package inspection

import (
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"deltarelay/internal/protocol"
)

var errUncommittedCapture = errors.New("uncommitted inspection capture")

func privateFile(path string, max int64) (*os.File, error) {
	f, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 || info.Size() > max {
		_ = f.Close()
		return nil, errors.New("unsafe inspection file")
	}
	return f, nil
}

func loadLegacyCapture(root, id string, config Config) (Trace, int64, int64, error) {
	dir := filepath.Join(root, id)
	info, err := os.Lstat(dir)
	if err != nil || !info.IsDir() || info.Mode().Perm()&0077 != 0 {
		return Trace{}, 0, 0, errors.New("unsafe inspection directory")
	}
	metadataLimit := int64(maxMetadataBytes)
	if config.MaxCaptureBytes <= 0 {
		metadataLimit = unlimited
	} else if config.MaxCaptureBytes > metadataLimit {
		metadataLimit = config.MaxCaptureBytes
	}
	f, err := privateFile(filepath.Join(dir, "capture.json"), metadataLimit)
	if errors.Is(err, os.ErrNotExist) {
		files, readErr := os.ReadDir(dir)
		if readErr != nil {
			return Trace{}, 0, 0, readErr
		}
		for _, file := range files {
			if !strings.HasPrefix(file.Name(), ".pending-") {
				return Trace{}, 0, 0, errors.New("capture directory has no metadata")
			}
		}
		for _, file := range files {
			if err := os.Remove(filepath.Join(dir, file.Name())); err != nil {
				return Trace{}, 0, 0, err
			}
		}
		if err := os.Remove(dir); err != nil {
			return Trace{}, 0, 0, err
		}
		return Trace{}, 0, 0, errUncommittedCapture
	}
	if err != nil {
		return Trace{}, 0, 0, err
	}
	var t Trace
	d := json.NewDecoder(io.LimitReader(f, metadataLimit))
	err = d.Decode(&t)
	var extra any
	trailing := d.Decode(&extra)
	_ = f.Close()
	if err != nil || trailing != io.EOF || t.Version != 1 || t.ID != id || t.Body.ID != "body" || t.StartedAt.IsZero() || len(t.Chunks) > 65536 || len(t.Attempts) > maxEvents || len(t.Inventories) > maxEvents {
		return Trace{}, 0, 0, errors.New("invalid inspection metadata")
	}
	if err := validateTrace(t); err != nil {
		return Trace{}, 0, 0, err
	}
	allowed := map[string]bool{"capture.json": true, "body.bin": true}
	for index, a := range t.Attempts {
		if a.Index != index || a.Payload != nil && a.Payload.ID != attemptArtifact(index) ||
			a.DecodedBytes < 0 || a.PreparedBytes < 0 || a.ConsumedBytes < 0 || a.ConsumedBytes > a.PreparedBytes || a.Status < 0 || a.Status > 599 {
			return Trace{}, 0, 0, errors.New("invalid inspection attempt")
		}
		if a.Payload != nil {
			allowed[a.Payload.ID+".bin"] = true
		}
	}
	files, err := os.ReadDir(dir)
	if err != nil {
		return Trace{}, 0, 0, err
	}
	var size, metadataBytes int64
	sizes := map[string]int64{}
	for _, file := range files {
		pending := strings.HasPrefix(file.Name(), ".pending-")
		orphan := strings.HasPrefix(file.Name(), "attempt-") && strings.HasSuffix(file.Name(), ".bin") && decimal(strings.TrimSuffix(strings.TrimPrefix(file.Name(), "attempt-"), ".bin"), maxEvents-1)
		if !allowed[file.Name()] && !pending && !orphan {
			return Trace{}, 0, 0, errors.New("unexpected file in inspection capture")
		}
		f, err := privateFile(filepath.Join(dir, file.Name()), 1<<30)
		if err != nil {
			return Trace{}, 0, 0, err
		}
		i, err := f.Stat()
		_ = f.Close()
		if err != nil {
			return Trace{}, 0, 0, err
		}
		if pending {
			if err := os.Remove(filepath.Join(dir, file.Name())); err != nil {
				return Trace{}, 0, 0, err
			}
			continue
		}
		size += i.Size()
		sizes[file.Name()] = i.Size()
		if file.Name() == "capture.json" {
			metadataBytes = i.Size()
		}
	}
	short := func(a *Artifact) bool {
		if a == nil || a.CapturedBytes == 0 {
			return false
		}
		actual, ok := sizes[a.ID+".bin"]
		if ok && actual >= a.CapturedBytes {
			return false
		}
		if ok {
			a.CapturedBytes = actual
		} else {
			a.CapturedBytes = 0
		}
		a.Truncated, a.WriteError = true, true
		t.StorageError = true
		return true
	}
	short(&t.Body)
	for i := range t.Attempts {
		short(t.Attempts[i].Payload)
	}
	if t.State == "running" {
		now := time.Now().UTC()
		t.State, t.FinishedAt = "interrupted", &now
		for i := range t.Attempts {
			if t.Attempts[i].FinishedAt == nil {
				t.Attempts[i].Outcome = "interrupted"
			}
		}
	}
	return t, size, metadataBytes, nil
}

func validArtifact(a Artifact) bool {
	if a.SourceBytes < 0 || a.CapturedBytes < 0 || a.CapturedBytes > a.SourceBytes {
		return false
	}
	if a.Representation != "captured" && a.Representation != "redacted" {
		return false
	}
	if a.Encoding != "identity" && a.Encoding != "gzip" {
		return false
	}
	return a.SHA256 == "" || len(a.SHA256) == 64 && protocol.ValidHash(a.SHA256)
}

func validProtocolChunk(c protocol.Chunk) bool {
	return protocol.ValidHash(c.Hash) && c.Size > 0 && c.Size <= protocol.MaxChunkSize
}

func validateTrace(t Trace) error {
	if t.State != "running" && t.State != "completed" && t.State != "failed" && t.State != "cancelled" && t.State != "interrupted" {
		return errors.New("invalid inspection state")
	}
	if (t.State == "running") != (t.FinishedAt == nil) {
		return errors.New("inspection state and finish time disagree")
	}
	if !validArtifact(t.Body) || t.Body.Representation != "captured" || t.Body.Encoding != "identity" || t.Body.Complete && t.Body.SHA256 == "" {
		return errors.New("invalid inspection body artifact")
	}
	var offset int64
	for index, c := range t.Chunks {
		if c.Index != index || c.Offset != offset || !validProtocolChunk(protocol.Chunk{Hash: c.Hash, Size: c.Size}) {
			return errors.New("invalid inspection chunk range")
		}
		offset += c.Size
	}
	for index, inv := range t.Inventories {
		if inv.Index != index || (inv.Kind != "initial" && inv.Kind != "recovery") || inv.ObservedAt.IsZero() || len(inv.StateID) > 128 {
			return errors.New("invalid inspection inventory")
		}
		for _, c := range append(append([]protocol.Chunk{}, inv.Scope...), inv.Missing...) {
			if !validProtocolChunk(c) {
				return errors.New("invalid inspection inventory chunk")
			}
		}
	}
	for index, a := range t.Attempts {
		if a.Index != index || a.StartedAt.IsZero() || a.DecodedBytes < 0 || a.PreparedBytes < 0 || a.ConsumedBytes < 0 || a.ConsumedBytes > a.PreparedBytes || a.Status < 0 || a.Status > 599 || len(a.Path) > 512 {
			return errors.New("invalid inspection attempt")
		}
		if a.Payload != nil && (!validArtifact(*a.Payload) || a.Payload.ID != attemptArtifact(index)) {
			return errors.New("invalid inspection attempt payload")
		}
		for _, c := range a.Chunks {
			if !validProtocolChunk(c) {
				return errors.New("invalid inspection attempt chunk")
			}
		}
	}
	return nil
}
