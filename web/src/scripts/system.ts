import { relativeTime } from "../lib/metrics.js"
import { createPoller } from "../lib/polling.js"
import { connectionState, fetchSystem, type SystemStatus } from "../lib/system.js"
import { systemObservations, type SystemObservation } from "../lib/state.js"
import { mountControls } from "./features/controls.js"
import { mountHeader } from "./features/header.js"
import { fetchSetup, type SetupStatus } from "../lib/setup.js"
import { mountSetup } from "./features/setup.js"
import { mountAuth } from "./features/auth.js"
import { renderBrandStatus } from "./features/brand-status.js"

export interface SystemOptions {
  autoStart?: boolean
  /** Render the shared page header. Health-only pages leave it to the dashboard poller. */
  manageHeader?: boolean
  refreshNote?: string
  waitingLabel?: string
}

export interface SystemApp {
  refresh(): Promise<void>
  renderAuth(): void
  pause(): void
  resume(): void
  destroy(): void
  readonly paused: boolean
}

// The supervisor schedule is independent from the gateway diagnostics schedule.
// It publishes explicit freshness observations for features on the same page
// and mounts controls only when the current page includes them.
export function startSystemStatus(doc: Document = document, options: SystemOptions = {}): SystemApp {
  const {
    autoStart = true,
    manageHeader = true,
    refreshNote = "Auto-refresh every 1s",
    waitingLabel = "Loading local supervisor…",
  } = options
  const view = doc.defaultView ?? globalThis
  const controlsRoot = doc.getElementById("controls")
  let system: SystemStatus | null = null
  let stale = true
  let busy = false
  let paused = false
  let receivedAt = 0
  let attempted = false
  let destroyed = false
  let setupStatus: SetupStatus | null = null
  let setupStale = true

  const header = manageHeader ? mountHeader({
    doc,
    refreshNote,
    onRefresh: () => void refresh(),
    onPauseToggle: () => togglePause(),
  }) : null
  const controls = controlsRoot ? mountControls({ root: controlsRoot, onRefresh: () => void refresh() }) : null
  const authRoot = doc.getElementById("provider-auth")
  const auth = authRoot ? mountAuth(authRoot) : null
  const setupRoot = doc.getElementById("remote-setup")
  const setup = setupRoot ? mountSetup(setupRoot, () => void refresh()) : null
  const poller = createPoller({ intervalMs: controlsRoot ? 1_000 : 5_000, run: refreshStatus, document: doc, onPaused: render })
  const countdownTimer: ReturnType<typeof setInterval> | null = auth && autoStart
    ? view.setInterval(() => { if (doc.visibilityState !== "hidden") auth.render() }, 1_000)
    : null

  function observation(): SystemObservation {
    if (!system) return { connection: "unknown", collectedAt: null, receivedAt: receivedAt || null, stale: true, attempted, managed: false, auth: null, go: null }
    return {
      connection: connectionState(system),
      collectedAt: system.collected_at,
      receivedAt: receivedAt || null,
      stale,
      attempted,
      managed: system.managed,
      auth: system.auth,
      go: system.go ?? null,
      goAccounts: system.go_accounts ?? [],
      settings: system.settings,
    }
  }

  function render() {
    if (destroyed) return
    const initializing = !system && !attempted
    renderBrandStatus(doc, system, stale)
    controls?.update(system, stale, receivedAt, initializing)
    auth?.update(system, stale, receivedAt, attempted)
    setup?.update(setupStatus, system, stale || setupStale)
    systemObservations.publish(observation())
    if (!header) return
    const notice = initializing
      ? null
      : stale
        ? "System status is stale. Controls are disabled until a fresh connection is available."
        : paused ? "Automatic status refresh is paused." : null
    header.render({
      label: initializing ? "Connecting…" : stale ? "Disconnected" : system ? paused ? "Paused" : "Live" : "Connecting…",
      updatedAt: system ? `Updated ${relativeTime(system.collected_at)}` : waitingLabel,
      paused,
      stale: !initializing && stale,
      busy,
      notice,
    })
  }

  function togglePause() {
    paused = !paused
    if (paused) poller.pause()
    else poller.resume()
    render()
  }

  async function refresh() {
    await refreshStatus()
  }

  async function refreshStatus() {
    if (destroyed || busy) return
    busy = true
    render()
    try {
      const [systemResult, setupResult] = await Promise.allSettled([
        fetchSystem(AbortSignal.timeout(6000)),
        setup ? fetchSetup(AbortSignal.timeout(6000)) : Promise.resolve(null),
      ])
      if (setupResult.status === "fulfilled") {
        setupStatus = setupResult.value
        setupStale = false
      } else setupStale = true
      if (systemResult.status === "rejected") throw systemResult.reason
      const next = systemResult.value
      if (destroyed) return
      system = next
      stale = false
      receivedAt = Date.now()
    } catch {
      if (destroyed) return
      // Keep the last successful status on screen but mark it stale, which
      // disables every control until a fresh observation arrives.
      stale = true
    } finally {
      if (!destroyed) {
        busy = false
        attempted = true
        render()
      }
    }
  }

  render()
  if (autoStart) {
    poller.start()
    void refresh()
  }

  return {
    refresh,
    renderAuth: () => auth?.render(),
    pause() {
      if (paused) return
      togglePause()
    },
    resume() {
      if (!paused) return
      togglePause()
    },
    destroy() {
      destroyed = true
      poller.stop()
      controls?.destroy()
      if (countdownTimer !== null) view.clearInterval(countdownTimer)
    },
    get paused() { return paused },
  }
}
