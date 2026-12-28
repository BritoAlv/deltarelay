package telemetry

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"deltarelay/internal/segmentlog"
	"deltarelay/internal/transfer"
	"deltarelay/internal/usage"
)

const (
	storageVersion  = 2
	logSegmentBytes = 8 << 20
)

const (
	eventBase       = "base"
	eventRequest    = "request"
	eventBegin      = "begin"
	eventFinish     = "finish"
	eventCapture    = "capture"
	eventAPIKey     = "api_key"
	eventUsage      = "usage"
	eventInterrupt  = "interrupt"
	eventAccounting = "accounting"
	eventMerge      = "merge"
)

type diskManifest struct {
	StorageVersion int    `json:"storage_version"`
	Sequence       uint64 `json:"sequence,omitempty"`
	Snapshot
}

type beginRecord struct {
	Host      string    `json:"host"`
	ID        string    `json:"id"`
	SessionID string    `json:"session_id"`
	Upstream  string    `json:"upstream"`
	Kind      string    `json:"kind"`
	Client    string    `json:"client,omitempty"`
	Sequence  uint64    `json:"sequence"`
	StartedAt time.Time `json:"started_at"`
}

type finishRecord struct {
	Sequence       uint64         `json:"sequence"`
	Status         int            `json:"status"`
	Failed         bool           `json:"failed"`
	Code           string         `json:"code,omitempty"`
	Stats          transfer.Stats `json:"transfer"`
	ResponseBytes  int64          `json:"response_bytes"`
	DurationMillis int64          `json:"duration_millis"`
	FinishedAt     time.Time      `json:"finished_at"`
}

type interruptRecord struct {
	Sequence   uint64    `json:"sequence"`
	FinishedAt time.Time `json:"finished_at"`
}

type accountingRecord struct {
	AccountingVersion int               `json:"accounting_version"`
	Totals            Totals            `json:"totals"`
	HostTotals        map[string]Totals `json:"host_totals"`
	Sessions          []Session         `json:"sessions"`
}

type logEvent struct {
	Kind       string            `json:"kind"`
	Base       *Snapshot         `json:"base,omitempty"`
	Request    *Request          `json:"request,omitempty"`
	Begin      *beginRecord      `json:"begin,omitempty"`
	Finish     *finishRecord     `json:"finish,omitempty"`
	Capture    *captureRecord    `json:"capture,omitempty"`
	APIKey     *apiKeyRecord     `json:"api_key,omitempty"`
	Usage      *usageRecord      `json:"usage,omitempty"`
	Interrupt  *interruptRecord  `json:"interrupt,omitempty"`
	Accounting *accountingRecord `json:"accounting,omitempty"`
	Merge      *Snapshot         `json:"merge,omitempty"`
}

type captureRecord struct {
	Sequence uint64 `json:"sequence"`
	ID       string `json:"id"`
}

type apiKeyRecord struct {
	Sequence uint64    `json:"sequence"`
	Key      usage.Key `json:"key"`
}

type usageRecord struct {
	Sequence    uint64            `json:"sequence"`
	Measurement usage.Measurement `json:"measurement"`
}

func logDirectory(path string) string {
	return path + ".segments"
}

func manifestFromSnapshot(snapshot Snapshot, sequence uint64) diskManifest {
	snapshot.RecentRequests = []Request{}
	snapshot.Persistent = true
	return diskManifest{StorageVersion: storageVersion, Sequence: sequence, Snapshot: snapshot}
}

func readManifest(path string) (Snapshot, error) {
	info, err := os.Lstat(path)
	if err != nil {
		return Snapshot{}, err
	}
	if !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		return Snapshot{}, errors.New("statistics file must be private and regular")
	}
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return Snapshot{}, err
	}
	defer f.Close()
	decoder := json.NewDecoder(f)
	var manifest diskManifest
	if err := decoder.Decode(&manifest); err != nil {
		return Snapshot{}, errors.New("invalid statistics file")
	}
	var extra any
	if err := decoder.Decode(&extra); err != io.EOF {
		return Snapshot{}, errors.New("unsupported statistics history")
	}
	if manifest.StorageVersion != storageVersion {
		return Snapshot{}, errors.New("unsupported statistics storage format")
	}
	snapshot := manifest.Snapshot
	if err := validateBaseSnapshot(&snapshot, "local"); err != nil {
		return Snapshot{}, err
	}
	return snapshot, nil
}

func decodeLegacySnapshot(path string, host string) (Snapshot, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return Snapshot{}, err
	}
	defer f.Close()
	decoder := json.NewDecoder(f)
	var saved Snapshot
	if err := decoder.Decode(&saved); err != nil {
		return Snapshot{}, errors.New("invalid statistics file")
	}
	var extra any
	if err := decoder.Decode(&extra); err != io.EOF || saved.Version != 1 || saved.Since.IsZero() {
		return Snapshot{}, errors.New("unsupported statistics history")
	}
	if saved.AccountingVersion < 0 || saved.AccountingVersion > currentAccountingVersion {
		return Snapshot{}, errors.New("unsupported statistics accounting version")
	}
	seen := map[string]bool{}
	hosts := map[string]bool{}
	var active int64
	for i := range saved.Sessions {
		s := &saved.Sessions[i]
		if s.Host == "" {
			s.Host = host
		}
		if !ValidLabel(s.Host) || s.ID != "" && !ValidLabel(s.ID) || seen[sessionKey(s.Host, s.ID)] || !validTotals(s.Totals) || s.StartedAt.IsZero() || s.UpdatedAt.IsZero() {
			return Snapshot{}, errors.New("invalid statistics session")
		}
		seenClients := map[string]bool{}
		for _, client := range s.Clients {
			if !ValidLabel(client) || seenClients[client] {
				return Snapshot{}, errors.New("invalid statistics session client")
			}
			seenClients[client] = true
		}
		seen[sessionKey(s.Host, s.ID)] = true
		hosts[s.Host] = true
		active += s.Active
		s.Failed += s.Active
		if s.Active > 0 {
			s.LastError = "gateway_restarted"
		}
		s.Active = 0
	}
	if saved.HostTotals == nil || len(saved.HostTotals) == 0 {
		if len(hosts) > 1 {
			return Snapshot{}, errors.New("invalid statistics host totals")
		}
		saved.HostTotals = map[string]Totals{}
		saved.HostTotals[host] = saved.Totals
		hosts[host] = true
	}
	for hostName, totals := range saved.HostTotals {
		if !ValidLabel(hostName) || !validTotals(totals) {
			return Snapshot{}, errors.New("invalid statistics host totals")
		}
		if totals.Active > 0 {
			totals.Failed += totals.Active
			totals.Active = 0
			saved.HostTotals[hostName] = totals
		}
		hosts[hostName] = true
	}
	if !validTotals(saved.Totals) || saved.Totals.Active != active {
		return Snapshot{}, errors.New("invalid statistics totals")
	}
	saved.Totals.Failed += saved.Totals.Active
	saved.Totals.Active = 0
	if !sumTotals(saved.HostTotals, saved.Totals) {
		return Snapshot{}, errors.New("inconsistent statistics host totals")
	}
	if err := normalizeLegacyOutcomes(&saved); err != nil {
		return Snapshot{}, err
	}
	now := time.Now().UTC()
	sequences := map[uint64]bool{}
	var running int64
	for i := range saved.RecentRequests {
		request := &saved.RecentRequests[i]
		if request.Host == "" {
			request.Host = host
		}
		if !ValidLabel(request.Host) || request.Sequence == 0 || sequences[request.Sequence] || request.StartedAt.IsZero() || request.SessionID != "" && !ValidLabel(request.SessionID) || request.Client != "" && !ValidLabel(request.Client) || request.CaptureID != "" && !validCaptureID(request.CaptureID) {
			return Snapshot{}, errors.New("invalid statistics request")
		}
		if !usage.Valid(request.Usage) || request.APIKey != nil && (!validCaptureID(request.APIKey.ID) || request.APIKey.Name == "" || usage.Label(request.APIKey.Name) != request.APIKey.Name) {
			return Snapshot{}, errors.New("invalid statistics usage metadata")
		}
		hosts[request.Host] = true
		sequences[request.Sequence] = true
		switch request.State {
		case "completed", "failed", "cancelled", "interrupted":
			if request.FinishedAt == nil {
				return Snapshot{}, errors.New("invalid finished statistics request")
			}
		case "running":
			if !seen[sessionKey(request.Host, request.SessionID)] {
				return Snapshot{}, errors.New("active statistics session missing")
			}
			running++
		default:
			return Snapshot{}, errors.New("invalid statistics request state")
		}
		if request.State == "running" {
			request.State, request.ErrorCode, request.FinishedAt = "interrupted", "gateway_restarted", &now
		}
	}
	if running != active {
		return Snapshot{}, errors.New("inconsistent active statistics")
	}
	for i := range saved.Traffic.Hourly.Buckets {
		if saved.Traffic.Hourly.Buckets[i].Host == "" {
			saved.Traffic.Hourly.Buckets[i].Host = host
		}
		hosts[saved.Traffic.Hourly.Buckets[i].Host] = true
	}
	for i := range saved.Traffic.Daily.Buckets {
		if saved.Traffic.Daily.Buckets[i].Host == "" {
			saved.Traffic.Daily.Buckets[i].Host = host
		}
		hosts[saved.Traffic.Daily.Buckets[i].Host] = true
	}
	for hostName := range hosts {
		if _, ok := saved.HostTotals[hostName]; !ok {
			saved.HostTotals[hostName] = Totals{}
		}
	}
	if !validTraffic(saved.Traffic, len(hosts)) {
		return Snapshot{}, errors.New("invalid statistics traffic")
	}
	saved.Traffic.Hourly.RetentionSeconds = 0
	saved.Traffic.Daily.RetentionSeconds = 0
	saved.Host = host
	return saved, nil
}

func validateBaseSnapshot(saved *Snapshot, host string) error {
	if saved.Version != 1 || saved.Since.IsZero() {
		return errors.New("unsupported statistics history")
	}
	if saved.AccountingVersion < 0 || saved.AccountingVersion > currentAccountingVersion {
		return errors.New("unsupported statistics accounting version")
	}
	seen := map[string]bool{}
	hosts := map[string]bool{}
	var active int64
	for i := range saved.Sessions {
		s := &saved.Sessions[i]
		if s.Host == "" {
			s.Host = host
		}
		if !ValidLabel(s.Host) || s.ID != "" && !ValidLabel(s.ID) || seen[sessionKey(s.Host, s.ID)] || !validTotals(s.Totals) || s.StartedAt.IsZero() || s.UpdatedAt.IsZero() {
			return errors.New("invalid statistics session")
		}
		seenClients := map[string]bool{}
		for _, client := range s.Clients {
			if !ValidLabel(client) || seenClients[client] {
				return errors.New("invalid statistics session client")
			}
			seenClients[client] = true
		}
		seen[sessionKey(s.Host, s.ID)] = true
		hosts[s.Host] = true
		active += s.Active
	}
	if saved.HostTotals == nil || len(saved.HostTotals) == 0 {
		if len(hosts) > 1 {
			return errors.New("invalid statistics host totals")
		}
		saved.HostTotals = map[string]Totals{}
		saved.HostTotals[host] = saved.Totals
		hosts[host] = true
	}
	for hostName, totals := range saved.HostTotals {
		if !ValidLabel(hostName) || !validTotals(totals) {
			return errors.New("invalid statistics host totals")
		}
		hosts[hostName] = true
	}
	if !validTotals(saved.Totals) || saved.Totals.Active != active {
		return errors.New("invalid statistics totals")
	}
	if !sumTotals(saved.HostTotals, saved.Totals) {
		return errors.New("inconsistent statistics host totals")
	}
	for i := range saved.Traffic.Hourly.Buckets {
		if saved.Traffic.Hourly.Buckets[i].Host == "" {
			saved.Traffic.Hourly.Buckets[i].Host = host
		}
		hosts[saved.Traffic.Hourly.Buckets[i].Host] = true
	}
	for i := range saved.Traffic.Daily.Buckets {
		if saved.Traffic.Daily.Buckets[i].Host == "" {
			saved.Traffic.Daily.Buckets[i].Host = host
		}
		hosts[saved.Traffic.Daily.Buckets[i].Host] = true
	}
	if saved.HostTotals == nil {
		saved.HostTotals = map[string]Totals{}
	}
	for hostName := range hosts {
		if _, ok := saved.HostTotals[hostName]; !ok {
			saved.HostTotals[hostName] = Totals{}
		}
	}
	if !validTraffic(saved.Traffic, len(hosts)) {
		return errors.New("invalid statistics traffic")
	}
	saved.Traffic.Hourly.RetentionSeconds = 0
	saved.Traffic.Daily.RetentionSeconds = 0
	saved.Host = host
	if saved.RecentRequests == nil {
		saved.RecentRequests = []Request{}
	}
	return nil
}

func normalizeLegacyOutcomes(saved *Snapshot) error {
	if saved.AccountingVersion >= currentAccountingVersion {
		return nil
	}
	for i := range saved.Sessions {
		s := &saved.Sessions[i]
		if s.Failed == 0 || s.Failed != s.Requests || s.LastStatus != 499 || s.LastError != "request_cancelled" {
			continue
		}
		amount := s.Failed
		hostTotals, ok := saved.HostTotals[s.Host]
		if !ok || amount > hostTotals.Failed || amount > saved.Totals.Failed {
			return errors.New("inconsistent legacy statistics totals")
		}
		s.Failed -= amount
		s.Legacy += amount
		hostTotals.Failed -= amount
		hostTotals.Legacy += amount
		saved.HostTotals[s.Host] = hostTotals
		saved.Totals.Failed -= amount
		saved.Totals.Legacy += amount
	}
	saved.AccountingVersion = currentAccountingVersion
	if !validTotals(saved.Totals) || !sumTotals(saved.HostTotals, saved.Totals) {
		return errors.New("inconsistent legacy statistics totals")
	}
	return nil
}

func (r *Recorder) replayLog() error {
	seenBase := false
	if err := segmentlog.Scan(r.logDir, func(_ segmentlog.Position, payload []byte) error {
		var event logEvent
		if err := json.Unmarshal(payload, &event); err != nil {
			return errors.New("invalid statistics log record")
		}
		if !seenBase {
			if event.Kind != eventBase || event.Base == nil {
				return errors.New("statistics log does not start with a base record")
			}
			base := *event.Base
			base.RecentRequests = []Request{}
			if err := validateBaseSnapshot(&base, r.host); err != nil {
				return err
			}
			r.data = base
			r.requests = map[uint64]int{}
			r.sessions = make(map[string]int, len(base.Sessions))
			r.sessionRequests = map[string][]int{}
			r.active = map[uint64]struct{}{}
			r.latest = map[string]uint64{}
			for i := range r.data.Sessions {
				r.sessions[sessionKey(r.data.Sessions[i].Host, r.data.Sessions[i].ID)] = i
			}
			r.data.Host = r.host
			seenBase = true
			return nil
		}
		return r.applyLogEventLocked(event)
	}); err != nil {
		return err
	}
	if !seenBase {
		return errors.New("statistics log is empty")
	}
	active, running := int64(0), int64(0)
	for i := range r.data.Sessions {
		active += r.data.Sessions[i].Active
	}
	seenSequences := map[uint64]bool{}
	for i := range r.data.RecentRequests {
		request := &r.data.RecentRequests[i]
		if seenSequences[request.Sequence] {
			return errors.New("duplicate statistics request sequence")
		}
		seenSequences[request.Sequence] = true
		if request.State == "running" {
			running++
		}
	}
	if active != running || r.data.Totals.Active != active {
		return errors.New("inconsistent active statistics")
	}
	if !validTotals(r.data.Totals) || !sumTotals(r.data.HostTotals, r.data.Totals) {
		return errors.New("inconsistent statistics totals")
	}
	return nil
}

func (r *Recorder) applyLogEventLocked(event logEvent) error {
	switch event.Kind {
	case eventRequest:
		if event.Request == nil {
			return errors.New("invalid statistics request record")
		}
		request := *event.Request
		if err := r.validateReplayedRequest(&request); err != nil {
			return err
		}
		if _, exists := r.requests[request.Sequence]; exists {
			return errors.New("duplicate statistics request sequence")
		}
		index := len(r.data.RecentRequests)
		r.requests[request.Sequence] = index
		r.data.RecentRequests = append(r.data.RecentRequests, request)
		if r.sessionRequests == nil {
			r.sessionRequests = map[string][]int{}
		}
		r.sessionRequests[request.SessionID] = append(r.sessionRequests[request.SessionID], index)
		if request.State == "running" {
			if r.active == nil {
				r.active = map[uint64]struct{}{}
			}
			r.active[request.Sequence] = struct{}{}
		} else {
			r.observeFinishedLocked(&r.data.RecentRequests[index])
		}
		if request.Sequence > r.sequence {
			r.sequence = request.Sequence
		}
	case eventBegin:
		if event.Begin == nil {
			return errors.New("invalid statistics begin record")
		}
		record := *event.Begin
		if !ValidLabel(record.Host) || !ValidLabel(record.ID) || record.Sequence == 0 || record.StartedAt.IsZero() || record.SessionID != "" && !ValidLabel(record.SessionID) || record.Client != "" && !ValidLabel(record.Client) || record.Upstream == "" {
			return errors.New("invalid statistics begin record")
		}
		if _, exists := r.requests[record.Sequence]; exists {
			return errors.New("duplicate statistics request sequence")
		}
		if record.Sequence <= r.sequence {
			return errors.New("non-monotonic statistics request sequence")
		}
		kind := record.Kind
		switch kind {
		case "primary", "title", "compaction", "generate":
		default:
			kind = "unknown"
		}
		index := r.sessionIndex(record.Host, record.SessionID)
		if index < 0 {
			r.data.Sessions = append(r.data.Sessions, Session{Host: record.Host, ID: record.SessionID, StartedAt: record.StartedAt})
			index = len(r.data.Sessions) - 1
			r.sessions[sessionKey(record.Host, record.SessionID)] = index
		}
		session := &r.data.Sessions[index]
		session.UpdatedAt, session.Upstream, session.LastRequestID = record.StartedAt, record.Upstream, record.ID
		if record.Client != "" && !containsClient(session.Clients, record.Client) {
			session.Clients = append(session.Clients, record.Client)
		}
		session.Requests++
		session.Active++
		r.data.Totals.Requests++
		r.data.Totals.Active++
		r.hostTotalsLocked(record.Host, func(t *Totals) {
			t.Requests++
			t.Active++
		})
		r.sequence = record.Sequence
		requestIndex := len(r.data.RecentRequests)
		r.requests[record.Sequence] = requestIndex
		r.data.RecentRequests = append(r.data.RecentRequests, Request{Host: record.Host, Client: record.Client, Sequence: record.Sequence, ID: record.ID, SessionID: record.SessionID, Upstream: record.Upstream, Kind: kind, StartedAt: record.StartedAt, State: "running"})
		r.trackBeginLocked(record.Sequence, requestIndex, record.SessionID)
	case eventFinish:
		if event.Finish == nil {
			return errors.New("invalid statistics finish record")
		}
		record := *event.Finish
		index, ok := r.requests[record.Sequence]
		if !ok {
			return errors.New("statistics finish for unknown request")
		}
		request := &r.data.RecentRequests[index]
		if request.State != "running" || record.FinishedAt.IsZero() {
			return errors.New("statistics finish for non-running request")
		}
		r.applyFinishLocked(request, record.Status, record.Failed, record.Code, record.Stats, record.ResponseBytes, record.DurationMillis, record.FinishedAt)
	case eventCapture:
		if event.Capture == nil || event.Capture.Sequence == 0 || !validCaptureID(event.Capture.ID) {
			return errors.New("invalid statistics capture record")
		}
		index, ok := r.requests[event.Capture.Sequence]
		if !ok {
			return errors.New("statistics capture for unknown request")
		}
		r.data.RecentRequests[index].CaptureID = event.Capture.ID
	case eventAPIKey:
		if event.APIKey == nil || event.APIKey.Sequence == 0 || !validCaptureID(event.APIKey.Key.ID) || event.APIKey.Key.Name == "" || usage.Label(event.APIKey.Key.Name) != event.APIKey.Key.Name {
			return errors.New("invalid statistics api key record")
		}
		index, ok := r.requests[event.APIKey.Sequence]
		if !ok {
			return errors.New("statistics api key for unknown request")
		}
		copy := event.APIKey.Key
		r.data.RecentRequests[index].APIKey = &copy
	case eventUsage:
		if event.Usage == nil || event.Usage.Sequence == 0 || !usage.Valid(&event.Usage.Measurement) {
			return errors.New("invalid statistics usage record")
		}
		index, ok := r.requests[event.Usage.Sequence]
		if !ok {
			return errors.New("statistics usage for unknown request")
		}
		copy := event.Usage.Measurement
		r.data.RecentRequests[index].Usage = &copy
	case eventInterrupt:
		if event.Interrupt == nil || event.Interrupt.Sequence == 0 || event.Interrupt.FinishedAt.IsZero() {
			return errors.New("invalid statistics interrupt record")
		}
		index, ok := r.requests[event.Interrupt.Sequence]
		if !ok {
			return errors.New("statistics interrupt for unknown request")
		}
		request := &r.data.RecentRequests[index]
		if request.State != "running" {
			return errors.New("statistics interrupt for non-running request")
		}
		r.applyInterruptLocked(request, event.Interrupt.FinishedAt)
	case eventAccounting:
		if event.Accounting == nil {
			return errors.New("invalid statistics accounting record")
		}
		record := *event.Accounting
		if record.AccountingVersion != currentAccountingVersion || !validTotals(record.Totals) || !sumTotals(record.HostTotals, record.Totals) {
			return errors.New("invalid statistics accounting record")
		}
		r.data.AccountingVersion = record.AccountingVersion
		r.data.Totals = record.Totals
		r.data.HostTotals = record.HostTotals
		r.data.Sessions = record.Sessions
		r.sessions = make(map[string]int, len(record.Sessions))
		for i := range r.data.Sessions {
			session := &r.data.Sessions[i]
			if !ValidLabel(session.Host) || session.ID != "" && !ValidLabel(session.ID) || !validTotals(session.Totals) || session.StartedAt.IsZero() || session.UpdatedAt.IsZero() {
				return errors.New("invalid statistics accounting session")
			}
			key := sessionKey(session.Host, session.ID)
			if _, exists := r.sessions[key]; exists {
				return errors.New("duplicate statistics accounting session")
			}
			r.sessions[key] = i
		}
	case eventMerge:
		if event.Merge == nil {
			return errors.New("invalid statistics merge record")
		}
		merged := *event.Merge
		merged.RecentRequests = []Request{}
		if err := validateBaseSnapshot(&merged, r.host); err != nil {
			return err
		}
		if merged.AccountingVersion != currentAccountingVersion {
			return errors.New("invalid statistics merge accounting version")
		}
		r.data.Since = merged.Since
		r.data.AccountingVersion = merged.AccountingVersion
		r.data.Totals = merged.Totals
		r.data.HostTotals = merged.HostTotals
		r.data.Sessions = merged.Sessions
		r.data.Traffic = merged.Traffic
		r.data.EvictedSessions = merged.EvictedSessions
		r.data.DroppedRequests = merged.DroppedRequests
		r.sessions = make(map[string]int, len(merged.Sessions))
		for i := range r.data.Sessions {
			r.sessions[sessionKey(r.data.Sessions[i].Host, r.data.Sessions[i].ID)] = i
		}
	default:
		return errors.New("unknown statistics log record")
	}
	return nil
}

func (r *Recorder) validateReplayedRequest(request *Request) error {
	if request.Host == "" {
		request.Host = r.host
	}
	if !ValidLabel(request.Host) || request.Sequence == 0 || request.StartedAt.IsZero() || request.SessionID != "" && !ValidLabel(request.SessionID) || request.Client != "" && !ValidLabel(request.Client) || request.CaptureID != "" && !validCaptureID(request.CaptureID) {
		return errors.New("invalid statistics request")
	}
	if !usage.Valid(request.Usage) || request.APIKey != nil && (!validCaptureID(request.APIKey.ID) || request.APIKey.Name == "" || usage.Label(request.APIKey.Name) != request.APIKey.Name) {
		return errors.New("invalid statistics usage metadata")
	}
	switch request.State {
	case "completed", "failed", "cancelled", "interrupted":
		if request.FinishedAt == nil {
			return errors.New("invalid finished statistics request")
		}
	case "running":
		if request.FinishedAt != nil {
			return errors.New("invalid running statistics request")
		}
	default:
		return errors.New("invalid statistics request state")
	}
	return nil
}

func (r *Recorder) applyFinishLocked(request *Request, status int, failed bool, code string, stats transfer.Stats, responseBytes, duration int64, at time.Time) {
	cancelled := status == 499
	if cancelled {
		failed = false
	}
	request.FinishedAt, request.Status, request.ErrorCode = &at, status, code
	request.Transfer, request.ResponseBytes, request.DurationMillis = stats, responseBytes, duration
	request.State = "completed"
	if failed {
		request.State = "failed"
	}
	if cancelled {
		request.State = "cancelled"
	}
	s := &r.data.Sessions[r.sessionIndex(request.Host, request.SessionID)]
	s.UpdatedAt, s.LastStatus, s.LastError = at, status, code
	addResult(&s.Totals, failed, cancelled, stats, responseBytes, duration)
	addResult(&r.data.Totals, failed, cancelled, stats, responseBytes, duration)
	r.hostTotalsLocked(request.Host, func(t *Totals) { addResult(t, failed, cancelled, stats, responseBytes, duration) })
	r.addTrafficLocked(request.Host, at, stats, responseBytes, duration, failed, cancelled)
	r.trackFinishLocked(request)
}

func (r *Recorder) applyInterruptLocked(request *Request, at time.Time) {
	request.State, request.ErrorCode, request.FinishedAt = "interrupted", "gateway_restarted", &at
	r.trackFinishLocked(request)
	if index := r.sessionIndex(request.Host, request.SessionID); index >= 0 {
		session := &r.data.Sessions[index]
		if session.Active > 0 {
			session.Active--
		}
		session.Failed++
		session.LastError = "gateway_restarted"
	}
	r.data.Totals.Active--
	r.data.Totals.Failed++
	r.hostTotalsLocked(request.Host, func(t *Totals) {
		t.Active--
		t.Failed++
	})
}

func marshalEvent(event logEvent) ([]byte, error) {
	return json.Marshal(event)
}

func (r *Recorder) enqueueEventLocked(event logEvent) {
	if r.path == "" {
		return
	}
	r.pending = append(r.pending, event)
	r.revision++
	r.markDirty()
}

func snapshotWithoutRequests(snapshot Snapshot) Snapshot {
	snapshot.Sessions = append([]Session{}, snapshot.Sessions...)
	hosts := snapshot.HostTotals
	snapshot.HostTotals = make(map[string]Totals, len(hosts))
	for host, totals := range hosts {
		snapshot.HostTotals[host] = totals
	}
	snapshot.Traffic.Hourly.Buckets = append([]TrafficBucket{}, snapshot.Traffic.Hourly.Buckets...)
	snapshot.Traffic.Daily.Buckets = append([]TrafficBucket{}, snapshot.Traffic.Daily.Buckets...)
	snapshot.RecentRequests = []Request{}
	return snapshot
}

func (r *Recorder) writeFreshLog() error {
	writer, err := segmentlog.OpenWriter(r.logDir, logSegmentBytes)
	if err != nil {
		return err
	}
	base := snapshotWithoutRequests(r.data)
	base.Host = r.host
	payload, err := marshalEvent(logEvent{Kind: eventBase, Base: &base})
	if err != nil {
		_ = writer.Close()
		return err
	}
	if _, err := writer.Append(payload); err != nil {
		_ = writer.Close()
		return err
	}
	if err := writer.Sync(); err != nil {
		_ = writer.Close()
		return err
	}
	return writer.Close()
}

func (r *Recorder) migrateLegacy(path, host string) (Snapshot, error) {
	saved, err := decodeLegacySnapshot(path, host)
	if err != nil {
		return Snapshot{}, err
	}
	requests := saved.RecentRequests
	base := snapshotWithoutRequests(saved)
	base.Host = host
	if err := os.MkdirAll(filepath.Dir(r.logDir), 0700); err != nil {
		return Snapshot{}, err
	}
	if _, err := os.Lstat(r.logDir); err == nil {
		entries, readErr := os.ReadDir(r.logDir)
		if readErr != nil || len(entries) != 0 {
			return Snapshot{}, errors.New("statistics history has both legacy file and segment log")
		}
	} else if !errors.Is(err, os.ErrNotExist) {
		return Snapshot{}, err
	}
	writer, err := segmentlog.OpenWriter(r.logDir, logSegmentBytes)
	if err != nil {
		return Snapshot{}, err
	}
	fail := func(err error) (Snapshot, error) {
		_ = writer.Close()
		return Snapshot{}, err
	}
	payload, err := marshalEvent(logEvent{Kind: eventBase, Base: &base})
	if err != nil {
		return fail(err)
	}
	if _, err := writer.Append(payload); err != nil {
		return fail(err)
	}
	for i := range requests {
		request := requests[i]
		payload, err := marshalEvent(logEvent{Kind: eventRequest, Request: &request})
		if err != nil {
			return fail(err)
		}
		if _, err := writer.Append(payload); err != nil {
			return fail(err)
		}
	}
	if err := writer.Sync(); err != nil {
		return fail(err)
	}
	if err := writer.Close(); err != nil {
		return Snapshot{}, err
	}
	backup := path + ".legacy"
	if _, statErr := os.Lstat(backup); errors.Is(statErr, os.ErrNotExist) {
		_ = os.Link(path, backup)
	}
	return saved, nil
}

func isManifestFile(path string) (bool, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return false, err
	}
	defer f.Close()
	buffer := make([]byte, 4096)
	n, err := f.Read(buffer)
	if err != nil && err != io.EOF {
		return false, err
	}
	return strings.Contains(string(buffer[:n]), `"storage_version"`), nil
}
