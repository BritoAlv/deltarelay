import { escapeHtml as escape } from "../../lib/html.js"
import { iconMarkup } from "../../lib/icons.js"
import { dataValue, facts, loadingIndicator, reductionEquation } from "../../lib/presentation.js"
import { bytes, displaySessions, duration, historyHosts, percentage, relativeTime, sessionState, type SessionView } from "../../lib/metrics.js"
import { barComparison, requestMeasurement, sessionMeasurement } from "../../lib/measurement.js"
import {
  catalogDays,
  catalogEntry,
  catalogReduction,
  catalogSessions,
  catalogState,
  filterCatalogSessions,
  sessionDayLabel,
  type CatalogAvailability,
  type CatalogDay,
  type CatalogSession,
} from "../../lib/session-catalog.js"
import { dataPhase, type DashboardViewState } from "../../lib/state.js"
import type { RelayRequest, Snapshot } from "../../lib/types.js"
import { readSort, sortParams, type SortState } from "../../lib/url-state.js"
import { readViewParams, replaceViewParams } from "../../lib/preferences.js"
import { deferWhilePressed, mountSessionRows, requiredById } from "../dom.js"
import { mountInspection } from "./inspection.js"
import { createRequestPages } from "./request-pages.js"
import { requestUsageDetails } from "../../lib/usage-presentation.js"

export interface MeasurementFeature {
  render(state: DashboardViewState): void
  destroy(): void
}

const requestPageSize = 8
const sessionPageSize = 8
const integer = (value: number) => value.toLocaleString()
const pill = (label: string, state: string) => `<span class="status-pill ${state}">${escape(label)}</span>`
const sessionSortKeys = ["updated", "session", "started", "provider", "requests", "reduction", "status"] as const
type SessionSortKey = (typeof sessionSortKeys)[number]
const sessionSortLabels: Record<SessionSortKey, string> = {
  updated: "last updated",
  session: "session",
  started: "started date",
  provider: "provider",
  requests: "requests",
  reduction: "reduction",
  status: "status",
}
const asSessionSortKey = (value: string | undefined): SessionSortKey | null => sessionSortKeys.find((key) => key === value) ?? null
const sortWord = (direction: SortState<SessionSortKey>["direction"]) => direction === "asc" ? "ascending" : "descending"
const capitalised = (value: string) => value.replace(/^./, (letter) => letter.toUpperCase())

function stat(label: string, value: string, detail: string, tone = ""): string {
  return `<div class="trace-stat"><span>${escape(label)}</span><strong class="${tone}">${escape(value)}</strong><small>${escape(detail)}</small></div>`
}

function barRow(label: string, value: string, width: number, tone: string): string {
  const fill = Math.max(0, Math.min(100, width)) / 100
  return `<div class="trace-bar-row"><span>${escape(label)}</span><div class="trace-bar-track"><span class="trace-bar-fill ${tone}" style="transform:scaleX(${fill.toFixed(4)})"></span></div><strong>${escape(value)}</strong></div>`
}

function totalCell(label: string, value: string, width: number, tone: string, caption: string): string {
  const fill = Math.max(0, Math.min(100, width)) / 100
  return `<div class="trace-total"><div class="trace-total-head"><span>${escape(label)}</span><small>${escape(caption)}</small></div><strong>${escape(value)}</strong><div class="trace-total-track"><span class="trace-total-fill ${tone}" style="transform:scaleX(${fill.toFixed(4)})"></span></div></div>`
}

function sessionFacts(groups: ReadonlyArray<ReadonlyArray<readonly [string, string]>>): string {
  return `<div class="trace-session-facts">${groups.map((group) => `<table><tbody>${group.map(([label, value]) => `<tr><th scope="row">${escape(label)}</th><td>${escape(value)}</td></tr>`).join("")}</tbody></table>`).join("")}</div>`
}

function detail(label: string, value: string, tone = ""): string {
  return `<div class="trace-request-detail"><span>${escape(label)}</span><strong class="${tone}">${escape(value)}</strong></div>`
}

function positivePage(value: string | null): number {
  const parsed = Number(value)
  return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : 1
}

function validDay(value: string | null): string {
  return value && /^\d{4}-\d{2}-\d{2}$/.test(value) ? value : ""
}

export function mountMeasurement(root: HTMLElement): MeasurementFeature {
  const trigger = requiredById<HTMLButtonElement>(root, "measurement-session-trigger")
  const triggerTitle = requiredById(root, "measurement-session-trigger-title")
  const triggerMeta = requiredById(root, "measurement-session-trigger-meta")
  const dialog = requiredById<HTMLDialogElement>(root, "measurement-session-dialog")
  const closeDialog = requiredById<HTMLButtonElement>(root, "close-measurement-session")
  const search = requiredById<HTMLInputElement>(root, "measurement-session-search")
  const daySelect = requiredById<HTMLSelectElement>(root, "measurement-session-day")
  const availabilitySelect = requiredById<HTMLSelectElement>(root, "measurement-session-availability")
  const sortSelect = requiredById<HTMLSelectElement>(root, "measurement-session-sort")
  const sortDirectionButton = requiredById<HTMLButtonElement>(root, "measurement-session-sort-direction")
  const sortButtons = [...root.querySelectorAll<HTMLButtonElement>("#measurement-session-dialog button[data-sort-key]")]
  const sortHeaders = [...root.querySelectorAll<HTMLElement>("#measurement-session-dialog th[data-sort-key]")]
  const rowsBody = requiredById<HTMLTableSectionElement>(root, "measurement-session-rows")
  const renderRows = mountSessionRows(rowsBody)
  const rowPress = deferWhilePressed(rowsBody)
  const tableScroll = requiredById<HTMLElement>(root, "measurement-session-scroll")
  const emptyBrowser = requiredById<HTMLElement>(root, "measurement-session-empty")
  const summary = requiredById(root, "measurement-session-summary")
  const previous = requiredById<HTMLButtonElement>(root, "measurement-session-previous")
  const next = requiredById<HTMLButtonElement>(root, "measurement-session-next")
  const pageLabel = requiredById(root, "measurement-session-page")
  const notice = requiredById<HTMLElement>(root, "measurement-session-notice")
  const dialogSummary = requiredById(root, "measurement-session-dialog-summary")
  const trace = requiredById<HTMLElement>(root, "measurement-trace")
  const tracePress = deferWhilePressed(trace)
  const retention = requiredById(root, "retention-note")
  const doc = root.ownerDocument
  const inspectorRoot = requiredById<HTMLElement>(root, "request-inspector")
  const inspector = mountInspection(inspectorRoot)
  const initial = readViewParams(doc, "measurement")
  const requestParam = Number(initial.get("request"))
  let state: DashboardViewState | null = null
  let catalogEntries: CatalogSession[] = []
  let selectedSession: string | null = initial.get("session")
  let selectedRequest: number | null = Number.isSafeInteger(requestParam) && requestParam > 0 ? requestParam : null
  let showAll = false
  let sessionQuery = initial.get("q") ?? ""
  let sessionDay = validDay(initial.get("day"))
  let sessionAvailability: CatalogAvailability = initial.get("show") === "measured" ? "measured" : "all"
  search.value = sessionQuery
  availabilitySelect.value = sessionAvailability
  let sessionSort = readSort(initial, sessionSortKeys, "updated", "desc")
  let sessionPage = positivePage(initial.get("page"))
  let daySignature = ""
  let browserNotice = ""
  const openRequests = new Set<string>()
  const requestPages = createRequestPages(renderTrace)

  function syncTraceUrl(): void {
    replaceViewParams(doc, "measurement", {
      session: selectedSession === null ? null : selectedSession,
      request: selectedRequest !== null ? String(selectedRequest) : null,
      day: sessionDay || null,
      q: sessionQuery.trim() || null,
      show: sessionAvailability === "measured" ? "measured" : null,
      page: sessionPage > 1 ? String(sessionPage) : null,
      ...sortParams(sessionSort, "updated", "desc"),
    })
  }

  function selected(snapshot: Snapshot): SessionView | undefined {
    return displaySessions(snapshot, state?.host ?? "").find((session) => session.id === selectedSession)
  }

  function measuredEntries(): CatalogSession[] {
    return catalogEntries.filter((entry) => Boolean(entry.gateway))
  }

  function retentionText(snapshot: Snapshot): string {
    const history = snapshot.history
    const traffic = history.traffic
    const limitLabel = (value: number) => value > 0 ? integer(value) : "Unlimited"
    const aggregateLabel = (seconds: number) => seconds > 0 ? `${Math.round(seconds / 86_400)} days` : "Unlimited"
    const limits: [string, unknown][] = [
      ["History since", new Date(history.since).toLocaleString()],
      ["Hosts in retained history", historyHosts(snapshot).join(", ") || "None"],
      ["Gateway session limit", limitLabel(history.session_limit)],
      ["Request limit", limitLabel(history.request_limit)],
      ["Sessions evicted", integer(history.evicted_sessions)],
      ["Request entries trimmed", integer(history.dropped_requests)],
      ["Storage", history.persistent ? "Private gateway disk" : "In memory only"],
    ]
    if (traffic) limits.push(["Hourly aggregates", aggregateLabel(traffic.hourly.retention_seconds)], ["Daily aggregates", aggregateLabel(traffic.daily.retention_seconds)])
    const catalogText = state?.catalog ? " The session browser also lists sessions stored by OpenCode; only sessions with gateway measurements can be traced." : ""
    return `${facts(limits)}<p>New sessions, requests, and traffic are retained indefinitely; no eviction or age-based trimming is applied. Earlier gateway history is not imported from logs.${catalogText}</p>`
  }

  function stateLabel(entry: CatalogSession): string {
    const current = catalogState(entry)
    if (current === "unmeasured") return "Not measured"
    if (current === "active") return `${entry.gateway?.active ?? 0} active`
    if (current === "attention") return "Attention"
    return "Idle"
  }

  function stateTone(entry: CatalogSession): string {
    const current = catalogState(entry)
    return current === "unmeasured" ? "neutral" : current
  }

  function providerLabel(entry: CatalogSession): string {
    if (entry.gateway?.upstream) return entry.gateway.upstream
    if (entry.model) return entry.model
    return entry.project || "OpenCode session"
  }

  function providerDetail(entry: CatalogSession): string {
    const parts: string[] = []
    if (entry.model && entry.model !== providerLabel(entry)) parts.push(entry.model)
    if (entry.agent) parts.push(entry.agent)
    if (entry.hosts.length) parts.push(`Host: ${entry.hosts.join(", ")}`)
    return parts.join(" · ")
  }

  function compareCatalog(left: CatalogSession, right: CatalogSession): number {
    const direction = sessionSort.direction === "asc" ? 1 : -1
    const numeric = (a: number | null, b: number | null): number => {
      if (a === null && b === null) return 0
      if (a === null) return 1
      if (b === null) return -1
      return (a - b) * direction
    }
    switch (sessionSort.key) {
      case "session":
        return `${left.title} ${left.id}`.localeCompare(`${right.title} ${right.id}`, undefined, { numeric: true, sensitivity: "base" }) * direction
      case "started":
        return numeric(Date.parse(left.created_at) || null, Date.parse(right.created_at) || null)
      case "provider":
        return providerLabel(left).localeCompare(providerLabel(right), undefined, { numeric: true, sensitivity: "base" }) * direction
      case "requests":
        return numeric(left.gateway?.requests ?? null, right.gateway?.requests ?? null)
      case "reduction":
        return numeric(catalogReduction(left), catalogReduction(right))
      case "status":
        return stateLabel(left).localeCompare(stateLabel(right), undefined, { sensitivity: "base" }) * direction
      case "updated":
        return numeric(Date.parse(left.updated_at) || null, Date.parse(right.updated_at) || null)
    }
  }

  function updateSortControls(): void {
    for (const header of sortHeaders) {
      const active = header.dataset.sortKey === sessionSort.key
      header.setAttribute("aria-sort", active ? (sessionSort.direction === "asc" ? "ascending" : "descending") : "none")
    }
    for (const button of sortButtons) {
      const key = asSessionSortKey(button.dataset.sortKey)
      if (!key) continue
      const label = sessionSortLabels[key]
      const active = key === sessionSort.key
      button.setAttribute("aria-label", active
        ? `${capitalised(label)}, sorted ${sortWord(sessionSort.direction)}. Activate to sort ${sessionSort.direction === "asc" ? "descending" : "ascending"}.`
        : `Sort by ${label}`)
    }
    sortSelect.value = sessionSort.key
    const nextDirection = sessionSort.direction === "asc" ? "descending" : "ascending"
    sortDirectionButton.dataset.direction = sessionSort.direction
    sortDirectionButton.setAttribute("aria-label", `Sort direction: ${sortWord(sessionSort.direction)}. Activate to sort ${nextDirection}.`)
    sortDirectionButton.title = `Sorted ${sortWord(sessionSort.direction)} — reverse order`
  }

  function sortSessionsBy(key: SessionSortKey): void {
    if (key === sessionSort.key) {
      sessionSort = { key, direction: sessionSort.direction === "asc" ? "desc" : "asc" }
    } else {
      sessionSort = { key, direction: key === "started" || key === "updated" ? "desc" : "asc" }
    }
    sessionPage = 1
    renderSessionBrowser()
  }

  function reverseSessionSort(): void {
    sessionSort = { key: sessionSort.key, direction: sessionSort.direction === "asc" ? "desc" : "asc" }
    sessionPage = 1
    renderSessionBrowser()
  }

  function renderTrigger(): void {
    const snapshot = state?.snapshot
    const entry = catalogEntry(catalogEntries, selectedSession)
    if (!snapshot) {
      triggerTitle.textContent = "Loading retained sessions…"
      triggerMeta.textContent = ""
      trigger.disabled = true
      return
    }
    if (catalogEntries.length === 0) {
      triggerTitle.textContent = "No stored sessions"
      triggerMeta.textContent = ""
      trigger.disabled = true
      return
    }
    if (entry) {
      triggerTitle.textContent = entry.title || (entry.id || "Unattributed requests")
      triggerMeta.textContent = ""
    } else {
      triggerTitle.textContent = "Choose a session"
      triggerMeta.innerHTML = `${dataValue(integer(catalogEntries.length))} stored · ${dataValue(integer(measuredEntries().length))} measured`
    }
    trigger.disabled = false
  }

  function updateDayOptions(days: CatalogDay[]): void {
    const signature = days.map((day) => `${day.key}:${day.count}:${day.measured}`).join("|")
    if (signature !== daySignature) {
      daySignature = signature
      const options = [doc.createElement("option")]
      options[0]!.value = ""
      options[0]!.textContent = "All days"
      for (const day of days) {
        const option = doc.createElement("option")
        option.value = day.key
        option.textContent = `${day.label} · ${integer(day.count)} stored · ${integer(day.measured)} measured`
        options.push(option)
      }
      daySelect.replaceChildren(...options)
    }
    if (sessionDay && !days.some((day) => day.key === sessionDay)) sessionDay = ""
    daySelect.value = sessionDay
  }

  function renderBrowserNotice(): void {
    let message = browserNotice
    if (!message && state?.catalogError) message = state.catalog
      ? "OpenCode session titles may be stale; gateway measurements remain current."
      : "OpenCode session metadata is unavailable. Showing gateway-retained sessions by ID."
    else if (!message && state?.catalog?.stale) message = "OpenCode session titles may be stale; gateway measurements remain current."
    else if (!message && state?.catalog?.truncated) message = "Showing the first 2,000 sessions stored by OpenCode. Use search or the day filter to narrow the list."
    notice.hidden = !message
    if (message) notice.textContent = message
  }

  function renderSessionBrowser(): void {
    if (rowPress.defer(renderSessionBrowser)) return
    updateSortControls()
    const days = catalogDays(catalogEntries)
    updateDayOptions(days)
    search.value = sessionQuery
    availabilitySelect.value = sessionAvailability
    const filtered = filterCatalogSessions(catalogEntries, sessionQuery, sessionDay, sessionAvailability, state?.host ?? "")
      .sort((left, right) => compareCatalog(left, right))
    const totalPages = Math.max(1, Math.ceil(filtered.length / sessionPageSize))
    sessionPage = Math.min(Math.max(1, sessionPage), totalPages)
    const start = (sessionPage - 1) * sessionPageSize
    const visible = filtered.slice(start, start + sessionPageSize)
    renderRows(visible.map((entry) => {
      const measured = Boolean(entry.gateway)
      const reduction = catalogReduction(entry)
      const title = entry.title || (entry.id ? "Untitled session" : "Unattributed requests")
      const provider = providerLabel(entry)
      const providerNote = providerDetail(entry)
      return `<tr data-session-row="${escape(entry.id)}" class="session-browser-row${measured ? " measured" : " unmeasured"}${entry.id === selectedSession ? " selected" : ""}">
        <td><button class="session-browser-choice" type="button" data-session-choice="${escape(entry.id)}" aria-pressed="${entry.id === selectedSession}"${measured ? "" : ' aria-disabled="true"'} title="${escape(entry.title || entry.id || "Unattributed requests")}"><span class="session-browser-title">${escape(title)}</span><span class="session-browser-meta"><code translate="no">${escape(entry.id || "Unattributed requests")}</code>${entry.project ? ` · ${escape(entry.project)}` : ""}</span></button></td>
        <td><span class="session-browser-time">${escape(sessionDayLabel(entry.created_at))}</span><span class="session-browser-sub">last ${escape(relativeTime(entry.updated_at))}</span></td>
        <td><span class="session-browser-provider">${escape(provider)}</span>${providerNote ? `<span class="session-browser-sub">${escape(providerNote)}</span>` : ""}</td>
        <td class="number">${measured ? integer(entry.gateway?.requests ?? 0) : "—"}</td>
        <td class="number">${measured ? escape(percentage(reduction)) : "—"}</td>
        <td><div class="session-browser-status">${pill(stateLabel(entry), stateTone(entry))}<span class="session-browser-badge ${measured ? "measured" : "unmeasured"}">${measured ? "Measured" : "No gateway data"}</span></div></td>
      </tr>`
    }).join(""))
    emptyBrowser.hidden = filtered.length > 0
    tableScroll.hidden = filtered.length === 0
    const total = catalogEntries.length
    const measured = measuredEntries().length
    const sortNote = ` · sorted by ${sessionSortLabels[sessionSort.key]} ${sortWord(sessionSort.direction)}`
    const summaryHtml = filtered.length === 0
      ? (total ? `${dataValue(0)} of ${dataValue(integer(total))} stored sessions match${sortNote}` : "No stored sessions")
      : `${dataValue(`${integer(start + 1)}–${integer(Math.min(start + sessionPageSize, filtered.length))}`)} of ${dataValue(integer(filtered.length))}${filtered.length !== total ? ` matching (${dataValue(`${integer(total)} stored`)})` : ""} session${filtered.length === 1 ? "" : "s"} · ${dataValue(integer(measured))} measured${sortNote}`
    if (summary.innerHTML !== summaryHtml) summary.innerHTML = summaryHtml
    pageLabel.textContent = `Page ${sessionPage} of ${totalPages}`
    previous.disabled = sessionPage <= 1
    next.disabled = sessionPage >= totalPages
    const catalogCount = state?.catalog?.sessions.length ?? 0
    dialogSummary.innerHTML = catalogCount > 0
      ? `All sessions stored by OpenCode${state?.catalog?.truncated ? ` (first ${dataValue("2,000")})` : ""}.${state?.host ? ` Showing measured sessions for ${dataValue(state.host)}.` : ""} Only sessions with gateway measurements can be traced.`
      : state?.catalog
        ? "OpenCode returned no stored sessions. Showing sessions retained by the gateway."
        : "OpenCode session metadata is unavailable. Showing sessions retained by the gateway."
    renderBrowserNotice()
    syncTraceUrl()
  }

  function openSessionBrowser(): void {
    if (trigger.disabled) return
    browserNotice = ""
    if (!dialog.open) dialog.showModal()
    renderSessionBrowser()
    search.focus()
  }

  function chooseSession(id: string): void {
    const entry = catalogEntry(catalogEntries, id)
    if (!entry?.gateway) {
      browserNotice = entry
        ? "This session is stored by OpenCode but has no retained gateway measurements, so it cannot be traced."
        : "This session is no longer available."
      renderSessionBrowser()
      return
    }
    selectedSession = id
    selectedRequest = null
    showAll = false
    browserNotice = ""
    const filtered = filterCatalogSessions(catalogEntries, sessionQuery, sessionDay, sessionAvailability, state?.host ?? "")
      .sort((left, right) => compareCatalog(left, right))
    const index = filtered.findIndex((candidate) => candidate.id === id)
    if (index >= 0) sessionPage = Math.floor(index / sessionPageSize) + 1
    syncTraceUrl()
    renderTrigger()
    renderTrace()
    if (dialog.open) dialog.close()
  }

  function empty(message: string, heading = "No retained sessions"): void {
    trace.innerHTML = `<div class="empty-state"><h3>${escape(heading)}</h3><p>${escape(message)}</p></div>`
    renderTrigger()
    inspector.update(null, state?.snapshot?.inspection, state?.snapshot?.collected_at ?? "")
  }

  function renderPending(): void {
    const phase = state ? dataPhase(state) : "loading"
    const loading = phase !== "unavailable"
    triggerTitle.textContent = loading ? "Loading retained sessions…" : "Local gateway unavailable"
    triggerMeta.textContent = ""
    trigger.disabled = true
    retention.innerHTML = `${facts([["Gateway session limit", "Unlimited"], ["Request limit", "Unlimited"]])}<p>New sessions and requests are retained indefinitely. Earlier gateway history is not imported from logs.</p>`
    trace.innerHTML = loading
      ? `<div class="empty-state"><h3>Loading retained sessions…</h3><p>${loadingIndicator("Waiting for the local gateway and its retained measurements. No provider requests are sent by this page.")}</p></div>`
      : `<div class="empty-state"><h3>Session data unavailable</h3><p>The local gateway did not respond. Retrying automatically when automatic refresh is enabled.</p></div>`
    inspector.update(null, undefined, "", true)
    if (dialog.open) renderSessionBrowser()
  }

  function renderRequest(request: RelayRequest, snapshot: Snapshot): string {
    const measured = requestMeasurement(request, snapshot.collected_at)
    const bars = barComparison(measured.original, measured.encoded)
    const tone = request.state === "completed" ? "good" : request.state === "running" ? "active" : request.state === "cancelled" ? "neutral" : "warning"
    const reductionTone = measured.reduction !== null && measured.reduction < 0 ? "negative" : "accent"
    const status = request.status ? ` · HTTP ${request.status}` : ""
    const open = openRequests.has(request.id) ? " open" : ""
    const formula = reductionEquation(measured.original, measured.encoded)
    const body = measured.pending
      ? `<div class="trace-request-body"><p class="trace-request-note">Transfer totals are written when this request finishes. Elapsed time comes from the latest local gateway observation.</p><button class="text-button" type="button" data-inspect-request="${request.sequence}">Inspect Request Evidence</button></div>`
      : `<div class="trace-request-body">
          <div class="trace-request-bar" role="img" aria-label="Original body ${escape(bytes(measured.original))}, encoded upload ${escape(bytes(measured.encoded))}, saved ${escape(bytes(measured.saved))}">
            ${barRow("Original", bytes(measured.original), bars.originalPercent, "original")}
            ${barRow("Sent", bytes(measured.encoded), bars.encodedPercent, "accent")}
            ${barRow(bars.negative ? "Extra" : "Saved", bytes(Math.abs(measured.saved)), bars.savedPercent, bars.negative ? "danger" : "saved")}
          </div>
          <div class="trace-request-grid">
            ${detail("Original body", bytes(measured.original))}
            ${detail("Encoded upload", bytes(measured.encoded))}
            ${detail(measured.saved < 0 ? "Extra upload" : "Saved", bytes(Math.abs(measured.saved)), measured.saved < 0 ? "negative" : "accent")}
            ${detail("Reduction", percentage(measured.reduction), reductionTone)}
            ${detail("Reused content", bytes(measured.reused))}
            ${detail("Missing content", bytes(measured.missing))}
            ${detail("Raw chunks uploaded", bytes(measured.uploaded))}
            ${detail("HTTP attempts", integer(measured.httpRequests))}
            ${detail("Chunks", integer(request.transfer.chunks))}
            ${detail("Unique chunks", integer(request.transfer.unique_chunks))}
            ${detail("Uploaded chunks", integer(request.transfer.uploaded_chunks))}
            ${detail("Response download", bytes(request.response_bytes))}
          </div>
          <div class="trace-formula equation-block">${formula}</div>
          <p class="trace-request-note">Response bytes are shown for context but never subtracted from upload savings. Failed and cancelled attempts remain included in session totals. Uploaded-chunk counters follow logical batches; after recovery, inspect attempt evidence for actual retransmissions.</p>
          ${request.error_code ? `<p class="request-error">${escape(request.error_code)}</p>` : ""}
          <button class="text-button" type="button" data-inspect-request="${request.sequence}">Inspect Request Evidence</button>
        </div>`
    return `<details class="trace-request${selectedRequest === request.sequence ? " selected" : ""}" data-request-id="${escape(request.id)}" data-request-sequence="${request.sequence}"${open}>
      <summary>
        <span class="trace-request-chevron">${iconMarkup("chevron", 14)}</span>
        <code class="trace-request-id" translate="no">${escape(request.id)}</code>
        <span class="trace-request-meta metadata-line">${dataValue(request.kind)} ${dataValue(request.host || "local")} ${dataValue(relativeTime(request.started_at))} ${dataValue(duration(measured.elapsedMs))}${status ? dataValue(`HTTP ${request.status}`) : ""}</span>
        ${request.error_code ? `<span class="trace-request-error">${escape(request.error_code)}</span>` : ""}
        <div class="trace-request-values">
          ${selectedRequest === request.sequence ? '<span class="sr-only">Selected request</span>' : ""}
          ${pill(request.state, tone)}
          <strong class="${measured.reduction !== null && measured.reduction < 0 ? "negative" : "accent"}">${escape(measured.pending ? "Pending" : percentage(measured.reduction))}</strong>
          <span class="metadata-line">${measured.pending ? "Transfer totals pending" : `${dataValue(bytes(measured.original))}${iconMarkup("arrow-right", 14)}<span class="sr-only">to</span>${dataValue(bytes(measured.encoded))}`}</span>
        </div>
      </summary>
      ${body}
      ${requestUsageDetails(request)}
    </details>`
  }

  function bindOpenState(): void {
    trace.querySelectorAll<HTMLDetailsElement>("details[data-request-id]").forEach((request) => {
      request.addEventListener("toggle", () => {
        const id = request.dataset.requestId ?? ""
        if (!request.open) {
          openRequests.delete(id)
          return
        }
        openRequests.add(id)
        const sequence = Number(request.dataset.requestSequence)
        if (Number.isSafeInteger(sequence) && sequence > 0 && sequence !== selectedRequest) {
          selectedRequest = sequence
          renderTrace()
        }
      })
    })
  }

  interface TraceFocus {
    inspect?: string
    pageAction?: string
    more: boolean
    requestId?: string
    summary: boolean
  }

  function traceFocus(): TraceFocus | null {
    const active = doc.activeElement as HTMLElement | null
    if (!active || !trace.contains(active)) return null
    return {
      inspect: active.closest<HTMLElement>("[data-inspect-request]")?.dataset.inspectRequest,
      pageAction: active.closest<HTMLElement>("[data-request-page]")?.dataset.requestPage,
      more: Boolean(active.closest("[data-trace-more]")),
      requestId: active.closest<HTMLDetailsElement>("details[data-request-id]")?.dataset.requestId,
      summary: Boolean(active.closest("summary")),
    }
  }

  function restoreTraceFocus(focus: TraceFocus | null): void {
    if (!focus) return
    let target: HTMLElement | null = null
    if (focus.inspect) target = [...trace.querySelectorAll<HTMLElement>("[data-inspect-request]")].find((element) => element.dataset.inspectRequest === focus.inspect) ?? null
    else if (focus.pageAction) target = trace.querySelector<HTMLElement>(`[data-request-page="${focus.pageAction}"]`)
    else if (focus.more) target = trace.querySelector<HTMLElement>("[data-trace-more]")
    else if (focus.requestId) {
      const details = [...trace.querySelectorAll<HTMLDetailsElement>("details[data-request-id]")].find((element) => element.dataset.requestId === focus.requestId)
      target = focus.summary ? details?.querySelector("summary") ?? null : details ?? null
    }
    target?.focus({ preventScroll: true })
  }

  function renderTrace(): void {
    if (!state?.snapshot || tracePress.defer(renderTrace)) return
    const snapshot = state.snapshot
    const session = selected(snapshot)
    if (!session) {
      const fallback = measuredEntries()[0]
      if (!fallback) {
        selectedSession = null
        retention.innerHTML = retentionText(snapshot)
        syncTraceUrl()
        const message = catalogEntries.length
          ? `${integer(catalogEntries.length)} session${catalogEntries.length === 1 ? "" : "s"} are stored by OpenCode, but none have retained gateway measurements. DeltaRelay only measures requests routed through its gateway.`
          : "Requests routed through the gateway will appear here. Global totals remain available."
        empty(message, catalogEntries.length ? "No gateway measurements" : "No retained sessions")
        return
      }
      selectedSession = fallback.id
      showAll = false
      syncTraceUrl()
      renderTrigger()
    }
    const current = selected(snapshot)
    if (!current) return
    const entry = catalogEntry(catalogEntries, current.id)
    const requestPage = requestPages.sync(snapshot, current.id, state?.host ?? "", requestPageSize, selectedRequest)
    const requests = requestPage.requests
    if (!requestPage.loading && !requestPage.error && !requests.some((request) => request.sequence === selectedRequest)) selectedRequest = requests[0]?.sequence ?? null
    const inspected = requests.find((request) => request.sequence === selectedRequest) ?? null
    const measured = inspected ? requestMeasurement(inspected, snapshot.collected_at) : null
    const pipeline = [
      ["Original body", "Decoded source, before chunking. Inspect bytes or JSON.", measured ? bytes(measured.original) : "—"],
      ["Relay inventory", "Actual chunk availability at an observed inventory.", measured ? bytes(measured.reused) : "—"],
      ["Raw chunks uploaded", "Prepared batches and validated acknowledgments; recovery may re-inventory instead of retransmitting.", measured ? bytes(measured.uploaded) : "—"],
      ["Encoded upload", "Counted transport attempts, encoding and payloads.", measured ? bytes(measured.encoded) : "—"],
      [measured && measured.saved < 0 ? "Extra upload" : "Saved", "Calculated original minus encoded; not another byte stream.", measured ? bytes(Math.abs(measured.saved)) : "—"],
    ] as const
    const sessionSummary = sessionMeasurement(current, requests)
    if (requestPage.paged) {
      // Pagination is not missing history. Session totals still cover all
      // requests; only genuinely absent legacy entries count as missing.
      sessionSummary.retainedRequests = requestPage.total
      sessionSummary.missingRequests = requestPage.loading || requestPage.error ? 0 : Math.max(0, current.requests - requestPage.total)
    }
    const bars = barComparison(sessionSummary.original, sessionSummary.encoded)
    const visible = requestPage.paged || showAll ? requests : requests.slice(0, requestPageSize)
    const reductionTone = sessionSummary.reduction !== null && sessionSummary.reduction < 0 ? "negative" : "accent"
    const savedTone = sessionSummary.saved < 0 ? "negative" : ""
    const stateTone = sessionState(current)
    const reduced = sessionSummary.reduction === null ? '<span class="equation-unavailable">No finished body bytes yet; reduction is unavailable.</span>' : reductionEquation(sessionSummary.original, sessionSummary.encoded)
    const coverage = sessionSummary.missingRequests > 0
      ? `<p class="trace-coverage">Session totals include ${dataValue(integer(sessionSummary.missingRequests))} request${sessionSummary.missingRequests === 1 ? "" : "s"} no longer retained. The ledger below covers ${dataValue(integer(sessionSummary.retainedRequests))} retained entr${sessionSummary.retainedRequests === 1 ? "y" : "ies"}.</p>`
      : ""
    const more = requestPage.paged ? requestPages.controls() : requests.length > requestPageSize
      ? `<button class="text-button trace-more" type="button" data-trace-more>${showAll ? `Show Latest ${requestPageSize}` : `Show All ${integer(requests.length)} Retained Requests`}</button>`
      : ""
    const ledger = requestPage.paged && requests.length === 0 && (requestPage.loading || requestPage.error)
      ? more
      : requests.length === 0
      ? `<div class="empty-state trace-requests-empty"><h3>No retained request entries</h3><p>Session totals still include ${dataValue(integer(sessionSummary.totalRequests))} request${sessionSummary.totalRequests === 1 ? "" : "s"}; their request-level entries predate unlimited retention and cannot be reconstructed.</p></div>`
       : `${coverage}${visible.map((request) => renderRequest(request, snapshot)).join("")}${more}`

    const focus = traceFocus()
    const identityFacts: Array<readonly [string, string]> = [
      ["Session ID", current.id || "Unattributed requests"],
      ["Host", current.hosts.join(", ") || "Unknown host"],
      ["Upstream", current.upstream || "Unknown upstream"],
      ...(entry?.model ? [["Model", entry.model] as const] : []),
      ...(entry?.agent ? [["Agent", entry.agent] as const] : []),
      ...(entry?.project ? [["Project", entry.project] as const] : []),
    ]
    const activityFacts: Array<readonly [string, string]> = [
      ["State", stateTone === "active" ? `${current.active} active` : stateTone === "attention" ? "Attention" : "Idle"],
      ["Model requests", integer(sessionSummary.totalRequests)],
      ["Failed", integer(current.failed)],
      ...(current.legacy ? [["Legacy", integer(current.legacy)] as const] : []),
      ["Cancelled", integer(current.cancelled)],
      ["Last activity", relativeTime(current.updated_at)],
    ]
    const totalLabel = bars.negative ? "Extra sent" : "Saved"
    const totalCaption = bars.negative ? `${percentage(bars.savedPercent)} over original` : `${percentage(bars.savedPercent)} less than original`
    trace.innerHTML = `<div class="trace-session-head">
        ${sessionFacts([identityFacts, activityFacts])}
        <div class="trace-session-formula"><span>Upload reduction for this session</span><div class="equation-block">${reduced}</div></div>
      </div>
      <div class="trace-summary-grid">
        ${stat("Upload reduction", percentage(sessionSummary.reduction), "of original body bytes", reductionTone)}
        ${stat(sessionSummary.saved < 0 ? "Extra upload" : "Bandwidth saved", bytes(Math.abs(sessionSummary.saved)), sessionSummary.saved < 0 ? "encoded − original" : "original − encoded", savedTone)}
        ${stat("Original body", bytes(sessionSummary.original), "100% baseline")}
        ${stat("Encoded upload", bytes(sessionSummary.encoded), "manifests, framing, compression, retries")}
      </div>
      <div class="trace-visual">
        <section class="trace-totals">
          <div class="trace-visual-head"><h3>Session upload totals</h3><span class="trace-visual-meta">Session totals · finished requests only</span></div>
          <div class="trace-total-grid" role="img" aria-label="Original body ${escape(bytes(sessionSummary.original))}, encoded upload ${escape(bytes(sessionSummary.encoded))}, saved ${escape(bytes(sessionSummary.saved))}">
            ${totalCell("Original", bytes(sessionSummary.original), bars.originalPercent, "original", "100% baseline")}
            ${totalCell("Sent", bytes(sessionSummary.encoded), bars.encodedPercent, "accent", `${percentage(bars.encodedPercent)} of original`)}
            ${totalCell(totalLabel, bytes(Math.abs(sessionSummary.saved)), bars.savedPercent, bars.negative ? "danger" : "saved", totalCaption)}
          </div>
        </section>
        <section class="trace-stages">
          <div class="trace-visual-head"><h3>From body to wire</h3><span class="trace-visual-meta">Request-level stages, not a packet capture</span></div>
          <div class="trace-selected-request">
            <span class="trace-selected-label">Selected request</span>
            ${inspected ? `<code translate="no">${escape(inspected.id)}</code><span class="trace-selected-meta metadata-line">${dataValue(inspected.kind)}${dataValue(inspected.host || "local")}${dataValue(inspected.state)}${inspected.capture_id ? "" : dataValue("not captured")}</span>` : `<span class="trace-selected-meta">No retained request entries</span>`}
          </div>
          <table class="trace-stage-table">
            <caption class="sr-only">Selected request body-to-wire stages</caption>
            <thead><tr><th scope="col">Stage</th><th scope="col">What it counts</th><th scope="col" class="number">Amount</th></tr></thead>
            <tbody>
              ${pipeline.map(([label, note, value], i) => `<tr><td><span class="trace-stage-step">${i+1}</span><span class="trace-stage-name">${escape(label)}</span></td><td>${escape(note)}</td><td class="number"><code>${escape(measured?.pending ? "Pending" : value)}</code></td></tr>`).join("")}
            </tbody>
          </table>
          <p class="trace-request-note">Select a request in the list below to update these stages. Request-level application payload, not packet capture; use the evidence inspector for captured payloads.</p>
        </section>
      </div>
      <p class="trace-caveat">The comparison bars show session totals; the stages show the selected request. Select a request in the list below to update them. Content reuse and encoded upload are separate views, not an additive stack.</p>
      <div class="trace-requests">
        <div class="trace-requests-head"><div><h3>Requests in this session</h3><p>Retained request entries, newest first. Select one to update the stages above; expand it for full byte accounting.</p></div><span class="section-meta">${dataValue(`${integer(requests.length)} retained`)}${sessionSummary.missingRequests ? ` ${dataValue(`${integer(sessionSummary.missingRequests)} trimmed`)}` : ""}</span></div>
        ${ledger}
      </div>`
    bindOpenState()
    restoreTraceFocus(focus)
    inspector.update(inspected, snapshot.inspection, snapshot.collected_at)
    syncTraceUrl()
  }

  trigger.addEventListener("click", () => openSessionBrowser())
  closeDialog.addEventListener("click", () => dialog.close())
  dialog.addEventListener("click", (event) => {
    if (event.target !== dialog) return
    const bounds = dialog.getBoundingClientRect()
    if (event.clientX < bounds.left || event.clientX > bounds.right || event.clientY < bounds.top || event.clientY > bounds.bottom) dialog.close()
  })
  search.addEventListener("input", () => {
    sessionQuery = search.value
    sessionPage = 1
    browserNotice = ""
    renderSessionBrowser()
  })
  daySelect.addEventListener("change", () => {
    sessionDay = daySelect.value
    sessionPage = 1
    browserNotice = ""
    renderSessionBrowser()
  })
  availabilitySelect.addEventListener("change", () => {
    sessionAvailability = availabilitySelect.value === "measured" ? "measured" : "all"
    sessionPage = 1
    browserNotice = ""
    renderSessionBrowser()
  })
  for (const button of sortButtons) {
    button.addEventListener("click", () => {
      const key = asSessionSortKey(button.dataset.sortKey)
      if (key) sortSessionsBy(key)
    })
  }
  sortSelect.addEventListener("change", () => {
    const key = asSessionSortKey(sortSelect.value)
    if (key) sortSessionsBy(key)
  })
  sortDirectionButton.addEventListener("click", reverseSessionSort)
  previous.addEventListener("click", () => {
    sessionPage--
    renderSessionBrowser()
  })
  next.addEventListener("click", () => {
    sessionPage++
    renderSessionBrowser()
  })
  rowsBody.addEventListener("click", (event) => {
    const choice = (event.target as Element).closest<HTMLButtonElement>("[data-session-choice]")
    if (!choice) return
    chooseSession(choice.dataset.sessionChoice ?? "")
  })
  root.addEventListener("click", (event) => {
    const pageButton = (event.target as Element).closest<HTMLButtonElement>("[data-request-page]")
    if (pageButton) {
      requestPages.navigate(pageButton.dataset.requestPage!)
      return
    }
    const inspect = (event.target as Element).closest<HTMLButtonElement>("[data-inspect-request]")
    if (inspect?.dataset.inspectRequest) {
      selectedRequest = Number(inspect.dataset.inspectRequest)
      renderTrace()
      inspectorRoot.scrollIntoView?.({ block: "start" })
      return
    }
    const button = (event.target as Element).closest<HTMLButtonElement>("[data-trace-more]")
    if (!button) return
    showAll = !showAll
    renderTrace()
  })

  updateSortControls()

  return {
    destroy() {
      rowPress.destroy()
      tracePress.destroy()
      inspector.destroy()
      requestPages.destroy()
    },
    render(nextState) {
      state = nextState
      const snapshot = nextState.snapshot
      catalogEntries = catalogSessions(snapshot, nextState.catalog ?? null, nextState.host)
      if (!snapshot) {
        renderPending()
        return
      }
      retention.innerHTML = retentionText(snapshot)
      renderTrigger()
      if (dialog.open) renderSessionBrowser()
      if (catalogEntries.length === 0) {
        selectedSession = null
        empty("Requests routed through the gateway will appear here. Global totals remain available.")
        return
      }
      if (selectedSession === null || !displaySessions(snapshot, nextState.host).some((session) => session.id === selectedSession)) {
        const fallback = measuredEntries()[0]
        selectedSession = fallback?.id ?? null
        showAll = false
      }
      if (selectedSession === null) {
        syncTraceUrl()
        empty(
          `${integer(catalogEntries.length)} session${catalogEntries.length === 1 ? "" : "s"} are stored by OpenCode, but none have retained gateway measurements. DeltaRelay only measures requests routed through its gateway.`,
          "No gateway measurements",
        )
        return
      }
      renderTrigger()
      syncTraceUrl()
      renderTrace()
    },
  }
}
