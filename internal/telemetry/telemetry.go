// Package telemetry keeps metadata-only gateway statistics. It never
// reads model bodies, provider credentials, response content, or target URLs.
//
// In-memory accounting is synchronous: Begin and Finish return as soon as the
// retained snapshot has been updated. Optional history-file persistence runs on
// one background worker that coalesces dirty snapshots, so a slow or failing
// disk never delays provider forwarding. Statistics are optional observability,
// unlike the response mailbox and dispatch journal, which remain durable on the
// request path.
package telemetry

import (
	"errors"
	"os"
	"path/filepath"
	"sort"
	"sync"
	"syscall"
	"time"

	"deltarelay/internal/fsx"
	"deltarelay/internal/segmentlog"
	"deltarelay/internal/transfer"
	"deltarelay/internal/usage"
)

const (
	// SessionLimit and RequestLimit are zero because no retained observation is
	// discarded. The fields remain in the wire format so older dashboards can
	// distinguish bounded history from unlimited history.
	SessionLimit = 0
	RequestLimit = 0

	// Traffic aggregates are also retained indefinitely. Hourly buckets serve
	// short and medium ranges; daily buckets keep long-range history.
	HourlyTrafficRetention = 0
	DailyTrafficRetention  = 0

	// defaultFlushInterval bounds both how often the worker rewrites the
	// statistics file and how long a completed accounting update can remain
	// memory-only under normal operation.
	defaultFlushInterval = time.Second

	// shutdownFlushTimeout bounds how long Close waits for the worker's final
	// flush. A hung filesystem must not stall gateway shutdown indefinitely.
	shutdownFlushTimeout = 5 * time.Second

	// currentAccountingVersion identifies histories whose request outcomes use
	// separate failure, cancellation, and legacy buckets. Version zero is the
	// old accounting that counted every client-closed 499 stream as a failure.
	currentAccountingVersion = 1
)

type Totals struct {
	Requests  int64 `json:"requests"`
	Active    int64 `json:"active"`
	Failed    int64 `json:"failed"`
	Cancelled int64 `json:"cancelled"`
	// Legacy counts retained requests recorded before final-state
	// reconciliation, so their outcome is unknown. They are neither failures
	// nor cancellations and remain part of the byte totals.
	Legacy             int64 `json:"legacy,omitempty"`
	BodyBytes          int64 `json:"body_bytes"`
	UploadedChunkBytes int64 `json:"uploaded_chunk_bytes"`
	EncodedUploadBytes int64 `json:"encoded_upload_bytes"`
	ReusedBodyBytes    int64 `json:"reused_body_bytes"`
	ResponseBytes      int64 `json:"response_bytes"`
	DurationMillis     int64 `json:"duration_ms"`
}

type Session struct {
	Host          string    `json:"host,omitempty"`
	ID            string    `json:"id"`
	StartedAt     time.Time `json:"started_at"`
	UpdatedAt     time.Time `json:"updated_at"`
	Upstream      string    `json:"upstream"`
	LastStatus    int       `json:"last_status"`
	LastError     string    `json:"last_error,omitempty"`
	LastRequestID string    `json:"last_request_id"`
	Clients       []string  `json:"clients,omitempty"`
	Totals
}

type Request struct {
	APIKey         *usage.Key         `json:"api_key,omitempty"`
	Usage          *usage.Measurement `json:"usage,omitempty"`
	Host           string             `json:"host,omitempty"`
	CaptureID      string             `json:"capture_id,omitempty"`
	Sequence       uint64             `json:"sequence"`
	ID             string             `json:"id"`
	SessionID      string             `json:"session_id"`
	Upstream       string             `json:"upstream"`
	Client         string             `json:"client,omitempty"`
	Kind           string             `json:"kind"`
	StartedAt      time.Time          `json:"started_at"`
	FinishedAt     *time.Time         `json:"finished_at,omitempty"`
	State          string             `json:"state"`
	Status         int                `json:"status"`
	ErrorCode      string             `json:"error_code,omitempty"`
	Transfer       transfer.Stats     `json:"transfer"`
	ResponseBytes  int64              `json:"response_bytes"`
	DurationMillis int64              `json:"duration_ms"`
}

// TrafficBucket is a metadata-only aggregate of finished requests. It keeps
// long-range history compact without discarding session or request entries.
type TrafficBucket struct {
	Host               string    `json:"host,omitempty"`
	Start              time.Time `json:"start"`
	Requests           int64     `json:"requests"`
	Failed             int64     `json:"failed"`
	Cancelled          int64     `json:"cancelled"`
	BodyBytes          int64     `json:"body_bytes"`
	UploadedChunkBytes int64     `json:"uploaded_chunk_bytes"`
	EncodedUploadBytes int64     `json:"encoded_upload_bytes"`
	ReusedBodyBytes    int64     `json:"reused_body_bytes"`
	ResponseBytes      int64     `json:"response_bytes"`
	DurationMillis     int64     `json:"duration_ms"`
}

type TrafficSeries struct {
	Since            time.Time       `json:"since"`
	BucketSeconds    int64           `json:"bucket_seconds"`
	RetentionSeconds int64           `json:"retention_seconds"`
	Buckets          []TrafficBucket `json:"buckets"`
}

type Traffic struct {
	Hourly TrafficSeries `json:"hourly"`
	Daily  TrafficSeries `json:"daily"`
}

type Snapshot struct {
	Version           int               `json:"version"`
	Host              string            `json:"host,omitempty"`
	Since             time.Time         `json:"since"`
	AccountingVersion int               `json:"accounting_version,omitempty"`
	Totals            Totals            `json:"totals"`
	HostTotals        map[string]Totals `json:"host_totals,omitempty"`
	Sessions          []Session         `json:"sessions"`
	RecentRequests    []Request         `json:"recent_requests"`
	Traffic           Traffic           `json:"traffic"`
	SessionLimit      int               `json:"session_limit"`
	RequestLimit      int               `json:"request_limit"`
	EvictedSessions   int64             `json:"evicted_sessions"`
	DroppedRequests   int64             `json:"dropped_requests"`
	Persistent        bool              `json:"persistent"`
	PersistenceError  bool              `json:"persistence_error"`
}

// Recorder owns one in-memory history and, optionally, one background writer
// for its private statistics file. After startup validation, the writer is the
// only goroutine that replaces that file, so snapshots are written in revision
// order and an older observation can never overwrite a newer one.
type Recorder struct {
	mu       sync.Mutex
	path     string
	logDir   string
	host     string
	data     Snapshot
	sequence uint64
	written  uint64 // highest revision successfully persisted
	lock     *os.File
	closed   bool

	revision   uint64
	write      func(string, any) error
	flushAfter time.Duration
	shutdown   time.Duration

	writer          *segmentlog.Writer
	appendRecord    func([]byte) (segmentlog.Position, error)
	syncRecords     func() error
	pending         []logEvent
	unsynced        bool
	requests        map[uint64]int
	sessions        map[string]int
	sessionRequests map[string][]int
	active          map[uint64]struct{}
	latest          map[string]uint64

	wake chan struct{}
	stop chan struct{}
	done chan struct{}

	closeOnce sync.Once
}

// Open refuses malformed, non-private, or symlinked history files. An empty
// path keeps the same unlimited history in memory only.
func Open(path string) (*Recorder, error) {
	return OpenWithHost(path, "local")
}

// OpenWithHost labels observations with the remote host that carried them. A
// shared statistics file can then retain one continuous history while still
// distinguishing hosts in the dashboard.
func OpenWithHost(path, host string) (*Recorder, error) {
	if !ValidLabel(host) {
		return nil, errors.New("invalid history host")
	}
	return openRecorder(path, host, fsx.WriteJSON, defaultFlushInterval, shutdownFlushTimeout)
}

// openRecorder injects the metadata writer and timings for tests. Production
// callers use Open; the injected writer only changes optional statistics
// persistence, never in-memory accounting or validation.
func openRecorder(path, host string, write func(string, any) error, flushAfter, shutdown time.Duration) (_ *Recorder, openErr error) {
	if write == nil || flushAfter <= 0 || shutdown <= 0 || !ValidLabel(host) {
		return nil, errors.New("statistics writer, host, and timings must be valid")
	}
	started := time.Now().UTC()
	r := &Recorder{
		path:            path,
		logDir:          logDirectory(path),
		host:            host,
		data:            Snapshot{Version: 1, Host: host, Since: started, AccountingVersion: currentAccountingVersion, HostTotals: map[string]Totals{}, Sessions: []Session{}, RecentRequests: []Request{}, Traffic: newTraffic(started)},
		write:           write,
		flushAfter:      flushAfter,
		shutdown:        shutdown,
		requests:        map[uint64]int{},
		sessions:        map[string]int{},
		sessionRequests: map[string][]int{},
		active:          map[uint64]struct{}{},
		latest:          map[string]uint64{},
		wake:            make(chan struct{}, 1),
		stop:            make(chan struct{}),
		done:            make(chan struct{}),
	}
	if path == "" {
		return r, nil
	}
	if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
		return nil, err
	}
	lock, err := os.OpenFile(path+".lock", os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	r.lock = lock
	defer func() {
		if openErr != nil {
			_ = lock.Close()
		}
	}()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return nil, errors.New("statistics file is already owned by another gateway")
	}
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		if _, err := os.Lstat(r.logDir); err == nil {
			return nil, errors.New("statistics segment log exists without a manifest")
		} else if !errors.Is(err, os.ErrNotExist) {
			return nil, err
		}
		if err := r.writeFreshLog(); err != nil {
			return nil, err
		}
		if err := write(path, manifestFromSnapshot(snapshotWithoutRequests(r.data), 0)); err != nil {
			return nil, err
		}
		writer, err := segmentlog.OpenWriter(r.logDir, logSegmentBytes)
		if err != nil {
			return nil, err
		}
		r.attachWriter(writer)
		r.startWorker()
		return r, nil
	}
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		return nil, errors.New("statistics file must be private and regular")
	}
	manifest, err := isManifestFile(path)
	if err != nil {
		return nil, err
	}
	if manifest {
		if _, err := readManifest(path); err != nil {
			return nil, err
		}
		if err := r.replayLog(); err != nil {
			return nil, err
		}
		if err := r.prepareReplayedState(); err != nil {
			return nil, err
		}
		writer, err := segmentlog.OpenWriter(r.logDir, logSegmentBytes)
		if err != nil {
			return nil, err
		}
		r.attachWriter(writer)
		r.startWorker()
		return r, nil
	}
	saved, err := r.migrateLegacy(path, host)
	if err != nil {
		return nil, err
	}
	r.data = saved
	r.rebuildIndexes()
	if err := write(path, manifestFromSnapshot(snapshotWithoutRequests(r.data), r.sequence)); err != nil {
		return nil, err
	}
	writer, err := segmentlog.OpenWriter(r.logDir, logSegmentBytes)
	if err != nil {
		return nil, err
	}
	r.attachWriter(writer)
	r.startWorker()
	return r, nil
}

func (r *Recorder) attachWriter(writer *segmentlog.Writer) {
	r.writer = writer
	r.appendRecord = writer.Append
	r.syncRecords = writer.Sync
}

func (r *Recorder) resetIndexesLocked() {
	r.requests = make(map[uint64]int, len(r.data.RecentRequests))
	r.sessions = make(map[string]int, len(r.data.Sessions))
	r.sessionRequests = make(map[string][]int)
	r.active = make(map[uint64]struct{})
	r.latest = make(map[string]uint64)
	r.sequence = 0
	for i := range r.data.Sessions {
		r.sessions[sessionKey(r.data.Sessions[i].Host, r.data.Sessions[i].ID)] = i
	}
	for i := range r.data.RecentRequests {
		request := &r.data.RecentRequests[i]
		r.requests[request.Sequence] = i
		r.sessionRequests[request.SessionID] = append(r.sessionRequests[request.SessionID], i)
		if request.Sequence > r.sequence {
			r.sequence = request.Sequence
		}
		if request.State == "running" {
			r.active[request.Sequence] = struct{}{}
		} else {
			r.observeFinishedLocked(request)
		}
	}
}

func (r *Recorder) rebuildIndexes() {
	r.resetIndexesLocked()
}

func (r *Recorder) observeFinishedLocked(request *Request) {
	if done := request.FinishedAt; done != nil {
		previous, ok := r.latest[request.Upstream]
		if !ok {
			r.latest[request.Upstream] = request.Sequence
			return
		}
		index, found := r.requests[previous]
		if !found || index >= len(r.data.RecentRequests) || r.data.RecentRequests[index].FinishedAt == nil || done.After(*r.data.RecentRequests[index].FinishedAt) {
			r.latest[request.Upstream] = request.Sequence
		}
	}
}

func (r *Recorder) trackBeginLocked(sequence uint64, index int, sessionID string) {
	if r.active == nil {
		r.active = map[uint64]struct{}{}
	}
	if r.sessionRequests == nil {
		r.sessionRequests = map[string][]int{}
	}
	r.active[sequence] = struct{}{}
	r.sessionRequests[sessionID] = append(r.sessionRequests[sessionID], index)
}

func (r *Recorder) trackFinishLocked(request *Request) {
	if r.active != nil {
		delete(r.active, request.Sequence)
	}
	r.observeFinishedLocked(request)
}

func (r *Recorder) prepareReplayedState() error {
	before := r.data.AccountingVersion
	if err := normalizeLegacyOutcomes(&r.data); err != nil {
		return err
	}
	if before < currentAccountingVersion {
		record := accountingRecord{AccountingVersion: r.data.AccountingVersion, Totals: r.data.Totals, HostTotals: make(map[string]Totals, len(r.data.HostTotals)), Sessions: append([]Session{}, r.data.Sessions...)}
		for host, totals := range r.data.HostTotals {
			record.HostTotals[host] = totals
		}
		r.enqueueEventLocked(logEvent{Kind: eventAccounting, Accounting: &record})
	}
	now := time.Now().UTC()
	var running []uint64
	for i := range r.data.RecentRequests {
		if r.data.RecentRequests[i].State == "running" {
			running = append(running, r.data.RecentRequests[i].Sequence)
		}
	}
	for _, sequence := range running {
		record := interruptRecord{Sequence: sequence, FinishedAt: now}
		index := r.requests[sequence]
		r.applyInterruptLocked(&r.data.RecentRequests[index], now)
		r.enqueueEventLocked(logEvent{Kind: eventInterrupt, Interrupt: &record})
	}
	return nil
}

func validTotals(t Totals) bool {
	return t.Requests >= 0 && t.Active >= 0 && t.Failed >= 0 && t.Cancelled >= 0 && t.Legacy >= 0 && t.Active+t.Failed+t.Cancelled+t.Legacy <= t.Requests && t.BodyBytes >= 0 && t.UploadedChunkBytes >= 0 && t.EncodedUploadBytes >= 0 && t.ReusedBodyBytes >= 0 && t.ResponseBytes >= 0 && t.DurationMillis >= 0
}

func sessionKey(host, id string) string {
	return host + "\x00" + id
}

func addTotals(target *Totals, value Totals) {
	target.Requests += value.Requests
	target.Active += value.Active
	target.Failed += value.Failed
	target.Cancelled += value.Cancelled
	target.Legacy += value.Legacy
	target.BodyBytes += value.BodyBytes
	target.UploadedChunkBytes += value.UploadedChunkBytes
	target.EncodedUploadBytes += value.EncodedUploadBytes
	target.ReusedBodyBytes += value.ReusedBodyBytes
	target.ResponseBytes += value.ResponseBytes
	target.DurationMillis += value.DurationMillis
}

func sumTotals(hosts map[string]Totals, expected Totals) bool {
	var sum Totals
	for _, totals := range hosts {
		addTotals(&sum, totals)
	}
	return sum == expected
}

func newTraffic(since time.Time) Traffic {
	return Traffic{
		Hourly: TrafficSeries{
			Since:            since,
			BucketSeconds:    int64(time.Hour / time.Second),
			RetentionSeconds: int64(HourlyTrafficRetention / time.Second),
			Buckets:          []TrafficBucket{},
		},
		Daily: TrafficSeries{
			Since:            since,
			BucketSeconds:    int64(24 * time.Hour / time.Second),
			RetentionSeconds: int64(DailyTrafficRetention / time.Second),
			Buckets:          []TrafficBucket{},
		},
	}
}

func validTraffic(t Traffic, hosts int) bool {
	if hosts < 1 {
		hosts = 1
	}
	return validTrafficSeries(t.Hourly, int64(time.Hour/time.Second), hosts) &&
		validTrafficSeries(t.Daily, int64(24*time.Hour/time.Second), hosts)
}

func validTrafficSeries(series TrafficSeries, bucketSeconds int64, hosts int) bool {
	if series.Since.IsZero() || series.BucketSeconds != bucketSeconds || series.RetentionSeconds < 0 {
		return false
	}
	// Zero means unlimited. Finite values are accepted for compatibility with
	// older history files; the recorder normalizes them to unlimited on load.
	if series.RetentionSeconds > 0 && int64(len(series.Buckets)) > (series.RetentionSeconds/bucketSeconds+2)*int64(hosts) {
		return false
	}
	var previous time.Time
	var previousHost string
	for _, bucket := range series.Buckets {
		if !ValidLabel(bucket.Host) || bucket.Start.IsZero() || !validTrafficBucket(bucket) {
			return false
		}
		if !previous.IsZero() && bucket.Start.Before(previous) || bucket.Start.Equal(previous) && bucket.Host <= previousHost {
			return false
		}
		previous, previousHost = bucket.Start, bucket.Host
	}
	return true
}

func validTrafficBucket(bucket TrafficBucket) bool {
	return bucket.Requests >= 0 && bucket.Failed >= 0 && bucket.Cancelled >= 0 && bucket.Failed+bucket.Cancelled <= bucket.Requests &&
		bucket.BodyBytes >= 0 && bucket.UploadedChunkBytes >= 0 && bucket.EncodedUploadBytes >= 0 &&
		bucket.ReusedBodyBytes >= 0 && bucket.ResponseBytes >= 0 && bucket.DurationMillis >= 0
}

func hourlyTrafficStart(at time.Time) time.Time {
	local := at.In(time.Local)
	return time.Date(local.Year(), local.Month(), local.Day(), local.Hour(), 0, 0, 0, time.Local)
}

func dailyTrafficStart(at time.Time) time.Time {
	local := at.In(time.Local)
	return time.Date(local.Year(), local.Month(), local.Day(), 0, 0, 0, 0, time.Local)
}

func addTrafficBucket(buckets *[]TrafficBucket, host string, start time.Time, stats transfer.Stats, responseBytes, duration int64, failed, cancelled bool) {
	list := *buckets
	index := len(list) - 1
	for index >= 0 && (list[index].Start.After(start) || list[index].Start.Equal(start) && list[index].Host > host) {
		index--
	}
	if index >= 0 && list[index].Start.Equal(start) && list[index].Host == host {
		addTrafficResult(&list[index], stats, responseBytes, duration, failed, cancelled)
		*buckets = list
		return
	}
	bucket := TrafficBucket{Host: host, Start: start}
	addTrafficResult(&bucket, stats, responseBytes, duration, failed, cancelled)
	list = append(list, TrafficBucket{})
	copy(list[index+2:], list[index+1:])
	list[index+1] = bucket
	*buckets = list
}

func addTrafficResult(bucket *TrafficBucket, stats transfer.Stats, responseBytes, duration int64, failed, cancelled bool) {
	bucket.Requests++
	if failed {
		bucket.Failed++
	}
	if cancelled {
		bucket.Cancelled++
	}
	bucket.BodyBytes += stats.BodyBytes
	bucket.UploadedChunkBytes += stats.UploadedChunkBytes
	bucket.EncodedUploadBytes += stats.RequestBodyBytesSent
	bucket.ReusedBodyBytes += stats.ReusedBodyBytes
	bucket.ResponseBytes += responseBytes
	bucket.DurationMillis += duration
}

func (r *Recorder) addTrafficLocked(host string, at time.Time, stats transfer.Stats, responseBytes, duration int64, failed, cancelled bool) {
	addTrafficBucket(&r.data.Traffic.Hourly.Buckets, host, hourlyTrafficStart(at), stats, responseBytes, duration, failed, cancelled)
	addTrafficBucket(&r.data.Traffic.Daily.Buckets, host, dailyTrafficStart(at), stats, responseBytes, duration, failed, cancelled)
}

// Close marks the recorder closed and, for a persistent recorder, requests the
// worker's final flush and waits at most the shutdown timeout for it. Close is
// idempotent. Begin returns no sequence after Close; Finish for a request that
// began earlier still updates the retained in-memory snapshot but cannot
// schedule another file write. The writer releases the single-owner lock after
// its final flush; on timeout the process exits with the lock still held only
// until that write returns.
func (r *Recorder) Close() {
	r.closeOnce.Do(func() {
		r.mu.Lock()
		r.closed = true
		r.mu.Unlock()
		if r.path == "" {
			return
		}
		close(r.stop)
		timeout := time.NewTimer(r.shutdown)
		defer timeout.Stop()
		select {
		case <-r.done:
		case <-timeout.C:
		}
	})
}

// ValidLabel deliberately accepts only short opaque identifiers, not titles,
// filesystem paths, URLs, or arbitrary header values.
// validCaptureID mirrors the capture store's opaque random identifier format.
// It is deliberately not a general label: malformed history must fail startup.
func validCaptureID(value string) bool {
	if len(value) != 32 {
		return false
	}
	for _, c := range value {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

func ValidLabel(value string) bool {
	if len(value) == 0 || len(value) > 128 {
		return false
	}
	for _, c := range value {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-' || c == '_' || c == '.') {
			return false
		}
	}
	return true
}

// Begin records a request without a client label. Older callers and clients
// that do not expose one keep working; their UI column stays empty.
func (r *Recorder) Begin(id, sessionID, upstream, kind string) uint64 {
	return r.BeginWithClient(id, sessionID, upstream, kind, "")
}

// BeginWithClient records the requesting UI/client identity alongside the
// opaque session and request metadata. Every observation is retained; there is
// no eviction or trimming path.
func (r *Recorder) BeginWithClient(id, sessionID, upstream, kind, client string) uint64 {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.closed {
		return 0
	}
	if !ValidLabel(sessionID) {
		sessionID = ""
	}
	if !ValidLabel(client) {
		client = ""
	}
	switch kind {
	case "primary", "title", "compaction", "generate":
	default:
		kind = "unknown"
	}
	now := time.Now().UTC()
	index := r.sessionIndex(r.host, sessionID)
	if index < 0 {
		r.data.Sessions = append(r.data.Sessions, Session{Host: r.host, ID: sessionID, StartedAt: now})
		index = len(r.data.Sessions) - 1
		r.sessions[sessionKey(r.host, sessionID)] = index
	}
	s := &r.data.Sessions[index]
	s.UpdatedAt, s.Upstream, s.LastRequestID = now, upstream, id
	if client != "" && !containsClient(s.Clients, client) {
		s.Clients = append(s.Clients, client)
	}
	s.Requests++
	s.Active++
	r.data.Totals.Requests++
	r.data.Totals.Active++
	r.hostTotalsLocked(r.host, func(t *Totals) {
		t.Requests++
		t.Active++
	})
	r.sequence++
	index = len(r.data.RecentRequests)
	r.requests[r.sequence] = index
	r.data.RecentRequests = append(r.data.RecentRequests, Request{Host: r.host, Client: client, Sequence: r.sequence, ID: id, SessionID: sessionID, Upstream: upstream, Kind: kind, StartedAt: now, State: "running"})
	r.trackBeginLocked(r.sequence, index, sessionID)
	record := beginRecord{Host: r.host, ID: id, SessionID: sessionID, Upstream: upstream, Kind: kind, Client: client, Sequence: r.sequence, StartedAt: now}
	r.enqueueEventLocked(logEvent{Kind: eventBegin, Begin: &record})
	return r.sequence
}

func containsClient(clients []string, client string) bool {
	for _, current := range clients {
		if current == client {
			return true
		}
	}
	return false
}

func (r *Recorder) Finish(sequence uint64, status int, failed bool, code string, stats transfer.Stats, responseBytes, duration int64) {
	if sequence == 0 {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	index, ok := r.requests[sequence]
	if !ok || index < 0 || index >= len(r.data.RecentRequests) {
		return
	}
	request := &r.data.RecentRequests[index]
	if request.State != "running" {
		return
	}
	now := time.Now().UTC()
	r.applyFinishLocked(request, status, failed, code, stats, responseBytes, duration, now)
	record := finishRecord{Sequence: sequence, Status: status, Failed: failed, Code: code, Stats: stats, ResponseBytes: responseBytes, DurationMillis: duration, FinishedAt: now}
	r.enqueueEventLocked(logEvent{Kind: eventFinish, Finish: &record})
}

// AttachCapture links an optional content capture without moving payloads into
// the metadata-only history file. A capture has its own independent retention.
func (r *Recorder) AttachCapture(sequence uint64, id string) {
	if sequence == 0 || id == "" || !validCaptureID(id) {
		return
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	index, ok := r.requests[sequence]
	if !ok {
		return
	}
	r.data.RecentRequests[index].CaptureID = id
	record := captureRecord{Sequence: sequence, ID: id}
	r.enqueueEventLocked(logEvent{Kind: eventCapture, Capture: &record})
}

func addResult(t *Totals, failed, cancelled bool, stats transfer.Stats, responseBytes, duration int64) {
	t.Active--
	if failed {
		t.Failed++
	}
	if cancelled {
		t.Cancelled++
	}
	t.BodyBytes += stats.BodyBytes
	t.UploadedChunkBytes += stats.UploadedChunkBytes
	t.EncodedUploadBytes += stats.RequestBodyBytesSent
	t.ReusedBodyBytes += stats.ReusedBodyBytes
	t.ResponseBytes += responseBytes
	t.DurationMillis += duration
}

func (r *Recorder) sessionIndex(host, id string) int {
	if r.sessions == nil {
		return -1
	}
	if index, ok := r.sessions[sessionKey(host, id)]; ok {
		return index
	}
	return -1
}

// hostTotalsLocked keeps exact per-host totals independent of the retained
// session rows.
func (r *Recorder) hostTotalsLocked(host string, update func(*Totals)) {
	if r.data.HostTotals == nil {
		r.data.HostTotals = map[string]Totals{}
	}
	totals := r.data.HostTotals[host]
	update(&totals)
	r.data.HostTotals[host] = totals
}

func (r *Recorder) Snapshot() Snapshot {
	r.mu.Lock()
	defer r.mu.Unlock()
	copy := r.data
	copy.Sessions = append([]Session{}, r.data.Sessions...)
	copy.RecentRequests = append([]Request{}, r.data.RecentRequests...)
	copy.Traffic.Hourly.Buckets = append([]TrafficBucket{}, r.data.Traffic.Hourly.Buckets...)
	copy.Traffic.Daily.Buckets = append([]TrafficBucket{}, r.data.Traffic.Daily.Buckets...)
	copy.HostTotals = make(map[string]Totals, len(r.data.HostTotals))
	for host, totals := range r.data.HostTotals {
		copy.HostTotals[host] = totals
	}
	copy.Host = r.host
	copy.Traffic.Hourly.RetentionSeconds = 0
	copy.Traffic.Daily.RetentionSeconds = 0
	copy.SessionLimit, copy.RequestLimit, copy.Persistent = SessionLimit, RequestLimit, r.path != ""
	sort.Slice(copy.Sessions, func(i, j int) bool {
		if copy.Sessions[i].UpdatedAt.Equal(copy.Sessions[j].UpdatedAt) {
			if copy.Sessions[i].Host == copy.Sessions[j].Host {
				return copy.Sessions[i].ID < copy.Sessions[j].ID
			}
			return copy.Sessions[i].Host < copy.Sessions[j].Host
		}
		return copy.Sessions[i].UpdatedAt.After(copy.Sessions[j].UpdatedAt)
	})
	return copy
}

// markDirty reports that the retained snapshot changed. It never waits for the
// disk: a buffered signal wakes the single worker and all intermediate updates
// coalesce into one later write of the newest revision.
func (r *Recorder) markDirty() {
	if r.path == "" || r.closed {
		return
	}
	select {
	case r.wake <- struct{}{}:
	default:
	}
}

func (r *Recorder) scheduleRetry() {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.markDirty()
}

func (r *Recorder) startWorker() {
	go r.run()
}

func (r *Recorder) run() {
	var timer *time.Timer
	var timerC <-chan time.Time
	defer func() {
		if timer != nil {
			timer.Stop()
		}
		r.flush(true)
		r.mu.Lock()
		if r.writer != nil {
			_ = r.writer.Close()
			r.writer = nil
		}
		if r.lock != nil {
			_ = r.lock.Close()
			r.lock = nil
		}
		r.mu.Unlock()
		close(r.done)
	}()
	for {
		select {
		case <-r.stop:
			return
		default:
		}
		select {
		case <-r.wake:
			// Debounce: the first dirty update after a quiet period schedules
			// one write; later updates in the same window are coalesced.
			if timerC == nil {
				timer = time.NewTimer(r.flushAfter)
				timerC = timer.C
			}
		case <-timerC:
			r.flush(false)
			timerC = nil
		case <-r.stop:
			return
		}
	}
}

func (r *Recorder) flush(final bool) {
	r.mu.Lock()
	if r.path == "" || (r.closed && !final) || (!final && len(r.pending) == 0 && !r.unsynced) {
		r.mu.Unlock()
		return
	}
	batch := append([]logEvent{}, r.pending...)
	r.pending = nil
	revision := r.revision
	sequence := r.sequence
	snapshot := snapshotWithoutRequests(r.data)
	path, write := r.path, r.write
	appendRecord := r.appendRecord
	syncRecords := r.syncRecords
	r.mu.Unlock()

	var appendErr error
	applied := 0
	for index := range batch {
		payload, err := marshalEvent(batch[index])
		if err != nil {
			appendErr = err
			break
		}
		if _, err := appendRecord(payload); err != nil {
			appendErr = err
			break
		}
		applied++
	}
	var syncErr error
	if appendErr == nil && (applied > 0 || final) {
		syncErr = syncRecords()
	}
	if appendErr != nil || syncErr != nil {
		r.mu.Lock()
		if appendErr != nil && applied < len(batch) {
			r.pending = append(batch[applied:], r.pending...)
		}
		if syncErr != nil {
			r.unsynced = true
		}
		r.data.PersistenceError = true
		r.mu.Unlock()
		if final {
			if err := write(path, manifestFromSnapshot(snapshot, sequence)); err != nil {
				r.mu.Lock()
				r.data.PersistenceError = true
				r.mu.Unlock()
			}
			return
		}
		r.scheduleRetry()
		return
	}
	r.mu.Lock()
	r.unsynced = false
	r.data.PersistenceError = false
	if revision > r.written {
		r.written = revision
	}
	r.mu.Unlock()
	if !final {
		return
	}
	if err := write(path, manifestFromSnapshot(snapshot, sequence)); err != nil {
		r.mu.Lock()
		r.data.PersistenceError = true
		r.mu.Unlock()
	}
}
