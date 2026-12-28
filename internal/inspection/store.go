package inspection

import (
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"deltarelay/internal/segmentlog"
)

const (
	metaDirectory  = "meta"
	packDirectory  = "packs"
	metaSegmentMB  = 16 << 20
	packSegmentMB  = 256 << 20
	migrationChunk = 64 << 10
)

type artifactExtent struct {
	Segment uint64 `json:"segment"`
	Offset  int64  `json:"offset"`
	Length  int64  `json:"length"`
	Start   int64  `json:"start"`
}

type metaRecord struct {
	Kind    string                      `json:"kind"`
	ID      string                      `json:"id"`
	Trace   *Trace                      `json:"trace,omitempty"`
	Extents map[string][]artifactExtent `json:"extents,omitempty"`
}

type entry struct {
	id            string
	capture       *Capture
	created       time.Time
	active        bool
	bytes         int64
	metadataBytes int64
	writing       bool
	record        segmentlog.Position
}

type Store struct {
	mu      sync.Mutex
	config  Config
	entries map[string]*entry
	bytes   int64
	failed  atomic.Bool
	lock    *os.File
	stop    chan struct{}
	done    chan struct{}
	once    sync.Once
	metaMu  sync.Mutex
	meta    *segmentlog.Writer
	packMu  sync.Mutex
	pack    *segmentlog.Writer
	dirty   map[string]bool
}

func validID(id string) bool {
	if len(id) != 32 {
		return false
	}
	for _, c := range id {
		if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
			return false
		}
	}
	return true
}

const unlimited int64 = 1<<63 - 1

func atLimit(limit, value int64) bool   { return limit > 0 && value >= limit }
func overLimit(limit, value int64) bool { return limit > 0 && value > limit }
func room(limit, used int64) int64 {
	if limit <= 0 {
		return unlimited
	}
	return max(0, limit-used)
}

func (s *Store) metaPath() string { return filepath.Join(s.config.Dir, metaDirectory) }
func (s *Store) packPath() string { return filepath.Join(s.config.Dir, packDirectory) }

func ensureStoreDirectory(path string) error {
	info, err := os.Lstat(path)
	if errors.Is(err, os.ErrNotExist) {
		if err := os.Mkdir(path, 0700); err != nil {
			return err
		}
		info, err = os.Lstat(path)
	}
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 || info.Mode().Perm()&0077 != 0 {
		return errors.New("inspection storage directory must be private and regular")
	}
	return nil
}

func (s *Store) removeEntryDirectory(id string) error {
	dir := filepath.Join(s.config.Dir, id)
	info, err := os.Lstat(dir)
	if errors.Is(err, os.ErrNotExist) {
		return nil
	}
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 {
		return errors.New("unsafe inspection directory")
	}
	files, err := os.ReadDir(dir)
	if err != nil {
		return err
	}
	for _, file := range files {
		if err := os.Remove(filepath.Join(dir, file.Name())); err != nil {
			return err
		}
	}
	return os.Remove(dir)
}

func Open(config Config) (_ *Store, openErr error) {
	if config.Dir == "" {
		return nil, nil
	}
	if config.MaxBytes < 0 || config.MaxCaptureBytes < 0 || config.MaxCaptures < 0 || config.MaxAge < 0 ||
		config.MaxBytes > 0 && config.MaxCaptureBytes > config.MaxBytes ||
		config.MaxAge > 0 && config.MaxAge < time.Second {
		return nil, errors.New("invalid inspection retention limits")
	}
	if err := os.MkdirAll(config.Dir, 0700); err != nil {
		return nil, err
	}
	info, err := os.Lstat(config.Dir)
	if err != nil || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return nil, errors.New("inspection directory must be a private, non-symlink directory")
	}
	lock, err := os.OpenFile(filepath.Join(config.Dir, ".lock"), os.O_CREATE|os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	s := &Store{config: config, entries: map[string]*entry{}, lock: lock, stop: make(chan struct{}), done: make(chan struct{}), dirty: map[string]bool{}}
	defer func() {
		if openErr != nil {
			if s.meta != nil {
				_ = s.meta.Close()
			}
			if s.pack != nil {
				_ = s.pack.Close()
			}
			_ = lock.Close()
		}
	}()
	if err := syscall.Flock(int(lock.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		return nil, errors.New("inspection directory is already owned by another gateway")
	}
	files, err := os.ReadDir(config.Dir)
	if err != nil {
		return nil, err
	}
	var legacyIDs []string
	for _, file := range files {
		name := file.Name()
		switch {
		case name == ".lock":
		case name == metaDirectory || name == packDirectory:
			if !file.IsDir() || file.Type()&os.ModeSymlink != 0 {
				return nil, errors.New("unsafe inspection storage entry")
			}
		case validID(name) && file.IsDir() && file.Type()&os.ModeSymlink == 0:
			legacyIDs = append(legacyIDs, name)
		default:
			return nil, errors.New("unexpected entry in inspection directory")
		}
	}
	if err := ensureStoreDirectory(s.metaPath()); err != nil {
		return nil, err
	}
	if err := ensureStoreDirectory(s.packPath()); err != nil {
		return nil, err
	}
	if err := s.loadStore(); err != nil {
		return nil, err
	}
	if err := s.migrateLegacy(legacyIDs); err != nil {
		return nil, err
	}
	s.prune(time.Now(), 0, 0)
	go s.run()
	return s, nil
}

func (s *Store) packSizes() map[uint64]int64 {
	sizes := map[uint64]int64{}
	entries, err := os.ReadDir(s.packPath())
	if err != nil {
		return sizes
	}
	for _, entry := range entries {
		if entry.IsDir() || !strings.HasSuffix(entry.Name(), ".log") || len(entry.Name()) != 24 {
			continue
		}
		var segment uint64
		ok := true
		for _, c := range entry.Name()[:20] {
			if c < '0' || c > '9' {
				ok = false
				break
			}
			segment = segment*10 + uint64(c-'0')
		}
		if !ok {
			continue
		}
		info, err := entry.Info()
		if err == nil {
			sizes[segment] = info.Size()
		}
	}
	return sizes
}

func validateStoredTrace(id string, t *Trace) error {
	if t.Version != 1 || t.ID != id || t.Body.ID != "body" || t.StartedAt.IsZero() || len(t.Chunks) > 65536 || len(t.Attempts) > maxEvents || len(t.Inventories) > maxEvents {
		return errors.New("invalid inspection metadata")
	}
	return validateTrace(*t)
}

func trimArtifactExtents(a *Artifact, extents []artifactExtent, packSizes map[uint64]int64) ([]artifactExtent, bool) {
	if a == nil {
		return nil, false
	}
	var available int64
	var kept []artifactExtent
	for _, extent := range extents {
		if extent.Length < 0 || extent.Offset < 0 || extent.Start != available {
			break
		}
		size, ok := packSizes[extent.Segment]
		end := segmentlog.FrameEnd(segmentlog.Position{Segment: extent.Segment, Offset: extent.Offset, Length: extent.Length})
		if !ok || end > size {
			break
		}
		kept = append(kept, extent)
		available += extent.Length
	}
	if available >= a.CapturedBytes {
		return kept, false
	}
	a.CapturedBytes = available
	a.Truncated, a.WriteError = true, true
	return kept, true
}

func (s *Store) loadStore() error {
	type stored struct {
		record metaRecord
		pos    segmentlog.Position
		size   int
	}
	records := map[string]stored{}
	var lastMetaPosition *segmentlog.Position
	if err := segmentlog.Scan(s.metaPath(), func(pos segmentlog.Position, payload []byte) error {
		positionCopy := pos
		lastMetaPosition = &positionCopy
		var record metaRecord
		if err := json.Unmarshal(payload, &record); err != nil {
			return errors.New("invalid inspection metadata record")
		}
		switch record.Kind {
		case "delete":
			if !validID(record.ID) {
				return errors.New("invalid inspection deletion record")
			}
			delete(records, record.ID)
		case "trace":
			if !validID(record.ID) || record.Trace == nil || record.Trace.ID != record.ID {
				return errors.New("invalid inspection metadata record")
			}
			if err := validateStoredTrace(record.ID, record.Trace); err != nil {
				return err
			}
			allowedArtifacts := map[string]bool{"body": true}
			for index := range record.Trace.Attempts {
				if payload := record.Trace.Attempts[index].Payload; payload != nil {
					allowedArtifacts[payload.ID] = true
				}
			}
			for artifactID, extents := range record.Extents {
				if !allowedArtifacts[artifactID] {
					return errors.New("invalid inspection extent record")
				}
				for _, extent := range extents {
					if extent.Start < 0 || extent.Length < 0 || extent.Offset < 0 {
						return errors.New("invalid inspection extent")
					}
				}
			}
			records[record.ID] = stored{record: record, pos: pos, size: len(payload)}
		default:
			return errors.New("unknown inspection metadata record")
		}
		return nil
	}); err != nil {
		return err
	}
	packSizes := s.packSizes()
	packEnds := map[uint64]int64{}
	now := time.Now().UTC()
	for id, item := range records {
		record := item.record
		trace := *record.Trace
		extents := map[string][]artifactExtent{}
		changed := false
		validExtents, shortBody := trimArtifactExtents(&trace.Body, record.Extents["body"], packSizes)
		if shortBody {
			trace.StorageError = true
			changed = true
		}
		extents["body"] = validExtents
		for index := range trace.Attempts {
			payload := trace.Attempts[index].Payload
			if payload == nil {
				continue
			}
			valid, short := trimArtifactExtents(payload, record.Extents[payload.ID], packSizes)
			if short {
				trace.StorageError = true
				changed = true
			}
			extents[payload.ID] = valid
		}
		if trace.State == "running" {
			trace.State, trace.FinishedAt = "interrupted", &now
			for index := range trace.Attempts {
				if trace.Attempts[index].FinishedAt == nil {
					trace.Attempts[index].Outcome = "interrupted"
				}
			}
			changed = true
		}
		var artifactBytes int64
		for _, artifact := range []*Artifact{&trace.Body} {
			artifactBytes += artifact.CapturedBytes
		}
		for index := range trace.Attempts {
			if payload := trace.Attempts[index].Payload; payload != nil {
				artifactBytes += payload.CapturedBytes
			}
		}
		for _, list := range extents {
			for _, extent := range list {
				end := segmentlog.FrameEnd(segmentlog.Position{Segment: extent.Segment, Offset: extent.Offset, Length: extent.Length})
				if end > packEnds[extent.Segment] {
					packEnds[extent.Segment] = end
				}
			}
		}
		capt := &Capture{store: s, data: trace, extents: extents, revision: 1, written: 1, metadataBytes: int64(item.size)}
		if changed {
			capt.revision = 2
		}
		entry := &entry{id: id, created: trace.StartedAt, bytes: int64(item.size) + artifactBytes, metadataBytes: int64(item.size), record: item.pos}
		if changed {
			entry.capture = capt
			s.dirty[id] = true
		}
		s.entries[id] = entry
		s.bytes += entry.bytes
	}
	var lastSegment uint64
	var lastEnd int64
	for segment, end := range packEnds {
		if segment >= lastSegment {
			lastSegment, lastEnd = segment, end
		}
	}
	if len(packEnds) == 0 {
		lastSegment, lastEnd = 0, 0
	} else {
		lastEnd = packEnds[lastSegment]
	}
	packWriter, err := segmentlog.OpenAtEnd(s.packPath(), packSegmentMB, lastSegment, lastEnd)
	if err != nil {
		return err
	}
	var metaWriter *segmentlog.Writer
	if lastMetaPosition != nil {
		metaWriter, err = segmentlog.OpenAtEnd(s.metaPath(), metaSegmentMB, lastMetaPosition.Segment, segmentlog.FrameEnd(*lastMetaPosition))
	} else {
		metaWriter, err = segmentlog.OpenWriter(s.metaPath(), metaSegmentMB)
	}
	if err != nil {
		_ = packWriter.Close()
		return err
	}
	s.pack = packWriter
	s.meta = metaWriter
	return nil
}

func (s *Store) appendMetaLocked(record metaRecord, sync bool) (segmentlog.Position, int, error) {
	payload, err := json.Marshal(record)
	if err != nil {
		return segmentlog.Position{}, 0, err
	}
	s.metaMu.Lock()
	defer s.metaMu.Unlock()
	pos, err := s.meta.Append(payload)
	if err != nil {
		return segmentlog.Position{}, 0, err
	}
	if sync {
		if err := s.meta.Sync(); err != nil {
			return pos, len(payload), err
		}
	}
	return pos, len(payload), nil
}

func (s *Store) migrateLegacy(ids []string) error {
	for _, id := range ids {
		s.mu.Lock()
		_, exists := s.entries[id]
		s.mu.Unlock()
		if exists {
			if err := s.removeEntryDirectory(id); err != nil {
				return err
			}
			continue
		}
		trace, _, _, err := loadLegacyCapture(s.config.Dir, id, s.config)
		if errors.Is(err, errUncommittedCapture) {
			continue
		}
		if err != nil {
			return err
		}
		extents := map[string][]artifactExtent{}
		copyArtifact := func(a *Artifact) error {
			if a == nil || a.CapturedBytes == 0 {
				return nil
			}
			source := filepath.Join(s.config.Dir, id, a.ID+".bin")
			f, err := privateFile(source, 1<<30)
			if err != nil {
				return err
			}
			defer f.Close()
			remaining := a.CapturedBytes
			var start int64
			for remaining > 0 {
				buffer := make([]byte, min(remaining, migrationChunk))
				n, err := io.ReadFull(f, buffer)
				if err != nil {
					return errors.New("short legacy inspection artifact")
				}
				s.packMu.Lock()
				pos, appendErr := s.pack.Append(buffer[:n])
				s.packMu.Unlock()
				if appendErr != nil {
					return appendErr
				}
				extents[a.ID] = append(extents[a.ID], artifactExtent{Segment: pos.Segment, Offset: pos.Offset, Length: int64(n), Start: start})
				start += int64(n)
				remaining -= int64(n)
			}
			return nil
		}
		if err := copyArtifact(&trace.Body); err != nil {
			return err
		}
		for index := range trace.Attempts {
			if err := copyArtifact(trace.Attempts[index].Payload); err != nil {
				return err
			}
		}
		s.packMu.Lock()
		syncErr := s.pack.Sync()
		s.packMu.Unlock()
		if syncErr != nil {
			return syncErr
		}
		record := metaRecord{Kind: "trace", ID: id, Trace: &trace, Extents: extents}
		pos, size, err := s.appendMetaLocked(record, true)
		if err != nil {
			return err
		}
		var artifactBytes int64
		for _, list := range extents {
			for _, extent := range list {
				artifactBytes += extent.Length
			}
		}
		s.mu.Lock()
		s.entries[id] = &entry{id: id, created: trace.StartedAt, bytes: int64(size) + artifactBytes, metadataBytes: int64(size), record: pos}
		s.bytes += int64(size) + artifactBytes
		s.mu.Unlock()
		if err := s.removeEntryDirectory(id); err != nil {
			return err
		}
	}
	return nil
}

func (s *Store) Status() Status {
	if s == nil {
		return Status{}
	}
	s.mu.Lock()
	captures, used := len(s.entries), s.bytes
	s.mu.Unlock()
	return Status{Enabled: true, MaxBytes: s.config.MaxBytes, MaxCaptureBytes: s.config.MaxCaptureBytes, MaxCaptures: s.config.MaxCaptures, MaxAgeSeconds: int64(s.config.MaxAge / time.Second), Captures: captures, UsedBytes: used, StorageError: s.failed.Load()}
}

func (s *Store) markDirty(id string) {
	if s == nil {
		return
	}
	s.mu.Lock()
	if _, ok := s.entries[id]; ok {
		s.dirty[id] = true
	}
	s.mu.Unlock()
}

func (s *Store) reserveArtifact(id string, n int64) int64 {
	s.mu.Lock()
	e := s.entries[id]
	if e == nil {
		s.mu.Unlock()
		return 0
	}
	captureLimit := unlimited
	if s.config.MaxCaptureBytes > 0 {
		captureLimit = max(0, s.config.MaxCaptureBytes-min(int64(maxMetadataBytes), s.config.MaxCaptureBytes/4))
	}
	want := n
	if captureLimit != unlimited {
		want = min(n, room(captureLimit, e.bytes))
	}
	s.mu.Unlock()
	headroom := int64(0)
	if s.config.MaxBytes > 0 {
		headroom = min(int64(maxMetadataBytes), s.config.MaxBytes/4)
	}
	s.prune(time.Now(), 0, want+headroom)
	s.mu.Lock()
	defer s.mu.Unlock()
	e = s.entries[id]
	if e == nil {
		return 0
	}
	storeLimit := unlimited
	if s.config.MaxBytes > 0 {
		storeLimit = max(0, s.config.MaxBytes-min(int64(maxMetadataBytes), s.config.MaxBytes/4))
	}
	n = min(n, room(captureLimit, e.bytes), room(storeLimit, s.bytes))
	if n <= 0 {
		return 0
	}
	e.bytes += n
	s.bytes += n
	return n
}

func (s *Store) rollbackArtifact(id string, n int64) {
	if n <= 0 {
		return
	}
	s.mu.Lock()
	if e := s.entries[id]; e != nil {
		e.bytes -= n
		s.bytes -= n
	}
	s.mu.Unlock()
}

func (s *Store) writePack(data []byte) (segmentlog.Position, error) {
	s.packMu.Lock()
	defer s.packMu.Unlock()
	pos, err := s.pack.Append(data)
	if err != nil {
		s.failed.Store(true)
		return segmentlog.Position{}, err
	}
	return pos, nil
}

func (s *Store) Begin(requestID string, sequence uint64, contentType string) *Capture {
	if s == nil {
		return nil
	}
	var random [16]byte
	if _, err := rand.Read(random[:]); err != nil {
		s.failed.Store(true)
		return nil
	}
	id := hex.EncodeToString(random[:])
	s.prune(time.Now(), 1, 0)
	if len(contentType) > 256 {
		contentType = ""
	}
	now := time.Now().UTC()
	trace := Trace{Version: 1, ID: id, RequestID: requestID, Sequence: sequence, StartedAt: now, State: "running", Body: Artifact{ID: "body", Representation: "captured", ContentType: contentType, Encoding: "identity"}, Chunks: []Chunk{}, Inventories: []Inventory{}, Attempts: []Attempt{}}
	record := metaRecord{Kind: "trace", ID: id, Trace: &trace, Extents: map[string][]artifactExtent{"body": {}}}
	payload, err := json.Marshal(record)
	if err != nil {
		s.failed.Store(true)
		return nil
	}
	s.mu.Lock()
	if atLimit(int64(s.config.MaxCaptures), int64(len(s.entries))) || atLimit(s.config.MaxBytes, s.bytes) || overLimit(s.config.MaxCaptureBytes, int64(len(payload))) || overLimit(s.config.MaxBytes, s.bytes+int64(len(payload))) {
		s.failed.Store(true)
		s.mu.Unlock()
		return nil
	}
	s.mu.Unlock()
	if len(payload) > maxMetadataBytes {
		s.failed.Store(true)
		return nil
	}
	pos, size, err := s.appendMetaLocked(record, true)
	if err != nil {
		s.failed.Store(true)
		return nil
	}
	c := &Capture{store: s, data: trace, extents: map[string][]artifactExtent{"body": {}}, revision: 1, written: 1, metadataBytes: int64(size)}
	s.mu.Lock()
	s.entries[id] = &entry{id: id, capture: c, created: now, active: true, bytes: int64(size), metadataBytes: int64(size), record: pos}
	s.bytes += int64(size)
	s.mu.Unlock()
	return c
}

func (s *Store) get(id string) (*Capture, bool) {
	if s == nil || !validID(id) {
		return nil, false
	}
	s.mu.Lock()
	e, ok := s.entries[id]
	if !ok || !e.active && s.config.MaxAge > 0 && time.Since(e.created) > s.config.MaxAge {
		s.mu.Unlock()
		return nil, false
	}
	capture := e.capture
	record := e.record
	metadataBytes := e.metadataBytes
	s.mu.Unlock()
	if capture != nil {
		return capture, true
	}
	payload, err := segmentlog.ReadAt(s.metaPath(), record)
	if err != nil {
		return nil, false
	}
	var rec metaRecord
	if err := json.Unmarshal(payload, &rec); err != nil || rec.Kind != "trace" || rec.Trace == nil || rec.Trace.ID != id {
		return nil, false
	}
	c := &Capture{store: s, data: *rec.Trace, extents: rec.Extents, revision: 1, written: 1, metadataBytes: metadataBytes}
	return c, true
}

func (s *Store) prune(now time.Time, additional int, needed int64) {
	if s == nil {
		return
	}
	if s.config.MaxAge <= 0 && s.config.MaxCaptures <= 0 && s.config.MaxBytes <= 0 && additional == 0 && needed <= 0 {
		return
	}
	s.mu.Lock()
	var candidates []*entry
	for _, e := range s.entries {
		if !e.active && !e.writing {
			candidates = append(candidates, e)
		}
	}
	sort.Slice(candidates, func(i, j int) bool { return candidates[i].created.Before(candidates[j].created) })
	var removed []string
	for _, e := range candidates {
		withinAge := s.config.MaxAge <= 0 || now.Sub(e.created) <= s.config.MaxAge
		withinCount := s.config.MaxCaptures <= 0 || len(s.entries)+additional <= s.config.MaxCaptures
		withinBytes := s.config.MaxBytes <= 0 || s.bytes+needed <= s.config.MaxBytes
		if withinAge && withinCount && withinBytes {
			break
		}
		id := e.id
		delete(s.entries, id)
		delete(s.dirty, id)
		s.bytes -= e.bytes
		if e.capture != nil {
			e.capture.evicted.Store(true)
		}
		removed = append(removed, id)
	}
	s.mu.Unlock()
	for _, id := range removed {
		record := metaRecord{Kind: "delete", ID: id}
		if _, _, err := s.appendMetaLocked(record, true); err != nil {
			s.failed.Store(true)
		}
	}
}

func (s *Store) flush() {
	s.mu.Lock()
	var ids []string
	for id := range s.dirty {
		ids = append(ids, id)
		if entry := s.entries[id]; entry != nil {
			entry.writing = true
		}
	}
	s.dirty = map[string]bool{}
	s.mu.Unlock()
	if len(ids) == 0 {
		return
	}
	type flushItem struct {
		id       string
		capture  *Capture
		revision uint64
		payload  []byte
		size     int
		pos      segmentlog.Position
	}
	var items []flushItem
	for _, id := range ids {
		s.mu.Lock()
		e := s.entries[id]
		if e == nil || e.capture == nil {
			if e != nil {
				e.writing = false
			}
			s.mu.Unlock()
			continue
		}
		c := e.capture
		s.mu.Unlock()
		c.mu.Lock()
		if c.revision == c.written || c.evicted.Load() {
			c.mu.Unlock()
			s.mu.Lock()
			if e := s.entries[id]; e != nil {
				e.writing = false
				if e.capture == c && !e.active && c.written == c.revision {
					e.capture = nil
				}
			}
			s.mu.Unlock()
			continue
		}
		record := metaRecord{Kind: "trace", ID: id, Trace: &c.data, Extents: c.extents}
		payload, err := json.Marshal(record)
		revision := c.revision
		c.mu.Unlock()
		if err != nil {
			s.failed.Store(true)
			s.markDirty(id)
			s.mu.Lock()
			if e := s.entries[id]; e != nil {
				e.writing = false
			}
			s.mu.Unlock()
			continue
		}
		s.mu.Lock()
		e = s.entries[id]
		if e == nil || e.capture != c {
			if e != nil {
				e.writing = false
			}
			s.mu.Unlock()
			continue
		}
		delta := int64(len(payload)) - e.metadataBytes
		if overLimit(s.config.MaxCaptureBytes, e.bytes+delta) || overLimit(s.config.MaxBytes, s.bytes+delta) {
			e.writing = false
			s.failed.Store(true)
			s.mu.Unlock()
			c.mu.Lock()
			c.data.StorageError = true
			c.mu.Unlock()
			s.markDirty(id)
			continue
		}
		s.mu.Unlock()
		items = append(items, flushItem{id: id, capture: c, revision: revision, payload: payload, size: len(payload)})
	}
	if len(items) == 0 {
		return
	}
	s.packMu.Lock()
	syncErr := s.pack.Sync()
	s.packMu.Unlock()
	if syncErr != nil {
		s.failed.Store(true)
		for _, item := range items {
			s.markDirty(item.id)
			s.mu.Lock()
			if e := s.entries[item.id]; e != nil {
				e.writing = false
			}
			s.mu.Unlock()
		}
		return
	}
	var writeErr error
	s.metaMu.Lock()
	for index := range items {
		pos, err := s.meta.Append(items[index].payload)
		if err != nil {
			writeErr = err
			break
		}
		items[index].pos = pos
	}
	if writeErr == nil {
		writeErr = s.meta.Sync()
	}
	s.metaMu.Unlock()
	if writeErr != nil {
		s.failed.Store(true)
		for _, item := range items {
			s.markDirty(item.id)
			s.mu.Lock()
			if e := s.entries[item.id]; e != nil {
				e.writing = false
			}
			s.mu.Unlock()
		}
		return
	}
	for _, item := range items {
		s.mu.Lock()
		e := s.entries[item.id]
		if e != nil && e.capture == item.capture {
			delta := int64(item.size) - e.metadataBytes
			e.bytes += delta
			s.bytes += delta
			e.metadataBytes = int64(item.size)
			e.record = item.pos
			e.writing = false
			if !e.active {
				e.capture = nil
			}
		} else if e != nil {
			e.writing = false
		}
		s.mu.Unlock()
		c := item.capture
		c.mu.Lock()
		if item.revision > c.written {
			c.written = item.revision
		}
		c.mu.Unlock()
	}
}

func (s *Store) run() {
	defer close(s.done)
	defer s.lock.Close()
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		select {
		case <-ticker.C:
			s.flush()
			s.prune(time.Now(), 0, 0)
		case <-s.stop:
			s.flush()
			if s.pack != nil {
				s.packMu.Lock()
				_ = s.pack.Sync()
				_ = s.pack.Close()
				s.packMu.Unlock()
			}
			if s.meta != nil {
				s.metaMu.Lock()
				_ = s.meta.Sync()
				_ = s.meta.Close()
				s.metaMu.Unlock()
			}
			return
		}
	}
}

func (s *Store) Close() {
	if s == nil {
		return
	}
	s.once.Do(func() { close(s.stop) })
	select {
	case <-s.done:
	case <-time.After(5 * time.Second):
	}
}

func (s *Store) artifactExtents(id, artifactID string) ([]artifactExtent, int64, error) {
	s.mu.Lock()
	e, ok := s.entries[id]
	s.mu.Unlock()
	if !ok {
		return nil, 0, errors.New("capture is not retained")
	}
	if e.capture != nil {
		c := e.capture
		c.mu.Lock()
		extents := append([]artifactExtent{}, c.extents[artifactID]...)
		c.mu.Unlock()
		return extents, 0, nil
	}
	payload, err := segmentlog.ReadAt(s.metaPath(), e.record)
	if err != nil {
		return nil, 0, err
	}
	var rec metaRecord
	if err := json.Unmarshal(payload, &rec); err != nil || rec.Trace == nil {
		return nil, 0, errors.New("invalid inspection metadata")
	}
	return append([]artifactExtent{}, rec.Extents[artifactID]...), 0, nil
}
