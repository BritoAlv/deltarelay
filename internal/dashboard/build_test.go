package dashboard

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"deltarelay/internal/buildinfo"
)

func TestBuildEndpointReportsTheRunningEngineWithoutTheGateway(t *testing.T) {
	var calls atomic.Int32
	remote := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { calls.Add(1) }))
	defer remote.Close()
	h := newHandler(t, remote.URL)

	response := httptest.NewRecorder()
	h.ServeHTTP(response, httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8790/api/build", nil))
	var info buildinfo.Info
	if response.Code != http.StatusOK || response.Header().Get("Content-Type") != "application/json" ||
		json.Unmarshal(response.Body.Bytes(), &info) != nil || info.Version != buildinfo.Version {
		t.Fatalf("bad build response: %d %v %s", response.Code, response.Header(), response.Body)
	}
	if response.Header().Get("Cache-Control") != "no-store" {
		t.Fatal("build metadata must not be cached")
	}

	head := httptest.NewRecorder()
	h.ServeHTTP(head, httptest.NewRequest(http.MethodHead, "http://127.0.0.1:8790/api/build", nil))
	if head.Code != http.StatusOK || head.Body.Len() != 0 {
		t.Fatalf("bad HEAD response: %d %q", head.Code, head.Body)
	}

	post := httptest.NewRecorder()
	h.ServeHTTP(post, httptest.NewRequest(http.MethodPost, "http://127.0.0.1:8790/api/build", nil))
	if post.Code != http.StatusMethodNotAllowed {
		t.Fatalf("POST /api/build: got %d", post.Code)
	}
	if calls.Load() != 0 {
		t.Fatal("build metadata reached the gateway")
	}
}
