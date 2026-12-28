package segmentlog

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"testing"
)

func TestAppendScanRotateAndReadAt(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "segments")
	writer, err := OpenWriter(dir, 200)
	if err != nil {
		t.Fatal(err)
	}
	var payloads [][]byte
	var positions []Position
	for i := 0; i < 8; i++ {
		payload := bytes.Repeat([]byte{byte('a' + i)}, 100)
		position, err := writer.Append(payload)
		if err != nil {
			t.Fatal(err)
		}
		payloads = append(payloads, payload)
		positions = append(positions, position)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	if positions[0].Segment == positions[len(positions)-1].Segment {
		t.Fatal("writer did not rotate segments")
	}
	var scanned [][]byte
	if err := Scan(dir, func(position Position, payload []byte) error {
		scanned = append(scanned, append([]byte{}, payload...))
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if len(scanned) != len(payloads) {
		t.Fatalf("scanned %d of %d records", len(scanned), len(payloads))
	}
	for i := range payloads {
		if !bytes.Equal(scanned[i], payloads[i]) {
			t.Fatalf("record %d changed during scan", i)
		}
		data, err := ReadAt(dir, positions[i])
		if err != nil || !bytes.Equal(data, payloads[i]) {
			t.Fatalf("ReadAt %d failed: %v", i, err)
		}
	}
	entries, _ := os.ReadDir(dir)
	if len(entries) < 2 {
		t.Fatal("expected rotated segment files")
	}
}

func TestTornTailIsIgnoredAndTruncatedByWriter(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "segments")
	writer, err := OpenWriter(dir, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	first := []byte("first record")
	if _, err := writer.Append(first); err != nil {
		t.Fatal(err)
	}
	if err := writer.Sync(); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	entries, _ := os.ReadDir(dir)
	path := filepath.Join(dir, entries[0].Name())
	f, err := os.OpenFile(path, os.O_WRONLY|os.O_APPEND, 0)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.Write([]byte{0, 0, 0, 50, '{', '"'}); err != nil {
		t.Fatal(err)
	}
	_ = f.Close()
	var scanned [][]byte
	if err := Scan(dir, func(_ Position, payload []byte) error {
		scanned = append(scanned, append([]byte{}, payload...))
		return nil
	}); err != nil {
		t.Fatalf("torn tail failed scan: %v", err)
	}
	if len(scanned) != 1 || !bytes.Equal(scanned[0], first) {
		t.Fatalf("torn tail changed valid records: %q", scanned)
	}
	resumed, err := OpenWriter(dir, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	second := []byte("second record")
	if _, err := resumed.Append(second); err != nil {
		t.Fatal(err)
	}
	if err := resumed.Close(); err != nil {
		t.Fatal(err)
	}
	scanned = nil
	if err := Scan(dir, func(_ Position, payload []byte) error {
		scanned = append(scanned, append([]byte{}, payload...))
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if len(scanned) != 2 || !bytes.Equal(scanned[0], first) || !bytes.Equal(scanned[1], second) {
		t.Fatalf("resumed records invalid: %q", scanned)
	}
}

func TestCorruptionInCompletedSegmentFailsClosed(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "segments")
	writer, err := OpenWriter(dir, 120)
	if err != nil {
		t.Fatal(err)
	}
	for i := 0; i < 4; i++ {
		if _, err := writer.Append(bytes.Repeat([]byte("payload"), 5)); err != nil {
			t.Fatal(err)
		}
	}
	_ = writer.Close()
	entries, _ := os.ReadDir(dir)
	path := filepath.Join(dir, entries[0].Name())
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	data[len(data)-10] ^= 0xff
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatal(err)
	}
	if err := Scan(dir, func(Position, []byte) error { return nil }); !errors.Is(err, ErrCorrupt) {
		t.Fatalf("corrupt completed segment was accepted: %v", err)
	}
}

func TestOpenAtEndTruncatesUncommittedTailAndRejectsMissingSegment(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "segments")
	writer, err := OpenWriter(dir, 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	position, err := writer.Append([]byte("committed"))
	if err != nil {
		t.Fatal(err)
	}
	if err := writer.Sync(); err != nil {
		t.Fatal(err)
	}
	if err := writer.Close(); err != nil {
		t.Fatal(err)
	}
	entries, _ := os.ReadDir(dir)
	path := filepath.Join(dir, entries[0].Name())
	f, _ := os.OpenFile(path, os.O_WRONLY|os.O_APPEND, 0)
	_, _ = f.Write([]byte("uncommitted trailing bytes"))
	_ = f.Close()
	end := FrameEnd(position)
	resumed, err := OpenAtEnd(dir, 1<<20, position.Segment, end)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := resumed.Append([]byte("next")); err != nil {
		t.Fatal(err)
	}
	_ = resumed.Close()
	info, _ := os.Stat(path)
	if info.Size() != end+int64(frameOverhead)+int64(len("next")) {
		t.Fatalf("uncommitted tail was not truncated: %d", info.Size())
	}
	if _, err := OpenAtEnd(dir, 1<<20, 9, 100); err == nil {
		t.Fatal("missing committed segment was accepted")
	}
}
