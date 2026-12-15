package dashboard

import (
	"testing"

	"deltarelay/internal/gateway"
)

func validHealthTestResult() SystemHealth {
	checked := "2026-01-02T03:04:05Z"
	return SystemHealth{
		ContractVersion: 1,
		CollectedAt:     checked,
		Connection:      "connected",
		Network: &HealthNetwork{
			CollectedAt: checked,
			Remote:      RemoteStatus{ID: "host", Label: "Remote host", HostState: "running", Capabilities: []string{}},
		},
		Summary:     "ok",
		Diagnostics: DiagnosticObservation{State: "ready", CheckedAt: &checked, Snapshot: &gateway.HealthSnapshot{}},
		Auth:        AuthStatus{State: "valid"},
		GoUsage: UsageObservation{
			State:              "not_configured",
			GoUsageObservation: GoUsageObservation{Accounts: []GoAccountUsage{}},
		},
	}
}

func boolPointer(value bool) *bool { return &value }

func TestValidHealthChecksSystemConnectedConsistency(t *testing.T) {
	cases := []struct {
		name            string
		connection      string
		systemConnected *bool
		want            bool
	}{
		{name: "absent", connection: "remote_stopped", systemConnected: nil, want: true},
		{name: "connected true", connection: "connected", systemConnected: boolPointer(true), want: true},
		{name: "connected false", connection: "connected", systemConnected: boolPointer(false), want: false},
		{name: "not ready false", connection: "not_ready", systemConnected: boolPointer(false), want: true},
		{name: "not ready true", connection: "not_ready", systemConnected: boolPointer(true), want: false},
		{name: "remote stopped false", connection: "remote_stopped", systemConnected: boolPointer(false), want: true},
		{name: "remote stopped true", connection: "remote_stopped", systemConnected: boolPointer(true), want: false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			result := validHealthTestResult()
			result.Connection = tc.connection
			result.SystemConnected = tc.systemConnected
			if got := validHealth(result); got != tc.want {
				t.Fatalf("validHealth(%s, %v) = %v, want %v", tc.connection, tc.systemConnected, got, tc.want)
			}
		})
	}
}
