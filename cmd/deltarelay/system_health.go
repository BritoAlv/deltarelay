package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"io"

	"deltarelay/internal/dashboard"
)

// system-health is the supervisor's one-shot health collector.
func systemHealthCommand(ctx context.Context, args []string, stdout, stderr io.Writer) error {
	flags := flag.NewFlagSet("system-health", flag.ContinueOnError)
	flags.SetOutput(stderr)
	source := flags.String("source", "", "gateway, auth, or usage")
	origin := flags.String("gateway", defaultGatewayOrigin, "loopback gateway")
	tokenFile := flags.String("local-token-file", "", "private local token file")
	service := flags.String("opencode-service-file", "", "private service registration")
	integration := flags.String("auth-integration", dashboard.DefaultAuthIntegration, "OAuth integration to check")
	scope := flags.String("account-scope", "", "per-supervisor identifier scope")
	keysOnly := flags.Bool("keys-only", false, "read OpenCode Go API keys without the Console fallback")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return nil
		}
		return err
	}
	if flags.NArg() != 0 {
		return errors.New("unexpected health collector arguments")
	}
	var result any
	var err error
	switch *source {
	case "gateway":
		var token string
		token, err = readToken(*tokenFile, "DELTARELAY_LOCAL_TOKEN")
		if err == nil {
			result, err = dashboard.CollectGatewayHealth(ctx, *origin, token)
		} else {
			err = errors.New("gateway_configuration")
		}
	case "auth", "usage":
		if *service == "" || *scope == "" {
			return errors.New("invalid OpenCode health collector configuration")
		}
		result, err = dashboard.CollectOpenCodeHealth(ctx, *source, *service, *integration, *scope, *keysOnly)
	default:
		return errors.New("invalid health source")
	}
	// Failures on a known source are valid observations with stable codes.
	if err != nil {
		reason := err.Error()
		if *source == "auth" {
			reason = "auth_unavailable"
		}
		result = map[string]string{"error": reason}
	}
	return json.NewEncoder(stdout).Encode(result)
}
