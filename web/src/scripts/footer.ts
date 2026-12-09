import { buildDetails, formatBuild, parseBuildInfo } from "../lib/build.js"

const target = document.querySelector<HTMLElement>("[data-build-info]")
if (target) {
  fetch("/api/build", { headers: { Accept: "application/json" } })
    .then((response) => response.ok ? response.json() : null)
    .then((value) => {
      const info = parseBuildInfo(value)
      if (!info) return
      target.textContent = formatBuild(info)
      target.title = buildDetails(info)
    })
    .catch(() => {
      // Keep the neutral DeltaRelay fallback when build metadata is unavailable.
    })
}
