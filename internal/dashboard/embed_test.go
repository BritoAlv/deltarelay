package dashboard

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/fstest"
)

func embeddedAssets() fstest.MapFS {
	assets := fstest.MapFS{
		"index.html":             &fstest.MapFile{Data: []byte("<!doctype html><title>DeltaRelay</title>"), Mode: 0o444},
		"_astro/app.js":          &fstest.MapFile{Data: []byte("export {}"), Mode: 0o444},
		"favicon.svg":            &fstest.MapFile{Data: []byte("<svg></svg>"), Mode: 0o444},
		"measurement/index.html": &fstest.MapFile{Data: []byte("<!doctype html><title>Measurement</title>"), Mode: 0o444},
		"sessions/index.html":    &fstest.MapFile{Data: []byte("<!doctype html><title>Sessions</title>"), Mode: 0o444},
		"controls/index.html":    &fstest.MapFile{Data: []byte("<!doctype html><title>Controls</title>"), Mode: 0o444},
		"system/index.html":      &fstest.MapFile{Data: []byte("<!doctype html><title>System</title>"), Mode: 0o444},
	}
	return assets
}

func TestEmbeddedAssetsServeDashboardPages(t *testing.T) {
	h, err := New(Config{GatewayURL: "http://127.0.0.1:8788", LocalToken: "local-token", AssetFS: embeddedAssets()})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(h.Close)
	for path, want := range map[string]string{
		"/":              "DeltaRelay",
		"/measurement/":  "Measurement",
		"/sessions":      "Sessions",
		"/controls/":     "Controls",
		"/system":        "System",
		"/_astro/app.js": "export {}",
		"/favicon.svg":   "<svg>",
	} {
		w := httptest.NewRecorder()
		h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8790"+path, nil))
		if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), want) {
			t.Fatalf("embedded asset %s: got %d %q", path, w.Code, w.Body.String())
		}
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(http.MethodGet, "http://127.0.0.1:8790/measurement/private", nil))
	if w.Code != http.StatusNotFound {
		t.Fatalf("unlisted embedded subpath was served: %d", w.Code)
	}
}

func TestEmbeddedAssetsRequireEveryPage(t *testing.T) {
	for _, missing := range []string{
		"index.html",
		"measurement/index.html",
		"sessions/index.html",
		"controls/index.html",
		"system/index.html",
	} {
		t.Run(missing, func(t *testing.T) {
			assets := embeddedAssets()
			delete(assets, missing)
			if _, err := New(Config{GatewayURL: "http://127.0.0.1:8788", LocalToken: "local-token", AssetFS: assets}); err == nil {
				t.Fatalf("accepted embedded dashboard build without %s", missing)
			}
		})
	}
}
