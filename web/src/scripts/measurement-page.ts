import { fetchOpenCodeSessions, fetchSnapshot } from "../lib/api.js"
import { historyHosts, relativeTime } from "../lib/metrics.js"
import { createPoller } from "../lib/polling.js"
import type { DashboardViewState } from "../lib/state.js"
import { syncHostLinks } from "../lib/url-state.js"
import { readViewParams, replaceViewParams } from "../lib/preferences.js"
import { requiredById } from "./dom.js"
import { mountHeader } from "./features/header.js"
import { mountMeasurement } from "./features/measurement.js"

export interface MeasurementPageOptions {
  autoStart?: boolean
  onPauseChange?: (paused: boolean) => void
}

export interface MeasurementPageApp {
  refresh(): Promise<void>
  render(): void
  destroy(): void
  readonly paused: boolean
}

// The standalone measurement page uses the same read-only gateway snapshot as
// the main dashboard. It has its own poller so pausing this view never affects
// another open dashboard tab.
export function startMeasurementPage(doc: Document = document, options: MeasurementPageOptions = {}): MeasurementPageApp {
  const { autoStart = true } = options
  const view = doc.defaultView ?? globalThis
  const root = requiredById<HTMLElement>(doc, "measurement")
  const initialHost = readViewParams(doc, "host").get("host") ?? ""

  let state: DashboardViewState = { snapshot: null, stale: false, paused: false, error: "", system: null, host: initialHost, catalog: null, catalogError: "" }
  let generation = 0
  let catalogGeneration = 0
  let catalogBusy = false
  let destroyed = false
  let refreshTask: Promise<void> | null = null
  const measurement = mountMeasurement(root)
  const header = mountHeader({
    doc,
    idPrefix: "measurement-",
    refreshNote: "Auto-refresh every 10s",
    onRefresh: () => void refresh(),
    onPauseToggle: togglePause,
    onHostChange: setHost,
  })
  const poller = createPoller({ intervalMs: 10_000, run: refresh, document: doc, onPaused: render })

  function renderConnection() {
    const { snapshot, stale, paused } = state
    let message = ""
    if (state.error) message = `${state.error}${snapshot ? " Showing the last successful snapshot; measurement values may be stale." : ""}`
    else if (snapshot?.history.persistence_error) message = "Statistics could not be saved to disk. Live observations still work, but new history may be lost on restart. Check permissions and free space for the gateway’s --stats-file."
    else if (snapshot && !snapshot.history.persistent) message = "History is in-memory only. Set the gateway’s --stats-file to retain session statistics across restarts."
    header.render({
      label: stale ? "Disconnected" : snapshot ? paused ? "Paused" : "Live" : "Connecting…",
      updatedAt: snapshot ? `Updated ${relativeTime(snapshot.collected_at)}` : stale ? "No data received" : "Loading local gateway…",
      paused,
      stale,
      notice: message,
      host: state.host,
      hosts: historyHosts(snapshot),
    })
  }

  function setHost(host: string): void {
    const hosts = historyHosts(state.snapshot)
    state = { ...state, host: hosts.includes(host) ? host : "" }
    replaceViewParams(doc, "host", { host: state.host || null })
    syncHostLinks(doc, state.host)
    render()
  }

  function render() {
    if (destroyed) return
    if (state.snapshot && state.host && !historyHosts(state.snapshot).includes(state.host)) {
      state = { ...state, host: "" }
      syncHostLinks(doc, "")
    }
    if (state.snapshot) replaceViewParams(doc, "host", { host: state.host || null })
    measurement.render(state)
    renderConnection()
  }

  function togglePause() {
    state = { ...state, paused: !state.paused }
    if (state.paused) poller.pause()
    else poller.resume()
    options.onPauseChange?.(state.paused)
    render()
  }

  async function loadCatalog() {
    if (destroyed || catalogBusy) return
    catalogBusy = true
    const current = ++catalogGeneration
    const controller = new AbortController()
    const timeout = view.setTimeout(() => controller.abort(), 4000)
    try {
      const next = await fetchOpenCodeSessions(controller.signal)
      if (destroyed || current !== catalogGeneration) return
      state = { ...state, catalog: next, catalogError: "" }
    } catch (error) {
      if (destroyed || current !== catalogGeneration) return
      state = {
        ...state,
        catalogError: error instanceof Error && error.name !== "AbortError"
          ? error.message
          : "OpenCode session metadata request timed out.",
      }
    } finally {
      view.clearTimeout(timeout)
      if (!destroyed && current === catalogGeneration) {
        catalogBusy = false
        render()
      }
    }
  }

  function refresh(): Promise<void> {
    if (destroyed) return Promise.resolve()
    if (refreshTask) return refreshTask
    header.setRefreshing(true)
    refreshTask = refreshOnce().finally(() => {
      refreshTask = null
      if (!destroyed) header.setRefreshing(false)
    })
    return refreshTask
  }

  async function refreshOnce() {
    const current = ++generation
    const controller = new AbortController()
    const timeout = view.setTimeout(() => controller.abort(), 7000)
    try {
      const next = await fetchSnapshot(controller.signal, { compact: true })
      if (destroyed || current !== generation) return
      state = { ...state, snapshot: next, stale: false, error: "" }
      void loadCatalog()
    } catch (error) {
      if (destroyed || current !== generation) return
      state = {
        ...state,
        stale: true,
        error: error instanceof Error && error.name !== "AbortError" ? error.message : "The local diagnostics request timed out.",
      }
    } finally {
      view.clearTimeout(timeout)
      if (!destroyed && current === generation) render()
    }
  }

  syncHostLinks(doc, initialHost)
  render()
  if (autoStart) {
    poller.start()
    void refresh()
  }

  return {
    refresh,
    render,
    destroy() {
      destroyed = true
      poller.stop()
      header.destroy()
      measurement.destroy()
    },
    get paused() { return state.paused },
  }
}
