package dashboard

import (
	"bytes"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"deltarelay/testdata/contracts"
)

func TestUsageHistoryContractAndDecoder(t *testing.T) {
	for _, c := range contracts.Cases(t, "usage-history-cases.json") {
		t.Run(c.Name, func(t *testing.T) {
			data := c.Payload(t, "usage-history-v1.json")
			history, ok := decodeSystemUsageHistory(data)
			if ok != c.Valid {
				t.Fatalf("validity = %v, want %v", ok, c.Valid)
			}
			if !c.Valid {
				return
			}
			encoded, err := json.Marshal(history)
			if err != nil {
				t.Fatal(err)
			}
			contracts.EqualJSON(t, encoded, data)
		})
	}
}

func TestUsageHistoryDefaultsMissingSampleIntervalToZero(t *testing.T) {
	var value map[string]any
	if json.Unmarshal(contracts.Read(t, "usage-history-v1.json"), &value) != nil {
		t.Fatal("invalid fixture")
	}
	delete(value, "sample_interval_seconds")
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	history, ok := decodeSystemUsageHistory(data)
	if !ok || history.SampleIntervalSeconds != 0 {
		t.Fatalf("missing interval should report zero: ok=%v interval=%d", ok, history.SampleIntervalSeconds)
	}
}

func TestUsageHistoryEndpointIsBoundedAndStripsSupervisorExtras(t *testing.T) {
	fixture := contracts.Read(t, "usage-history-v1.json")
	var calls atomic.Int32
	socket := unixServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls.Add(1)
		if r.Method != "GET" || r.URL.Path != "/usage-history" || r.URL.RawQuery != "bucket=3600&end=1793536200&start=1793527200" {
			t.Errorf("unexpected supervisor request: %s %s", r.Method, r.URL)
		}
		if r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" || r.Header.Get("X-DeltaRelay-Control") != "" {
			t.Error("browser credentials reached the supervisor")
		}
		var value map[string]any
		if json.Unmarshal(fixture, &value) != nil {
			t.Fatal("invalid fixture")
		}
		value["private"] = "must-not-be-forwarded"
		data, _ := json.Marshal(value)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(data)
	}))
	h, err := New(Config{GatewayURL: "http://127.0.0.1:1", LocalToken: "gateway-private", ControlSocket: socket})
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()
	for _, method := range []string{"GET", "HEAD"} {
		r := httptest.NewRequest(method, "http://localhost/api/system/usage-history?start=1793527200&end=1793536200&bucket=3600", nil)
		r.Header.Set("Authorization", "Bearer browser-private")
		r.Header.Set("Cookie", "private-cookie")
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if w.Code != http.StatusOK || w.Header().Get("Cache-Control") != "no-store" || strings.Contains(w.Body.String(), "must-not-be-forwarded") {
			t.Fatalf("usage history unavailable or unsafe: %d %s", w.Code, w.Body)
		}
		if method == "HEAD" && w.Body.Len() != 0 || method == "GET" && !strings.Contains(w.Body.String(), `"observed_seconds":6000`) {
			t.Fatal(w.Body)
		}
	}
	for _, query := range []string{
		"", "?start=1&end=2", "?start=1&end=2&bucket=1&extra=1",
		"?start=1&end=2&bucket=1&bucket=1", "?start=-1&end=2&bucket=1",
		"?start=1&end=2&bucket=0", "?start=1&end=2&bucket=1e3",
		"?start=1&end=999999999999&bucket=1",
	} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest("GET", "http://localhost/api/system/usage-history"+query, nil))
		if w.Code != http.StatusBadRequest {
			t.Fatalf("invalid query accepted: %s %d", query, w.Code)
		}
	}
	if calls.Load() != 2 {
		t.Fatalf("invalid queries reached the supervisor: %d", calls.Load())
	}
	for _, method := range []string{"POST", "DELETE"} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(method, "http://localhost/api/system/usage-history?start=1&end=2&bucket=1", strings.NewReader(`{"command":"evil"}`)))
		if w.Code != http.StatusMethodNotAllowed {
			t.Fatal(w.Code)
		}
	}
	r := httptest.NewRequest("GET", "http://localhost/api/system/usage-history?start=1&end=2&bucket=1", nil)
	r.Header.Set("Sec-Fetch-Site", "cross-site")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != http.StatusForbidden || calls.Load() != 2 {
		t.Fatalf("unsafe request reached usage history: %d calls=%d", w.Code, calls.Load())
	}
}

func TestUsageHistoryMapsSupervisorFailures(t *testing.T) {
	fixture := contracts.Read(t, "usage-history-v1.json")
	for _, kind := range []string{"old", "bad-request", "server-error", "malformed", "version", "time", "totals", "content-type", "oversized", "private"} {
		t.Run(kind, func(t *testing.T) {
			var value map[string]any
			if json.Unmarshal(fixture, &value) != nil {
				t.Fatal("invalid fixture")
			}
			switch kind {
			case "version":
				value["version"] = 2
			case "time":
				value["generated_at"] = "yesterday"
			case "totals":
				value["accounts"].([]any)[0].(map[string]any)["totals"] = map[string]any{"rolling": map[string]any{"consumed_percent_x100": 1}}
			case "private":
				value["private"] = "not-forwarded"
			}
			data, _ := json.Marshal(value)
			socket := unixServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/json")
				switch kind {
				case "old":
					w.WriteHeader(http.StatusNotFound)
				case "bad-request":
					w.WriteHeader(http.StatusBadRequest)
				case "server-error":
					w.WriteHeader(http.StatusInternalServerError)
					_, _ = w.Write(data)
				case "malformed":
					_, _ = w.Write([]byte(`{"version":`))
				case "content-type":
					w.Header().Set("Content-Type", "text/plain")
					_, _ = w.Write(data)
				case "oversized":
					_, _ = w.Write(bytes.Repeat([]byte(" "), maxUsageHistoryBody+2))
				default:
					_, _ = w.Write(data)
				}
			}))
			h, err := New(Config{GatewayURL: "http://localhost:1", LocalToken: "secret", ControlSocket: socket})
			if err != nil {
				t.Fatal(err)
			}
			defer h.Close()
			w := httptest.NewRecorder()
			h.ServeHTTP(w, httptest.NewRequest("GET", "http://localhost/api/system/usage-history?start=1793527200&end=1793536200&bucket=3600", nil))
			status, code := http.StatusBadGateway, "invalid_supervisor_response"
			switch kind {
			case "old":
				status, code = http.StatusServiceUnavailable, "supervisor_upgrade_required"
			case "bad-request":
				status, code = http.StatusBadRequest, "invalid_request"
			case "private":
				status, code = http.StatusOK, ""
			}
			if w.Code != status || code != "" && !strings.Contains(w.Body.String(), code) ||
				code == "" && strings.Contains(w.Body.String(), "not-forwarded") {
				t.Fatalf("invalid usage history response: %d %s", w.Code, w.Body)
			}
		})
	}
}

func TestUsageHistoryRequiresSupervisorConfiguration(t *testing.T) {
	h := newHandler(t, "http://localhost:1")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest("GET", "http://localhost/api/system/usage-history?start=1&end=2&bucket=1", nil))
	if w.Code != http.StatusServiceUnavailable || !strings.Contains(w.Body.String(), "controls_not_configured") {
		t.Fatalf("unexpected unconfigured response: %d %s", w.Code, w.Body)
	}
}

func TestUsageHistoryQueryCanonicalizesDecodedValues(t *testing.T) {
	params, ok := parseHistoryQuery("start=01793527200&end=1793536200&bucket=03600")
	if !ok || params.canonical != "bucket=3600&end=1793536200&start=1793527200" ||
		params.start != 1793527200 || params.end != 1793536200 || params.bucket != 3600 {
		t.Fatalf("unexpected canonical query: %+v %v", params, ok)
	}
	encoded, ok := parseHistoryQuery("st%61rt=1793527200&end=1793536200&bucket=3600")
	if !ok || encoded.canonical != "bucket=3600&end=1793536200&start=1793527200" {
		t.Fatalf("unexpected encoded query: %q %v", encoded.canonical, ok)
	}
}

func TestUsageHistoryReportsSupervisorSocketFailure(t *testing.T) {
	h, err := New(Config{GatewayURL: "http://localhost:1", LocalToken: "secret", ControlSocket: filepath.Join(t.TempDir(), "missing.sock")})
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest("GET", "http://localhost/api/system/usage-history?start=1&end=2&bucket=1", nil))
	if w.Code != http.StatusServiceUnavailable || !strings.Contains(w.Body.String(), "supervisor_unavailable") {
		t.Fatalf("unexpected unavailable response: %d %s", w.Code, w.Body)
	}
}

func TestUsageHistoryRejectsResponseForAnotherRange(t *testing.T) {
	fixture := contracts.Read(t, "usage-history-v1.json")
	socket := unixServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write(fixture)
	}))
	h, err := New(Config{GatewayURL: "http://localhost:1", LocalToken: "secret", ControlSocket: socket})
	if err != nil {
		t.Fatal(err)
	}
	defer h.Close()
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest("GET", "http://localhost/api/system/usage-history?start=1793530800&end=1793539800&bucket=3600", nil))
	if w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), "invalid_supervisor_response") {
		t.Fatalf("mismatched range accepted: %d %s", w.Code, w.Body)
	}
}

func generatedUsageHistory(accounts, buckets int) SystemUsageHistory {
	start := time.Date(2026, 11, 1, 10, 0, 0, 0, time.UTC)
	const bucketSeconds = int64(6)
	end := start.Add(time.Duration(int64(buckets)*bucketSeconds) * time.Second)
	history := SystemUsageHistory{
		Version:       usageHistoryVersion,
		State:         "ready",
		TrackingSince: start.Format(time.RFC3339),
		GeneratedAt:   end.Format(time.RFC3339),
		Start:         start.Format(time.RFC3339),
		End:           end.Format(time.RFC3339),
		BucketSeconds: bucketSeconds,
		SampleSeconds: 120,
		Accounts:      make([]usageHistoryAccount, accounts),
		Persistent:    true,
	}
	level := int64(0)
	limited := false
	resetsAt := end.Format(time.RFC3339)
	point := usageWindowPoint{ConsumedPercentX100: 1, LevelPercentX100: &level, Limited: &limited, ResetsAt: &resetsAt}
	total := usageWindowTotal{ConsumedPercentX100: 1}
	for accountIndex := range history.Accounts {
		bucketList := make([]usageHistoryBucket, buckets)
		for bucketIndex := range bucketList {
			bucketList[bucketIndex] = usageHistoryBucket{Start: start.Add(time.Duration(int64(bucketIndex)*bucketSeconds) * time.Second).Format(time.RFC3339)}
		}
		bucketList[0].Seconds = bucketSeconds
		bucketList[0].Samples = 1
		bucketList[0].Rolling = point
		bucketList[0].Weekly = point
		bucketList[0].Monthly = point
		history.Accounts[accountIndex] = usageHistoryAccount{
			ID:      fmt.Sprintf("%032x", accountIndex+1),
			Label:   fmt.Sprintf("Key %03d", accountIndex),
			Buckets: bucketList,
			Totals:  usageHistoryTotals{Rolling: total, Weekly: total, Monthly: total, ObservedSeconds: bucketSeconds, Samples: 1},
		}
	}
	return history
}

func TestUsageHistoryGeneratedUpperBoundaries(t *testing.T) {
	for _, test := range []struct {
		name     string
		accounts int
		buckets  int
		valid    bool
	}{
		{name: "accounts-at-limit", accounts: maxUsageHistoryAccounts, buckets: 1, valid: true},
		{name: "accounts-over-limit", accounts: maxUsageHistoryAccounts + 1, buckets: 1, valid: false},
		{name: "buckets-at-limit", accounts: 1, buckets: maxHistoryBuckets, valid: true},
		{name: "buckets-over-limit", accounts: 1, buckets: maxHistoryBuckets + 1, valid: false},
	} {
		t.Run(test.name, func(t *testing.T) {
			data, err := json.Marshal(generatedUsageHistory(test.accounts, test.buckets))
			if err != nil {
				t.Fatal(err)
			}
			if _, ok := decodeSystemUsageHistory(data); ok != test.valid {
				t.Fatalf("validity = %v, want %v", ok, test.valid)
			}
		})
	}
}

func maximumUsageHistory() SystemUsageHistory {
	start := time.Date(2026, 11, 1, 10, 0, 0, 0, time.UTC)
	const bucketSeconds = maxHistorySpan / maxHistoryBuckets
	end := start.Add(time.Duration(maxHistorySpan) * time.Second)
	level := int64(maxUsageLevelPercent)
	limited := false
	resetsAt := [usageWindowCount]string{
		usageWindowRolling: "2037-01-05T06:07:08.123456789+05:30",
		usageWindowWeekly:  "2037-01-06T06:07:08.987654321-08:00",
		usageWindowMonthly: "2037-01-07T06:07:08.111111111+13:45",
	}
	var points [usageWindowCount]usageWindowPoint
	var totals usageHistoryTotals
	for index, window := range usageHistoryWindows {
		consumed := usageConsumedLimit(maxHistorySpan, window.seconds) / maxHistoryBuckets
		points[index] = usageWindowPoint{
			ConsumedPercentX100: consumed,
			LevelPercentX100:    &level,
			Limited:             &limited,
			ResetsAt:            &resetsAt[index],
		}
		switch index {
		case usageWindowRolling:
			totals.Rolling = usageWindowTotal{ConsumedPercentX100: consumed * maxHistoryBuckets}
		case usageWindowWeekly:
			totals.Weekly = usageWindowTotal{ConsumedPercentX100: consumed * maxHistoryBuckets}
		case usageWindowMonthly:
			totals.Monthly = usageWindowTotal{ConsumedPercentX100: consumed * maxHistoryBuckets}
		}
	}
	totals.ObservedSeconds = maxHistorySpan
	totals.Samples = maxUsageSamples
	buckets := make([]usageHistoryBucket, maxHistoryBuckets)
	for index := range buckets {
		buckets[index] = usageHistoryBucket{
			Start:   start.Add(time.Duration(int64(index)*bucketSeconds) * time.Second).Format(time.RFC3339),
			Seconds: bucketSeconds,
			Samples: maxUsageSamples / maxHistoryBuckets,
			Rolling: points[usageWindowRolling],
			Weekly:  points[usageWindowWeekly],
			Monthly: points[usageWindowMonthly],
		}
	}
	label := strings.Repeat("x", maxUsageLabelRunes)
	accounts := make([]usageHistoryAccount, maxUsageHistoryAccounts)
	for index := range accounts {
		accounts[index] = usageHistoryAccount{
			ID:      fmt.Sprintf("%032x", index+1),
			Label:   label,
			Buckets: buckets,
			Totals:  totals,
		}
	}
	return SystemUsageHistory{
		Version:       usageHistoryVersion,
		State:         "ready",
		TrackingSince: start.Format(time.RFC3339),
		GeneratedAt:   end.Format(time.RFC3339),
		Start:         start.Format(time.RFC3339),
		End:           end.Format(time.RFC3339),
		BucketSeconds: bucketSeconds,
		SampleSeconds: maxUsageSampleSeconds,
		Accounts:      accounts,
		Persistent:    true,
	}
}

func TestUsageHistoryMaximumShapeFitsBodyLimit(t *testing.T) {
	data, err := json.Marshal(maximumUsageHistory())
	if err != nil {
		t.Fatal(err)
	}
	if len(data) > maxUsageHistoryBody {
		t.Fatalf("maximum shape encodes %d bytes, body limit %d", len(data), maxUsageHistoryBody)
	}
	if len(data) <= maxUsageHistoryBody/2 {
		t.Fatalf("maximum shape encodes only %d bytes, body limit %d", len(data), maxUsageHistoryBody)
	}
	if _, ok := decodeSystemUsageHistory(data); !ok {
		t.Fatal("maximum shape rejected")
	}
	t.Logf("maximum shape encodes %d bytes, body limit %d", len(data), maxUsageHistoryBody)
}

func singleBucketUsageHistory(start, end time.Time, bucketSeconds int64) SystemUsageHistory {
	level := int64(0)
	limited := false
	resetsAt := end.Format(time.RFC3339Nano)
	point := usageWindowPoint{ConsumedPercentX100: 1, LevelPercentX100: &level, Limited: &limited, ResetsAt: &resetsAt}
	total := usageWindowTotal{ConsumedPercentX100: 1}
	return SystemUsageHistory{
		Version:       usageHistoryVersion,
		State:         "ready",
		TrackingSince: start.Format(time.RFC3339Nano),
		GeneratedAt:   end.Format(time.RFC3339Nano),
		Start:         start.Format(time.RFC3339Nano),
		End:           end.Format(time.RFC3339Nano),
		BucketSeconds: bucketSeconds,
		SampleSeconds: 120,
		Accounts: []usageHistoryAccount{{
			ID:    fmt.Sprintf("%032x", 1),
			Label: "Key 001",
			Buckets: []usageHistoryBucket{{
				Start:   start.Format(time.RFC3339Nano),
				Seconds: 1,
				Samples: 1,
				Rolling: point,
				Weekly:  point,
				Monthly: point,
			}},
			Totals: usageHistoryTotals{Rolling: total, Weekly: total, Monthly: total, ObservedSeconds: 1, Samples: 1},
		}},
		Persistent: true,
	}
}

func TestUsageHistoryBucketSecondsSharesQueryCap(t *testing.T) {
	start := time.Date(2026, 11, 1, 10, 0, 0, 0, time.UTC)
	for _, test := range []struct {
		name    string
		seconds int64
		valid   bool
	}{
		{name: "at-limit", seconds: maxHistoryQueryValue, valid: true},
		{name: "over-limit", seconds: maxHistoryQueryValue + 1, valid: false},
	} {
		t.Run(test.name, func(t *testing.T) {
			data, err := json.Marshal(singleBucketUsageHistory(start, start.Add(time.Second), test.seconds))
			if err != nil {
				t.Fatal(err)
			}
			if _, ok := decodeSystemUsageHistory(data); ok != test.valid {
				t.Fatalf("validity = %v, want %v", ok, test.valid)
			}
		})
	}
}

func TestUsageHistoryQuerySharesQueryCap(t *testing.T) {
	if _, ok := parseHistoryQuery(fmt.Sprintf("start=1&end=2&bucket=%d", maxHistoryQueryValue)); !ok {
		t.Fatal("bucket at query cap rejected")
	}
	if _, ok := parseHistoryQuery(fmt.Sprintf("start=1&end=2&bucket=%d", maxHistoryQueryValue+1)); ok {
		t.Fatal("bucket over query cap accepted")
	}
}

func TestUsageHistoryRangeRequiresWholeSeconds(t *testing.T) {
	start := time.Date(2026, 11, 1, 10, 0, 0, 0, time.UTC)
	for _, test := range []struct {
		name  string
		start time.Time
		end   time.Time
		valid bool
	}{
		{name: "whole", start: start, end: start.Add(time.Second), valid: true},
		{name: "fractional-start", start: start.Add(500 * time.Millisecond), end: start.Add(1500 * time.Millisecond), valid: false},
		{name: "fractional-end", start: start, end: start.Add(1500 * time.Millisecond), valid: false},
	} {
		t.Run(test.name, func(t *testing.T) {
			data, err := json.Marshal(singleBucketUsageHistory(test.start, test.end, 3600))
			if err != nil {
				t.Fatal(err)
			}
			if _, ok := decodeSystemUsageHistory(data); ok != test.valid {
				t.Fatalf("validity = %v, want %v", ok, test.valid)
			}
		})
	}
	fractional := singleBucketUsageHistory(start, start.Add(time.Second), 3600)
	fractional.TrackingSince = start.Add(-time.Hour).Add(500 * time.Millisecond).Format(time.RFC3339Nano)
	fractional.GeneratedAt = start.Add(30 * time.Minute).Add(500 * time.Millisecond).Format(time.RFC3339Nano)
	data, err := json.Marshal(fractional)
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := decodeSystemUsageHistory(data); !ok {
		t.Fatal("fractional tracking/generated timestamps rejected")
	}
}

func TestUsageHistoryRejectsSubNanosecondRangeAndBucketStart(t *testing.T) {
	start := time.Date(2026, 11, 1, 10, 0, 0, 0, time.UTC)
	for _, test := range []struct {
		name   string
		mutate func(*SystemUsageHistory)
		valid  bool
	}{
		{name: "start", mutate: func(h *SystemUsageHistory) { h.Start = "2026-11-01T10:00:00.0000000001Z" }, valid: false},
		{name: "end", mutate: func(h *SystemUsageHistory) { h.End = "2026-11-01T10:00:01.0000000001Z" }, valid: false},
		{name: "zero-fraction", mutate: func(h *SystemUsageHistory) { h.Start = "2026-11-01T10:00:00.000Z" }, valid: true},
		{name: "bucket-start", mutate: func(h *SystemUsageHistory) { h.Accounts[0].Buckets[0].Start = "2026-11-01T10:00:00.0000000001Z" }, valid: false},
	} {
		t.Run(test.name, func(t *testing.T) {
			history := singleBucketUsageHistory(start, start.Add(time.Second), 3600)
			test.mutate(&history)
			data, err := json.Marshal(history)
			if err != nil {
				t.Fatal(err)
			}
			if _, ok := decodeSystemUsageHistory(data); ok != test.valid {
				t.Fatalf("validity = %v, want %v", ok, test.valid)
			}
		})
	}
}

func TestUsageHistoryContentType(t *testing.T) {
	fixture := contracts.Read(t, "usage-history-v1.json")
	for _, test := range []struct {
		name        string
		contentType string
		status      int
	}{
		{name: "exact", contentType: "application/json", status: http.StatusOK},
		{name: "parameters", contentType: "application/json; charset=utf-8", status: http.StatusOK},
		{name: "case", contentType: "Application/JSON", status: http.StatusOK},
		{name: "suffix", contentType: "application/jsonx", status: http.StatusBadGateway},
		{name: "other-type", contentType: "text/json", status: http.StatusBadGateway},
	} {
		t.Run(test.name, func(t *testing.T) {
			socket := unixServer(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", test.contentType)
				_, _ = w.Write(fixture)
			}))
			h, err := New(Config{GatewayURL: "http://localhost:1", LocalToken: "secret", ControlSocket: socket})
			if err != nil {
				t.Fatal(err)
			}
			defer h.Close()
			w := httptest.NewRecorder()
			h.ServeHTTP(w, httptest.NewRequest("GET", "http://localhost/api/system/usage-history?start=1793527200&end=1793536200&bucket=3600", nil))
			if w.Code != test.status {
				t.Fatalf("content type %q: status = %d, want %d (%s)", test.contentType, w.Code, test.status, w.Body)
			}
		})
	}
}
