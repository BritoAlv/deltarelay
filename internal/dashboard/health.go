package dashboard

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"time"

	"deltarelay/internal/gateway"
)

type GoUsageObservation struct {
	Allowance *GoAllowance     `json:"allowance"`
	Accounts  []GoAccountUsage `json:"accounts"`
}

// The collector can run without an HTTP listener or any dashboard assets.
// Cache keys stay between the collector and the supervisor; clients see only
// opaque account IDs. A changed secret invalidates the previous allowance.
type GoUsageCollection struct {
	GoUsageObservation
	CacheKeys map[string]string `json:"cache_keys"`
}

type DiagnosticObservation struct {
	State     string                  `json:"state"`
	CheckedAt *string                 `json:"checked_at"`
	Error     string                  `json:"error"`
	Snapshot  *gateway.HealthSnapshot `json:"snapshot"`
}

type UsageObservation struct {
	GoUsageObservation
	State     string  `json:"state"`
	CheckedAt *string `json:"checked_at"`
	Error     string  `json:"error"`
}

type HealthNetwork struct {
	CollectedAt       string         `json:"collected_at"`
	InternetState     string         `json:"internet_state"`
	InternetCheckedAt *string        `json:"internet_checked_at"`
	RelayState        string         `json:"relay_state"`
	Remote            RemoteStatus   `json:"remote"`
	Recovery          SystemRecovery `json:"recovery"`
	Settings          SettingsValues `json:"settings"`
}

type SystemHealth struct {
	ContractVersion     int                   `json:"contract_version"`
	CollectedAt         string                `json:"collected_at"`
	Connection          string                `json:"connection"`
	SystemConnected     *bool                 `json:"system_connected,omitempty"`
	Network             *HealthNetwork        `json:"network"`
	Summary             string                `json:"summary"`
	StorageNearCapacity bool                  `json:"storage_near_capacity"`
	Diagnostics         DiagnosticObservation `json:"diagnostics"`
	Auth                AuthStatus            `json:"auth"`
	GoUsage             UsageObservation      `json:"go_usage"`
}

func (h *Handler) systemHealth(w http.ResponseWriter, r *http.Request) {
	if r.URL.RawQuery != "" {
		writeUnavailable(w, http.StatusBadRequest, "invalid_request")
		return
	}
	if h.control != nil {
		response, err := h.supervisorRequest(r.Context(), http.MethodGet, "/health", nil, true)
		if err == nil {
			defer response.Body.Close()
			if response.StatusCode == http.StatusOK {
				data, readErr := io.ReadAll(io.LimitReader(response.Body, (1<<18)+1))
				var result SystemHealth
				if readErr != nil || len(data) > 1<<18 || json.Unmarshal(data, &result) != nil || !validHealth(result) {
					writeUnavailable(w, http.StatusBadGateway, "invalid_supervisor_response")
					return
				}
				writeHealth(w, r, result)
				return
			}
		}
	}
	// The standalone dashboard (or an older controller) still serves its
	// read-only diagnostics. A current managed deployment uses the socket above.
	writeHealth(w, r, h.standaloneHealth(r.Context()))
}

func writeHealth(w http.ResponseWriter, r *http.Request, result SystemHealth) {
	w.Header().Set("Content-Type", "application/json")
	if r.Method != http.MethodHead {
		_ = json.NewEncoder(w).Encode(result)
	}
}

func validHealth(result SystemHealth) bool {
	if !(result.ContractVersion == 1 && statusTimestamp(result.CollectedAt) && result.Network != nil &&
		statusTimestamp(result.Network.CollectedAt) && validRemote(result.Network.Remote) &&
		oneOf(result.Connection, "connected", "not_ready", "remote_stopped", "no_internet", "vps_unreachable", "unknown") &&
		(result.SystemConnected == nil || (result.Connection == "connected" || result.Connection == "not_ready") &&
			*result.SystemConnected == (result.Connection == "connected")) &&
		oneOf(result.Summary, "sampling", "unavailable", "stale", "not_ready", "remote_stopped", "no_internet", "unreachable", "forwarding_disabled", "attention", "ok") &&
		oneOf(result.Diagnostics.State, "sampling", "unavailable", "stale", "ready") &&
		nullableStatusTimestamp(result.Diagnostics.CheckedAt) && safeCode.MatchString(result.Diagnostics.Error) &&
		(result.Diagnostics.Snapshot != nil) == oneOf(result.Diagnostics.State, "stale", "ready") &&
		result.Auth.State != "" && safeCode.MatchString(result.Auth.State) &&
		oneOf(result.GoUsage.State, "sampling", "unavailable", "stale", "ready", "not_configured") && result.GoUsage.Accounts != nil) {
		return false
	}
	return true
}

func (h *Handler) standaloneHealth(ctx context.Context) SystemHealth {
	result := SystemHealth{ContractVersion: 1, CollectedAt: time.Now().UTC().Format(time.RFC3339), Connection: "unknown"}
	status := h.supervisorStatus(ctx, false)
	if status.Managed {
		result.Network = &HealthNetwork{CollectedAt: status.CollectedAt, InternetState: status.InternetState,
			InternetCheckedAt: status.InternetCheckedAt, RelayState: status.RelayState, Remote: status.Remote,
			Recovery: status.Recovery, Settings: status.Settings}
		switch {
		case status.RelayState == "connected":
			result.Connection = "connected"
		case status.Remote.HostState == "stopped":
			result.Connection = "remote_stopped"
		case status.RelayState == "unreachable" && status.InternetState == "unreachable":
			result.Connection = "no_internet"
		case status.RelayState == "unreachable" && status.InternetState == "connected":
			result.Connection = "vps_unreachable"
		}
	}
	result.Auth = h.authStatus(ctx)
	allowance, accounts := h.goAllowances(ctx)
	result.GoUsage = UsageObservation{
		State:              "not_configured",
		GoUsageObservation: GoUsageObservation{Allowance: allowance, Accounts: append([]GoAccountUsage{}, accounts...)},
	}
	if h.config.OpenCodeServiceFile != "" {
		h.usageMu.Lock()
		switch {
		case h.usageErr != nil && (allowance != nil || len(accounts) > 0):
			result.GoUsage.State = "stale"
		case h.usageErr != nil:
			result.GoUsage.State = "unavailable"
		case h.usageRefreshing && allowance == nil && len(accounts) == 0:
			result.GoUsage.State = "sampling"
		default:
			result.GoUsage.State = "ready"
		}
		h.usageMu.Unlock()
	}
	view, err := readGatewayHealth(ctx, h.client, h.config.GatewayURL, h.config.LocalToken)
	if err != nil {
		result.Diagnostics = DiagnosticObservation{State: "unavailable", Error: err.Error()}
		result.Summary = "unavailable"
		return result
	}
	checked := view.CollectedAt.Format(time.RFC3339Nano)
	result.Diagnostics = DiagnosticObservation{State: "ready", CheckedAt: &checked, Snapshot: view}
	relay := view.Relay.Health
	result.StorageNearCapacity = view.Relay.Reachable &&
		(relay.MaxCacheBytes > 0 && float64(relay.CacheBytes)/float64(relay.MaxCacheBytes) >= .85 ||
			relay.MaxResponseStorageBytes > 0 && float64(relay.ResponseStorageBytes)/float64(relay.MaxResponseStorageBytes) >= .85)
	switch {
	case result.Connection == "not_ready":
		result.Summary = "not_ready"
	case !view.Relay.Reachable && oneOf(result.Connection, "remote_stopped", "no_internet"):
		result.Summary = result.Connection
	case !view.Relay.Reachable:
		result.Summary = "unreachable"
	case !relay.Forwarding:
		result.Summary = "forwarding_disabled"
	case result.StorageNearCapacity || view.Gateway.ControlError != "" || view.Gateway.PendingCancellations > 0:
		result.Summary = "attention"
	default:
		result.Summary = "ok"
	}
	return result
}

func CollectOpenCodeHealth(ctx context.Context, source, service, integration, scope string, keysOnly bool) (any, error) {
	if integration == "" {
		integration = DefaultAuthIntegration
	}
	h := &Handler{client: readClient(), config: Config{OpenCodeServiceFile: service, AuthIntegration: integration}, nonce: scope}
	defer h.client.CloseIdleConnections()
	if source == "auth" {
		return h.readAuth(ctx)
	}
	if source != "usage" {
		return nil, errors.New("invalid_health_source")
	}
	allowance, accounts, err := h.readGoUsage(ctx, keysOnly)
	if err != nil {
		if errors.Is(err, errGoKeysNotConfigured) {
			return nil, errGoKeysNotConfigured
		}
		return nil, errors.New("usage_unavailable")
	}
	if allowance != nil {
		allowance.CheckedAt = time.Now().UTC()
	}
	result := GoUsageCollection{
		GoUsageObservation: GoUsageObservation{Allowance: allowance, Accounts: accounts},
		CacheKeys:          make(map[string]string, len(accounts)),
	}
	for _, account := range accounts {
		key := hmac.New(sha256.New, []byte(scope))
		_, _ = key.Write([]byte(account.ID))
		_, _ = key.Write(account.keyHash[:])
		result.CacheKeys[account.ID] = hex.EncodeToString(key.Sum(nil))
	}
	return result, nil
}

func CollectGatewayHealth(ctx context.Context, origin, token string) (*gateway.HealthSnapshot, error) {
	if !gatewayOrigin(origin) || token == "" {
		return nil, errors.New("gateway_configuration")
	}
	client := readClient()
	defer client.CloseIdleConnections()
	return readGatewayHealth(ctx, client, strings.TrimSuffix(origin, "/"), token)
}

var errHealthRouteMissing = errors.New("gateway_upgrade_required")

func readGatewayHealth(ctx context.Context, client *http.Client, origin, token string) (*gateway.HealthSnapshot, error) {
	report, err := gatewayHealthRequest(ctx, client, origin+"/diagnostics/health", token, 1<<18)
	if err == errHealthRouteMissing {
		// Older gateways already publish these fields alongside history. Only
		// the diagnostic projection is returned to the caller.
		return gatewayHealthRequest(ctx, client, origin+"/dashboard?compact=1", token, 8<<20)
	}
	return report, err
}

func gatewayHealthRequest(ctx context.Context, client *http.Client, url, token string, bound int64) (*gateway.HealthSnapshot, error) {
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, url, nil)
	if err != nil {
		return nil, errors.New("gateway_configuration")
	}
	request.Header.Set("X-DeltaRelay-Local-Token", token)
	response, err := client.Do(request)
	if err != nil {
		return nil, errors.New("gateway_unreachable")
	}
	defer response.Body.Close()
	switch response.StatusCode {
	case http.StatusOK:
	case http.StatusNotFound:
		return nil, errHealthRouteMissing
	case http.StatusUnauthorized:
		return nil, errors.New("gateway_authentication")
	default:
		return nil, errors.New("gateway_unavailable")
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, bound+1))
	if err != nil || int64(len(data)) > bound {
		return nil, errors.New("invalid_gateway_response")
	}
	var snapshot gateway.HealthSnapshot
	fields := statusFields(data, "gateway", "relay", "history", "providers")
	relay := statusFields(fields["relay"], "reachable", "latency_ms", "health")
	if fields == nil || statusFields(fields["gateway"], "started_at", "active", "concurrency", "pending_cancellations") == nil ||
		relay == nil || statusFields(relay["health"], "version", "forwarding", "state_id", "cache_bytes", "max_cache_bytes",
		"response_storage_bytes", "max_response_storage_bytes", "pending_cancellations") == nil ||
		statusFields(fields["history"], "persistent", "persistence_error") == nil ||
		json.Unmarshal(data, &snapshot) != nil || snapshot.Version != 1 || snapshot.CollectedAt.IsZero() || snapshot.Gateway.StartedAt.IsZero() ||
		snapshot.Gateway.Active < 0 || snapshot.Gateway.Concurrency < 0 || snapshot.Gateway.PendingCancellations < 0 ||
		snapshot.Relay.LatencyMS < 0 || snapshot.Relay.Health.CacheBytes < 0 || snapshot.Relay.Health.MaxCacheBytes < 0 ||
		snapshot.Relay.Health.ResponseStorageBytes < 0 || snapshot.Relay.Health.MaxResponseStorageBytes < 0 {
		return nil, errors.New("invalid_gateway_response")
	}
	return &snapshot, nil
}
