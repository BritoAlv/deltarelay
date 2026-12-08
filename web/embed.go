//go:build embedassets

// Package web exposes the dashboard build embedded in release binaries.
package web

import (
	"embed"
	"io/fs"
)

//go:embed all:dist
var dist embed.FS

// Assets returns the embedded Astro build rooted at the dist directory.
func Assets() fs.FS {
	assets, err := fs.Sub(dist, "dist")
	if err != nil {
		panic("web: embedded dashboard assets unavailable: " + err.Error())
	}
	return assets
}

// Available reports whether this binary was built with embedded dashboard assets.
func Available() bool {
	return true
}
