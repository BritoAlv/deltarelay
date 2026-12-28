package telemetry

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"deltarelay/internal/fsx"
	"deltarelay/internal/segmentlog"
	transferstats "deltarelay/internal/transfer"
)

var sampleTransfer = transferstats.Stats{BodyBytes: 10000, UploadedChunkBytes: 700, RequestBodyBytesSent: 450, ReusedBodyBytes: 9000}

func recorder(t *testing.T, path string) *Recorder {
	t.Helper()
	r, err := Open(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(r.Close)
	return r
}

func recorderWith(t *testing.T, path string, write func(string, any) error, flushAfter, shutdown time.Duration) *Recorder {
	t.Helper()
	r, err := openRecorder(path, "local", write, flushAfter, shutdown)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(r.Close)
	return r
}

func waitFor(t *testing.T, description string, condition func() bool) {
	t.Helper()
	deadline := time.Now().Add(3 * time.Second)
	for time.Now().Before(deadline) {
		if condition() {
			return
		}
		time.Sleep(time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", description)
}

func readSnapshot(t *testing.T, path string) Snapshot {
	t.Helper()
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	var snapshot Snapshot
	if err := json.Unmarshal(data, &snapshot); err != nil {
		t.Fatal(err)
	}
	return snapshot
}

func TestAggregationAndConcurrentRequests(t *testing.T) {
	r := recorder(t, "")
	var wg sync.WaitGroup
	for i := 0; i < 64; i++ {
		wg.Add(1)
		go func(i int) {
			defer wg.Done()
			sequence := r.Begin(fmt.Sprintf("request-%016d", i), fmt.Sprintf("ses_%d", i%4), "mock", "primary")
			_ = r.Snapshot()
			r.Finish(sequence, 200, false, "", sampleTransfer, 25, 100)
			// Finishing twice must not double-count or take active below zero.
			r.Finish(sequence, 200, false, "", sampleTransfer, 25, 100)
		}(i)
	}
	wg.Wait()
	s := r.Snapshot()
	if len(s.Sessions) != 4 || s.Totals.Requests != 64 || s.Totals.Active != 0 || s.Totals.BodyBytes != 640000 || s.Totals.EncodedUploadBytes != 28800 || s.Totals.ResponseBytes != 1600 {
		t.Fatalf("unexpected totals: %+v", s.Totals)
	}
	for _, session := range s.Sessions {
		if session.Active != 0 || session.Requests != 16 {
			t.Fatalf("bad session totals: %+v", session)
		}
	}
	s.Sessions[0].ID = "mutated"
	s.RecentRequests[0].ID = "mutated"
	if r.Snapshot().Sessions[0].ID == "mutated" || r.Snapshot().RecentRequests[0].ID == "mutated" {
		t.Fatal("snapshot shared mutable slices")
	}
}

func TestCaptureLinkPersistenceAndValidation(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, path)
	captureID := strings.Repeat("a", 32)
	sequence := r.Begin("captured-request-0001", "ses_capture", "mock", "primary")
	r.AttachCapture(sequence, captureID)
	r.Finish(sequence, 200, false, "", sampleTransfer, 1, 1)
	r.Close()
	reopened := recorder(t, path)
	if saved := reopened.Snapshot(); saved.RecentRequests[0].CaptureID != captureID {
		t.Fatal("capture link was not persisted")
	}
	reopened.Close()

	legacy := filepath.Join(t.TempDir(), "legacy.json")
	now := time.Now().UTC()
	bad := Snapshot{
		Version: 1, Host: "local", Since: now.Add(-time.Hour), AccountingVersion: currentAccountingVersion,
		Totals: Totals{Requests: 1}, HostTotals: map[string]Totals{"local": {Requests: 1}},
		Sessions:       []Session{{Host: "local", ID: "ses_capture", StartedAt: now, UpdatedAt: now, Upstream: "mock", LastStatus: 200, LastRequestID: "captured-request-0001", Totals: Totals{Requests: 1}}},
		RecentRequests: []Request{{Host: "local", Sequence: 1, ID: "captured-request-0001", SessionID: "ses_capture", Upstream: "mock", Kind: "primary", StartedAt: now, FinishedAt: &now, State: "completed", Status: 200, CaptureID: "not-a-capture-id"}},
		Traffic:        newTraffic(now),
	}
	data, err := json.Marshal(bad)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(legacy, data, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(legacy); err == nil {
		t.Fatal("malformed capture ID accepted from history")
	}
}

func TestPrivatePersistenceAndRestart(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, path)
	completed := r.Begin("completed-request-0001", "ses_first", "mock", "primary")
	r.Finish(completed, 200, false, "", sampleTransfer, 17, 42)
	r.Begin("running-request-00001", "ses_first", "mock", "compaction")
	if _, err := Open(path); err == nil {
		t.Fatal("two gateways could overwrite the same history file")
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatal("history is not private")
	}
	r.Close()
	reopened := recorder(t, path)
	s := reopened.Snapshot()
	if !s.Persistent || s.PersistenceError || s.Totals.Requests != 2 || s.Totals.Active != 0 || s.Totals.Failed != 1 || s.Totals.BodyBytes != sampleTransfer.BodyBytes {
		t.Fatalf("restart lost or inflated counters: %+v", s)
	}
	if s.RecentRequests[1].State != "interrupted" || s.RecentRequests[1].ErrorCode != "gateway_restarted" || s.Sessions[0].LastError != "gateway_restarted" {
		t.Fatal("restart still reports old requests as running")
	}
	newID := reopened.Begin("new-request-000000001", "ses_first", "mock", "title")
	if newID <= s.RecentRequests[1].Sequence {
		t.Fatal("request sequence reused after restart")
	}
	reopened.Finish(newID, 499, true, "", transferstats.Stats{}, 0, 30)
	final := reopened.Snapshot()
	if final.RecentRequests[2].State != "cancelled" {
		t.Fatal("cancellation not recorded")
	}
	if final.Totals.Failed != 1 || final.Totals.Cancelled != 1 || final.Sessions[0].Failed != 1 || final.Sessions[0].Cancelled != 1 {
		t.Fatalf("cancellation was counted as a failure: totals=%+v session=%+v", final.Totals, final.Sessions[0].Totals)
	}
}

func TestSharedHistorySeparatesHostsWithoutResettingTotals(t *testing.T) {
	path := filepath.Join(t.TempDir(), "stats.json")
	first, err := OpenWithHost(path, "alpha")
	if err != nil {
		t.Fatal(err)
	}
	sequence := first.Begin("request-alpha-0001", "ses_shared", "mock", "primary")
	first.Finish(sequence, 200, false, "", sampleTransfer, 10, 20)
	first.Close()

	second, err := OpenWithHost(path, "beta")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(second.Close)
	sequence = second.Begin("request-beta-0001", "ses_shared", "mock", "primary")
	second.Finish(sequence, 200, false, "", sampleTransfer, 10, 20)
	s := second.Snapshot()
	if len(s.Sessions) != 2 || s.Sessions[0].ID != "ses_shared" || s.Sessions[1].Host == s.Sessions[0].Host {
		t.Fatalf("host sessions were not retained independently: %+v", s.Sessions)
	}
	if s.HostTotals["alpha"].Requests != 1 || s.HostTotals["beta"].Requests != 1 || s.Totals.Requests != 2 {
		t.Fatalf("host totals or global totals are wrong: hosts=%+v totals=%+v", s.HostTotals, s.Totals)
	}
	if len(s.Traffic.Hourly.Buckets) != 2 || s.Traffic.Hourly.Buckets[0].Host == s.Traffic.Hourly.Buckets[1].Host {
		t.Fatalf("traffic buckets did not keep host attribution: %+v", s.Traffic.Hourly.Buckets)
	}
	if s.RecentRequests[0].Host != "alpha" || s.RecentRequests[1].Host != "beta" {
		t.Fatalf("requests lost host attribution: %+v", s.RecentRequests)
	}
	if s.RecentRequests[0].Sequence >= s.RecentRequests[1].Sequence {
		t.Fatalf("request sequences were not carried across hosts: %+v", s.RecentRequests)
	}
}

func TestLegacyOutcomesAreSeparatedFromFailuresOnce(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	now := time.Now().UTC()
	totals := Totals{Requests: 7, Failed: 6, BodyBytes: 70, UploadedChunkBytes: 7, EncodedUploadBytes: 7, ReusedBodyBytes: 7, ResponseBytes: 7, DurationMillis: 7}
	legacy := Session{
		Host: "alpha", ID: "ses_legacy", StartedAt: now.Add(-time.Hour), UpdatedAt: now,
		Upstream: "mock", LastStatus: 499, LastError: "request_cancelled",
		Totals: Totals{Requests: 3, Failed: 3, BodyBytes: 30, UploadedChunkBytes: 3, EncodedUploadBytes: 3, ReusedBodyBytes: 3, ResponseBytes: 3, DurationMillis: 3},
	}
	realFailure := Session{
		Host: "alpha", ID: "ses_failed", StartedAt: now.Add(-time.Hour), UpdatedAt: now,
		Upstream: "mock", LastStatus: 507, LastError: "relay_failure",
		Totals: Totals{Requests: 1, Failed: 1, BodyBytes: 10, UploadedChunkBytes: 1, EncodedUploadBytes: 1, ReusedBodyBytes: 1, ResponseBytes: 1, DurationMillis: 1},
	}
	mixed := Session{
		Host: "alpha", ID: "ses_mixed", StartedAt: now.Add(-time.Hour), UpdatedAt: now,
		Upstream: "mock", LastStatus: 499, LastError: "request_cancelled",
		Totals: Totals{Requests: 2, Failed: 1, BodyBytes: 20, UploadedChunkBytes: 2, EncodedUploadBytes: 2, ReusedBodyBytes: 2, ResponseBytes: 2, DurationMillis: 2},
	}
	restarted := Session{
		Host: "alpha", ID: "ses_restarted", StartedAt: now.Add(-time.Hour), UpdatedAt: now,
		Upstream: "mock", LastStatus: 499, LastError: "gateway_restarted",
		Totals: Totals{Requests: 1, Failed: 1, BodyBytes: 10, UploadedChunkBytes: 1, EncodedUploadBytes: 1, ReusedBodyBytes: 1, ResponseBytes: 1, DurationMillis: 1},
	}
	saved := Snapshot{
		Version: 1, Host: "alpha", Since: now.Add(-time.Hour), AccountingVersion: 0,
		Totals: totals, HostTotals: map[string]Totals{"alpha": totals},
		Sessions: []Session{legacy, realFailure, mixed, restarted},
		Traffic:  newTraffic(now),
	}
	data, err := json.Marshal(saved)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}

	reopened, err := OpenWithHost(path, "alpha")
	if err != nil {
		t.Fatal(err)
	}
	s := reopened.Snapshot()
	if s.AccountingVersion != currentAccountingVersion {
		t.Fatalf("accounting version was not upgraded: %d", s.AccountingVersion)
	}
	if s.Totals.Requests != 7 || s.Totals.Failed != 3 || s.Totals.Cancelled != 0 || s.Totals.Legacy != 3 {
		t.Fatalf("global totals were not normalized: %+v", s.Totals)
	}
	if s.HostTotals["alpha"].Failed != 3 || s.HostTotals["alpha"].Legacy != 3 {
		t.Fatalf("host totals were not normalized: %+v", s.HostTotals["alpha"])
	}
	for _, session := range s.Sessions {
		switch session.ID {
		case "ses_legacy":
			if session.Failed != 0 || session.Legacy != 3 {
				t.Fatalf("legacy session was not separated: %+v", session.Totals)
			}
		case "ses_failed", "ses_mixed", "ses_restarted":
			if session.Failed != 1 || session.Legacy != 0 {
				t.Fatalf("non-legacy session changed: %+v", session.Totals)
			}
		}
	}
	reopened.Close()

	again, err := OpenWithHost(path, "alpha")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(again.Close)
	if s := again.Snapshot(); s.Totals.Failed != 3 || s.Totals.Legacy != 3 || s.HostTotals["alpha"].Legacy != 3 {
		t.Fatalf("normalization was not idempotent: %+v %+v", s.Totals, s.HostTotals["alpha"])
	}
}

func TestFutureAccountingVersionIsRejected(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	now := time.Now().UTC()
	saved := Snapshot{
		Version: 1, Host: "alpha", Since: now.Add(-time.Hour), AccountingVersion: currentAccountingVersion + 1,
		Totals: Totals{}, HostTotals: map[string]Totals{"alpha": {}}, Traffic: newTraffic(now),
	}
	data, err := json.Marshal(saved)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := OpenWithHost(path, "alpha"); err == nil {
		t.Fatal("accepted a future accounting version")
	}
}

func TestUnlimitedRetentionKeepsEveryObservation(t *testing.T) {
	const sessionCount = 300
	const requestCount = 1200
	r := recorder(t, "")
	active := r.Begin("active-request-000001", "ses_active", "mock", "primary")
	for i := 0; i < sessionCount; i++ {
		sequence := r.Begin(fmt.Sprintf("request-%016d", i), fmt.Sprintf("ses_%d", i), "mock", "primary")
		r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	}
	if s := r.Snapshot(); len(s.Sessions) != sessionCount+1 || s.EvictedSessions != 0 || s.Totals.Active != 1 {
		t.Fatalf("sessions were discarded: sessions=%d evicted=%d totals=%+v", len(s.Sessions), s.EvictedSessions, s.Totals)
	}
	r.Finish(active, 200, false, "", sampleTransfer, 0, 1)
	for i := 0; i < requestCount; i++ {
		sequence := r.Begin(fmt.Sprintf("recent-request-%016d", i), "ses_recent", "mock", "primary")
		r.Finish(sequence, 503, true, "relay_unreachable", sampleTransfer, 0, 1)
	}
	s := r.Snapshot()
	if len(s.RecentRequests) != sessionCount+1+requestCount || s.DroppedRequests != 0 {
		t.Fatalf("request entries were discarded: requests=%d dropped=%d", len(s.RecentRequests), s.DroppedRequests)
	}
	if s.Totals.Active != 0 || s.Totals.Failed != requestCount || s.SessionLimit != 0 || s.RequestLimit != 0 {
		t.Fatalf("unlimited history changed totals or limits: %+v %d %d", s.Totals, s.SessionLimit, s.RequestLimit)
	}
}

func TestClientLabelsAreRecordedPerSessionAndRequest(t *testing.T) {
	r := recorder(t, "")
	first := r.BeginWithClient("client-request-000001", "ses_client", "mock", "primary", "cli")
	second := r.BeginWithClient("client-request-000002", "ses_client", "mock", "title", "desktop")
	r.Finish(first, 200, false, "", sampleTransfer, 0, 1)
	r.Finish(second, 200, false, "", sampleTransfer, 0, 1)
	s := r.Snapshot()
	if len(s.Sessions) != 1 || len(s.Sessions[0].Clients) != 2 || s.Sessions[0].Clients[0] != "cli" || s.Sessions[0].Clients[1] != "desktop" {
		t.Fatalf("session clients were not retained: %+v", s.Sessions)
	}
	if s.RecentRequests[0].Client != "cli" || s.RecentRequests[1].Client != "desktop" {
		t.Fatalf("request clients were not retained: %+v", s.RecentRequests)
	}
	invalid := r.BeginWithClient("client-request-000003", "ses_client", "mock", "primary", "not a client")
	r.Finish(invalid, 200, false, "", sampleTransfer, 0, 1)
	if got := r.Snapshot(); got.RecentRequests[2].Client != "" || len(got.Sessions[0].Clients) != 2 {
		t.Fatalf("invalid client label was retained: %+v", got.RecentRequests[2])
	}
}

func TestInvalidLabelsAndKindsAreNotRecorded(t *testing.T) {
	r := recorder(t, "")
	for _, id := range []string{"../private", "https://secret", "session title", "<script>", strings.Repeat("a", 129)} {
		sequence := r.Begin("request-00000000001", id, "mock", "arbitrary-private-kind")
		r.Finish(sequence, 200, false, "", transferstats.Stats{}, 0, 1)
	}
	s := r.Snapshot()
	if len(s.Sessions) != 1 || s.Sessions[0].ID != "" || s.RecentRequests[0].Kind != "unknown" {
		t.Fatal("invalid metadata was retained")
	}
}

func TestRefusesUnsafeOrCorruptHistory(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	for _, contents := range []string{`{`, `{"version":99}`, `null`, `{}` + `{}`} {
		if err := os.WriteFile(path, []byte(contents), 0600); err != nil {
			t.Fatal(err)
		}
		if _, err := Open(path); err == nil {
			t.Fatalf("accepted invalid history: %q", contents)
		}
	}
	r := recorder(t, "")
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	data, _ := json.Marshal(r.Snapshot())
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(path); err == nil {
		t.Fatal("accepted world-readable history")
	}
	link := filepath.Join(t.TempDir(), "link")
	if err := os.Symlink(path, link); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(link); err == nil {
		t.Fatal("accepted symlinked history")
	}
}

func TestPersistenceFailureDoesNotLoseLiveStatistics(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorderWith(t, path, fsx.WriteJSON, 2*time.Millisecond, time.Second)
	r.mu.Lock()
	_ = r.writer.Close()
	r.mu.Unlock()
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	waitFor(t, "persistence failure to be reported", func() bool { return r.Snapshot().PersistenceError })
	if s := r.Snapshot(); s.Totals.Requests != 1 || s.Totals.BodyBytes != sampleTransfer.BodyBytes {
		t.Fatalf("save failure broke live history: %+v", s)
	}
}

func TestSlowPersistenceDoesNotDelayAccounting(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	var block atomic.Bool
	blocked := make(chan struct{}, 1)
	release := make(chan struct{})
	r := recorderWith(t, path, fsx.WriteJSON, time.Millisecond, time.Second)
	original := r.appendRecord
	r.mu.Lock()
	r.appendRecord = func(payload []byte) (segmentlog.Position, error) {
		if block.Load() {
			select {
			case blocked <- struct{}{}:
			default:
			}
			<-release
		}
		return original(payload)
	}
	r.mu.Unlock()
	block.Store(true)
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	select {
	case <-blocked:
	case <-time.After(3 * time.Second):
		t.Fatal("background writer never started")
	}
	started := time.Now()
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	_ = r.Snapshot()
	if elapsed := time.Since(started); elapsed > 500*time.Millisecond {
		t.Fatalf("accounting waited for slow persistence: %s", elapsed)
	}
	close(release)
}

func TestPersistenceFailureIsRetriedWithTheNewestSnapshot(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	var fail atomic.Bool
	r := recorderWith(t, path, fsx.WriteJSON, 2*time.Millisecond, time.Second)
	original := r.appendRecord
	r.mu.Lock()
	r.appendRecord = func(payload []byte) (segmentlog.Position, error) {
		if fail.Load() {
			return segmentlog.Position{}, errors.New("injected persistence failure")
		}
		return original(payload)
	}
	r.mu.Unlock()
	fail.Store(true)
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	waitFor(t, "injected persistence failure", func() bool { return r.Snapshot().PersistenceError })
	fail.Store(false)
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	waitFor(t, "successful retry", func() bool { return !r.Snapshot().PersistenceError })
	r.Close()
	reopened := recorder(t, path)
	snapshot := reopened.Snapshot()
	if snapshot.Totals.Requests != 1 || snapshot.Totals.BodyBytes != sampleTransfer.BodyBytes {
		t.Fatalf("newest snapshot did not reach disk: %+v", snapshot.Totals)
	}
}

func TestOlderSnapshotsCannotOverwriteNewerOnes(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	var block atomic.Bool
	blocked := make(chan struct{}, 1)
	release := make(chan struct{})
	var mu sync.Mutex
	var appended []int
	r := recorderWith(t, path, fsx.WriteJSON, time.Millisecond, 2*time.Second)
	original := r.appendRecord
	r.mu.Lock()
	r.appendRecord = func(payload []byte) (segmentlog.Position, error) {
		if block.Load() {
			select {
			case blocked <- struct{}{}:
			default:
			}
			<-release
		}
		mu.Lock()
		appended = append(appended, len(payload))
		mu.Unlock()
		return original(payload)
	}
	r.mu.Unlock()
	block.Store(true)
	r.Begin("request-00000000001", "ses_1", "mock", "primary")
	select {
	case <-blocked:
	case <-time.After(3 * time.Second):
		t.Fatal("background writer never started")
	}
	r.Begin("request-00000000002", "ses_1", "mock", "primary")
	r.Begin("request-00000000003", "ses_1", "mock", "primary")
	close(release)
	r.Close()
	reopened := recorder(t, path)
	snapshot := reopened.Snapshot()
	if snapshot.Totals.Requests != 3 || len(snapshot.RecentRequests) != 3 {
		t.Fatalf("newest events were not persisted: %+v", snapshot.Totals)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(appended) == 0 {
		t.Fatal("background writer never persisted events")
	}
}

func TestCloseFlushesFinalSnapshotAndIsIdempotent(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, path)
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	r.Close()
	r.Close()
	if snapshot := readSnapshot(t, path); snapshot.Totals.Requests != 1 || snapshot.Totals.BodyBytes != sampleTransfer.BodyBytes {
		t.Fatalf("final flush did not persist the last snapshot: %+v", snapshot.Totals)
	}
	if r.Begin("request-00000000002", "ses_1", "mock", "primary") != 0 {
		t.Fatal("recorder accepted work after Close")
	}
}

func TestFinalFlushFailureDoesNotHangClose(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	var slow atomic.Bool
	write := func(p string, value any) error {
		if slow.Load() {
			time.Sleep(250 * time.Millisecond)
			return errors.New("injected final flush failure")
		}
		return fsx.WriteJSON(p, value)
	}
	r := recorderWith(t, path, write, time.Hour, 20*time.Millisecond)
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	slow.Store(true)
	started := time.Now()
	r.Close()
	if elapsed := time.Since(started); elapsed > time.Second {
		t.Fatalf("Close waited for a hung final flush: %s", elapsed)
	}
	// The worker still owns the lock until its bounded write returns.
	<-r.done
	if !r.Snapshot().PersistenceError {
		t.Fatal("final flush failure was not reported")
	}
}

func TestMemoryRecorderIgnoresPersistenceAndClosesRepeatedly(t *testing.T) {
	r := recorder(t, "")
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	r.Close()
	r.Close()
	if s := r.Snapshot(); s.Persistent || s.PersistenceError || s.Totals.Requests != 1 {
		t.Fatalf("memory-only recorder changed semantics: %+v", s)
	}
}

func TestTrafficAggregatesFinishedRequests(t *testing.T) {
	r := recorder(t, "")
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 25, 100)
	failed := r.Begin("request-00000000002", "ses_1", "mock", "primary")
	r.Finish(failed, 503, true, "relay_unreachable", sampleTransfer, 30, 120)
	cancelled := r.Begin("request-00000000003", "ses_1", "mock", "primary")
	r.Finish(cancelled, 499, true, "request_cancelled", sampleTransfer, 5, 40)
	s := r.Snapshot()
	if s.Totals.Failed != 1 || s.Totals.Cancelled != 1 || s.Totals.Active != 0 {
		t.Fatalf("unexpected totals: %+v", s.Totals)
	}
	for _, series := range []TrafficSeries{s.Traffic.Hourly, s.Traffic.Daily} {
		if len(series.Buckets) != 1 {
			t.Fatalf("expected one traffic bucket, got %+v", series.Buckets)
		}
		bucket := series.Buckets[0]
		if bucket.Requests != 3 || bucket.Failed != 1 || bucket.Cancelled != 1 || bucket.BodyBytes != sampleTransfer.BodyBytes*3 ||
			bucket.EncodedUploadBytes != sampleTransfer.RequestBodyBytesSent*3 || bucket.ReusedBodyBytes != sampleTransfer.ReusedBodyBytes*3 ||
			bucket.ResponseBytes != 60 || bucket.DurationMillis != 260 {
			t.Fatalf("unexpected traffic bucket: %+v", bucket)
		}
	}
	s.Traffic.Hourly.Buckets[0].BodyBytes = -1
	if r.Snapshot().Traffic.Hourly.Buckets[0].BodyBytes != sampleTransfer.BodyBytes*3 {
		t.Fatal("snapshot shared mutable traffic buckets")
	}
}

func TestTrafficBucketInsertionMergesAndOrders(t *testing.T) {
	start := time.Date(2026, 11, 3, 10, 0, 0, 0, time.UTC)
	var buckets []TrafficBucket
	addTrafficBucket(&buckets, "local", start, sampleTransfer, 1, 2, false, false)
	addTrafficBucket(&buckets, "local", start.Add(2*time.Hour), sampleTransfer, 3, 4, false, true)
	addTrafficBucket(&buckets, "local", start.Add(time.Hour), sampleTransfer, 5, 6, false, false)
	addTrafficBucket(&buckets, "local", start, sampleTransfer, 7, 8, false, false)
	if len(buckets) != 3 || !buckets[0].Start.Equal(start) || !buckets[1].Start.Equal(start.Add(time.Hour)) || !buckets[2].Start.Equal(start.Add(2*time.Hour)) {
		t.Fatalf("traffic buckets are not ordered: %+v", buckets)
	}
	if buckets[0].Requests != 2 || buckets[0].BodyBytes != sampleTransfer.BodyBytes*2 || buckets[1].Requests != 1 || buckets[2].Cancelled != 1 || buckets[2].Failed != 0 {
		t.Fatalf("traffic buckets did not merge or retain cancellations: %+v", buckets)
	}
}

func TestTrafficAggregatesAreRetainedAndLegacyWindowsBecomeUnlimited(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, path)
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	r.Close()
	saved := readSnapshot(t, path)
	if len(saved.Traffic.Hourly.Buckets) != 1 || len(saved.Traffic.Daily.Buckets) != 1 {
		t.Fatalf("traffic aggregates were not persisted: %+v", saved.Traffic)
	}
	saved.Traffic.Hourly.RetentionSeconds = int64(31 * 24 * time.Hour / time.Second)
	saved.Traffic.Daily.RetentionSeconds = int64(91 * 24 * time.Hour / time.Second)
	legacy := filepath.Join(t.TempDir(), "legacy.json")
	if err := fsx.WriteJSON(legacy, saved); err != nil {
		t.Fatal(err)
	}
	reopened := recorder(t, legacy)
	s := reopened.Snapshot()
	if s.Traffic.Hourly.RetentionSeconds != 0 || s.Traffic.Daily.RetentionSeconds != 0 {
		t.Fatalf("legacy retention windows were not normalized: %+v", s.Traffic)
	}
	if len(s.Traffic.Hourly.Buckets) != 1 || len(s.Traffic.Daily.Buckets) != 1 {
		t.Fatalf("traffic aggregates were discarded on load: %+v", s.Traffic)
	}
}

func TestHistoryRequiresTrafficAggregates(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, "")
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 25, 100)
	failed := r.Begin("request-00000000002", "ses_1", "mock", "primary")
	r.Finish(failed, 503, true, "relay_unreachable", sampleTransfer, 30, 120)
	cancelled := r.Begin("request-00000000003", "ses_1", "mock", "primary")
	r.Finish(cancelled, 499, true, "request_cancelled", sampleTransfer, 5, 40)
	snapshot := r.Snapshot()
	snapshot.Traffic = Traffic{}
	data, err := json.Marshal(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(path); err == nil {
		t.Fatal("accepted history without traffic aggregates")
	}
	if saved, err := os.ReadFile(path); err != nil || !bytes.Equal(saved, data) {
		t.Fatal("rejected history was modified")
	}
}

func TestTrafficPersistsAndRejectsCorruption(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, path)
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 25, 100)
	r.Close()
	reopened := recorder(t, path)
	if s := reopened.Snapshot(); len(s.Traffic.Hourly.Buckets) != 1 || len(s.Traffic.Daily.Buckets) != 1 {
		t.Fatalf("traffic did not survive restart: %+v", s.Traffic)
	}
	reopened.Close()
	corrupt := readSnapshot(t, path)
	corrupt.Traffic.Hourly.Buckets = append(corrupt.Traffic.Hourly.Buckets, corrupt.Traffic.Hourly.Buckets[0])
	data, err := json.Marshal(corrupt)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := Open(path); err == nil {
		t.Fatal("accepted duplicate traffic buckets")
	}
}

func TestTrafficBucketsSurviveLoadWithoutRetentionWindows(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, "")
	sequence := r.Begin("request-00000000001", "ses_1", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 25, 100)
	snapshot := r.Snapshot()
	now := time.Now().UTC()
	snapshot.Traffic.Hourly.Buckets = []TrafficBucket{
		{Host: "local", Start: hourlyTrafficStart(now.Add(-365 * 24 * time.Hour)), Requests: 1},
		{Host: "local", Start: hourlyTrafficStart(now), Requests: 1},
	}
	snapshot.Traffic.Daily.Buckets = []TrafficBucket{
		{Host: "local", Start: dailyTrafficStart(now.Add(-365 * 24 * time.Hour)), Requests: 1},
		{Host: "local", Start: dailyTrafficStart(now), Requests: 1},
	}
	data, err := json.Marshal(snapshot)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	reopened := recorder(t, path)
	s := reopened.Snapshot()
	if len(s.Traffic.Hourly.Buckets) != 2 || len(s.Traffic.Daily.Buckets) != 2 || s.Traffic.Hourly.RetentionSeconds != 0 || s.Traffic.Daily.RetentionSeconds != 0 {
		t.Fatalf("old traffic buckets were discarded on load: %+v", s.Traffic)
	}
}

func TestPerRequestPersistenceIsBoundedAndIdleQuiet(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	seed := recorder(t, "")
	for i := 0; i < 500; i++ {
		sequence := seed.Begin(fmt.Sprintf("seed-request-%06d", i), "ses_seed", "mock", "primary")
		seed.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	}
	legacyData, err := json.Marshal(seed.Snapshot())
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, legacyData, 0600); err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	writeCalls := 0
	write := func(p string, value any) error {
		mu.Lock()
		writeCalls++
		mu.Unlock()
		return fsx.WriteJSON(p, value)
	}
	r, err := openRecorder(path, "local", write, 10*time.Millisecond, 2*time.Second)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(r.Close)
	mu.Lock()
	baselineWrites := writeCalls
	mu.Unlock()
	if baselineWrites != 1 {
		t.Fatalf("migration wrote manifest %d times", baselineWrites)
	}
	var appendedBytes int64
	var appends, syncs int
	r.mu.Lock()
	originalAppend, originalSync := r.appendRecord, r.syncRecords
	r.appendRecord = func(payload []byte) (segmentlog.Position, error) {
		mu.Lock()
		appendedBytes += int64(len(payload))
		appends++
		mu.Unlock()
		return originalAppend(payload)
	}
	r.syncRecords = func() error {
		mu.Lock()
		syncs++
		mu.Unlock()
		return originalSync()
	}
	r.mu.Unlock()
	sequence := r.Begin("new-request-000000001", "ses_new", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 0, 1)
	waitFor(t, "new events to persist", func() bool {
		r.mu.Lock()
		defer r.mu.Unlock()
		return len(r.pending) == 0 && !r.unsynced && r.revision == r.written
	})
	mu.Lock()
	bytesAfter, appendsAfter, syncsAfter, writesAfter := appendedBytes, appends, syncs, writeCalls
	mu.Unlock()
	if bytesAfter > 4096 || appendsAfter == 0 || appendsAfter > 4 {
		t.Fatalf("per-request persistence amplified writes: bytes=%d appends=%d", bytesAfter, appendsAfter)
	}
	if writesAfter != baselineWrites {
		t.Fatalf("flush rewrote the manifest: %d -> %d", baselineWrites, writesAfter)
	}
	time.Sleep(60 * time.Millisecond)
	mu.Lock()
	defer mu.Unlock()
	if appendedBytes != bytesAfter || appends != appendsAfter || syncs != syncsAfter || writeCalls != writesAfter {
		t.Fatalf("idle recorder kept writing: bytes=%d/%d appends=%d/%d syncs=%d/%d writes=%d/%d", appendedBytes, bytesAfter, appends, appendsAfter, syncs, syncsAfter, writeCalls, writesAfter)
	}
}

func TestMigratesLegacySnapshotAndRecoversTornLogTail(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "history.json")
	seed := recorder(t, "")
	first := seed.Begin("legacy-request-000001", "ses_legacy", "mock", "primary")
	seed.Finish(first, 200, false, "", sampleTransfer, 7, 9)
	second := seed.Begin("legacy-request-000002", "ses_legacy", "mock", "title")
	seed.Finish(second, 503, true, "relay_unreachable", sampleTransfer, 0, 5)
	data, err := json.Marshal(seed.Snapshot())
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	r := recorder(t, path)
	if s := r.Snapshot(); len(s.RecentRequests) != 2 || s.Totals.Requests != 2 || len(s.Sessions) != 1 || len(s.Traffic.Hourly.Buckets) != 1 {
		t.Fatalf("migration lost legacy observations: %+v", s)
	}
	r.Close()
	manifestData, err := os.ReadFile(path)
	if err != nil || !bytes.Contains(manifestData, []byte(`"storage_version":2`)) {
		t.Fatalf("manifest was not rewritten in segmented format: %v", err)
	}
	if _, err := os.Stat(path + ".legacy"); err != nil {
		t.Fatalf("legacy backup missing: %v", err)
	}
	entries, err := os.ReadDir(logDirectory(path))
	if err != nil || len(entries) == 0 {
		t.Fatalf("segment log missing: %v", err)
	}
	last := filepath.Join(logDirectory(path), entries[len(entries)-1].Name())
	f, err := os.OpenFile(last, os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		t.Fatal(err)
	}
	_, _ = f.Write([]byte{0, 0, 0, 40, '{', '"', 't'})
	_ = f.Close()
	reopened := recorder(t, path)
	s := reopened.Snapshot()
	if len(s.RecentRequests) != 2 || s.Totals.Requests != 2 {
		t.Fatalf("torn tail lost valid records: %+v", s)
	}
	next := reopened.Begin("after-torn-request-01", "ses_legacy", "mock", "primary")
	if next != 3 {
		t.Fatalf("sequence did not continue after recovery: %d", next)
	}
	reopened.Finish(next, 200, false, "", sampleTransfer, 0, 1)
	reopened.Close()
	again := recorder(t, path)
	if got := again.Snapshot(); len(got.RecentRequests) != 3 || got.Totals.Requests != 3 {
		t.Fatalf("post-recovery events not durable: %+v", got)
	}
}

func TestSegmentedMergeAndRequestEventsReplay(t *testing.T) {
	path := filepath.Join(t.TempDir(), "history.json")
	r := recorder(t, path)
	sequence := r.Begin("initial-request-00001", "ses_local", "mock", "primary")
	r.Finish(sequence, 200, false, "", sampleTransfer, 1, 2)
	r.Close()
	merged := readSnapshot(t, path)
	now := time.Now().UTC()
	merged.Totals.Requests = 2
	merged.HostTotals["beta"] = Totals{Requests: 1}
	local := merged.HostTotals["local"]
	local.Requests = 1
	merged.HostTotals["local"] = local
	merged.Sessions = append(merged.Sessions, Session{Host: "beta", ID: "ses_remote", StartedAt: now, UpdatedAt: now, Upstream: "mock", LastStatus: 200, LastRequestID: "remote-request-0001", Totals: Totals{Requests: 1}})
	writer, err := segmentlog.OpenWriter(logDirectory(path), logSegmentBytes)
	if err != nil {
		t.Fatal(err)
	}
	mergePayload, err := marshalEvent(logEvent{Kind: eventMerge, Merge: &merged})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := writer.Append(mergePayload); err != nil {
		t.Fatal(err)
	}
	remote := Request{Host: "beta", Sequence: sequence + 1, ID: "remote-request-0001", SessionID: "ses_remote", Upstream: "mock", Kind: "primary", StartedAt: now, FinishedAt: &now, State: "completed", Status: 200}
	requestPayload, err := marshalEvent(logEvent{Kind: eventRequest, Request: &remote})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := writer.Append(requestPayload); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	reopened := recorder(t, path)
	s := reopened.Snapshot()
	if s.Totals.Requests != 2 || len(s.RecentRequests) != 2 || s.RecentRequests[1].Host != "beta" || s.HostTotals["beta"].Requests != 1 || len(s.Sessions) != 2 {
		t.Fatalf("segmented merge replay failed: %+v", s)
	}
	if next := reopened.Begin("after-merge-request-01", "ses_remote", "mock", "primary"); next != sequence+2 {
		t.Fatalf("merged sequence offset wrong: %d", next)
	}
}
