package buildinfo

import (
	"runtime/debug"
	"testing"
)

func TestFromBuildInfoReadsVCSMetadata(t *testing.T) {
	build := &debug.BuildInfo{Settings: []debug.BuildSetting{
		{Key: "vcs.revision", Value: "a2a24c2a33d7a0a1b6e726303c25e9b50af90af3"},
		{Key: "vcs.time", Value: "2026-12-08T22:25:12Z"},
		{Key: "vcs.modified", Value: "true"},
	}}
	got := fromBuildInfo(build)
	want := Info{
		Version:    Version,
		Commit:     "a2a24c2a33d7a0a1b6e726303c25e9b50af90af3",
		CommitTime: "2026-12-08T22:25:12Z",
		Modified:   true,
	}
	if got != want {
		t.Fatalf("fromBuildInfo() = %+v, want %+v", got, want)
	}
}

func TestFromBuildInfoWithoutVCSMetadata(t *testing.T) {
	for name, build := range map[string]*debug.BuildInfo{
		"nil":         nil,
		"no-settings": {},
	} {
		t.Run(name, func(t *testing.T) {
			if got := fromBuildInfo(build); got != (Info{Version: Version}) {
				t.Fatalf("fromBuildInfo() = %+v", got)
			}
		})
	}
}

func TestCurrentAlwaysReportsTheSemanticVersion(t *testing.T) {
	if got := Current(); got.Version != Version {
		t.Fatalf("Current().Version = %q, want %q", got.Version, Version)
	}
}
