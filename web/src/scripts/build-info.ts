import { buildParts, parseBuildInfo } from "../lib/build.js"

const target = document.querySelector<HTMLElement>("[data-build-info]")
const version = document.querySelector<HTMLElement>("[data-build-version]")
const meta = document.querySelector<HTMLElement>("[data-build-meta]")
if (target && version && meta) {
  fetch("/api/build", { headers: { Accept: "application/json" } })
    .then((response) => response.ok ? response.json() : null)
    .then((value) => {
      const parts = buildParts(parseBuildInfo(value))
      if (!parts) return
      version.textContent = parts.version
      meta.textContent = parts.meta
      target.title = parts.details
    })
    .catch(() => {
      // Keep the sidebar label alone when build metadata is unavailable.
    })
}
