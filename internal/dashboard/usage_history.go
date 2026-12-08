package dashboard

import (
	"bytes"
	"encoding/json"
	"io"
	"mime"
	"net/http"
	"regexp"
	"strings"
	"time"
)

const (
	usageHistoryVersion     = 1
	maxUsageHistoryAccounts = 100
	maxUsageHistoryBody     = 128 << 20
	minUsageSampleSeconds   = 30
	maxUsageSampleSeconds   = 300
	maxUsageSampleInterval  = 86400
	maxUsageLevelPercent    = 10000
	maxUsageSafeInteger     = 1<<53 - 1
	maxUsageSamples         = 1_000_000_000
	maxUsageLabelRunes      = 80
)

var usageHistoryStates = []string{"ready", "not_configured"}

const (
	usageWindowRolling = iota
	usageWindowWeekly
	usageWindowMonthly
	usageWindowCount
)

var usageHistoryWindows = [usageWindowCount]struct {
	name    string
	seconds int64
}{
	usageWindowRolling: {name: "rolling", seconds: 5 * 3600},
	usageWindowWeekly:  {name: "weekly", seconds: 7 * 86400},
	usageWindowMonthly: {name: "monthly", seconds: 28 * 86400},
}

var usageAccountID = regexp.MustCompile(`^[a-f0-9]{32}$`)
var usageFraction = regexp.MustCompile(`\.(\d+)`)

type usageWindowPoint struct {
	ConsumedPercentX100 int64   `json:"consumed_percent_x100"`
	LevelPercentX100    *int64  `json:"level_percent_x100"`
	Limited             *bool   `json:"limited"`
	ResetsAt            *string `json:"resets_at"`
}

type usageWindowTotal struct {
	ConsumedPercentX100 int64 `json:"consumed_percent_x100"`
}

type usageHistoryTotals struct {
	Rolling         usageWindowTotal `json:"rolling"`
	Weekly          usageWindowTotal `json:"weekly"`
	Monthly         usageWindowTotal `json:"monthly"`
	ObservedSeconds int64            `json:"observed_seconds"`
	Samples         int64            `json:"samples"`
}

type usageHistoryBucket struct {
	Start   string           `json:"start"`
	Seconds int64            `json:"seconds"`
	Samples int64            `json:"samples"`
	Rolling usageWindowPoint `json:"rolling"`
	Weekly  usageWindowPoint `json:"weekly"`
	Monthly usageWindowPoint `json:"monthly"`
}

type usageHistoryAccount struct {
	ID      string               `json:"id"`
	Label   string               `json:"label"`
	Active  bool                 `json:"active"`
	Buckets []usageHistoryBucket `json:"buckets"`
	Totals  usageHistoryTotals   `json:"totals"`
}

type SystemUsageHistory struct {
	Version               int                   `json:"version"`
	State                 string                `json:"state"`
	TrackingSince         string                `json:"tracking_since"`
	GeneratedAt           string                `json:"generated_at"`
	Start                 string                `json:"start"`
	End                   string                `json:"end"`
	BucketSeconds         int64                 `json:"bucket_seconds"`
	SampleSeconds         int64                 `json:"sample_seconds"`
	SampleIntervalSeconds int64                 `json:"sample_interval_seconds"`
	Accounts              []usageHistoryAccount `json:"accounts"`
	Persistent            bool                  `json:"persistent"`
	StorageError          bool                  `json:"storage_error"`
}

func usageWindowFields(fields map[string]json.RawMessage) [usageWindowCount]json.RawMessage {
	var windows [usageWindowCount]json.RawMessage
	for index, window := range usageHistoryWindows {
		windows[index] = fields[window.name]
	}
	return windows
}

func usageWholeSecondTimestamp(value string) bool {
	if !statusTimestamp(value) {
		return false
	}
	fraction := usageFraction.FindStringSubmatch(value)
	return fraction == nil || strings.Trim(fraction[1], "0") == ""
}

func usageObject(data []byte, required ...string) map[string]json.RawMessage {
	var fields map[string]json.RawMessage
	if json.Unmarshal(data, &fields) != nil || fields == nil || len(fields) != len(required) {
		return nil
	}
	for _, name := range required {
		if _, ok := fields[name]; !ok {
			return nil
		}
	}
	return fields
}

func usageInteger(raw json.RawMessage, minimum, maximum int64) (int64, bool) {
	if raw == nil || bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		return 0, false
	}
	var value int64
	if json.Unmarshal(raw, &value) != nil || value < minimum || value > maximum {
		return 0, false
	}
	return value, true
}

func usageNullableInteger(raw json.RawMessage, minimum, maximum int64) (*int64, bool) {
	if bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		return nil, true
	}
	value, ok := usageInteger(raw, minimum, maximum)
	if !ok {
		return nil, false
	}
	return &value, true
}

func usageNullableBoolean(raw json.RawMessage) (*bool, bool) {
	if bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		return nil, true
	}
	var value bool
	if json.Unmarshal(raw, &value) != nil {
		return nil, false
	}
	return &value, true
}

func usageNullableTime(raw json.RawMessage) (*string, bool) {
	if bytes.Equal(bytes.TrimSpace(raw), []byte("null")) {
		return nil, true
	}
	var value string
	if json.Unmarshal(raw, &value) != nil || !statusTimestamp(value) {
		return nil, false
	}
	return &value, true
}

func usageConsumedLimit(length, windowLength int64) int64 {
	return (length + 2*windowLength) * maxUsageLevelPercent / windowLength
}

func decodeUsageWindowPoint(data []byte, samples, length, windowLength int64) (usageWindowPoint, bool) {
	fields := usageObject(data, "consumed_percent_x100", "level_percent_x100", "limited", "resets_at")
	if fields == nil {
		return usageWindowPoint{}, false
	}
	consumed, ok := usageInteger(fields["consumed_percent_x100"], 0, usageConsumedLimit(length, windowLength))
	if !ok {
		return usageWindowPoint{}, false
	}
	level, ok := usageNullableInteger(fields["level_percent_x100"], 0, maxUsageLevelPercent)
	if !ok {
		return usageWindowPoint{}, false
	}
	limited, ok := usageNullableBoolean(fields["limited"])
	if !ok {
		return usageWindowPoint{}, false
	}
	resetsAt, ok := usageNullableTime(fields["resets_at"])
	if !ok {
		return usageWindowPoint{}, false
	}
	if samples == 0 {
		if consumed != 0 || level != nil || limited != nil || resetsAt != nil {
			return usageWindowPoint{}, false
		}
	} else if level == nil || limited == nil || resetsAt == nil {
		return usageWindowPoint{}, false
	}
	return usageWindowPoint{ConsumedPercentX100: consumed, LevelPercentX100: level, Limited: limited, ResetsAt: resetsAt}, true
}

func decodeUsageWindowTotal(data []byte, span, windowLength int64) (usageWindowTotal, bool) {
	fields := usageObject(data, "consumed_percent_x100")
	if fields == nil {
		return usageWindowTotal{}, false
	}
	consumed, ok := usageInteger(fields["consumed_percent_x100"], 0, usageConsumedLimit(span, windowLength))
	if !ok {
		return usageWindowTotal{}, false
	}
	return usageWindowTotal{ConsumedPercentX100: consumed}, true
}

func decodeUsageTotals(data []byte, span, observedSeconds, samples int64, consumed [usageWindowCount]int64) (usageHistoryTotals, bool) {
	var totals usageHistoryTotals
	if json.Unmarshal(data, &totals) != nil {
		return usageHistoryTotals{}, false
	}
	fields := usageObject(data, "rolling", "weekly", "monthly", "observed_seconds", "samples")
	if fields == nil {
		return usageHistoryTotals{}, false
	}
	rawWindows := usageWindowFields(fields)
	for index, window := range usageHistoryWindows {
		total, ok := decodeUsageWindowTotal(rawWindows[index], span, window.seconds)
		if !ok || total.ConsumedPercentX100 != consumed[index] {
			return usageHistoryTotals{}, false
		}
		switch index {
		case usageWindowRolling:
			totals.Rolling = total
		case usageWindowWeekly:
			totals.Weekly = total
		case usageWindowMonthly:
			totals.Monthly = total
		}
	}
	observed, ok := usageInteger(fields["observed_seconds"], 0, span)
	if !ok || observed != observedSeconds {
		return usageHistoryTotals{}, false
	}
	count, ok := usageInteger(fields["samples"], 0, maxUsageSamples)
	if !ok || count != samples {
		return usageHistoryTotals{}, false
	}
	totals.ObservedSeconds = observed
	totals.Samples = count
	return totals, true
}

func decodeUsageBucket(data []byte, index, span, bucketSeconds int64, start time.Time) (usageHistoryBucket, [usageWindowCount]int64, int64, int64, bool) {
	var bucket usageHistoryBucket
	if json.Unmarshal(data, &bucket) != nil {
		return usageHistoryBucket{}, [usageWindowCount]int64{}, 0, 0, false
	}
	fields := usageObject(data, "start", "seconds", "samples", "rolling", "weekly", "monthly")
	if fields == nil {
		return usageHistoryBucket{}, [usageWindowCount]int64{}, 0, 0, false
	}
	if !usageWholeSecondTimestamp(bucket.Start) {
		return usageHistoryBucket{}, [usageWindowCount]int64{}, 0, 0, false
	}
	bucketStart, ok := parseHistoryTime(bucket.Start)
	if !ok || !bucketStart.Equal(start.Add(time.Duration(index)*time.Duration(bucketSeconds)*time.Second)) {
		return usageHistoryBucket{}, [usageWindowCount]int64{}, 0, 0, false
	}
	limit := bucketLimit(span, bucketSeconds, index)
	seconds, ok := usageInteger(fields["seconds"], 0, limit)
	if !ok {
		return usageHistoryBucket{}, [usageWindowCount]int64{}, 0, 0, false
	}
	samples, ok := usageInteger(fields["samples"], 0, maxUsageSamples)
	if !ok {
		return usageHistoryBucket{}, [usageWindowCount]int64{}, 0, 0, false
	}
	rawWindows := usageWindowFields(fields)
	var consumed [usageWindowCount]int64
	for windowIndex, window := range usageHistoryWindows {
		point, valid := decodeUsageWindowPoint(rawWindows[windowIndex], samples, limit, window.seconds)
		if !valid {
			return usageHistoryBucket{}, [usageWindowCount]int64{}, 0, 0, false
		}
		consumed[windowIndex] = point.ConsumedPercentX100
	}
	return bucket, consumed, seconds, samples, true
}

func decodeUsageAccount(data []byte, start time.Time, span, bucketSeconds, bucketCount, sampleSeconds int64) (usageHistoryAccount, bool) {
	var account usageHistoryAccount
	if json.Unmarshal(data, &account) != nil {
		return usageHistoryAccount{}, false
	}
	fields := usageObject(data, "id", "label", "active", "buckets", "totals")
	if fields == nil || !usageAccountID.MatchString(account.ID) || account.Label == "" || !safeText(account.Label, maxUsageLabelRunes) {
		return usageHistoryAccount{}, false
	}
	if bytes.Equal(bytes.TrimSpace(fields["active"]), []byte("null")) {
		return usageHistoryAccount{}, false
	}
	var rawBuckets []json.RawMessage
	if !json.Valid(fields["buckets"]) || json.Unmarshal(fields["buckets"], &rawBuckets) != nil ||
		rawBuckets == nil || len(rawBuckets) != len(account.Buckets) ||
		int64(len(rawBuckets)) != bucketCount || len(rawBuckets) > maxHistoryBuckets {
		return usageHistoryAccount{}, false
	}
	var consumed [usageWindowCount]int64
	var observedSeconds, samples int64
	for index, raw := range rawBuckets {
		bucket, sums, seconds, count, ok := decodeUsageBucket(raw, int64(index), span, bucketSeconds, start)
		if !ok || observedSeconds > maxUsageSafeInteger-seconds || samples > maxUsageSafeInteger-count {
			return usageHistoryAccount{}, false
		}
		account.Buckets[index] = bucket
		for windowIndex := range consumed {
			consumed[windowIndex] += sums[windowIndex]
		}
		observedSeconds += seconds
		samples += count
	}
	if observedSeconds > span || samples == 0 {
		return usageHistoryAccount{}, false
	}
	totals, ok := decodeUsageTotals(fields["totals"], span, observedSeconds, samples, consumed)
	if !ok || totals.ObservedSeconds > totals.Samples*sampleSeconds {
		return usageHistoryAccount{}, false
	}
	account.Totals = totals
	return account, true
}

func usageAccountsOrdered(accounts []usageHistoryAccount) bool {
	for index := 1; index < len(accounts); index++ {
		previous, current := accounts[index-1], accounts[index]
		if previous.Active != current.Active {
			if !previous.Active {
				return false
			}
			continue
		}
		if previous.Label == current.Label {
			if previous.ID >= current.ID {
				return false
			}
		} else if previous.Label > current.Label {
			return false
		}
	}
	return true
}

func decodeSystemUsageHistory(data []byte) (SystemUsageHistory, bool) {
	var history SystemUsageHistory
	root := statusFields(data, "version", "state", "tracking_since", "generated_at", "start", "end",
		"bucket_seconds", "sample_seconds", "accounts", "persistent", "storage_error")
	if root == nil || json.Unmarshal(data, &history) != nil || history.Version != usageHistoryVersion ||
		!oneOf(history.State, usageHistoryStates...) {
		return SystemUsageHistory{}, false
	}
	start, startOK := parseHistoryTime(history.Start)
	end, endOK := parseHistoryTime(history.End)
	trackingSince, trackingOK := parseHistoryTime(history.TrackingSince)
	generatedAt, generatedOK := parseHistoryTime(history.GeneratedAt)
	if !startOK || !endOK || !trackingOK || !generatedOK || !start.Before(end) ||
		!usageWholeSecondTimestamp(history.Start) || !usageWholeSecondTimestamp(history.End) ||
		trackingSince.After(generatedAt) {
		return SystemUsageHistory{}, false
	}
	spanSeconds := int64(end.Sub(start) / time.Second)
	if spanSeconds < 1 || spanSeconds > maxHistorySpan ||
		history.BucketSeconds < 1 || history.BucketSeconds > maxHistoryQueryValue ||
		history.SampleSeconds < minUsageSampleSeconds || history.SampleSeconds > maxUsageSampleSeconds {
		return SystemUsageHistory{}, false
	}
	// Older supervisors predate the background sampler. Zero means unknown or
	// disabled; consumers fall back to the per-observation coverage so their
	// freshness warning keeps its old meaning.
	history.SampleIntervalSeconds = 0
	if raw := root["sample_interval_seconds"]; raw != nil {
		value, ok := usageInteger(raw, 0, maxUsageSampleInterval)
		if !ok {
			return SystemUsageHistory{}, false
		}
		history.SampleIntervalSeconds = value
	}
	bucketCount := (spanSeconds + history.BucketSeconds - 1) / history.BucketSeconds
	if bucketCount < 1 || bucketCount > maxHistoryBuckets {
		return SystemUsageHistory{}, false
	}
	var rawAccounts []json.RawMessage
	if !json.Valid(root["accounts"]) || json.Unmarshal(root["accounts"], &rawAccounts) != nil ||
		rawAccounts == nil || len(rawAccounts) != len(history.Accounts) || len(rawAccounts) > maxUsageHistoryAccounts {
		return SystemUsageHistory{}, false
	}
	if history.State == "not_configured" && len(rawAccounts) != 0 {
		return SystemUsageHistory{}, false
	}
	seen := make(map[string]bool, len(rawAccounts))
	for index, raw := range rawAccounts {
		account, ok := decodeUsageAccount(raw, start, spanSeconds, history.BucketSeconds, bucketCount, history.SampleSeconds)
		if !ok || seen[account.ID] {
			return SystemUsageHistory{}, false
		}
		seen[account.ID] = true
		history.Accounts[index] = account
	}
	if !usageAccountsOrdered(history.Accounts) {
		return SystemUsageHistory{}, false
	}
	return history, true
}

func (h *Handler) usageHistory(w http.ResponseWriter, r *http.Request) {
	query, ok := parseHistoryQuery(r.URL.RawQuery)
	if !ok {
		writeUnavailable(w, http.StatusBadRequest, "invalid_request")
		return
	}
	if h.control == nil {
		writeUnavailable(w, http.StatusServiceUnavailable, "controls_not_configured")
		return
	}
	request, _ := http.NewRequestWithContext(r.Context(), http.MethodGet, "http://supervisor/usage-history?"+query.canonical, nil)
	response, err := h.control.Do(request)
	if err != nil {
		writeUnavailable(w, http.StatusServiceUnavailable, "supervisor_unavailable")
		return
	}
	defer response.Body.Close()
	if response.StatusCode == http.StatusNotFound {
		writeUnavailable(w, http.StatusServiceUnavailable, "supervisor_upgrade_required")
		return
	}
	data, readErr := io.ReadAll(io.LimitReader(response.Body, maxUsageHistoryBody+1))
	if response.StatusCode == http.StatusBadRequest {
		writeUnavailable(w, http.StatusBadRequest, "invalid_request")
		return
	}
	contentType, _, contentTypeErr := mime.ParseMediaType(response.Header.Get("Content-Type"))
	history, valid := decodeSystemUsageHistory(data)
	if response.StatusCode != http.StatusOK || readErr != nil || len(data) > maxUsageHistoryBody ||
		contentTypeErr != nil || contentType != "application/json" || !valid {
		writeUnavailable(w, http.StatusBadGateway, "invalid_supervisor_response")
		return
	}
	decodedStart, startOK := parseHistoryTime(history.Start)
	decodedEnd, endOK := parseHistoryTime(history.End)
	if !startOK || !endOK || !decodedStart.Equal(time.Unix(query.start, 0)) ||
		!decodedEnd.Equal(time.Unix(query.end, 0)) || history.BucketSeconds != query.bucket {
		writeUnavailable(w, http.StatusBadGateway, "invalid_supervisor_response")
		return
	}
	w.Header().Set("Content-Type", "application/json")
	if r.Method != http.MethodHead {
		_ = json.NewEncoder(w).Encode(history)
	}
}
