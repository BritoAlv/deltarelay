package main

import (
	"bytes"
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
)

func TestRunMissingRootReportsJSONError(t *testing.T) {
	base := t.TempDir()
	var stdout, stderr bytes.Buffer
	code := run([]string{
		"--root", filepath.Join(base, "missing"),
		"--expected-state-id", strings.Repeat("a", 64),
	}, &stdout, &stderr)
	if code != 73 {
		t.Fatalf("missing root exit = %d, stderr = %q", code, stderr.String())
	}
	var response map[string]string
	if err := json.Unmarshal(stdout.Bytes(), &response); err != nil || response["error"] == "" {
		t.Fatalf("missing root output = %q, %v", stdout.String(), err)
	}
}

func TestRunRejectsUsageAndInvalidPort(t *testing.T) {
	var stdout, stderr bytes.Buffer
	if code := run(nil, &stdout, &stderr); code != 2 {
		t.Fatalf("missing flags exit = %d", code)
	}
	base := t.TempDir()
	stdout.Reset()
	stderr.Reset()
	if code := run([]string{
		"--root", base,
		"--expected-state-id", strings.Repeat("a", 64),
		"--port", "65536",
	}, &stdout, &stderr); code != 2 || !strings.Contains(stderr.String(), "between 1 and 65535") {
		t.Fatalf("invalid port exit = %d, stderr = %q", code, stderr.String())
	}
}
