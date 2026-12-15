package remote

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

// These ports belong to the local production-style setup and must never be
// probed or bound by tests.
var forbiddenTestPorts = []int{18787, 18788, 8787, 8790, 18789}

func integrationBinaries(t *testing.T) (relay, recoverBinary string) {
	t.Helper()
	if testing.Short() {
		t.Skip("integration test builds the relay binaries")
	}
	goTool, err := exec.LookPath("go")
	if err != nil {
		t.Skip("go toolchain is not available")
	}
	repository, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	build := func(pkg, name string) string {
		target := filepath.Join(t.TempDir(), name)
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()
		command := exec.CommandContext(ctx, goTool, "build", "-trimpath", "-o", target, pkg)
		command.Dir = repository
		command.Env = append(os.Environ(), "CGO_ENABLED=0", "GOPROXY=off", "GOTOOLCHAIN=local")
		if output, err := command.CombinedOutput(); err != nil {
			t.Fatalf("build %s: %v\n%s", pkg, err, output)
		}
		return target
	}
	return build("./cmd/deltarelay", "deltarelay"), build("./cmd/deltarelay-recover", "deltarelay-recover")
}

func freeTestPort(t *testing.T) int {
	t.Helper()
	for attempt := 0; attempt < 50; attempt++ {
		listener, err := net.Listen("tcp4", "127.0.0.1:0")
		if err != nil {
			continue
		}
		port := listener.Addr().(*net.TCPAddr).Port
		listener.Close()
		nearForbidden := false
		for _, forbidden := range forbiddenTestPorts {
			if port >= forbidden-9 && port <= forbidden+9 {
				nearForbidden = true
			}
		}
		if !nearForbidden {
			return port
		}
	}
	t.Skip("could not find a test port away from production-style ports")
	return 0
}

func assertTestPort(t *testing.T, port int) {
	t.Helper()
	for _, forbidden := range forbiddenTestPorts {
		if port == forbidden {
			t.Fatalf("test bound production-style port %d", port)
		}
	}
}

func setupRelayStore(t *testing.T, relayBinary string) (root, identity, token string) {
	t.Helper()
	base := t.TempDir()
	root = filepath.Join(base, "relay")
	if err := os.Mkdir(root, 0700); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(relayBinary)
	if err != nil {
		t.Fatal(err)
	}
	installed := filepath.Join(root, "deltarelay")
	if err := os.WriteFile(installed, data, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(installed, 0700); err != nil {
		t.Fatal(err)
	}
	token = "integration-test-token"
	privateFile(t, filepath.Join(root, "relay.token"), []byte(token+"\n"))
	privateFile(t, filepath.Join(root, "upstreams.json"), []byte(`[{"name":"mock","origin":"https://example.invalid","path_prefix":"/"}]`))
	identity = strings.Repeat("a", 64)
	if err := os.MkdirAll(filepath.Join(root, "cache", "mailbox"), 0700); err != nil {
		t.Fatal(err)
	}
	privateFile(t, filepath.Join(root, "cache", "mailbox", "identity.json"), mustJSON(t, identity))
	privateFile(t, filepath.Join(root, "cache", ".server.lock"), nil)
	cleanupRelayProcess(t, root)
	return root, identity, token
}

// cleanupRelayProcess stops whichever relay PID is recorded when the test
// ends. Recover children are detached from this process, so they never receive
// the test harness's cleanup automatically.
func cleanupRelayProcess(t *testing.T, root string) {
	t.Helper()
	t.Cleanup(func() {
		data, err := os.ReadFile(filepath.Join(root, "server.pid"))
		if err != nil {
			return
		}
		pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
		if err != nil || pid <= 1 {
			return
		}
		syscall.Kill(pid, syscall.SIGTERM)
		deadline := time.Now().Add(10 * time.Second)
		for time.Now().Before(deadline) {
			if err := syscall.Kill(pid, 0); errors.Is(err, syscall.ESRCH) {
				return
			}
			time.Sleep(50 * time.Millisecond)
		}
		syscall.Kill(pid, syscall.SIGKILL)
	})
}

func runRecoverCLI(t *testing.T, binary, root, identity string, port int, autoPort, restart bool) EnsureResult {
	t.Helper()
	arguments := []string{"--root", root, "--expected-state-id", identity, "--port", strconv.Itoa(port)}
	if autoPort {
		arguments = append(arguments, "--auto-port")
	}
	if restart {
		arguments = append(arguments, "--restart")
	}
	output, err := exec.Command(binary, arguments...).CombinedOutput()
	if err != nil {
		t.Fatalf("recover %v: %v\n%s", arguments, err, output)
	}
	var result EnsureResult
	if err := json.Unmarshal(output, &result); err != nil {
		t.Fatalf("decode recover output %q: %v", output, err)
	}
	return result
}

func assertHealthy(t *testing.T, port int, token, identity string) {
	t.Helper()
	info, err := relayInfo(port, token, identity, 3*time.Second)
	if err != nil {
		t.Fatalf("health probe port %d: %v", port, err)
	}
	if info == nil || info.Version != 2 || info.StateID != identity || !info.Forwarding {
		t.Fatalf("health info = %+v", info)
	}
	if info.MaxCacheBytes != 10<<30 {
		t.Fatalf("health max_cache_bytes = %d, want %d", info.MaxCacheBytes, int64(10<<30))
	}
}

func TestRecoverEnsureRestartIntegration(t *testing.T) {
	relay, recoverBinary := integrationBinaries(t)
	root, identity, token := setupRelayStore(t, relay)
	port := freeTestPort(t)
	identityPath := filepath.Join(root, "cache", "mailbox", "identity.json")
	identityBefore, err := os.ReadFile(identityPath)
	if err != nil {
		t.Fatal(err)
	}
	first := runRecoverCLI(t, recoverBinary, root, identity, port, false, false)
	if !first.Started || first.StateID != identity || first.DataDirectory != filepath.Join(root, "cache") || first.Port != 0 {
		t.Fatalf("first ensure = %+v", first)
	}
	assertTestPort(t, port)
	assertHealthy(t, port, token, identity)
	second := runRecoverCLI(t, recoverBinary, root, identity, port, false, false)
	if second.Started {
		t.Fatalf("healthy relay was reported as started: %+v", second)
	}
	restarted := runRecoverCLI(t, recoverBinary, root, identity, port, false, true)
	if !restarted.Started {
		t.Fatalf("restart did not start a relay: %+v", restarted)
	}
	assertHealthy(t, port, token, identity)
	afterRestart := runRecoverCLI(t, recoverBinary, root, identity, port, false, false)
	if afterRestart.Started {
		t.Fatalf("relay reported started after restart: %+v", afterRestart)
	}
	identityAfter, err := os.ReadFile(identityPath)
	if err != nil || !bytes.Equal(identityBefore, identityAfter) {
		t.Fatalf("identity changed: %q %v", identityAfter, err)
	}
}

func TestRecoverAutoPortIntegration(t *testing.T) {
	relay, recoverBinary := integrationBinaries(t)
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	preferred := freeTestPort(t)
	identity := strings.Repeat("c", 64)
	token := "auto-port-install-token"
	relayData, err := os.ReadFile(relay)
	if err != nil {
		t.Fatal(err)
	}
	recoverData, err := os.ReadFile(recoverBinary)
	if err != nil {
		t.Fatal(err)
	}
	files := map[string][]byte{
		"deltarelay":         relayData,
		"deltarelay-recover": recoverData,
		"relay.token":        []byte(token + "\n"),
		"upstreams.json":     []byte(`[{"name":"mock","origin":"https://example.invalid","path_prefix":"/"}]`),
	}
	installed, err := Install(context.Background(), InstallOptions{
		Root: root, ExpectedStateID: identity, Port: preferred, AutoPort: true,
	}, bytes.NewReader(archiveFromFiles(t, files)))
	if err != nil {
		t.Fatalf("auto-port install: %v", err)
	}
	cleanupRelayProcess(t, root)
	if installed.StateID != identity || installed.RemotePort < 1024 || installed.RemotePort > 65535 {
		t.Fatalf("auto-port install result = %+v", installed)
	}
	assertTestPort(t, installed.RemotePort)
	assertHealthy(t, installed.RemotePort, token, identity)
	record, err := listenerRecordFor(filepath.Join(root, "cache"))
	if err != nil || record == nil || record.Port != installed.RemotePort {
		t.Fatalf("listener record = %+v, %v; want port %d", record, err, installed.RemotePort)
	}
	identityPath := filepath.Join(root, "cache", "mailbox", "identity.json")
	identityBefore, err := os.ReadFile(identityPath)
	if err != nil {
		t.Fatal(err)
	}
	second := runRecoverCLI(t, recoverBinary, root, identity, installed.RemotePort, true, false)
	if second.Started || second.Port != installed.RemotePort {
		t.Fatalf("second auto-port ensure = %+v", second)
	}
	restarted := runRecoverCLI(t, recoverBinary, root, identity, installed.RemotePort, true, true)
	if !restarted.Started || restarted.Port != installed.RemotePort {
		t.Fatalf("auto-port restart = %+v", restarted)
	}
	assertHealthy(t, installed.RemotePort, token, identity)
	identityAfter, err := os.ReadFile(identityPath)
	if err != nil || !bytes.Equal(identityBefore, identityAfter) {
		t.Fatalf("identity changed: %q %v", identityAfter, err)
	}
}

func TestInstallIntegration(t *testing.T) {
	relay, recoverBinary := integrationBinaries(t)
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	port := freeTestPort(t)
	identity := strings.Repeat("b", 64)
	token := "install-integration-token"
	relayData, err := os.ReadFile(relay)
	if err != nil {
		t.Fatal(err)
	}
	recoverData, err := os.ReadFile(recoverBinary)
	if err != nil {
		t.Fatal(err)
	}
	files := map[string][]byte{
		"deltarelay":         relayData,
		"deltarelay-recover": recoverData,
		"relay.token":        []byte(token + "\n"),
		"upstreams.json":     []byte(`[{"name":"mock","origin":"https://example.invalid","path_prefix":"/"}]`),
	}
	result, err := Install(context.Background(), InstallOptions{
		Root: root, ExpectedStateID: identity, Port: port,
	}, bytes.NewReader(archiveFromFiles(t, files)))
	if err != nil {
		t.Fatalf("install: %v", err)
	}
	cleanupRelayProcess(t, root)
	if result.StateID != identity || result.Root != root || result.RemotePort != 0 {
		t.Fatalf("install result = %+v", result)
	}
	assertTestPort(t, port)
	assertHealthy(t, port, token, identity)
	helperInfo, err := os.Stat(filepath.Join(root, "deltarelay-recover"))
	if err != nil || helperInfo.Mode().Perm() != 0700 {
		t.Fatalf("installed recovery helper = %v, %v", helperInfo, err)
	}
	installedRecover := filepath.Join(root, "deltarelay-recover")
	ensure := runRecoverCLI(t, installedRecover, root, identity, port, false, false)
	if ensure.Started {
		t.Fatalf("installed helper started a healthy relay: %+v", ensure)
	}
	restarted := runRecoverCLI(t, installedRecover, root, identity, port, false, true)
	if !restarted.Started {
		t.Fatalf("installed helper restart = %+v", restarted)
	}
	assertHealthy(t, port, token, identity)
	marker, err := os.ReadFile(filepath.Join(root, ".setup.json"))
	if err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(string(marker), `"state_id":"`+identity+`"`) {
		t.Fatalf("marker = %s", marker)
	}
}
