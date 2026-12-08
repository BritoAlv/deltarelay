package remote

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"testing"
	"time"
)

const recoveryIdentity = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

func storeFixture(t *testing.T) (root, data string) {
	t.Helper()
	root = t.TempDir()
	data = filepath.Join(root, "cache")
	if err := os.MkdirAll(filepath.Join(data, "mailbox"), 0700); err != nil {
		t.Fatal(err)
	}
	identity, err := json.Marshal(recoveryIdentity)
	if err != nil {
		t.Fatal(err)
	}
	privateFile(t, filepath.Join(data, "mailbox", "identity.json"), identity)
	privateFile(t, filepath.Join(data, ".server.lock"), nil)
	privateFile(t, filepath.Join(root, "relay.token"), []byte("test-token\n"))
	return root, data
}

func TestSavedStoreAutoPort(t *testing.T) {
	root, data := storeFixture(t)
	found, err := savedStore(root, recoveryIdentity, true)
	if err != nil || found != data {
		t.Fatalf("savedStore = %q, %v; want %q", found, err, data)
	}
	identityPath := filepath.Join(data, "mailbox", "identity.json")
	if _, err := savedStore(root, strings.Repeat("b", 64), true); err == nil {
		t.Fatal("wrong identity was accepted")
	}
	if got, err := os.ReadFile(identityPath); err != nil || string(got) != string(mustJSON(t, recoveryIdentity)) {
		t.Fatalf("identity changed: %q %v", got, err)
	}
	if err := os.Chmod(filepath.Join(data, "mailbox"), 0755); err != nil {
		t.Fatal(err)
	}
	if _, err := savedStore(root, recoveryIdentity, true); err == nil {
		t.Fatal("public mailbox directory was accepted")
	}
}

func TestSavedStoreRequiresExactlyOneMatch(t *testing.T) {
	root := t.TempDir()
	one := filepath.Join(root, "one")
	two := filepath.Join(root, "two")
	if err := os.MkdirAll(filepath.Join(one, "mailbox"), 0700); err != nil {
		t.Fatal(err)
	}
	privateFile(t, filepath.Join(one, "mailbox", "identity.json"), mustJSON(t, recoveryIdentity))
	if err := os.MkdirAll(filepath.Join(two, "mailbox"), 0700); err != nil {
		t.Fatal(err)
	}
	privateFile(t, filepath.Join(two, "mailbox", "identity.json"), mustJSON(t, strings.Repeat("b", 64)))
	found, err := savedStore(root, recoveryIdentity, false)
	if err != nil {
		t.Fatalf("single-match lookup: %v", err)
	}
	if found != one {
		t.Fatalf("savedStore = %q, want %q", found, one)
	}
	privateFile(t, filepath.Join(two, "mailbox", "identity.json"), mustJSON(t, recoveryIdentity))
	if _, err := savedStore(root, recoveryIdentity, false); err == nil || !strings.Contains(err.Error(), "exactly one") {
		t.Fatalf("ambiguous lookup error = %v", err)
	}
	empty := t.TempDir()
	if _, err := savedStore(empty, recoveryIdentity, false); err == nil || !strings.Contains(err.Error(), "exactly one") {
		t.Fatalf("empty lookup error = %v", err)
	}
	other := filepath.Join(empty, "other")
	if err := os.MkdirAll(filepath.Join(other, "mailbox"), 0700); err != nil {
		t.Fatal(err)
	}
	privateFile(t, filepath.Join(other, "mailbox", "identity.json"), mustJSON(t, strings.Repeat("b", 64)))
	if _, err := savedStore(empty, recoveryIdentity, false); err == nil || !strings.Contains(err.Error(), "exactly one") {
		t.Fatalf("mismatched-only lookup error = %v", err)
	}
}

func mustJSON(t *testing.T, value any) []byte {
	t.Helper()
	data, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	return data
}

func TestEnsureRefusesLiveStoreLock(t *testing.T) {
	root, data := storeFixture(t)
	lock, err := privateLock(filepath.Join(data, ".server.lock"))
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	port := freeTestPort(t)
	_, err = Ensure(context.Background(), root, recoveryIdentity, port, false)
	var recovery *RecoveryError
	if err == nil || !errors.As(err, &recovery) || !strings.Contains(err.Error(), "no duplicate launched") {
		t.Fatalf("live store lock error = %v", err)
	}
}

func TestListenerRecordParsing(t *testing.T) {
	data := t.TempDir()
	path := filepath.Join(data, ".listener.json")
	privateFile(t, path, []byte(`{"port":24500,"pid":1234}`))
	record, err := listenerRecordFor(data)
	if err != nil || record == nil || record.Port != 24500 || record.PID != 1234 {
		t.Fatalf("listener record = %+v, %v", record, err)
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	if record, err := listenerRecordFor(data); err != nil || record != nil {
		t.Fatalf("missing listener = %+v, %v", record, err)
	}
	cases := map[string]string{
		"invalid-json": `{`,
		"array":        `[1,2]`,
		"extra-key":    `{"port":24500,"pid":1234,"other":1}`,
		"missing-pid":  `{"port":24500}`,
		"bool-port":    `{"port":true,"pid":1234}`,
		"float-port":   `{"port":24500.5,"pid":1234}`,
		"low-port":     `{"port":80,"pid":1234}`,
		"self-pid":     `{"port":24500,"pid":1}`,
		"string-pid":   `{"port":24500,"pid":"1234"}`,
		"null":         `null`,
	}
	for name, contents := range cases {
		t.Run(name, func(t *testing.T) {
			privateFile(t, path, []byte(contents))
			if _, err := listenerRecordFor(data); err == nil {
				t.Fatal("invalid listener record was accepted")
			}
		})
	}
	privateFile(t, path, []byte(`{"port":24500,"pid":1234}`))
	if err := os.Chmod(path, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := listenerRecordFor(data); err == nil {
		t.Fatal("public listener record was accepted")
	}
}

func TestProcessOwnership(t *testing.T) {
	base := t.TempDir()
	pidPath := privateFile(t, filepath.Join(base, "server.pid"), []byte(fmt.Sprintf("%d\n", os.Getpid())))
	args := []string{os.Args[0]}
	if pid := ownedPID(pidPath, args); pid != os.Getpid() {
		t.Fatalf("ownedPID = %d, want %d", pid, os.Getpid())
	}
	if pid := ownedPID(pidPath, []string{"not-the-expected-command"}); pid != 0 {
		t.Fatalf("wrong arguments owner = %d, want 0", pid)
	}
	if !ownsProcess(os.Getpid(), nil) {
		t.Fatal("process did not accept an empty expectation")
	}
	for _, value := range []string{"1", "stale", "-1", "0"} {
		privateFile(t, pidPath, []byte(value))
		if pid := ownedPID(pidPath, nil); pid != 0 {
			t.Fatalf("ownedPID(%q) = %d, want 0", value, pid)
		}
	}
	if ownsProcess(1, nil) {
		t.Fatal("pid 1 was accepted")
	}
	birth, err := procStartTime(os.Getpid())
	if err != nil {
		t.Fatalf("process start time: %v", err)
	}
	if _, err := strconv.Atoi(birth); err != nil {
		t.Fatalf("start time = %q, want numeric", birth)
	}
}

func TestParseProcStat(t *testing.T) {
	fields, err := parseProcStat("123 (a) b) S 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 4242 20")
	if err != nil {
		t.Fatal(err)
	}
	if fields[0] != "S" || fields[19] != "20" {
		t.Fatalf("parsed fields = %v", fields)
	}
	for _, invalid := range []string{"", "123 no-close", "123 (x) S 1 2"} {
		if _, err := parseProcStat(invalid); err == nil {
			t.Fatalf("invalid stat accepted: %q", invalid)
		}
	}
}

func TestResolveExistingRootFollowsSymlinks(t *testing.T) {
	base := t.TempDir()
	real := privateDir(t, filepath.Join(base, "real"))
	link := filepath.Join(base, "link")
	if err := os.Symlink(real, link); err != nil {
		t.Fatal(err)
	}
	resolved, err := resolveExistingRoot(link)
	if err != nil || resolved != real {
		t.Fatalf("resolve symlink = %q, %v", resolved, err)
	}
	if _, err := resolveExistingRoot(filepath.Join(base, "missing")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing root error = %v", err)
	}
}

func servePort(t *testing.T, server *httptest.Server) int {
	t.Helper()
	parsed, err := url.Parse(server.URL)
	if err != nil {
		t.Fatal(err)
	}
	port, err := strconv.Atoi(parsed.Port())
	if err != nil {
		t.Fatal(err)
	}
	return port
}

func TestRelayInfoSuccess(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer test-token" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		fmt.Fprintf(w, `{"version":2,"state_id":%q,"forwarding":true}`, recoveryIdentity)
	}))
	defer server.Close()
	info, err := relayInfo(servePort(t, server), "test-token", recoveryIdentity, time.Second)
	if err != nil || info == nil || info.Version != 2 || info.StateID != recoveryIdentity {
		t.Fatalf("relayInfo = %+v, %v", info, err)
	}
	var recovery *RecoveryError
	if info, err := relayInfo(servePort(t, server), "wrong-token", recoveryIdentity, time.Second); err == nil || !errors.As(err, &recovery) {
		t.Fatalf("authentication failure = %+v, %v", info, err)
	} else if !strings.Contains(err.Error(), "HTTP 401") {
		t.Fatalf("authentication error = %v", err)
	}
}

func TestRelayInfoProtocolFailures(t *testing.T) {
	cases := map[string]string{
		"identity-mismatch":  fmt.Sprintf(`{"version":2,"state_id":%q,"forwarding":true}`, strings.Repeat("b", 64)),
		"version-mismatch":   fmt.Sprintf(`{"version":1,"state_id":%q,"forwarding":true}`, recoveryIdentity),
		"forwarding-off":     fmt.Sprintf(`{"version":2,"state_id":%q,"forwarding":false}`, recoveryIdentity),
		"forwarding-missing": fmt.Sprintf(`{"version":2,"state_id":%q}`, recoveryIdentity),
		"invalid-json":       `{`,
		"array":              `[]`,
		"null":               `null`,
	}
	for name, body := range cases {
		t.Run(name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				fmt.Fprint(w, body)
			}))
			defer server.Close()
			if _, err := relayInfo(servePort(t, server), "test-token", recoveryIdentity, time.Second); err == nil {
				t.Fatal("invalid health response was accepted")
			} else {
				var recovery *RecoveryError
				var link *LinkError
				if !errors.As(err, &recovery) || errors.As(err, &link) {
					t.Fatalf("protocol error type = %T %v, want non-link RecoveryError", err, err)
				}
			}
		})
	}
}

func TestRelayInfoRejectsRedirects(t *testing.T) {
	var redirected bool
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/other" {
			redirected = true
			return
		}
		http.Redirect(w, r, "/other", http.StatusFound)
	}))
	defer server.Close()
	if _, err := relayInfo(servePort(t, server), "test-token", recoveryIdentity, time.Second); err == nil || !strings.Contains(err.Error(), "HTTP 302") {
		t.Fatalf("redirect error = %v", err)
	}
	if redirected {
		t.Fatal("health probe followed a redirect")
	}
}

func TestRelayInfoConnectionFailures(t *testing.T) {
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	listener.Close()
	info, err := relayInfo(port, "test-token", recoveryIdentity, time.Second)
	if err != nil || info != nil {
		t.Fatalf("refused connection = %+v, %v; want nil, nil", info, err)
	}
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		time.Sleep(200 * time.Millisecond)
	}))
	defer slow.Close()
	_, err = relayInfo(servePort(t, slow), "test-token", recoveryIdentity, 30*time.Millisecond)
	var link *LinkError
	if err == nil || !errors.As(err, &link) {
		t.Fatalf("timeout error = %T %v, want LinkError", err, err)
	}
}

func TestExitCodes(t *testing.T) {
	if code := ExitCode(recoveryError("bad")); code != 73 {
		t.Fatalf("recovery exit = %d, want 73", code)
	}
	if code := ExitCode(linkError("retry")); code != 74 {
		t.Fatalf("link exit = %d, want 74", code)
	}
	if code := ExitCode(os.ErrPermission); code != 73 {
		t.Fatalf("generic exit = %d, want 73", code)
	}
}

func TestTruthy(t *testing.T) {
	for value, want := range map[any]bool{
		nil: false, false: false, true: true, float64(0): false, float64(1): true, "": false, "yes": true,
	} {
		if got := truthy(value); got != want {
			t.Fatalf("truthy(%v) = %v, want %v", value, got, want)
		}
	}
}
