// Package buildinfo reports the identity of the running DeltaRelay engine.
package buildinfo

import (
	"runtime/debug"
	"strings"
)

// Version is the semantic version shown by the CLI and the dashboard.
const Version = "0.3.0"

// Info is the subset of Go build metadata that identifies a binary.
type Info struct {
	Version    string `json:"version"`
	Commit     string `json:"commit,omitempty"`
	CommitTime string `json:"commit_time,omitempty"`
	Modified   bool   `json:"modified"`
}

// Current reads the VCS metadata embedded by go build.
func Current() Info {
	build, ok := debug.ReadBuildInfo()
	if !ok {
		return Info{Version: Version}
	}
	return fromBuildInfo(build)
}

func fromBuildInfo(build *debug.BuildInfo) Info {
	info := Info{Version: Version}
	if build == nil {
		return info
	}
	for _, setting := range build.Settings {
		switch setting.Key {
		case "vcs.revision":
			info.Commit = setting.Value
		case "vcs.time":
			info.CommitTime = setting.Value
		case "vcs.modified":
			info.Modified = strings.EqualFold(setting.Value, "true")
		}
	}
	return info
}
