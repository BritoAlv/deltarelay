package remote

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func privateDir(t *testing.T, path string) string {
	t.Helper()
	if err := os.Mkdir(path, 0700); err != nil {
		t.Fatalf("mkdir %s: %v", path, err)
	}
	return path
}

func privateFile(t *testing.T, path string, data []byte) string {
	t.Helper()
	if err := os.WriteFile(path, data, 0600); err != nil {
		t.Fatalf("write %s: %v", path, err)
	}
	if err := os.Chmod(path, 0600); err != nil {
		t.Fatalf("chmod %s: %v", path, err)
	}
	return path
}

func TestPrivateDirectory(t *testing.T) {
	base := t.TempDir()
	good := privateDir(t, filepath.Join(base, "good"))
	if err := privateDirectory(good, "private directory required"); err != nil {
		t.Fatalf("private directory rejected: %v", err)
	}
	public := privateDir(t, filepath.Join(base, "public"))
	if err := os.Chmod(public, 0755); err != nil {
		t.Fatal(err)
	}
	if err := privateDirectory(public, "private directory required"); err == nil {
		t.Fatal("public directory was accepted")
	}
	link := filepath.Join(base, "link")
	if err := os.Symlink(good, link); err != nil {
		t.Fatal(err)
	}
	if err := privateDirectory(link, "private directory required"); err == nil {
		t.Fatal("symlinked directory was accepted")
	}
	file := privateFile(t, filepath.Join(base, "file"), []byte("x"))
	if err := privateDirectory(file, "private directory required"); err == nil {
		t.Fatal("regular file was accepted as a directory")
	}
	if err := privateDirectory(filepath.Join(base, "missing"), "private directory required"); err == nil {
		t.Fatal("missing directory was accepted")
	}
}

func TestPrivateReadFile(t *testing.T) {
	base := t.TempDir()
	good := privateFile(t, filepath.Join(base, "good"), []byte("secret"))
	data, err := readPrivateFile(good, 4096)
	if err != nil || string(data) != "secret" {
		t.Fatalf("read private file: %q %v", data, err)
	}
	public := privateFile(t, filepath.Join(base, "public"), []byte("secret"))
	if err := os.Chmod(public, 0644); err != nil {
		t.Fatal(err)
	}
	if _, err := readPrivateFile(public, 4096); !errors.Is(err, errPrivateFile) {
		t.Fatalf("public file error = %v, want private-file error", err)
	}
	link := filepath.Join(base, "link")
	if err := os.Symlink(good, link); err != nil {
		t.Fatal(err)
	}
	if _, err := readPrivateFile(link, 4096); err == nil {
		t.Fatal("symlinked file was accepted")
	}
	if _, err := readPrivateFile(good, 3); !errors.Is(err, errPrivateFile) {
		t.Fatalf("oversize file error = %v, want private-file error", err)
	}
	text, err := privateText(good)
	if err != nil || text != "secret" {
		t.Fatalf("private text = %q, %v", text, err)
	}
	if _, err := privateText(filepath.Join(base, "missing")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing private text error = %v", err)
	}
}

func validInstallOptions(root string) InstallOptions {
	return InstallOptions{Root: root, ExpectedStateID: strings.Repeat("a", 64), Port: 18787}
}

func TestInspectRootIsReadOnlyAndValidatesIdentity(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "new", "relay")
	opts := validInstallOptions(root)
	resolved, err := InspectRoot(opts)
	if err != nil {
		t.Fatalf("inspect new root: %v", err)
	}
	if want, _ := filepath.Abs(root); resolved != want {
		t.Fatalf("resolved root = %q, want %q", resolved, want)
	}
	if _, err := os.Lstat(root); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("inspect created the root: %v", err)
	}
	for _, update := range []func(*InstallOptions){
		func(o *InstallOptions) { o.ExpectedStateID = strings.Repeat("A", 64) },
		func(o *InstallOptions) { o.ExpectedStateID = strings.Repeat("a", 63) },
		func(o *InstallOptions) { o.Port = 1023 },
		func(o *InstallOptions) { o.Port = 65536 },
		func(o *InstallOptions) { o.Root = "/" },
	} {
		changed := opts
		update(&changed)
		if _, err := InspectRoot(changed); err == nil {
			t.Fatalf("invalid options accepted: %+v", changed)
		}
	}
	home := filepath.Join(base, "home")
	if err := os.Mkdir(home, 0700); err != nil {
		t.Fatal(err)
	}
	homeOptions := opts
	homeOptions.Root = home
	if _, err := InspectRoot(homeOptions); err == nil {
		t.Fatal("home directory was accepted as a deployment root")
	}
}

func TestInspectRootRejectsSymlinkedComponents(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	real := privateDir(t, filepath.Join(base, "real"))
	link := filepath.Join(base, "link")
	if err := os.Symlink(real, link); err != nil {
		t.Fatal(err)
	}
	options := validInstallOptions(filepath.Join(link, "relay"))
	if _, err := InspectRoot(options); err == nil || !strings.Contains(err.Error(), "Symlinked") {
		t.Fatalf("symlinked parent error = %v", err)
	}
	rootLink := filepath.Join(base, "root-link")
	if err := os.Symlink(filepath.Join(base, "target"), rootLink); err != nil {
		t.Fatal(err)
	}
	options = validInstallOptions(rootLink)
	if _, err := InspectRoot(options); err == nil || !strings.Contains(err.Error(), "Symlinked") {
		t.Fatalf("symlinked root error = %v", err)
	}
}

func TestInspectRootResumeAndMismatch(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := privateDir(t, filepath.Join(base, "relay"))
	options := validInstallOptions(root)
	marker, err := encodeSetupMarker(setupMarkerFor(options))
	if err != nil {
		t.Fatal(err)
	}
	markerPath := filepath.Join(root, ".setup.json")
	privateFile(t, markerPath, marker)
	if _, err := InspectRoot(options); err != nil {
		t.Fatalf("matching marker rejected: %v", err)
	}
	if !markerMatches(marker, setupMarkerFor(options)) {
		t.Fatal("encoded marker did not match")
	}
	if markerMatches(append(append([]byte{}, marker...), []byte("{}")...), setupMarkerFor(options)) {
		t.Fatal("trailing JSON was accepted")
	}
	extra := bytes.Replace(marker, []byte("{"), []byte(`{"extra":true,`), 1)
	if markerMatches(extra, setupMarkerFor(options)) {
		t.Fatal("unknown marker field was accepted")
	}
	auto := options
	auto.AutoPort = true
	if markerMatches(marker, setupMarkerFor(auto)) {
		t.Fatal("marker without auto_port matched auto-port setup")
	}
	other := options
	other.ExpectedStateID = strings.Repeat("b", 64)
	if _, err := InspectRoot(other); err == nil || !strings.Contains(err.Error(), "already exists") {
		t.Fatalf("different identity error = %v", err)
	}
	if err := os.Remove(markerPath); err != nil {
		t.Fatal(err)
	}
	if _, err := InspectRoot(options); err == nil || !strings.Contains(err.Error(), "already exists") {
		t.Fatalf("directory without marker error = %v", err)
	}
	if _, err := os.Stat(markerPath); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("inspect recreated the marker")
	}
	public := privateDir(t, filepath.Join(base, "public"))
	if err := os.Chmod(public, 0755); err != nil {
		t.Fatal(err)
	}
	publicOptions := validInstallOptions(public)
	if _, err := InspectRoot(publicOptions); err == nil || !strings.Contains(err.Error(), "private directory") {
		t.Fatalf("public directory error = %v", err)
	}
}

func TestPublishFileNeverReplaces(t *testing.T) {
	base := t.TempDir()
	path := filepath.Join(base, "file")
	if err := publishFile(path, []byte("one"), 0600); err != nil {
		t.Fatalf("publish new file: %v", err)
	}
	info, err := os.Stat(path)
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatalf("published mode = %v, %v", info.Mode(), err)
	}
	if err := publishFile(path, []byte("one"), 0600); err != nil {
		t.Fatalf("republish identical file: %v", err)
	}
	if err := publishFile(path, []byte("two"), 0600); err == nil || !strings.Contains(err.Error(), "differs") {
		t.Fatalf("different content error = %v", err)
	}
	data, err := os.ReadFile(path)
	if err != nil || string(data) != "one" {
		t.Fatalf("original content changed: %q %v", data, err)
	}
	link := filepath.Join(base, "link")
	if err := os.Symlink(path, link); err != nil {
		t.Fatal(err)
	}
	if err := publishFile(link, []byte("one"), 0600); err == nil {
		t.Fatal("symlinked destination was accepted")
	}
	public := privateFile(t, filepath.Join(base, "public"), []byte("one"))
	if err := os.Chmod(public, 0644); err != nil {
		t.Fatal(err)
	}
	if err := publishFile(public, []byte("one"), 0600); !errors.Is(err, errPrivateFile) {
		t.Fatalf("public destination error = %v", err)
	}
}

func TestExpandUser(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", base)
	got, err := expandUser("~/relay")
	if err != nil || got != filepath.Join(base, "relay") {
		t.Fatalf("expand ~/relay = %q, %v", got, err)
	}
	got, err = expandUser("~")
	if err != nil || got != base {
		t.Fatalf("expand ~ = %q, %v", got, err)
	}
	got, err = expandUser("relative")
	if err != nil || got != "relative" {
		t.Fatalf("expand relative = %q, %v", got, err)
	}
}
