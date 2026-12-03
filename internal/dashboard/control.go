package dashboard

import (
	"bytes"
	"context"
	"crypto/subtle"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"regexp"
	"strings"
	"time"
	"unicode"
	"unicode/utf8"
)

type ComponentStatus struct {
	ID         string `json:"id"`
	Label      string `json:"label"`
	State      string `json:"state"`
	CanStart   bool   `json:"can_start"`
	CanRestart bool   `json:"can_restart"`
}

type RemoteStatus struct {
	ID           string   `json:"id"`
	Label        string   `json:"label"`
	HostState    string   `json:"host_state"`
	Capabilities []string `json:"capabilities"`
}

const systemVersionHeader = "X-DeltaRelay-System-Version"

type SystemRule struct {
	Available            bool   `json:"available"`
	Reason               string `json:"reason"`
	ConfirmationRequired bool   `json:"confirmation_required"`
}

type SystemOperation struct {
	ID        string `json:"id"`
	RequestID string `json:"request_id"`
	Target    string `json:"target"`
	Action    string `json:"action"`
	Status    string `json:"status"`
	Error     string `json:"error"`
}

type SettingsValues struct {
	AutoReconnect bool `json:"auto_reconnect"`
	AutoWake      bool `json:"auto_wake"`
}

type SystemSettings struct {
	ContractVersion      int                   `json:"contract_version"`
	Settings             SettingsValues        `json:"settings"`
	SettingsAvailability map[string]SystemRule `json:"settings_availability"`
}

type SystemRecovery struct {
	Busy            bool    `json:"busy"`
	Phase           string  `json:"phase"`
	Attempts        int     `json:"attempts"`
	LastError       string  `json:"last_error"`
	LastConnectedAt *string `json:"last_connected_at"`
	NextRetryAt     *string `json:"next_retry_at"`
}

type SystemStatus struct {
	Version              int                              `json:"version"`
	Managed              bool                             `json:"managed"`
	CollectedAt          string                           `json:"collected_at"`
	CSRFToken            string                           `json:"csrf_token"`
	Error                string                           `json:"error,omitempty"`
	Settings             SettingsValues                   `json:"settings"`
	Recovery             SystemRecovery                   `json:"recovery"`
	RelayState           string                           `json:"relay_state"`
	SystemConnected      *bool                            `json:"system_connected,omitempty"`
	InternetState        string                           `json:"internet_state"`
	InternetCheckedAt    *string                          `json:"internet_checked_at"`
	Remote               RemoteStatus                     `json:"remote"`
	Components           []ComponentStatus                `json:"components"`
	Auth                 AuthStatus                       `json:"auth"`
	Go                   *GoAllowance                     `json:"go,omitempty"`
	GoAccounts           []GoAccountUsage                 `json:"go_accounts,omitempty"`
	Topology             *TopologyStatus                  `json:"topology,omitempty"`
	ContractVersion      int                              `json:"contract_version,omitempty"`
	Connection           string                           `json:"connection,omitempty"`
	DashboardEnabled     *bool                            `json:"dashboard_enabled,omitempty"`
	ActionAvailability   map[string]map[string]SystemRule `json:"action_availability,omitempty"`
	SettingsAvailability map[string]SystemRule            `json:"settings_availability,omitempty"`
	LastOperation        *SystemOperation                 `json:"last_operation,omitempty"`
}

var remoteID = regexp.MustCompile(`^[a-z][a-z0-9_-]{0,63}$`)

func validRemote(remote RemoteStatus) bool {
	if !remoteID.MatchString(remote.ID) || utf8.RuneCountInString(remote.Label) == 0 || utf8.RuneCountInString(remote.Label) > 80 || len(remote.Capabilities) > 4 || remote.Capabilities == nil {
		return false
	}
	for _, r := range remote.Label {
		if unicode.IsControl(r) {
			return false
		}
	}
	switch remote.HostState {
	case "running", "stopped", "starting", "stopping", "unknown":
	default:
		return false
	}
	seen := map[string]bool{}
	for _, capability := range remote.Capabilities {
		switch capability {
		case "relay.ensure", "relay.restart", "host.wake", "host.stop":
		default:
			return false
		}
		if seen[capability] {
			return false
		}
		seen[capability] = true
	}
	return true
}

func controlClient(socket string) *http.Client {
	transport := &http.Transport{DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", socket)
	}}
	return &http.Client{Transport: transport, Timeout: 2 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func (h *Handler) supervisorRequest(ctx context.Context, method, path string, body []byte, versioned bool) (*http.Response, error) {
	request, err := http.NewRequestWithContext(ctx, method, "http://supervisor"+path, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	if body != nil {
		request.Header.Set("Content-Type", "application/json")
	}
	if versioned {
		request.Header.Set(systemVersionHeader, "1")
	}
	if path == "/status" {
		request.Header.Set("X-DeltaRelay-Frontend", "dashboard")
	}
	return h.control.Do(request)
}

func (h *Handler) supervisorStatus(ctx context.Context, versioned bool) SystemStatus {
	result := SystemStatus{Version: 2, CollectedAt: time.Now().UTC().Format(time.RFC3339), Components: []ComponentStatus{}, Error: "controls_not_configured", Remote: RemoteStatus{ID: "configured", Label: "Remote host", HostState: "unknown", Capabilities: []string{}}}
	if h.control != nil {
		result.Error = "supervisor_unavailable"
		response, err := h.supervisorRequest(ctx, http.MethodGet, "/status", nil, versioned)
		if err == nil {
			defer response.Body.Close()
			data, readErr := io.ReadAll(io.LimitReader(response.Body, 65537))
			if response.StatusCode == 200 && readErr == nil && len(data) <= 65536 {
				if state, ok := decodeSupervisorStatus(data); ok {
					result = state
				}
			}
		}
	}
	return result
}

func (h *Handler) system(w http.ResponseWriter, r *http.Request) {
	versioned := r.Header.Get(systemVersionHeader) == "1"
	result := h.supervisorStatus(r.Context(), versioned)
	result.CSRFToken = h.nonce
	if result.ContractVersion == 1 {
		// A current client gets provider readings from the shared health API.
		result.Auth = AuthStatus{State: "not_configured"}
	} else {
		result.Auth = h.authStatus(r.Context())
		result.Go, result.GoAccounts = h.goAllowances(r.Context())
	}
	w.Header().Set("Content-Type", "application/json")
	if r.Method != http.MethodHead {
		_ = json.NewEncoder(w).Encode(result)
	}
}

func (h *Handler) writeControl(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodPost {
		w.Header().Set("Allow", "POST")
		http.Error(w, "POST required", http.StatusMethodNotAllowed)
		return
	}
	if r.URL.RawQuery != "" || r.URL.Fragment != "" {
		http.Error(w, "query parameters are not accepted", http.StatusBadRequest)
		return
	}
	// Unlike read-only diagnostics, actions require an exact Origin and an
	// unpredictable per-process nonce. Never put service tokens in browser storage.
	if r.Header.Get("Origin") != "http://"+r.Host || r.Header.Get("Content-Type") != "application/json" || subtle.ConstantTimeCompare([]byte(r.Header.Get("X-DeltaRelay-Control")), []byte(h.nonce)) != 1 {
		http.Error(w, "same-origin control authorization required", http.StatusForbidden)
		return
	}
	if h.control == nil {
		writeUnavailable(w, 503, "controls_not_configured")
		return
	}
	data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 4096))
	if err != nil {
		writeUnavailable(w, 400, "invalid_request")
		return
	}
	path := "/action"
	if r.URL.Path == "/api/system/settings" {
		path = "/settings"
	} else if r.URL.Path == "/api/system/setup" {
		path = "/setup"
	}
	// The supervisor validates fixed schemas, including the setup destination.
	// No shell commands, incoming headers, or queries follow.
	versioned := r.Header.Get(systemVersionHeader) == "1"
	response, err := h.supervisorRequest(r.Context(), http.MethodPost, path, data, versioned)
	if err != nil {
		writeUnavailable(w, 503, "supervisor_unavailable")
		return
	}
	defer response.Body.Close()
	reply, err := io.ReadAll(io.LimitReader(response.Body, 4097))
	if err != nil || len(reply) > 4096 {
		writeUnavailable(w, 502, "invalid_supervisor_response")
		return
	}
	status := response.StatusCode
	if status == 200 && versioned && path == "/settings" {
		if state, ok := decodeSystemSettings(reply); ok {
			w.Header().Set("Content-Type", "application/json")
			_ = json.NewEncoder(w).Encode(state)
		} else {
			writeUnavailable(w, 502, "invalid_supervisor_response")
		}
		return
	}
	if status != 202 && status != 400 && status != 409 {
		writeUnavailable(w, 502, "supervisor_unavailable")
		return
	}
	var answer struct {
		Accepted        bool   `json:"accepted"`
		Error           string `json:"error,omitempty"`
		ContractVersion int    `json:"contract_version,omitempty"`
		OperationID     string `json:"operation_id,omitempty"`
	}
	if json.Unmarshal(reply, &answer) != nil || status == 202 &&
		(!answer.Accepted || versioned && (answer.ContractVersion != 1 || !recoveryOperationID.MatchString(answer.OperationID))) ||
		status != 202 && (answer.Error == "" || !safeCode.MatchString(answer.Error)) {
		writeUnavailable(w, 502, "invalid_supervisor_response")
		return
	}
	if !versioned {
		answer.ContractVersion, answer.OperationID = 0, ""
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(answer)
}

func (h *Handler) systemRead(w http.ResponseWriter, r *http.Request) {
	path := strings.TrimPrefix(r.URL.Path, "/api/system")
	if r.URL.RawQuery != "" || path != "/settings" && !recoveryOperationID.MatchString(strings.TrimPrefix(path, "/operations/")) {
		writeUnavailable(w, http.StatusBadRequest, "invalid_request")
		return
	}
	if h.control == nil {
		writeUnavailable(w, http.StatusServiceUnavailable, "controls_not_configured")
		return
	}
	response, err := h.supervisorRequest(r.Context(), http.MethodGet, path, nil, true)
	if err != nil {
		writeUnavailable(w, http.StatusServiceUnavailable, "supervisor_unavailable")
		return
	}
	defer response.Body.Close()
	if response.StatusCode == http.StatusNotFound {
		code := "unsupported_system_version"
		if path != "/settings" {
			code = "operation_not_found"
		}
		writeUnavailable(w, http.StatusNotFound, code)
		return
	}
	reply, err := io.ReadAll(io.LimitReader(response.Body, 4097))
	if err == nil && len(reply) <= 4096 && response.StatusCode == http.StatusOK {
		var data any
		if path == "/settings" {
			if settings, ok := decodeSystemSettings(reply); ok {
				data = settings
			}
		} else {
			var result struct {
				SystemOperation
				ContractVersion int `json:"contract_version"`
			}
			if json.Unmarshal(reply, &result) == nil && result.ContractVersion == 1 &&
				validSystemOperation(&result.SystemOperation) && path == "/operations/"+result.ID {
				data = result
			}
		}
		if data != nil {
			w.Header().Set("Content-Type", "application/json")
			if r.Method != http.MethodHead {
				_ = json.NewEncoder(w).Encode(data)
			}
			return
		}
	}
	writeUnavailable(w, http.StatusBadGateway, "invalid_supervisor_response")
}
