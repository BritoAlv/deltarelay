package main

import (
	"path/filepath"
	"reflect"
	"testing"
)

func TestSanitizeEnvironmentDropsInheritedBundleState(t *testing.T) {
	environment := []string{
		"PATH=/usr/bin:/bin",
		"_PYI_APPLICATION_HOME_DIR=/tmp/_MEI00099999AaBbCc",
		"_PYI_ARCHIVE_FILE=/opt/deltarelay/bin/deltarelay-python",
		"_PYI_LINUX_PROCESS_NAME=deltarelay",
		"_PYI_PARENT_PROCESS_LEVEL=0",
		"_PYI_SPLASH_IPC=0",
		"_MEIPASS=/tmp/_MEI00099999AaBbCc",
		"_MEIPASS2=/tmp/_MEI00099999AaBbCc",
		"PYTHONHOME=/opt/python",
		"PYTHONPATH=/opt/python/lib",
		"LD_LIBRARY_PATH=/tmp/_MEI00099999AaBbCc:/opt/lib::/usr/local/lib",
		"PYINSTALLER_RESET_ENVIRONMENT=0",
		"HOME=/home/test",
	}

	got := sanitizeEnvironment(environment)
	want := []string{
		"PATH=/usr/bin:/bin",
		"LD_LIBRARY_PATH=/opt/lib:/usr/local/lib",
		"HOME=/home/test",
		"PYINSTALLER_RESET_ENVIRONMENT=1",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("sanitizeEnvironment() = %#v, want %#v", got, want)
	}
}

func TestSanitizeEnvironmentPreservesUserEntriesAndUnrelatedVariables(t *testing.T) {
	environment := []string{
		"LD_LIBRARY_PATH=/opt/app/lib:/usr/lib/x86_64-linux-gnu",
		"PYTHONPATH=",
		"GOOD=value",
	}

	got := sanitizeEnvironment(environment)
	want := []string{
		"LD_LIBRARY_PATH=/opt/app/lib:/usr/lib/x86_64-linux-gnu",
		"GOOD=value",
		"PYINSTALLER_RESET_ENVIRONMENT=1",
	}
	if !reflect.DeepEqual(got, want) {
		t.Fatalf("sanitizeEnvironment() = %#v, want %#v", got, want)
	}
}

func TestSanitizeEnvironmentRemovesAnEmptyOrMEIOnlyLibraryPath(t *testing.T) {
	for _, value := range []string{"", "/tmp/_MEIabc", "/tmp/_MEIabc:"} {
		t.Run(value, func(t *testing.T) {
			got := sanitizeEnvironment([]string{"LD_LIBRARY_PATH=" + value})
			want := []string{"PYINSTALLER_RESET_ENVIRONMENT=1"}
			if !reflect.DeepEqual(got, want) {
				t.Fatalf("sanitizeEnvironment() = %#v, want %#v", got, want)
			}
		})
	}
}

func TestBundlePathUsesTheSiblingPythonBundle(t *testing.T) {
	executable := filepath.Join("/opt/deltarelay", "current", "bin", "deltarelay")
	want := filepath.Join("/opt/deltarelay", "current", "bin", "deltarelay-python")
	if got := bundlePath(executable); got != want {
		t.Fatalf("bundlePath() = %q, want %q", got, want)
	}
}
