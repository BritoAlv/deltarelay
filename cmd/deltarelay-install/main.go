// Command deltarelay-install performs the one-time setup of a private remote
// relay deployment. The tar payload is read from stdin so secrets never appear
// in process arguments.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"runtime"
	"syscall"

	"deltarelay/internal/remote"
)

func main() {
	// Match the reference installer: every newly created path is private even
	// if the invoking SSH session has a permissive umask.
	syscall.Umask(0o077)
	os.Exit(run(os.Args[1:], os.Stdin, os.Stdout, os.Stderr))
}

func run(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet("deltarelay-install", flag.ContinueOnError)
	flags.SetOutput(stderr)
	flags.Usage = func() {
		fmt.Fprintln(stderr, "Usage: deltarelay-install --root DIR --expected-state-id HEX --port PORT [--auto-port] [--check]")
		flags.PrintDefaults()
	}
	root := flags.String("root", "", "new private deployment directory")
	expected := flags.String("expected-state-id", "", "pinned 64-lowercase-hex relay identity")
	port := flags.Int("port", 0, "loopback relay port (1024-65535)")
	autoPort := flags.Bool("auto-port", false, "select an available loopback port near the requested one")
	check := flags.Bool("check", false, "read-only destination and platform check")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return 0
		}
		return 2
	}
	if flags.NArg() != 0 {
		flags.Usage()
		return 2
	}
	portSet := false
	flags.Visit(func(current *flag.Flag) {
		if current.Name == "port" {
			portSet = true
		}
	})
	if *root == "" || *expected == "" || !portSet {
		fmt.Fprintln(stderr, "deltarelay-install: --root, --expected-state-id and --port are required")
		return 2
	}
	options := remote.InstallOptions{
		Root:            *root,
		ExpectedStateID: *expected,
		Port:            *port,
		AutoPort:        *autoPort,
	}
	encoder := json.NewEncoder(stdout)
	if *check {
		resolved, err := remote.InspectRoot(options)
		if err != nil {
			fmt.Fprintf(stderr, "Remote setup failed: %v\n", err)
			return 1
		}
		system, machine := platform()
		if err := encoder.Encode(map[string]string{"system": system, "machine": machine, "root": resolved}); err != nil {
			fmt.Fprintf(stderr, "Remote setup failed: %v\n", err)
			return 1
		}
		return 0
	}
	result, err := remote.Install(context.Background(), options, stdin)
	if err != nil {
		fmt.Fprintf(stderr, "Remote setup failed: %v\n", err)
		return 1
	}
	if err := encoder.Encode(result); err != nil {
		fmt.Fprintf(stderr, "Remote setup failed: %v\n", err)
		return 1
	}
	return 0
}

// platform reports the names the existing SSH onboarding preflight expects:
// Linux and uname-style machine values. The target binaries are Linux-only.
func platform() (string, string) {
	system := runtime.GOOS
	if system == "linux" {
		system = "Linux"
	}
	machine := runtime.GOARCH
	switch machine {
	case "amd64":
		machine = "x86_64"
	case "arm64":
		machine = "aarch64"
	}
	return system, machine
}
