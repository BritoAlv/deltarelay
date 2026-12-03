import { relativeTime } from "../lib/metrics.js"
import { createPoller } from "../lib/polling.js"
import { connectionState, controlError, fetchSystem, type SystemStatus } from "../lib/system.js"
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
  let paused = false
  let receivedAt = 0
  let attempted = false
  let destroyed = false
  let setupStatus: SetupStatus | null = null
  let setupStale = true
  let refreshTask: Promise<void> | null = null
  let refreshPending = false

  const header = manageHeader ? mountHeader({
    doc,
    refreshNote,
    onRefresh: () => void refresh(),
    onPauseToggle: () => togglePause(),
  }) : null
  const controls = controlsRoot ? mountControls({ root: controlsRoot, onRefresh: refreshAfterAction }) : null
  const authRoot = doc.getElementById("provider-auth")
  const auth = authRoot ? mountAuth(authRoot) : null
  const setupRoot = doc.getElementById("remote-setup")
  const setup = setupRoot ? mountSetup(setupRoot, refreshAfterAction) : null
  const poller = createPoller({ intervalMs: controlsRoot ? 1_000 : 5_000, run: refresh, document: doc, onPaused: render })
  const countdownTimer: ReturnType<typeof setInterval> | null = auth && autoStart
    ? view.setInterval(() => { if (doc.visibilityState !== "hidden") auth.render() }, 1_000)
    : null

  function observation(): SystemObservation {
    if (!system) return { connection: "unknown", systemConnected: null, collectedAt: null, receivedAt: receivedAt || null, stale: true, attempted, managed: false, auth: null, go: null }
    return {
      connection: connectionState(system),
      systemConnected: system.system_connected ?? null,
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
    let notice = ""
    if (!initializing && stale) notice = `Can’t reach the local supervisor.${system?.managed ? " Showing the last known status." : ""}`
    else if (system && !system.managed) notice = controlError(system.error ?? "controls_not_configured")
    header.render({
      label: initializing ? "Connecting…" : stale ? "Disconnected" : !system?.managed ? "Unmanaged" : paused ? "Paused" : "Live",
      updatedAt: system ? `Updated ${relativeTime(system.collected_at)}` : initializing ? waitingLabel : "No status received",
      paused,
      stale: !initializing && stale,
      notice,
    })
  }

  function togglePause() {
    paused = !paused
    if (paused) poller.pause()
    else poller.resume()
    render()
  }

  function refresh(): Promise<void> {
    if (destroyed) return Promise.resolve()
    if (refreshTask) return refreshTask
    header?.setRefreshing(true)
    refreshTask = (async () => {
      do {
        refreshPending = false
        await Promise.all([refreshStatus(), refreshSetup()])
      } while (refreshPending && !destroyed)
    })().finally(() => {
      refreshTask = null
      if (!destroyed) header?.setRefreshing(false)
    })
    return refreshTask
  }

  function refreshAfterAction() {
    // A read already underway may predate the accepted operation.
    if (refreshTask) refreshPending = true
    else void refresh()
  }

  async function refreshStatus() {
    try {
      const next = await fetchSystem(AbortSignal.timeout(6000))
      if (destroyed || refreshPending) return
      // The dashboard can return a valid HTTP response even when its
      // supervisor is unreachable. It contains no new supervisor observation.
      stale = next.error === "supervisor_unavailable"
      if (!stale) {
        system = next
        receivedAt = Date.now()
      }
    } catch {
      if (!destroyed && !refreshPending) stale = true
    } finally {
      if (!destroyed && !refreshPending) {
        attempted = true
        render()
      }
    }
  }

  async function refreshSetup() {
    if (!setup) return
    try {
      const next = await fetchSetup(AbortSignal.timeout(6000))
      if (destroyed || refreshPending) return
      setupStatus = next
      setupStale = false
    } catch {
      if (!destroyed && !refreshPending) setupStale = true
    }
    if (!destroyed && !refreshPending) setup.update(setupStatus, system, stale || setupStale)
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
      header?.destroy()
      controls?.destroy()
      if (countdownTimer !== null) view.clearInterval(countdownTimer)
    },
    get paused() { return paused },
  }
}
