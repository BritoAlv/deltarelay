// Command deltarelay-recover ensures or restarts an existing remote relay
// deployment. It is uploaded next to the relay and is the SSH provider's
// recovery entry point; it never initializes or resets a store.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"

	"deltarelay/internal/remote"
)

func main() {
	os.Exit(run(os.Args[1:], os.Stdout, os.Stderr))
}

func run(args []string, stdout, stderr io.Writer) int {
	flags := flag.NewFlagSet("deltarelay-recover", flag.ContinueOnError)
	flags.SetOutput(stderr)
	flags.Usage = func() {
		fmt.Fprintln(stderr, "Usage: deltarelay-recover --root DIR --expected-state-id HEX [--port PORT] [--auto-port] [--restart]")
		flags.PrintDefaults()
	}
	root := flags.String("root", "", "existing private deployment directory")
	expected := flags.String("expected-state-id", "", "pinned 64-lowercase-hex relay identity")
	port := flags.Int("port", remote.DefaultRecoverPort, "loopback relay port")
	autoPort := flags.Bool("auto-port", false, "use the port recorded by SSH setup")
	restart := flags.Bool("restart", false, "explicit disruptive restart; never reset the existing store")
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
	if *root == "" || *expected == "" {
		fmt.Fprintln(stderr, "deltarelay-recover: --root and --expected-state-id are required")
		return 2
	}
	if *port < 1 || *port > 65535 {
		fmt.Fprintln(stderr, "deltarelay-recover: port must be between 1 and 65535")
		return 2
	}
	result, err := remote.Recover(context.Background(), remote.RecoverOptions{
		Root:            *root,
		ExpectedStateID: *expected,
		Port:            *port,
		AutoPort:        *autoPort,
		Restart:         *restart,
	})
	encoder := json.NewEncoder(stdout)
	if err != nil {
		encoder.Encode(map[string]string{"error": err.Error()})
		return remote.ExitCode(err)
	}
	if err := encoder.Encode(result); err != nil {
		fmt.Fprintf(stderr, "deltarelay-recover: %v\n", err)
		return 73
	}
	return 0
}
