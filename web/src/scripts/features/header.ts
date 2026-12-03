import { requiredById } from "../dom.js"
import { iconMarkup } from "../../lib/icons.js"

export interface HeaderView {
  label: string
  updatedAt: string
  paused: boolean
  stale: boolean
  notice?: string | null
  host?: string
  hosts?: string[]
}

export interface HeaderOptions {
  doc: Document
  refreshNote: string
  idPrefix?: string
  onRefresh: () => void
  onPauseToggle: () => void
  onHostChange?: (host: string) => void
}

export interface HeaderFeature {
  render(view: HeaderView): void
  setRefreshing(refreshing: boolean): void
  destroy(): void
}

const playIcon = iconMarkup("play", 17)

// Shared heading controls for dashboard-backed and supervisor-backed pages.
// Each page has one header and one poller, so pausing or refreshing never
// reaches another page's schedule.
export function mountHeader({ doc, refreshNote, idPrefix = "", onRefresh, onPauseToggle, onHostChange }: HeaderOptions): HeaderFeature {
  const view = doc.defaultView ?? globalThis
  const id = (name: string) => `${idPrefix}${name}`
  const refreshButton = requiredById<HTMLButtonElement>(doc, id("refresh-button"))
  const pauseButton = requiredById<HTMLButtonElement>(doc, id("pause-button"))
  const pauseIcon = pauseButton.innerHTML
  const connectionBadge = requiredById(doc, id("connection-badge"))
  const connectionLabel = requiredById(doc, id("connection-label"))
  const updatedAt = requiredById(doc, id("updated-at"))
  const refreshNoteElement = requiredById(doc, id("refresh-note"))
  const notice = requiredById<HTMLElement>(doc, id("notice"))
  const hostFilter = doc.getElementById(id("host-filter")) as HTMLSelectElement | null
  let hostSignature = ""
  let refreshTimer: ReturnType<typeof view.setTimeout> | undefined
  const listeners = new AbortController()
  const { signal } = listeners

  refreshButton.addEventListener("click", onRefresh, { signal })
  pauseButton.addEventListener("click", onPauseToggle, { signal })
  hostFilter?.addEventListener("change", () => onHostChange?.(hostFilter.value), { signal })

  function showRefreshing(refreshing: boolean): void {
    refreshButton.setAttribute("aria-busy", String(refreshing))
    refreshButton.title = refreshing ? "Updating status…" : "Refresh status"
  }

  function setRefreshing(refreshing: boolean): void {
    view.clearTimeout(refreshTimer)
    // Fast background checks only update the timestamp. Longer reads get a
    // visible indicator without taking the Refresh control out of the tab order.
    refreshTimer = refreshing ? view.setTimeout(() => showRefreshing(true), 300) : undefined
    if (!refreshing) showRefreshing(false)
  }

  function renderHosts(hosts: string[], host: string): void {
    if (!hostFilter) return
    const signature = hosts.join("\u0000")
    if (signature !== hostSignature) {
      hostSignature = signature
      const options = [doc.createElement("option")]
      options[0]!.value = ""
      options[0]!.textContent = "All hosts"
      for (const name of hosts) {
        const option = doc.createElement("option")
        option.value = name
        option.textContent = name
        options.push(option)
      }
      hostFilter.replaceChildren(...options)
    }
    hostFilter.disabled = hosts.length === 0
    hostFilter.value = hosts.includes(host) ? host : ""
  }

  return {
    render({ label, updatedAt: timestamp, paused, stale, notice: message = null, host = "", hosts = [] }) {
      renderHosts(hosts, host)
      connectionBadge.classList.toggle("stale", stale || paused)
      connectionBadge.classList.toggle("connecting", label === "Connecting…")
      if (connectionLabel.textContent !== label) connectionLabel.textContent = label
      if (updatedAt.textContent !== timestamp) updatedAt.textContent = timestamp
      const note = paused ? "Automatic refresh paused" : refreshNote
      if (refreshNoteElement.textContent !== note) refreshNoteElement.textContent = note
      if (pauseButton.getAttribute("aria-pressed") !== String(paused)) {
        const label = paused ? "Resume automatic refresh" : "Pause automatic refresh"
        pauseButton.setAttribute("aria-label", label)
        pauseButton.title = label
        pauseButton.setAttribute("aria-pressed", String(paused))
        pauseButton.innerHTML = paused ? playIcon : pauseIcon
      }
      const wasHidden = notice.hidden
      notice.hidden = !message
      if (message && (wasHidden || notice.textContent !== message)) notice.textContent = message
    },
    setRefreshing,
    destroy() {
      listeners.abort()
      setRefreshing(false)
    },
  }
}
