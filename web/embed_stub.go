//go:build !embedassets

// Package web exposes the dashboard build embedded in release binaries.
package web

import "io/fs"

// Assets returns nil because this binary does not embed the dashboard build.
func Assets() fs.FS {
	return nil
}

// Available reports whether this binary was built with embedded dashboard assets.
func Available() bool {
	return false
}
