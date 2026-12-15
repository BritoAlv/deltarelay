package remote

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	// DefaultRecoverPort is the documented fixed loopback relay port.
	DefaultRecoverPort = 18787
	startupReady       = 120 * time.Second
	startupProbe       = time.Second
	healthTimeout      = 5 * time.Second
	restartGrace       = 12 * time.Second
)

// EnsureResult is the recovery command's JSON success value. Port is present
// only for auto-port deployments.
type EnsureResult struct {
	Started       bool   `json:"started"`
	StateID       string `json:"state_id"`
	DataDirectory string `json:"data_directory"`
	Port          int    `json:"port,omitempty"`
}

// RecoverOptions describes one recovery operation against an existing store.
type RecoverOptions struct {
	Root            string
	ExpectedStateID string
	Port            int
	AutoPort        bool
	Restart         bool
}

type ensureRelayFunc func(ctx context.Context, root, expected string, port int, autoPort bool) (EnsureResult, error)

type listenerRecord struct {
	Port int `json:"port"`
	PID  int `json:"pid"`
}

type healthInfo struct {
	Version       int    `json:"version"`
	StateID       string `json:"state_id"`
	Forwarding    bool   `json:"forwarding"`
	MaxCacheBytes int64  `json:"max_cache_bytes"`
}

// Recover resolves the remote root, takes the non-blocking recovery lock, and
// performs either an idempotent ensure or an explicit restart. It never
// creates a store.
func Recover(ctx context.Context, opts RecoverOptions) (EnsureResult, error) {
	root, err := resolveExistingRoot(opts.Root)
	if err != nil {
		return EnsureResult{}, err
	}
	lock, err := privateLock(filepath.Join(root, ".recovery.lock"))
	if err != nil {
		return EnsureResult{}, fmt.Errorf("remote recovery lock: %w", err)
	}
	defer lock.Close()
	if opts.AutoPort {
		data, err := savedStore(root, opts.ExpectedStateID, true)
		if err != nil {
			return EnsureResult{}, err
		}
		record, err := listenerRecordFor(data)
		if err != nil {
			return EnsureResult{}, err
		}
		if record == nil || record.Port != opts.Port {
			return EnsureResult{}, recoveryError("Assigned relay port missing or changed; no listener was replaced")
		}
	}
	if opts.Restart {
		return restartRelay(ctx, root, opts.ExpectedStateID, opts.Port, opts.AutoPort)
	}
	return Ensure(ctx, root, opts.ExpectedStateID, opts.Port, opts.AutoPort)
}

// Ensure starts the relay if it is not already healthy and waits for readiness.
// An existing healthy relay is reported with Started false.
func Ensure(ctx context.Context, root, expected string, port int, autoPort bool) (EnsureResult, error) {
	if !identityPattern.MatchString(expected) {
		return EnsureResult{}, recoveryError("Invalid pinned relay identity")
	}
	info, err := os.Stat(root)
	if err != nil || !info.IsDir() {
		return EnsureResult{}, recoveryError("Remote deployment is missing; recovery does not redeploy it")
	}
	data, err := savedStore(root, expected, autoPort)
	if err != nil {
		return EnsureResult{}, err
	}
	token, err := privateText(filepath.Join(root, "relay.token"))
	if err != nil {
		return EnsureResult{}, err
	}
	if token == "" || strings.ContainsAny(token, "\r\n") {
		return EnsureResult{}, recoveryError("Invalid relay token file")
	}
	binary := relayBinary(root)
	expectedArgs := []string{binary, "serve"}
	var listener *listenerRecord
	if autoPort {
		expectedArgs = append(expectedArgs, "--data", data, "--auto-port")
		// Never send credentials to a caller-chosen port: another relay may own
		// it. The child reports the port it actually bound.
		listener, err = activeListener(data, expectedArgs)
		if err != nil {
			return EnsureResult{}, err
		}
	} else {
		healthy, probeErr := relayInfo(port, token, expected, healthTimeout)
		if probeErr != nil {
			return EnsureResult{}, probeErr
		}
		if healthy != nil {
			return EnsureResult{Started: false, StateID: expected, DataDirectory: data}, nil
		}
	}
	pid := 0
	if listener != nil {
		pid = listener.PID
	} else {
		pid = ownedPID(filepath.Join(root, "server.pid"), expectedArgs)
	}
	launch := pid == 0
	if launch {
		lock, lockErr := privateLockExisting(filepath.Join(data, ".server.lock"))
		switch {
		case lockErr == nil:
			// Release before the child takes the same lock.
			lock.Close()
		case errors.Is(lockErr, syscall.EWOULDBLOCK):
			if !autoPort {
				return EnsureResult{}, recoveryError("Existing store is owned by a live server; no duplicate launched")
			}
			// Wait for the live owner to publish its listener record.
			launch = false
		default:
			return EnsureResult{}, lockErr
		}
	}
	var child *exec.Cmd
	if launch {
		binaryInfo, err := os.Stat(binary)
		if err != nil || !binaryInfo.Mode().IsRegular() || binaryInfo.Mode().Perm()&0111 == 0 {
			return EnsureResult{}, recoveryError("Remote binary or allowlist is missing; no files were replaced")
		}
		upstreamsInfo, err := os.Stat(filepath.Join(root, "upstreams.json"))
		if err != nil || !upstreamsInfo.Mode().IsRegular() {
			return EnsureResult{}, recoveryError("Remote binary or allowlist is missing; no files were replaced")
		}
		command := []string{
			binary, "serve", "--listen", fmt.Sprintf("127.0.0.1:%d", port),
			"--data", data, "--token-file", filepath.Join(root, "relay.token"),
			"--upstreams", filepath.Join(root, "upstreams.json"),
			// Match serve's normal cache limit and journal capacity. Recovery
			// must not impose smaller limits or erase existing claims.
			"--max-cache-bytes", strconv.FormatInt(10<<30, 10), "--max-journal-records", "100000",
		}
		if autoPort {
			command = append(command, "--auto-port")
		}
		logFile, err := os.OpenFile(filepath.Join(root, "recovery-server.log"), os.O_WRONLY|os.O_APPEND|os.O_CREATE|syscall.O_NOFOLLOW, 0600)
		if err != nil {
			return EnsureResult{}, err
		}
		child = exec.Command(command[0], command[1:]...)
		child.Stdin = nil
		child.Stdout = logFile
		child.Stderr = logFile
		child.Dir = root
		child.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
		startErr := child.Start()
		closeErr := logFile.Close()
		if startErr != nil {
			return EnsureResult{}, startErr
		}
		if closeErr != nil {
			return EnsureResult{}, closeErr
		}
		if err := writePID(filepath.Join(root, "server.pid"), child.Process.Pid); err != nil {
			return EnsureResult{}, err
		}
	}
	var exited <-chan error
	if child != nil {
		wait := make(chan error, 1)
		exited = wait
		go func() { wait <- child.Wait() }()
	}
	// Startup includes a full integrity pass over persisted state before the
	// listener exists. Probe quickly but allow a cold store the full window.
	deadline := time.Now().Add(startupReady)
	boundPort := port
	for time.Now().Before(deadline) {
		if exited != nil {
			select {
			case <-exited:
				return EnsureResult{}, recoveryError("Remote relay exited; inspect the private recovery-server.log")
			default:
			}
		}
		if autoPort {
			listener, err = activeListener(data, expectedArgs)
			if err != nil {
				return EnsureResult{}, err
			}
			if listener != nil {
				boundPort = listener.Port
			} else {
				boundPort = 0
			}
		}
		var healthy *healthInfo
		if boundPort != 0 {
			healthy, err = relayInfo(boundPort, token, expected, startupProbe)
			if err != nil {
				var transient *LinkError
				if !errors.As(err, &transient) {
					return EnsureResult{}, err
				}
				healthy = nil
			}
		}
		if healthy != nil {
			result := EnsureResult{Started: child != nil, StateID: expected, DataDirectory: data}
			if autoPort {
				result.Port = boundPort
			}
			return result, nil
		}
		remaining := time.Until(deadline)
		if remaining <= 0 {
			break
		}
		if remaining > startupProbe {
			remaining = startupProbe
		}
		timer := time.NewTimer(remaining)
		select {
		case <-ctx.Done():
			timer.Stop()
			return EnsureResult{}, ctx.Err()
		case <-timer.C:
		}
	}
	return EnsureResult{}, linkError("Existing relay did not become ready; no process was killed")
}

// restartRelay validates identity and process ownership before signaling a
// confirmed relay, then ensures a replacement on the same store.
func restartRelay(ctx context.Context, root, expected string, port int, autoPort bool) (EnsureResult, error) {
	data, err := savedStore(root, expected, autoPort)
	if err != nil {
		return EnsureResult{}, err
	}
	binary := relayBinary(root)
	expectedArgs := []string{binary, "serve", "--data", data}
	var listener *listenerRecord
	if autoPort {
		listener, err = activeListener(data, append(append([]string{}, expectedArgs...), "--auto-port"))
		if err != nil {
			return EnsureResult{}, err
		}
		if listener == nil {
			return Ensure(ctx, root, expected, port, true)
		}
		port = listener.Port
	}
	token, err := privateText(filepath.Join(root, "relay.token"))
	if err != nil {
		return EnsureResult{}, err
	}
	// Validate authentication and identity before signaling any process.
	healthy, err := relayInfo(port, token, expected, healthTimeout)
	if err != nil {
		return EnsureResult{}, err
	}
	if healthy == nil {
		return Ensure(ctx, root, expected, port, autoPort)
	}
	pid := 0
	if listener != nil {
		pid = listener.PID
	} else {
		pid = ownedPID(filepath.Join(root, "server.pid"), expectedArgs)
	}
	if pid == 0 {
		return EnsureResult{}, recoveryError("Cannot verify the relay process owner; no process stopped")
	}
	birth, err := procStartTime(pid)
	if err != nil {
		return EnsureResult{}, recoveryError("Cannot verify the relay process owner; no process stopped")
	}
	if err := syscall.Kill(pid, syscall.SIGTERM); err != nil {
		return EnsureResult{}, err
	}
	deadline := time.Now().Add(restartGrace)
	stopped := false
	for time.Now().Before(deadline) {
		fields, statErr := procStatFields(pid)
		if statErr != nil {
			if errors.Is(statErr, os.ErrNotExist) {
				stopped = true
				break
			}
			return EnsureResult{}, statErr
		}
		if len(fields) <= 19 {
			return EnsureResult{}, recoveryError("Cannot verify the relay process owner; no process stopped")
		}
		if fields[19] != birth || fields[0] == "Z" {
			stopped = true
			break
		}
		time.Sleep(100 * time.Millisecond)
	}
	if !stopped {
		// An explicit restart may recover a confirmed hung relay. Recheck the
		// birth time so a recycled PID is never signaled.
		fields, statErr := procStatFields(pid)
		if statErr != nil && !errors.Is(statErr, os.ErrNotExist) {
			return EnsureResult{}, statErr
		}
		if statErr == nil && len(fields) > 19 && fields[19] == birth && fields[0] != "Z" {
			if err := syscall.Kill(pid, syscall.SIGKILL); err != nil && !errors.Is(err, syscall.ESRCH) {
				return EnsureResult{}, err
			}
			forced := false
			for attempt := 0; attempt < 30; attempt++ {
				fields, statErr = procStatFields(pid)
				if statErr != nil {
					if errors.Is(statErr, os.ErrNotExist) {
						forced = true
						break
					}
					return EnsureResult{}, statErr
				}
				if fields[19] != birth || fields[0] == "Z" {
					forced = true
					break
				}
				time.Sleep(100 * time.Millisecond)
			}
			if !forced {
				return EnsureResult{}, recoveryError("Relay did not stop after a verified forced kill")
			}
		}
	}
	return Ensure(ctx, root, expected, port, autoPort)
}

func relayBinary(root string) string {
	binary := filepath.Join(root, "deltarelay")
	if _, err := os.Stat(binary); err == nil {
		return binary
	}
	return filepath.Join(root, "deltarelay-linux-amd64")
}

func savedStore(root, expected string, autoPort bool) (string, error) {
	if autoPort {
		data := filepath.Join(root, "cache")
		mailbox := filepath.Join(data, "mailbox")
		for _, path := range []string{root, data, mailbox} {
			if err := privateDirectory(path, "Expected an owned private relay directory"); err != nil {
				if _, statErr := os.Lstat(path); statErr != nil {
					return "", statErr
				}
				return "", recoveryError("Expected an owned private relay directory")
			}
		}
		identity, err := privateText(filepath.Join(mailbox, "identity.json"))
		if err != nil {
			return "", err
		}
		found, err := decodeJSONString([]byte(identity))
		if err != nil {
			return "", recoveryError("Relay identity mismatch; no state was reset")
		}
		if found != expected {
			return "", recoveryError("Relay identity mismatch; no state was reset")
		}
		return data, nil
	}
	entries, err := os.ReadDir(root)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return "", recoveryError("Expected exactly one existing store matching the local relay identity; refusing to initialize or reset state")
		}
		return "", err
	}
	matches := make([]string, 0, 1)
	for _, entry := range entries {
		path := filepath.Join(root, entry.Name(), "mailbox", "identity.json")
		if _, err := os.Lstat(path); err != nil {
			continue
		}
		identity, err := privateText(path)
		if err != nil {
			return "", err
		}
		found, err := decodeJSONString([]byte(identity))
		if err != nil {
			return "", recoveryError("Relay identity mismatch; no state was reset")
		}
		if found == expected {
			matches = append(matches, filepath.Join(root, entry.Name()))
		}
	}
	if len(matches) != 1 {
		return "", recoveryError("Expected exactly one existing store matching the local relay identity; refusing to initialize or reset state")
	}
	return matches[0], nil
}

func listenerRecordFor(data string) (*listenerRecord, error) {
	text, err := privateText(filepath.Join(data, ".listener.json"))
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return nil, nil
		}
		return nil, err
	}
	var value map[string]json.RawMessage
	if err := json.Unmarshal([]byte(text), &value); err != nil || value == nil {
		return nil, recoveryError("Invalid saved relay listener")
	}
	if len(value) != 2 {
		return nil, recoveryError("Invalid saved relay listener")
	}
	portRaw, portOK := value["port"]
	pidRaw, pidOK := value["pid"]
	if !portOK || !pidOK {
		return nil, recoveryError("Invalid saved relay listener")
	}
	var record listenerRecord
	if err := json.Unmarshal(portRaw, &record.Port); err != nil {
		return nil, recoveryError("Invalid saved relay listener")
	}
	if err := json.Unmarshal(pidRaw, &record.PID); err != nil {
		return nil, recoveryError("Invalid saved relay listener")
	}
	if record.Port < 1024 || record.Port > 65535 || record.PID <= 1 {
		return nil, recoveryError("Invalid saved relay listener")
	}
	return &record, nil
}

func activeListener(data string, expectedArgs []string) (*listenerRecord, error) {
	record, err := listenerRecordFor(data)
	if err != nil {
		return nil, err
	}
	if record != nil && ownsProcess(record.PID, expectedArgs) {
		return record, nil
	}
	return nil, nil
}

func ownsProcess(pid int, expected []string) bool {
	if pid <= 1 {
		return false
	}
	directory := filepath.Join("/proc", strconv.Itoa(pid))
	info, err := os.Stat(directory)
	if err != nil || !ownedByCurrentUser(info) {
		return false
	}
	data, err := os.ReadFile(filepath.Join(directory, "cmdline"))
	if err != nil {
		return false
	}
	args := strings.Split(string(data), "\x00")
	for _, want := range expected {
		found := false
		for _, arg := range args {
			if arg == want {
				found = true
				break
			}
		}
		if !found {
			return false
		}
	}
	return true
}

func ownedPID(path string, expected []string) int {
	data, err := os.ReadFile(path)
	if err != nil {
		return 0
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil || !ownsProcess(pid, expected) {
		return 0
	}
	return pid
}

// procStatFields returns the fields after the parenthesized command name. The
// process start time (field 22 overall) is index 19 in this slice.
func procStatFields(pid int) ([]string, error) {
	data, err := os.ReadFile(filepath.Join("/proc", strconv.Itoa(pid), "stat"))
	if err != nil {
		return nil, err
	}
	return parseProcStat(string(data))
}

func parseProcStat(stat string) ([]string, error) {
	index := strings.LastIndexByte(stat, ')')
	if index < 0 {
		return nil, errors.New("invalid /proc stat")
	}
	fields := strings.Fields(stat[index+1:])
	if len(fields) <= 19 {
		return nil, errors.New("invalid /proc stat")
	}
	return fields, nil
}

func procStartTime(pid int) (string, error) {
	fields, err := procStatFields(pid)
	if err != nil {
		return "", err
	}
	return fields[19], nil
}

// relayInfo performs the authenticated loopback health probe. A refused
// connection means there is no listener yet (nil, nil); timeouts and dropped
// connections are retryable LinkErrors; HTTP/protocol/identity failures are
// terminal RecoveryErrors.
func relayInfo(port int, token, expected string, timeout time.Duration) (*healthInfo, error) {
	client := &http.Client{
		Timeout: timeout,
		Transport: &http.Transport{
			Proxy:             nil,
			DisableKeepAlives: true,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}
	request, err := http.NewRequest(http.MethodGet, fmt.Sprintf("http://127.0.0.1:%d/info", port), nil)
	if err != nil {
		return nil, recoveryError("Invalid relay health response; no process replaced")
	}
	request.Header.Set("Authorization", "Bearer "+token)
	response, err := client.Do(request)
	if err != nil {
		if errors.Is(err, syscall.ECONNREFUSED) {
			return nil, nil
		}
		var netErr net.Error
		if errors.As(err, &netErr) && netErr.Timeout() {
			return nil, linkError("Relay health connection timed out or dropped; no process replaced")
		}
		return nil, linkError("Relay health connection failed; no process replaced")
	}
	defer response.Body.Close()
	if response.StatusCode < 200 || response.StatusCode > 299 {
		return nil, recoveryError("Relay authentication/health failed (HTTP %d)", response.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, 65537))
	if err != nil {
		return nil, linkError("Relay health connection timed out or dropped; no process replaced")
	}
	var value any
	if err := json.Unmarshal(data, &value); err != nil {
		return nil, recoveryError("Invalid relay health response; no process replaced")
	}
	object, ok := value.(map[string]any)
	if !ok || object == nil {
		return nil, recoveryError("Invalid relay health response; no process replaced")
	}
	version, versionOK := object["version"].(float64)
	stateID, stateOK := object["state_id"].(string)
	if !versionOK || version != 2 || !stateOK || stateID != expected {
		return nil, recoveryError("Relay protocol or identity mismatch; no state was reset")
	}
	if !truthy(object["forwarding"]) {
		return nil, recoveryError("Relay forwarding is disabled; check the upstream allowlist")
	}
	maxCacheBytes, _ := object["max_cache_bytes"].(float64)
	return &healthInfo{Version: int(version), StateID: stateID, Forwarding: true, MaxCacheBytes: int64(maxCacheBytes)}, nil
}

func truthy(value any) bool {
	switch typed := value.(type) {
	case nil:
		return false
	case bool:
		return typed
	case float64:
		return typed != 0
	case string:
		return typed != ""
	default:
		return true
	}
}
