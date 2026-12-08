// Package remote implements the on-host half of SSH relay deployment: the
// one-time installer and the recovery helper that keeps an existing store
// running. It intentionally shares no state with local client stores.
package remote

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/user"
	"path/filepath"
	"strings"
	"syscall"

	"deltarelay/internal/fsx"
)

const maxPrivateRead = 64 << 20

// RecoveryError reports a deployment, identity, or protocol problem. The
// recover command prints its message as JSON and exits 73.
type RecoveryError struct {
	Message string
}

func (e *RecoveryError) Error() string { return e.Message }

// LinkError reports a transient listener/link failure. The recover command
// prints it as JSON and exits 74 so callers can retry without treating the
// store as broken.
type LinkError struct {
	Message string
}

func (e *LinkError) Error() string { return e.Message }

// ExitCode maps an error to the recovery command's documented exit status.
func ExitCode(err error) int {
	var link *LinkError
	if errors.As(err, &link) {
		return 74
	}
	return 73
}

func recoveryError(format string, args ...any) error {
	return &RecoveryError{Message: fmt.Sprintf(format, args...)}
}

func linkError(message string) error {
	return &LinkError{Message: message}
}

var errPrivateFile = errors.New("expected an owned private regular file")

func ownedByCurrentUser(info os.FileInfo) bool {
	stat, ok := info.Sys().(*syscall.Stat_t)
	return ok && int(stat.Uid) == os.Getuid()
}

// privateDirectory requires an existing real directory owned by the current
// user with no group or other permissions. Symlinks fail the directory test
// because Lstat reports the link itself.
func privateDirectory(path, message string) error {
	info, err := os.Lstat(path)
	if err != nil {
		return err
	}
	if !info.IsDir() || !ownedByCurrentUser(info) || info.Mode().Perm()&0o077 != 0 {
		return errors.New(message)
	}
	return nil
}

// readPrivateFile opens path without following a final symlink, verifies that
// it is a small regular file owned by this user with private permissions, and
// reads at most limit bytes.
func readPrivateFile(path string, limit int64) ([]byte, error) {
	file, err := os.OpenFile(path, os.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
	if err != nil {
		return nil, err
	}
	defer file.Close()
	info, err := file.Stat()
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() || !ownedByCurrentUser(info) || info.Mode().Perm()&0o077 != 0 || info.Size() > limit {
		return nil, errPrivateFile
	}
	data, err := io.ReadAll(io.LimitReader(file, limit+1))
	if err != nil {
		return nil, err
	}
	if int64(len(data)) > limit {
		return nil, errPrivateFile
	}
	return data, nil
}

// privateText matches the recovery helper's small private text-file profile.
func privateText(path string) (string, error) {
	data, err := readPrivateFile(path, 4096)
	if err != nil {
		if errors.Is(err, errPrivateFile) {
			return "", recoveryError("Expected a small private regular file: %s", path)
		}
		return "", err
	}
	return strings.TrimSpace(string(data)), nil
}

// publishFile writes data to path only when path is absent, or verifies that
// an existing private file has exactly the same content. The temporary file is
// fsynced, given its final mode, hard-linked into place, and the directory is
// fsynced. Nothing is ever replaced.
func publishFile(path string, data []byte, mode os.FileMode) error {
	if _, err := os.Lstat(path); err == nil {
		existing, readErr := readPrivateFile(path, maxPrivateRead)
		if readErr != nil {
			return readErr
		}
		if !bytes.Equal(existing, data) {
			return errors.New("Existing deployment file differs; nothing was replaced")
		}
		return nil
	} else if !errors.Is(err, os.ErrNotExist) {
		return err
	}
	if err := publishExclusive(path, data, mode); err != nil {
		if errors.Is(err, os.ErrExist) {
			// A concurrent publisher won the link race. Verify its content
			// rather than replacing it.
			existing, readErr := readPrivateFile(path, maxPrivateRead)
			if readErr != nil {
				return readErr
			}
			if !bytes.Equal(existing, data) {
				return errors.New("Existing deployment file differs; nothing was replaced")
			}
			return nil
		}
		return err
	}
	return nil
}

func publishExclusive(path string, data []byte, mode os.FileMode) error {
	directory := filepath.Dir(path)
	file, err := os.CreateTemp(directory, ".pending-*")
	if err != nil {
		return err
	}
	temporary := file.Name()
	defer os.Remove(temporary)
	defer file.Close()
	if _, err := file.Write(data); err != nil {
		return err
	}
	if err := file.Sync(); err != nil {
		return err
	}
	if err := file.Close(); err != nil {
		return err
	}
	if err := os.Chmod(temporary, mode); err != nil {
		return err
	}
	if err := os.Link(temporary, path); err != nil {
		return err
	}
	return syncDirectory(directory)
}

func syncDirectory(path string) error {
	dir, err := os.OpenFile(path, os.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
	if err != nil {
		return err
	}
	err = dir.Sync()
	closeErr := dir.Close()
	if err != nil {
		return err
	}
	return closeErr
}

// privateLock opens a private lock file without following a symlink, creating
// it when needed, and takes an exclusive non-blocking flock. Closing the
// returned file releases it.
func privateLock(path string) (*os.File, error) {
	return privateLockFlags(path, os.O_CREATE)
}

// privateLockExisting requires an already-created lock file. The relay's
// store lock is created by the installer, so recovery never initializes one.
func privateLockExisting(path string) (*os.File, error) {
	return privateLockFlags(path, 0)
}

func privateLockFlags(path string, create int) (*os.File, error) {
	file, err := os.OpenFile(path, os.O_RDWR|create|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return nil, err
	}
	if err := syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB); err != nil {
		file.Close()
		return nil, err
	}
	return file, nil
}

// createPrivateFile creates an empty lock file when needed. Existing files are
// opened without following symlinks and never replaced.
func createPrivateFile(path string) error {
	file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE|syscall.O_NOFOLLOW, 0600)
	if err != nil {
		return err
	}
	return file.Close()
}

// writePID atomically replaces the PID file with a newline-terminated value.
func writePID(path string, pid int) error {
	if err := fsx.Replace(path, func(file *os.File) error {
		_, err := fmt.Fprintf(file, "%d\n", pid)
		return err
	}); err != nil {
		return err
	}
	return fsx.SyncDir(filepath.Dir(path))
}

// expandUser mirrors pathlib's expanduser for the forms accepted by the
// deploy tooling: "~", "~/path", and "~user/path".
func expandUser(path string) (string, error) {
	if path != "~" && !strings.HasPrefix(path, "~") {
		return path, nil
	}
	if path == "~" || strings.HasPrefix(path, "~/") {
		home, err := os.UserHomeDir()
		if err != nil || home == "" {
			return "", errors.New("could not resolve the home directory")
		}
		if path == "~" {
			return home, nil
		}
		return filepath.Join(home, path[2:]), nil
	}
	name, rest := path[1:], ""
	if index := strings.IndexByte(name, '/'); index >= 0 {
		name, rest = name[:index], name[index+1:]
	}
	account, err := user.Lookup(name)
	if err != nil || account.HomeDir == "" {
		return "", fmt.Errorf("could not resolve home directory for %q", name)
	}
	return filepath.Join(account.HomeDir, rest), nil
}

// absoluteUserPath expands a leading tilde and makes the path absolute without
// resolving symlinks, matching the installer's destination checks.
func absoluteUserPath(path string) (string, error) {
	expanded, err := expandUser(path)
	if err != nil {
		return "", err
	}
	return filepath.Abs(expanded)
}

// rejectSymlinkedComponents refuses any symlink component from / down to the
// final path. Missing components are allowed: they are about to be created.
func rejectSymlinkedComponents(path string) error {
	clean := filepath.Clean(path)
	component := string(filepath.Separator)
	for _, name := range strings.Split(strings.TrimPrefix(clean, string(filepath.Separator)), string(filepath.Separator)) {
		if name == "" {
			continue
		}
		component = filepath.Join(component, name)
		info, err := os.Lstat(component)
		if err == nil && info.Mode()&os.ModeSymlink != 0 {
			return errors.New("Symlinked deployment paths are not accepted")
		}
	}
	return nil
}

// resolveExistingRoot expands a remote path and resolves symlinks, matching
// Path.resolve(strict=True) in the recovery reference. Recovery never
// redeploys, so the root must already exist.
func resolveExistingRoot(path string) (string, error) {
	absolute, err := absoluteUserPath(path)
	if err != nil {
		return "", err
	}
	return filepath.EvalSymlinks(absolute)
}

func decodeJSONString(data []byte) (string, error) {
	var value string
	if err := json.Unmarshal(data, &value); err != nil {
		return "", err
	}
	return value, nil
}
