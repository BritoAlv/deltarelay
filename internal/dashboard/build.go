package dashboard

import (
	"encoding/json"
	"net/http"

	"deltarelay/internal/buildinfo"
)

func (h *Handler) build(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "application/json")
	if r.Method == http.MethodHead {
		return
	}
	_ = json.NewEncoder(w).Encode(buildinfo.Current())
}
