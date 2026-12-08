package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestRunCheckIsReadOnly(t *testing.T) {
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	identity := strings.Repeat("a", 64)
	var stdout, stderr bytes.Buffer
	code := run([]string{"--root", root, "--expected-state-id", identity, "--port", "24600", "--check"}, strings.NewReader(""), &stdout, &stderr)
	if code != 0 {
		t.Fatalf("check exit = %d, stderr = %s", code, stderr.String())
	}
	var output map[string]string
	if err := json.Unmarshal(stdout.Bytes(), &output); err != nil {
		t.Fatalf("check output %q: %v", stdout.String(), err)
	}
	if output["system"] != "Linux" || output["machine"] == "" || output["root"] != root {
		t.Fatalf("check output = %+v", output)
	}
	if _, err := os.Lstat(root); !os.IsNotExist(err) {
		t.Fatalf("check created the root: %v", err)
	}
}

func TestRunRejectsUsageAndInvalidDestination(t *testing.T) {
	var stdout, stderr bytes.Buffer
	if code := run(nil, strings.NewReader(""), &stdout, &stderr); code != 2 {
		t.Fatalf("missing flags exit = %d", code)
	}
	base := t.TempDir()
	t.Setenv("HOME", filepath.Join(base, "home"))
	root := filepath.Join(base, "relay")
	var out2, err2 bytes.Buffer
	code := run([]string{"--root", root, "--expected-state-id", strings.Repeat("A", 64), "--port", "24601", "--check"}, strings.NewReader(""), &out2, &err2)
	if code != 1 || !strings.Contains(err2.String(), "Remote setup failed") {
		t.Fatalf("invalid identity exit = %d, stderr = %q", code, err2.String())
	}
}
