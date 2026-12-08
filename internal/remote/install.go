package remote

import (
	"archive/tar"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"regexp"
)

const setupMarkerVersion = 1

var identityPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)

// InstallOptions describes one remote deployment destination and identity.
type InstallOptions struct {
	Root            string
	ExpectedStateID string
	Port            int
	AutoPort        bool
}

// InstallResult is the installer's JSON response. RemotePort is present only
// when auto-port setup assigned a listener port.
type InstallResult struct {
	StateID    string `json:"state_id"`
	Root       string `json:"root"`
	RemotePort int    `json:"remote_port,omitempty"`
}

type setupMarker struct {
	Version  int    `json:"version"`
	StateID  string `json:"state_id"`
	Port     int    `json:"port"`
	AutoPort bool   `json:"auto_port,omitempty"`
}

type payloadSpec struct {
	Name  string
	Limit int64
	Mode  os.FileMode
}

// The archive order is also the publication order, matching the reference
// installer's deterministic tar payload.
var payloadSpecs = []payloadSpec{
	{Name: "deltarelay", Limit: 64 << 20, Mode: 0700},
	{Name: "deltarelay-recover", Limit: 64 << 20, Mode: 0700},
	{Name: "relay.token", Limit: 4096, Mode: 0600},
	{Name: "upstreams.json", Limit: 65536, Mode: 0600},
}

func setupMarkerFor(opts InstallOptions) setupMarker {
	return setupMarker{
		Version:  setupMarkerVersion,
		StateID:  opts.ExpectedStateID,
		Port:     opts.Port,
		AutoPort: opts.AutoPort,
	}
}

func encodeSetupMarker(marker setupMarker) ([]byte, error) {
	return json.Marshal(marker)
}

// markerMatches accepts the same semantic marker produced by this installer.
// It rejects unknown fields, missing fields, and trailing values so a
// different deployment can never be adopted by accident.
func markerMatches(data []byte, want setupMarker) bool {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	var got setupMarker
	if err := decoder.Decode(&got); err != nil {
		return false
	}
	if err := decoder.Decode(new(any)); !errors.Is(err, io.EOF) {
		return false
	}
	return got == want
}

// InspectRoot validates a destination without modifying it. The install
// command uses it for --check; Install calls it before creating anything.
func InspectRoot(opts InstallOptions) (string, error) {
	root, _, err := inspectRoot(opts)
	return root, err
}

func inspectRoot(opts InstallOptions) (string, []byte, error) {
	if !identityPattern.MatchString(opts.ExpectedStateID) || opts.Port < 1024 || opts.Port > 65535 {
		return "", nil, errors.New("Invalid setup identity or port")
	}
	root, err := absoluteUserPath(opts.Root)
	if err != nil {
		return "", nil, err
	}
	home, homeErr := absoluteUserPath("~")
	if root == string(filepath.Separator) || (homeErr == nil && root == home) {
		return "", nil, errors.New("Choose a new deployment directory, not a home/root directory")
	}
	if err := rejectSymlinkedComponents(root); err != nil {
		return "", nil, err
	}
	marker := setupMarkerFor(opts)
	encoded, err := encodeSetupMarker(marker)
	if err != nil {
		return "", nil, err
	}
	_, err = os.Lstat(root)
	switch {
	case err == nil:
		if err := privateDirectory(root, "Expected an owned private directory; no existing files changed"); err != nil {
			return "", nil, err
		}
		existing, readErr := readPrivateFile(filepath.Join(root, ".setup.json"), 4096)
		if readErr != nil {
			if errors.Is(readErr, os.ErrNotExist) {
				return "", nil, errors.New("Remote directory already exists; choose a new directory. No deployment was overwritten")
			}
			return "", nil, readErr
		}
		if !markerMatches(existing, marker) {
			return "", nil, errors.New("Remote directory already exists; choose a new directory. No deployment was overwritten")
		}
	case errors.Is(err, os.ErrNotExist):
	default:
		return "", nil, err
	}
	return root, encoded, nil
}

// Install creates or resumes exactly one deployment, then runs recovery while
// holding the recovery lock. It never replaces an existing deployment file.
func Install(ctx context.Context, opts InstallOptions, payload io.Reader) (InstallResult, error) {
	return installWithEnsure(ctx, opts, payload, Ensure)
}

// installWithEnsure is the testable form of Install. Production callers pass
// the real Ensure implementation; tests can observe publication without
// starting a relay.
func installWithEnsure(ctx context.Context, opts InstallOptions, payload io.Reader, start ensureRelayFunc) (InstallResult, error) {
	root, marker, err := inspectRoot(opts)
	if err != nil {
		return InstallResult{}, err
	}
	if err := os.MkdirAll(filepath.Dir(root), 0700); err != nil {
		return InstallResult{}, err
	}
	if err := os.Mkdir(root, 0700); err != nil {
		if !errors.Is(err, os.ErrExist) {
			return InstallResult{}, err
		}
		// A concurrent creator must pass the same resume verification.
		if _, _, err := inspectRoot(opts); err != nil {
			return InstallResult{}, err
		}
	} else if err := syncDirectory(filepath.Dir(root)); err != nil {
		return InstallResult{}, err
	}
	if err := privateDirectory(root, "Expected an owned private directory; no existing files changed"); err != nil {
		return InstallResult{}, err
	}
	lock, err := privateLock(filepath.Join(root, ".setup.lock"))
	if err != nil {
		return InstallResult{}, fmt.Errorf("remote setup lock: %w", err)
	}
	defer lock.Close()
	markerPath := filepath.Join(root, ".setup.json")
	if _, statErr := os.Lstat(markerPath); statErr == nil {
		// Revalidate under the setup lock so a concurrent creator between
		// inspectRoot and here can never slip in a different marker.
		existing, readErr := readPrivateFile(markerPath, 4096)
		if readErr != nil {
			return InstallResult{}, readErr
		}
		if !markerMatches(existing, setupMarkerFor(opts)) {
			return InstallResult{}, errors.New("Existing deployment file differs; nothing was replaced")
		}
	} else if errors.Is(statErr, os.ErrNotExist) {
		if err := publishFile(markerPath, marker, 0600); err != nil {
			return InstallResult{}, err
		}
	} else {
		return InstallResult{}, statErr
	}
	// An existing marker is deliberately not rewritten: a marker produced by
	// the reference installer differs only in JSON whitespace and must still
	// resume.
	files, err := readPayload(payload)
	if err != nil {
		return InstallResult{}, err
	}
	for _, spec := range payloadSpecs {
		if err := publishFile(filepath.Join(root, spec.Name), files[spec.Name], spec.Mode); err != nil {
			return InstallResult{}, err
		}
	}
	data := filepath.Join(root, "cache")
	for _, directory := range []string{data, filepath.Join(data, "mailbox")} {
		if err := os.Mkdir(directory, 0700); err != nil && !errors.Is(err, os.ErrExist) {
			return InstallResult{}, err
		}
		if err := privateDirectory(directory, "Expected an owned private directory; no existing files changed"); err != nil {
			return InstallResult{}, err
		}
	}
	identity, err := json.Marshal(opts.ExpectedStateID)
	if err != nil {
		return InstallResult{}, err
	}
	if err := publishFile(filepath.Join(data, "mailbox", "identity.json"), identity, 0600); err != nil {
		return InstallResult{}, err
	}
	// The relay requires this lock to exist before recovery opens it.
	if err := createPrivateFile(filepath.Join(data, ".server.lock")); err != nil {
		return InstallResult{}, err
	}
	recoveryLock, err := privateLock(filepath.Join(root, ".recovery.lock"))
	if err != nil {
		return InstallResult{}, fmt.Errorf("remote recovery lock: %w", err)
	}
	defer recoveryLock.Close()
	if start == nil {
		start = Ensure
	}
	result, err := start(ctx, root, opts.ExpectedStateID, opts.Port, opts.AutoPort)
	if err != nil {
		return InstallResult{}, err
	}
	response := InstallResult{StateID: result.StateID, Root: root}
	if opts.AutoPort {
		response.RemotePort = result.Port
	}
	return response, nil
}

// readPayload accepts exactly the four named regular files, each within its
// size limit, with no duplicates or additional entries.
func readPayload(payload io.Reader) (map[string][]byte, error) {
	limits := make(map[string]payloadSpec, len(payloadSpecs))
	for _, spec := range payloadSpecs {
		limits[spec.Name] = spec
	}
	files := make(map[string][]byte, len(payloadSpecs))
	archive := tar.NewReader(payload)
	for {
		header, err := archive.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, fmt.Errorf("Invalid setup archive entry: %w", err)
		}
		spec, allowed := limits[header.Name]
		if !allowed || (header.Typeflag != tar.TypeReg && header.Typeflag != tar.TypeRegA) || header.Size <= 0 || header.Size > spec.Limit {
			return nil, errors.New("Invalid setup archive entry")
		}
		if _, duplicate := files[header.Name]; duplicate {
			return nil, errors.New("Invalid setup archive entry")
		}
		data, err := io.ReadAll(io.LimitReader(archive, spec.Limit+1))
		if err != nil || int64(len(data)) != header.Size || int64(len(data)) > spec.Limit {
			return nil, errors.New("Invalid setup archive entry")
		}
		files[header.Name] = data
	}
	for _, spec := range payloadSpecs {
		if _, present := files[spec.Name]; !present {
			return nil, errors.New("Incomplete setup archive")
		}
	}
	return files, nil
}
