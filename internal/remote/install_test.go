package remote

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

type tarEntry struct {
	name     string
	data     []byte
	typeflag byte
}

func makeArchive(t *testing.T, entries []tarEntry) []byte {
	t.Helper()
	var buffer bytes.Buffer
	writer := tar.NewWriter(&buffer)
	for _, entry := range entries {
		mode := int64(0600)
		if entry.name == "deltarelay" || entry.name == "deltarelay-recover" {
			mode = 0700
		}
		header := &tar.Header{Name: entry.name, Mode: mode, Size: int64(len(entry.data)), Typeflag: tar.TypeReg}
		if entry.typeflag != 0 {
			header.Typeflag = entry.typeflag
		}
		if header.Typeflag != tar.TypeReg && header.Typeflag != tar.TypeRegA {
			header.Size = 0
		}
		if err := writer.WriteHeader(header); err != nil {
			t.Fatalf("write tar header %q: %v", entry.name, err)
		}
		if header.Typeflag == tar.TypeReg || header.Typeflag == tar.TypeRegA {
			if _, err := writer.Write(entry.data); err != nil {
				t.Fatalf("write tar body %q: %v", entry.name, err)
			}
		}
	}
	if err := writer.Close(); err != nil {
		t.Fatalf("close tar: %v", err)
	}
	return buffer.Bytes()
}

func validPayload() map[string][]byte {
	return map[string][]byte{
		"deltarelay":         []byte("relay-binary"),
		"deltarelay-recover": []byte("recover-binary"),
		"relay.token":        []byte("private-test-token\n"),
		"upstreams.json":     []byte(`[{"name":"mock","origin":"https://example.invalid","path_prefix":"/"}]`),
	}
}

func archiveFromFiles(t *testing.T, files map[string][]byte) []byte {
	t.Helper()
	entries := make([]tarEntry, 0, len(files))
	for _, spec := range payloadSpecs {
		entries = append(entries, tarEntry{name: spec.Name, data: files[spec.Name]})
	}
	return makeArchive(t, entries)
}

func TestReadPayloadValid(t *testing.T) {
	files := validPayload()
	parsed, err := readPayload(bytes.NewReader(archiveFromFiles(t, files)))
	if err != nil {
		t.Fatalf("read valid payload: %v", err)
	}
	if len(parsed) != len(files) {
		t.Fatalf("parsed %d entries, want %d", len(parsed), len(files))
	}
	for name, data := range files {
		if !bytes.Equal(parsed[name], data) {
			t.Fatalf("payload %s = %q, want %q", name, parsed[name], data)
		}
	}
}

func TestReadPayloadRejectsInvalidArchives(t *testing.T) {
	files := validPayload()
	oversize := bytes.Repeat([]byte("x"), 4097)
	valid := func() []tarEntry {
		return []tarEntry{
			{name: "deltarelay", data: files["deltarelay"]},
			{name: "deltarelay-recover", data: files["deltarelay-recover"]},
			{name: "relay.token", data: files["relay.token"]},
			{name: "upstreams.json", data: files["upstreams.json"]},
		}
	}
	cases := map[string][]tarEntry{
		"duplicate": {
			{name: "deltarelay", data: files["deltarelay"]},
			{name: "deltarelay", data: files["deltarelay"]},
			{name: "deltarelay-recover", data: files["deltarelay-recover"]},
			{name: "relay.token", data: files["relay.token"]},
			{name: "upstreams.json", data: files["upstreams.json"]},
		},
		"traversal":  append(valid(), tarEntry{name: "../escaped", data: []byte("bad")}),
		"absolute":   append(valid(), tarEntry{name: "/deltarelay", data: []byte("bad")}),
		"old-helper": append(valid(), tarEntry{name: "recover_relay.py", data: []byte("bad")}),
		"missing":    valid()[:3],
		"empty":      {},
		"zero-size": {
			{name: "deltarelay", data: files["deltarelay"]},
			{name: "deltarelay-recover", data: files["deltarelay-recover"]},
			{name: "relay.token"},
			{name: "upstreams.json", data: files["upstreams.json"]},
		},
		"oversize-token": {
			{name: "deltarelay", data: files["deltarelay"]},
			{name: "deltarelay-recover", data: files["deltarelay-recover"]},
			{name: "relay.token", data: oversize},
			{name: "upstreams.json", data: files["upstreams.json"]},
		},
		"symlink-entry": {
			{name: "deltarelay", typeflag: tar.TypeSymlink},
			{name: "deltarelay-recover", data: files["deltarelay-recover"]},
			{name: "relay.token", data: files["relay.token"]},
			{name: "upstreams.json", data: files["upstreams.json"]},
		},
		"directory-entry": {
			{name: "deltarelay", typeflag: tar.TypeDir},
			{name: "deltarelay-recover", data: files["deltarelay-recover"]},
			{name: "relay.token", data: files["relay.token"]},
			{name: "upstreams.json", data: files["upstreams.json"]},
		},
	}
	for name, entries := range cases {
		t.Run(name, func(t *testing.T) {
			if _, err := readPayload(bytes.NewReader(makeArchive(t, entries))); err == nil {
				t.Fatal("invalid archive was accepted")
			}
		})
	}
}

func TestReadPayloadRejectsTruncatedArchive(t *testing.T) {
	archive := makeArchive(t, []tarEntry{
		{name: "deltarelay", data: []byte("relay")},
		{name: "deltarelay-recover", data: []byte("recover")},
		{name: "relay.token", data: []byte("token")},
		{name: "upstreams.json", data: []byte("[]")},
	})
	if _, err := readPayload(bytes.NewReader(archive[:len(archive)-200])); err == nil {
		t.Fatal("truncated archive was accepted")
	}
}

func fakeEnsure(calls *int, port int) ensureRelayFunc {
	return func(_ context.Context, root, expected string, requested int, auto bool) (EnsureResult, error) {
		*calls++
		result := EnsureResult{Started: true, StateID: expected, DataDirectory: filepath.Join(root, "cache")}
		if auto {
			result.Port = port
		}
		return result, nil
	}
}

func installWithFake(opts InstallOptions, payload []byte, ensure ensureRelayFunc) (InstallResult, error) {
	return installWithEnsure(context.Background(), opts, bytes.NewReader(payload), ensure)
}

func TestInstallCreatesAndResumesStore(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	identity := strings.Repeat("a", 64)
	options := InstallOptions{Root: root, ExpectedStateID: identity, Port: 24001}
	calls := 0
	ensure := fakeEnsure(&calls, 0)
	payload := archiveFromFiles(t, validPayload())
	result, err := installWithFake(options, payload, ensure)
	if err != nil {
		t.Fatalf("install: %v", err)
	}
	if result.StateID != identity || result.Root != root || result.RemotePort != 0 {
		t.Fatalf("install result = %+v", result)
	}
	if calls != 1 {
		t.Fatalf("ensure calls = %d, want 1", calls)
	}
	for path, wantMode := range map[string]os.FileMode{
		root:                              0700,
		filepath.Join(root, "deltarelay"): 0700,
		filepath.Join(root, "deltarelay-recover"):                0700,
		filepath.Join(root, "relay.token"):                       0600,
		filepath.Join(root, "upstreams.json"):                    0600,
		filepath.Join(root, "cache"):                             0700,
		filepath.Join(root, "cache", "mailbox"):                  0700,
		filepath.Join(root, "cache", "mailbox", "identity.json"): 0600,
		filepath.Join(root, ".setup.json"):                       0600,
		filepath.Join(root, ".setup.lock"):                       0600,
		filepath.Join(root, ".recovery.lock"):                    0600,
		filepath.Join(root, "cache", ".server.lock"):             0600,
	} {
		info, err := os.Stat(path)
		if err != nil {
			t.Fatalf("stat %s: %v", path, err)
		}
		if info.Mode().Perm() != wantMode {
			t.Fatalf("%s mode = %o, want %o", path, info.Mode().Perm(), wantMode)
		}
	}
	markerData, err := os.ReadFile(filepath.Join(root, ".setup.json"))
	if err != nil {
		t.Fatal(err)
	}
	var marker setupMarker
	if err := json.Unmarshal(markerData, &marker); err != nil {
		t.Fatalf("decode marker: %v", err)
	}
	if marker.Version != 1 || marker.StateID != identity || marker.Port != 24001 || marker.AutoPort {
		t.Fatalf("marker = %+v", marker)
	}
	identityData, err := os.ReadFile(filepath.Join(root, "cache", "mailbox", "identity.json"))
	if err != nil {
		t.Fatal(err)
	}
	decoded, err := decodeJSONString(identityData)
	if err != nil || decoded != identity {
		t.Fatalf("identity file = %q, %v", decoded, err)
	}
	if data, err := os.ReadFile(filepath.Join(root, "deltarelay")); err != nil || string(data) != "relay-binary" {
		t.Fatalf("relay payload = %q, %v", data, err)
	}
	saved := filepath.Join(root, "cache", "saved-response")
	if err := os.WriteFile(saved, []byte("must survive"), 0600); err != nil {
		t.Fatal(err)
	}
	if _, err := installWithFake(options, payload, ensure); err != nil {
		t.Fatalf("resume: %v", err)
	}
	if calls != 2 {
		t.Fatalf("ensure calls after resume = %d, want 2", calls)
	}
	if data, err := os.ReadFile(saved); err != nil || string(data) != "must survive" {
		t.Fatalf("resume removed cache data: %q %v", data, err)
	}
	// A different payload is refused without replacing the original file.
	mismatched := validPayload()
	mismatched["relay.token"] = []byte("replacement-token\n")
	if _, err := installWithFake(options, archiveFromFiles(t, mismatched), ensure); err == nil {
		t.Fatal("mismatched payload was accepted")
	}
	if token, err := os.ReadFile(filepath.Join(root, "relay.token")); err != nil || !bytes.Equal(token, validPayload()["relay.token"]) {
		t.Fatalf("token changed: %q %v", token, err)
	}
	// A different identity never adopts the existing directory.
	other := options
	other.ExpectedStateID = strings.Repeat("b", 64)
	if _, err := installWithFake(other, payload, ensure); err == nil {
		t.Fatal("different identity adopted the existing directory")
	}
	markerAfter, err := os.ReadFile(filepath.Join(root, ".setup.json"))
	if err != nil || !bytes.Equal(markerAfter, markerData) {
		t.Fatalf("marker changed: %q %v", markerAfter, err)
	}
}

func TestInstallAutoPortReportsAssignedPort(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	calls := 0
	options := InstallOptions{
		Root: root, ExpectedStateID: strings.Repeat("c", 64), Port: 24002, AutoPort: true,
	}
	result, err := installWithFake(options, archiveFromFiles(t, validPayload()), fakeEnsure(&calls, 24009))
	if err != nil {
		t.Fatalf("auto-port install: %v", err)
	}
	if result.RemotePort != 24009 || result.StateID != options.ExpectedStateID {
		t.Fatalf("auto-port result = %+v", result)
	}
	markerData, err := os.ReadFile(filepath.Join(root, ".setup.json"))
	if err != nil {
		t.Fatal(err)
	}
	var marker setupMarker
	if err := json.Unmarshal(markerData, &marker); err != nil || !marker.AutoPort {
		t.Fatalf("auto-port marker = %+v, %v", marker, err)
	}
}

func TestInstallResumesReferenceMarker(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := privateDir(t, filepath.Join(base, "relay"))
	identity := strings.Repeat("a", 64)
	marker := []byte(`{"version": 1, "state_id": "` + identity + `", "port": 24006}`)
	privateFile(t, filepath.Join(root, ".setup.json"), marker)
	calls := 0
	options := InstallOptions{
		Root: root, ExpectedStateID: identity, Port: 24006,
	}
	if _, err := installWithFake(options, archiveFromFiles(t, validPayload()), fakeEnsure(&calls, 0)); err != nil {
		t.Fatalf("resume with reference marker: %v", err)
	}
	if calls != 1 {
		t.Fatalf("ensure calls = %d, want 1", calls)
	}
	after, err := os.ReadFile(filepath.Join(root, ".setup.json"))
	if err != nil || !bytes.Equal(after, marker) {
		t.Fatalf("reference marker was rewritten: %q %v", after, err)
	}
}

func TestInstallRejectsExistingDirectoryWithoutMarker(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := privateDir(t, filepath.Join(base, "relay"))
	existing := privateFile(t, filepath.Join(root, "relay.token"), []byte("existing-secret"))
	options := InstallOptions{Root: root, ExpectedStateID: strings.Repeat("d", 64), Port: 24003}
	if _, err := installWithFake(options, archiveFromFiles(t, validPayload()), fakeEnsure(new(int), 0)); err == nil || !strings.Contains(err.Error(), "already exists") {
		t.Fatalf("existing directory error = %v", err)
	}
	if data, err := os.ReadFile(existing); err != nil || string(data) != "existing-secret" {
		t.Fatalf("existing file changed: %q %v", data, err)
	}
	if _, err := os.Stat(filepath.Join(root, ".setup.json")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("installer wrote a marker into the rejected directory")
	}
}

func TestInstallRejectedArchiveCanResume(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	calls := 0
	options := InstallOptions{
		Root: root, ExpectedStateID: strings.Repeat("e", 64), Port: 24004,
	}
	ensure := fakeEnsure(&calls, 0)
	incomplete := validPayload()
	delete(incomplete, "upstreams.json")
	if _, err := installWithFake(options, archiveFromFiles(t, incomplete), ensure); err == nil {
		t.Fatal("incomplete archive was accepted")
	}
	if _, err := os.Stat(filepath.Join(root, ".setup.json")); err != nil {
		t.Fatalf("marker was not published before archive validation: %v", err)
	}
	if _, err := os.Stat(filepath.Join(root, "relay.token")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("incomplete archive published a file")
	}
	if _, err := installWithFake(options, archiveFromFiles(t, validPayload()), ensure); err != nil {
		t.Fatalf("resume after rejected archive: %v", err)
	}
	if calls != 1 {
		t.Fatalf("ensure calls = %d, want 1", calls)
	}
}

func TestInstallLockIsExclusive(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	options := InstallOptions{Root: root, ExpectedStateID: strings.Repeat("f", 64), Port: 24005}
	ensure := fakeEnsure(new(int), 0)
	payload := archiveFromFiles(t, validPayload())
	if _, err := installWithFake(options, payload, ensure); err != nil {
		t.Fatal(err)
	}
	lock, err := privateLock(filepath.Join(root, ".setup.lock"))
	if err != nil {
		t.Fatal(err)
	}
	defer lock.Close()
	if _, err := installWithFake(options, payload, ensure); err == nil {
		t.Fatal("install ignored an existing setup lock")
	}
}
