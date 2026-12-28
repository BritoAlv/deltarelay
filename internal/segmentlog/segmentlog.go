package segmentlog

import (
	"crypto/sha256"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
)

const (
	headerBytes   = 4
	digestBytes   = sha256.Size
	frameOverhead = headerBytes + digestBytes
	segmentSuffix = ".log"
	maxFrameBytes = 64 << 20
)

var (
	ErrCorrupt       = errors.New("corrupt segment log")
	ErrFrameTooLarge = errors.New("segment log frame exceeds limit")
)

type Position struct {
	Segment uint64 `json:"segment"`
	Offset  int64  `json:"offset"`
	Length  int64  `json:"length"`
}

func segmentName(segment uint64) string {
	return fmt.Sprintf("%020d%s", segment, segmentSuffix)
}

func parseSegmentName(name string) (uint64, bool) {
	if !strings.HasSuffix(name, segmentSuffix) {
		return 0, false
	}
	base := strings.TrimSuffix(name, segmentSuffix)
	if len(base) != 20 {
		return 0, false
	}
	for _, c := range base {
		if c < '0' || c > '9' {
			return 0, false
		}
	}
	value, err := strconv.ParseUint(base, 10, 64)
	if err != nil {
		return 0, false
	}
	return value, true
}

func ensurePrivateDir(dir string) error {
	info, err := os.Lstat(dir)
	if errors.Is(err, os.ErrNotExist) {
		if err := os.MkdirAll(dir, 0700); err != nil {
			return err
		}
		info, err = os.Lstat(dir)
	}
	if err != nil {
		return err
	}
	if !info.IsDir() || info.Mode()&os.ModeSymlink != 0 || info.Mode().Perm()&0077 != 0 {
		return errors.New("segment log directory must be a private, non-symlink directory")
	}
	return nil
}

func openPrivateSegment(path string) (*os.File, error) {
	f, err := os.OpenFile(path, os.O_RDWR|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		_ = f.Close()
		return nil, errors.New("unsafe segment file")
	}
	return f, nil
}

func segments(dir string) ([]uint64, error) {
	entries, err := os.ReadDir(dir)
	if errors.Is(err, os.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	var result []uint64
	for _, entry := range entries {
		if entry.IsDir() || entry.Type()&os.ModeSymlink != 0 {
			return nil, fmt.Errorf("unexpected entry in segment directory: %s", entry.Name())
		}
		info, err := entry.Info()
		if err != nil {
			return nil, err
		}
		if !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
			return nil, fmt.Errorf("unsafe segment file: %s", entry.Name())
		}
		segment, ok := parseSegmentName(entry.Name())
		if !ok {
			return nil, fmt.Errorf("unexpected segment file: %s", entry.Name())
		}
		result = append(result, segment)
	}
	sort.Slice(result, func(i, j int) bool { return result[i] < result[j] })
	for i := 1; i < len(result); i++ {
		if result[i] == result[i-1] {
			return nil, errors.New("duplicate segment file")
		}
	}
	return result, nil
}

func readFrame(r io.ReaderAt, offset, fileSize int64, allowTorn bool) ([]byte, int64, bool, error) {
	if offset < 0 || offset > fileSize {
		return nil, 0, false, ErrCorrupt
	}
	if offset == fileSize {
		return nil, 0, false, io.EOF
	}
	if fileSize-offset < headerBytes {
		return nil, 0, allowTorn, io.ErrUnexpectedEOF
	}
	var header [headerBytes]byte
	if _, err := r.ReadAt(header[:], offset); err != nil {
		return nil, 0, allowTorn, err
	}
	length := binary.BigEndian.Uint32(header[:])
	if length > maxFrameBytes {
		return nil, 0, false, ErrFrameTooLarge
	}
	total := int64(headerBytes) + int64(length) + digestBytes
	if offset+total > fileSize {
		return nil, 0, allowTorn, io.ErrUnexpectedEOF
	}
	buffer := make([]byte, total-headerBytes)
	if _, err := r.ReadAt(buffer, offset+headerBytes); err != nil {
		return nil, 0, false, err
	}
	payload := buffer[:length]
	digest := sha256.Sum256(payload)
	var expected [digestBytes]byte
	copy(expected[:], buffer[length:])
	if digest != expected {
		return nil, 0, allowTorn && offset+total == fileSize, ErrCorrupt
	}
	return payload, total, false, nil
}

func scanSegment(path string, allowTorn bool, visit func(int64, []byte) error) (int64, int64, error) {
	f, err := openPrivateSegment(path)
	if err != nil {
		return 0, 0, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return 0, 0, err
	}
	size := info.Size()
	var offset int64
	for offset < size {
		payload, total, torn, err := readFrame(f, offset, size, allowTorn)
		if err != nil {
			if errors.Is(err, io.EOF) && offset == size {
				break
			}
			if torn && allowTorn {
				break
			}
			if errors.Is(err, ErrCorrupt) || errors.Is(err, ErrFrameTooLarge) {
				return offset, size, fmt.Errorf("%w at offset %d", ErrCorrupt, offset)
			}
			return offset, size, err
		}
		if visit != nil {
			if err := visit(offset, payload); err != nil {
				return offset, size, err
			}
		}
		offset += total
	}
	return offset, size, nil
}

func Scan(dir string, visit func(Position, []byte) error) error {
	if _, err := os.Lstat(dir); errors.Is(err, os.ErrNotExist) {
		return nil
	} else if err != nil {
		return err
	}
	if err := ensurePrivateDir(dir); err != nil {
		return err
	}
	list, err := segments(dir)
	if err != nil {
		return err
	}
	for index, segment := range list {
		path := filepath.Join(dir, segmentName(segment))
		last := index == len(list)-1
		_, _, err := scanSegment(path, last, func(offset int64, payload []byte) error {
			return visit(Position{Segment: segment, Offset: offset, Length: int64(len(payload))}, payload)
		})
		if err != nil {
			return err
		}
	}
	return nil
}

type Writer struct {
	dir          string
	segmentBytes int64
	segment      uint64
	offset       int64
	file         *os.File
}

func OpenWriter(dir string, segmentBytes int64) (*Writer, error) {
	if segmentBytes < frameOverhead+1 {
		return nil, errors.New("segment size must be positive")
	}
	if err := ensurePrivateDir(dir); err != nil {
		return nil, err
	}
	list, err := segments(dir)
	if err != nil {
		return nil, err
	}
	if len(list) == 0 {
		active, err := os.OpenFile(filepath.Join(dir, segmentName(0)), os.O_RDWR|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0600)
		if err != nil {
			return nil, err
		}
		if err := fsyncDir(dir); err != nil {
			_ = active.Close()
			return nil, err
		}
		return &Writer{dir: dir, segmentBytes: segmentBytes, segment: 0, file: active}, nil
	}
	for index, segment := range list {
		last := index == len(list)-1
		path := filepath.Join(dir, segmentName(segment))
		valid, size, err := scanSegment(path, last, nil)
		if err != nil {
			return nil, err
		}
		if !last {
			if valid != size {
				return nil, ErrCorrupt
			}
			continue
		}
		if valid < size {
			truncate, err := openPrivateSegment(path)
			if err != nil {
				return nil, err
			}
			if err := truncate.Truncate(valid); err != nil {
				_ = truncate.Close()
				return nil, err
			}
			if err := truncate.Sync(); err != nil {
				_ = truncate.Close()
				return nil, err
			}
			_ = truncate.Close()
		}
		active, err := openPrivateSegment(path)
		if err != nil {
			return nil, err
		}
		if _, err := active.Seek(valid, io.SeekStart); err != nil {
			_ = active.Close()
			return nil, err
		}
		return &Writer{dir: dir, segmentBytes: segmentBytes, segment: segment, offset: valid, file: active}, nil
	}
	return nil, errors.New("segment list changed concurrently")
}

func OpenAtEnd(dir string, segmentBytes int64, segment uint64, offset int64) (*Writer, error) {
	if segmentBytes < frameOverhead+1 || offset < 0 {
		return nil, errors.New("invalid segment position")
	}
	if err := ensurePrivateDir(dir); err != nil {
		return nil, err
	}
	list, err := segments(dir)
	if err != nil {
		return nil, err
	}
	for _, existing := range list {
		path := filepath.Join(dir, segmentName(existing))
		if existing < segment {
			continue
		}
		if existing > segment {
			if err := os.Remove(path); err != nil {
				return nil, err
			}
			continue
		}
		file, err := openPrivateSegment(path)
		if err != nil {
			return nil, err
		}
		info, err := file.Stat()
		if err != nil {
			_ = file.Close()
			return nil, err
		}
		if info.Size() < offset {
			_ = file.Close()
			return nil, errors.New("segment is shorter than committed offset")
		}
		if info.Size() > offset {
			if err := file.Truncate(offset); err != nil {
				_ = file.Close()
				return nil, err
			}
			if err := file.Sync(); err != nil {
				_ = file.Close()
				return nil, err
			}
		}
		if _, err := file.Seek(offset, io.SeekStart); err != nil {
			_ = file.Close()
			return nil, err
		}
		return &Writer{dir: dir, segmentBytes: segmentBytes, segment: segment, offset: offset, file: file}, nil
	}
	if offset != 0 {
		return nil, errors.New("committed segment file is missing")
	}
	path := filepath.Join(dir, segmentName(segment))
	file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	if err := fsyncDir(dir); err != nil {
		_ = file.Close()
		return nil, err
	}
	return &Writer{dir: dir, segmentBytes: segmentBytes, segment: segment, offset: 0, file: file}, nil
}

func FrameEnd(position Position) int64 {
	return position.Offset + headerBytes + position.Length + digestBytes
}

func (w *Writer) Append(payload []byte) (Position, error) {
	if w == nil || w.file == nil {
		return Position{}, errors.New("segment writer is closed")
	}
	if len(payload) > maxFrameBytes {
		return Position{}, ErrFrameTooLarge
	}
	frameSize := int64(frameOverhead + len(payload))
	if w.offset > 0 && w.offset+frameSize > w.segmentBytes {
		if err := w.file.Sync(); err != nil {
			return Position{}, err
		}
		if err := w.file.Close(); err != nil {
			w.file = nil
			return Position{}, err
		}
		nextSegment := w.segment + 1
		path := filepath.Join(w.dir, segmentName(nextSegment))
		next, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|os.O_EXCL|syscall.O_NOFOLLOW, 0600)
		if err != nil {
			w.file = nil
			return Position{}, err
		}
		if err := fsyncDir(w.dir); err != nil {
			_ = next.Close()
			w.file = nil
			return Position{}, err
		}
		w.segment = nextSegment
		w.offset = 0
		w.file = next
	}
	start := w.offset
	frame := make([]byte, frameSize)
	binary.BigEndian.PutUint32(frame[:headerBytes], uint32(len(payload)))
	copy(frame[headerBytes:headerBytes+len(payload)], payload)
	digest := sha256.Sum256(payload)
	copy(frame[headerBytes+len(payload):], digest[:])
	written, err := w.file.Write(frame)
	if err == nil && written != len(frame) {
		err = io.ErrShortWrite
	}
	if err != nil {
		_ = w.file.Truncate(start)
		_, _ = w.file.Seek(start, io.SeekStart)
		return Position{}, err
	}
	w.offset += frameSize
	return Position{Segment: w.segment, Offset: start, Length: int64(len(payload))}, nil
}

func (w *Writer) Sync() error {
	if w == nil || w.file == nil {
		return errors.New("segment writer is not open")
	}
	return w.file.Sync()
}

func (w *Writer) Close() error {
	if w == nil || w.file == nil {
		return nil
	}
	err := w.file.Sync()
	closeErr := w.file.Close()
	w.file = nil
	if err != nil {
		return err
	}
	return closeErr
}

func ReadAt(dir string, position Position) ([]byte, error) {
	if position.Offset < 0 || position.Length < 0 || position.Length > maxFrameBytes {
		return nil, ErrCorrupt
	}
	path := filepath.Join(dir, segmentName(position.Segment))
	f, err := openPrivateSegment(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, err
	}
	payload, _, torn, err := readFrame(f, position.Offset, info.Size(), false)
	if err != nil {
		if torn {
			return nil, io.ErrUnexpectedEOF
		}
		return nil, err
	}
	if int64(len(payload)) != position.Length {
		return nil, ErrCorrupt
	}
	return payload, nil
}

func fsyncDir(path string) error {
	f, err := os.Open(path)
	if err != nil {
		return err
	}
	err = f.Sync()
	closeErr := f.Close()
	if err != nil {
		return err
	}
	return closeErr
}
