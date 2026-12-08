// Command deltarelay-launch starts the packaged DeltaRelay Python bundle.
//
// The release keeps this launcher beside deltarelay-python. Shells started by
// a running one-file bundle can inherit PyInstaller's ephemeral _MEI
// environment. That environment is invalid once the parent bundle exits, so
// clear it before executing the Python bundle and let it unpack its own
// runtime.
package main

import (
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

const pythonBundleName = "deltarelay-python"

func main() {
	if err := run(os.Args); err != nil {
		fmt.Fprintf(os.Stderr, "deltarelay: %v\n", err)
		os.Exit(1)
	}
}

func run(argv []string) error {
	executable, err := os.Executable()
	if err != nil {
		return fmt.Errorf("cannot locate the launcher: %w", err)
	}
	bundle := bundlePath(executable)
	info, err := os.Stat(bundle)
	if err != nil {
		if errors.Is(err, os.ErrNotExist) {
			return fmt.Errorf("missing Python bundle %s", bundle)
		}
		return fmt.Errorf("cannot inspect Python bundle %s: %w", bundle, err)
	}
	if info.IsDir() {
		return fmt.Errorf("Python bundle %s is a directory", bundle)
	}
	if info.Mode()&0o111 == 0 {
		return fmt.Errorf("Python bundle %s is not executable", bundle)
	}
	args := make([]string, 0, len(argv))
	args = append(args, bundle)
	if len(argv) > 1 {
		args = append(args, argv[1:]...)
	}
	return syscall.Exec(bundle, args, sanitizeEnvironment(os.Environ()))
}

func bundlePath(executable string) string {
	return filepath.Join(filepath.Dir(executable), pythonBundleName)
}

// sanitizeEnvironment removes the state PyInstaller uses to hand its extracted
// runtime to an already-running one-file process. Real user entries in
// LD_LIBRARY_PATH are preserved; only paths naming an _MEI directory are
// dropped. PYINSTALLER_RESET_ENVIRONMENT is set as a second guard so the
// bootloader unconditionally unpacks a fresh runtime instead of inheriting a
// stale one.
func sanitizeEnvironment(environ []string) []string {
	result := make([]string, 0, len(environ)+1)
	for _, entry := range environ {
		key, value, found := strings.Cut(entry, "=")
		if found {
			if inheritedBundleVariable(key) {
				continue
			}
			if key == "LD_LIBRARY_PATH" {
				value = cleanLibraryPath(value)
				if value == "" {
					continue
				}
				entry = key + "=" + value
			}
		}
		result = append(result, entry)
	}
	return append(result, "PYINSTALLER_RESET_ENVIRONMENT=1")
}

func inheritedBundleVariable(key string) bool {
	if strings.HasPrefix(key, "_PYI_") {
		return true
	}
	switch key {
	case "_MEIPASS", "_MEIPASS2", "PYTHONHOME", "PYTHONPATH", "PYINSTALLER_RESET_ENVIRONMENT":
		return true
	}
	return false
}

func cleanLibraryPath(value string) string {
	parts := strings.Split(value, string(os.PathListSeparator))
	kept := make([]string, 0, len(parts))
	for _, part := range parts {
		if part == "" || strings.Contains(part, "_MEI") {
			continue
		}
		kept = append(kept, part)
	}
	return strings.Join(kept, string(os.PathListSeparator))
}
