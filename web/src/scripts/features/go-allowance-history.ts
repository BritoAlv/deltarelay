import { escapeHtml } from "../../lib/html.js"
import { span } from "../../lib/metrics.js"
import { loadingIndicator } from "../../lib/presentation.js"
import { formatAxisLabel, formatBucketWindow, formatDateTime, niceScale, type TrafficRange } from "../../lib/traffic.js"
import {
  fetchUsageHistory,
  usageHistoryWindows,
  type SystemUsageHistory,
  type UsageHistoryAccount,
  type UsageHistoryBucket,
  type UsageHistoryWindow,
} from "../../lib/usage-history.js"
import {
  buildCumulative,
  chartAriaLabel,
  chartDescription,
  chartNote,
  chartTitle,
  coverage,
  formatAllowanceUnit,
  formatBucketCoverage,
  formatPercentX100,
  goAllowanceScales,
  goAllowanceViews,
  hasLimited,
  latestObservation,
  levelTicks,
  noRecentFetch,
  resetIndices,
  scaleMaximum,
  selectAccount,
  unobservedRuns,
  usageWindowLabels,
  type GoAllowanceScale,
  type GoAllowanceView,
  type UnobservedBand,
} from "../../lib/usage-history-view.js"
import type { Snapshot } from "../../lib/types.js"
import { required, requiredById } from "../dom.js"

export interface ActiveGoAccount {
  id?: string
  label: string
}

export interface GoAllowanceHistoryFeature {
  render(snapshot: Snapshot | null, range: TrafficRange | null, paused: boolean, activeAccount?: ActiveGoAccount): void
  refresh(): void
  destroy(): void
}

interface ChartLayout {
  width: number
  height: number
  left: number
  right: number
  startMs: number
  endMs: number
  bucketMs: number
  count: number
  xCenter: (index: number) => number
  observedIndices: number[]
  hits: ChartHit[]
}

interface ChartHit {
  index: number
  x: number
  y: number
}

const hitRadius = 12

interface NoticeMessage {
  html: string
  warning: boolean
}

const maximumChartWidth = 760
const desktopChartHeight = 248
const minimumChartWidth = 280
const minimumChartHeight = 200
const hatchID = "go-allowance-hatch"

function rangeKey(range: TrafficRange): string {
  return `${range.start}:${range.end}:${range.bucketMs}`
}

function axisIndices(length: number, target: number): number[] {
  if (length <= target) return Array.from({ length }, (_, index) => index)
  const indices: number[] = []
  for (let index = 0; index < target; index++) {
    const value = Math.round(index * (length - 1) / (target - 1))
    if (!indices.includes(value)) indices.push(value)
  }
  return indices
}

function formatAxisPercent(value: number): string {
  const rounded = Math.abs(value - Math.round(value)) < 0.001 ? Math.round(value) : value
  return `${rounded.toLocaleString(undefined, { maximumFractionDigits: 1 })}%`
}

function failureName(cause: unknown): string {
  return typeof cause === "object" && cause !== null && "name" in cause
    ? String((cause as { name?: unknown }).name)
    : ""
}

function bucketEnd(bucket: UsageHistoryBucket, history: SystemUsageHistory): number {
  return Math.min(Date.parse(history.end), Date.parse(bucket.start) + history.bucket_seconds * 1_000)
}

function observedEnd(bucket: UsageHistoryBucket, history: SystemUsageHistory): number {
  return Math.min(Date.parse(history.end), Date.parse(bucket.start) + bucket.seconds * 1_000)
}

function bandLabel(band: UnobservedBand, width: number): string {
  if (band.kind === "before") return width >= 86 ? band.label : ""
  if (band.kind === "gap") return width >= 34 ? band.label : ""
  return width >= 78 ? band.label : ""
}

export function mountGoAllowanceHistory(root: HTMLElement): GoAllowanceHistoryFeature {
  const subtitle = required<HTMLElement>(root, "[data-go-allowance-subtitle]")
  const panelTitle = required<HTMLElement>(root, "#go-allowance-title")
  const accounts = requiredById<HTMLElement>(root, "go-allowance-accounts")
  const status = requiredById<HTMLElement>(root, "go-allowance-status")
  const summary = requiredById<HTMLElement>(root, "go-allowance-summary")
  const coverageElement = requiredById<HTMLElement>(root, "go-allowance-coverage")
  const notice = requiredById<HTMLElement>(root, "go-allowance-notice")
  const chartTitleElement = required<HTMLElement>(root, "[data-go-allowance-chart-title]")
  const chartDescriptionElement = required<HTMLElement>(root, "[data-go-allowance-chart-description]")
  const chartNoteElement = required<HTMLElement>(root, "[data-go-allowance-chart-note]")
  const scaleGroup = requiredById<HTMLElement>(root, "go-allowance-scale")
  const legend = requiredById<HTMLElement>(root, "go-allowance-legend")
  const chart = requiredById<HTMLElement>(root, "go-allowance-chart")
  const tooltip = requiredById<HTMLElement>(root, "go-allowance-tooltip")
  const footerState = required<HTMLElement>(root, "[data-go-allowance-footer-state]")
  const viewButtons = [...root.querySelectorAll<HTMLButtonElement>("[data-go-allowance-view]")]
  const scaleButtons = [...root.querySelectorAll<HTMLButtonElement>("[data-go-allowance-scale]")]
  const totalValues = Object.fromEntries(usageHistoryWindows.map((window) => [
    window,
    required<HTMLElement>(root, `[data-go-allowance-total="${window}"]`),
  ])) as Record<UsageHistoryWindow, HTMLElement>
  const totalUnits = Object.fromEntries(usageHistoryWindows.map((window) => [
    window,
    required<HTMLElement>(root, `[data-go-allowance-unit="${window}"]`),
  ])) as Record<UsageHistoryWindow, HTMLElement>
  const viewWindow = root.ownerDocument.defaultView
  const document = root.ownerDocument

  let snapshotReady = false
  let range: TrafficRange | null = null
  let activeKey = ""
  let paused = false
  let activeAccount: ActiveGoAccount | null = null
  let data: SystemUsageHistory | null = null
  let dataKey = ""
  let pendingKey = ""
  let failureKey = ""
  let error = ""
  let loading = false
  let lastLoadedAt: number | null = null
  let selectedAccountId: string | null = null
  let accountsSignature = ""
  let noticeMarkup = ""
  let view: GoAllowanceView = "cumulative"
  let scale: GoAllowanceScale = "all"
  let controller: AbortController | null = null
  let request = 0
  let destroyed = false
  let layout: ChartLayout | null = null
  let activeIndex: number | null = null
  let pinned: number | null = null
  let resizeFrame = 0
  let lastWidth = 0
  let lastHeight = 0
  let observer: ResizeObserver | null = null
  let windowResize: (() => void) | null = null
  const schedule = viewWindow?.requestAnimationFrame?.bind(viewWindow) ?? ((callback: FrameRequestCallback) => setTimeout(() => callback(Date.now()), 16))

  function historyForRange(): SystemUsageHistory | null {
    return data && dataKey === activeKey ? data : null
  }

  function hasCurrentActiveId(): boolean {
    return Boolean(activeAccount?.id)
  }

  function isActive(account: UsageHistoryAccount): boolean {
    return hasCurrentActiveId() ? account.id === activeAccount?.id : account.active
  }

  function currentActiveHistory(history: SystemUsageHistory): UsageHistoryAccount | null {
    const id = activeAccount?.id
    if (id) return history.accounts.find((account) => account.id === id) ?? null
    return history.accounts.find((account) => account.active) ?? null
  }

  function accountFor(history: SystemUsageHistory | null): UsageHistoryAccount | null {
    if (!history) return null
    if (selectedAccountId && !history.accounts.some((account) => account.id === selectedAccountId)) selectedAccountId = null
    return selectAccount(history.accounts, selectedAccountId, activeAccount?.id ?? null)
  }

  function currentlyLoading(): boolean {
    return loading && pendingKey === activeKey
  }

  function summaryPlaceholder(): string {
    if (!snapshotReady || !range || currentlyLoading()) return "Loading…"
    if (error) return "Unavailable"
    const history = historyForRange()
    if (history?.state === "not_configured") return "Not configured"
    if (history) return "No history"
    if (paused) return "Refresh paused"
    return "Unavailable"
  }

  function statusInfo(history: SystemUsageHistory | null, account: UsageHistoryAccount | null): { label: string; tone: string } {
    if (!snapshotReady || !range) return { label: "Loading", tone: "loading" }
    if (!history) {
      if (error) return { label: "Unavailable", tone: "warning" }
      if (paused) return { label: "Paused", tone: "neutral" }
      return { label: "Loading", tone: "loading" }
    }
    if (error) return { label: "Refresh failed", tone: "warning" }
    if (history.state === "not_configured") return { label: "Not configured", tone: "neutral" }
    if (history.storage_error) return { label: "Storage error", tone: "warning" }
    if (paused) return { label: "Paused", tone: "neutral" }
    const latest = latestObservation(account)
    if (noRecentFetch(history, latest)) return { label: "No recent fetch", tone: "warning" }
    if (!history.persistent) return { label: "In memory", tone: "neutral" }
    if (history.accounts.length === 0) return { label: "No history", tone: "neutral" }
    if (account && !isActive(account) && !currentActiveHistory(history)) return { label: "Saved key", tone: "neutral" }
    return { label: "Recorded", tone: "neutral" }
  }

  function activeContext(history: SystemUsageHistory, account: UsageHistoryAccount): string {
    const active = currentActiveHistory(history)
    if (!active || isActive(account)) return ""
    return `<div class="provider-account-active-context"><span class="provider-usage-key-status active">Active key</span> <span dir="auto">${escapeHtml(active.label)}</span></div>`
  }

  function renderAccounts(history: SystemUsageHistory | null, account: UsageHistoryAccount | null, focusSummary: boolean): void {
    if (!history) {
      if (focusSummary) accounts.querySelector<HTMLElement>("summary")?.focus()
      return
    }
    const signature = account && history.accounts.length > 0
      ? JSON.stringify([
          history.accounts.map((option) => [option.id, option.label, isActive(option)]),
          account.id,
          activeAccount?.label ?? "",
        ])
      : ""
    if (signature === accountsSignature) {
      if (focusSummary) accounts.querySelector<HTMLElement>("summary")?.focus()
      return
    }
    const previous = accounts.querySelector<HTMLDetailsElement>("details")
    const wasOpen = previous?.open ?? false
    const scrolled = previous?.querySelector<HTMLElement>(".provider-account-options")?.scrollTop ?? 0
    const focused = accounts.contains(document.activeElement)
    accountsSignature = signature
    if (!account || history.accounts.length === 0) {
      accounts.replaceChildren()
      accounts.hidden = true
      if (focused) panelTitle.focus()
      return
    }
    const focusedAccount = focused && document.activeElement instanceof HTMLInputElement
      ? document.activeElement.dataset.goAllowanceAccount
      : undefined
    accounts.hidden = false
    if (history.accounts.length === 1) {
      const marker = isActive(account)
        ? '<span class="provider-usage-key-status active">Active key</span>'
        : '<span class="go-allowance-saved-marker">Saved key</span>'
      accounts.innerHTML = `<div class="go-allowance-account-static"><span class="go-allowance-account-prefix">Account</span> <strong dir="auto" title="${escapeHtml(account.label)}">${escapeHtml(account.label)}</strong> ${marker}</div>`
      if (focused) panelTitle.focus()
      return
    }
    const options = history.accounts.map((option) => `<label class="provider-account-option"><input type="radio" name="go-allowance-account" data-go-allowance-account="${escapeHtml(option.id)}"${option.id === account.id ? " checked" : ""}><span dir="auto">${escapeHtml(option.label)}</span>${isActive(option) ? '<span class="provider-usage-key-status active">Active key</span>' : '<span class="go-allowance-saved-marker">Saved</span>'}</label>`).join("")
    accounts.innerHTML = `<details class="provider-account-chooser go-allowance-chooser"><summary class="provider-account-trigger" aria-label="Account ${escapeHtml(account.label)}; choose Go account history to view"><span class="go-allowance-account-summary"><span class="go-allowance-account-prefix">Account</span> <strong dir="auto" title="${escapeHtml(account.label)}">${escapeHtml(account.label)}</strong></span><svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false"><path d="m6 9 6 6 6-6"/></svg></summary><fieldset class="provider-account-options"><legend class="sr-only">Account history to view</legend>${options}</fieldset><p class="provider-usage-message">Recorded history only. Change the active key in OpenCode.</p></details>${activeContext(history, account)}`
    const chooser = accounts.querySelector<HTMLDetailsElement>("details")
    if (chooser && wasOpen) chooser.open = true
    const optionsElement = chooser?.querySelector<HTMLElement>(".provider-account-options")
    if (optionsElement) optionsElement.scrollTop = scrolled
    if (focusSummary) chooser?.querySelector<HTMLElement>("summary")?.focus()
    else if (chooser && focused) {
      const input = focusedAccount
        ? [...chooser.querySelectorAll<HTMLInputElement>("input[data-go-allowance-account]")].find((option) => option.dataset.goAllowanceAccount === focusedAccount)
        : null
      const target = input ?? chooser.querySelector<HTMLElement>("summary")
      target?.focus({ preventScroll: true })
    }
  }

  function noticesFor(history: SystemUsageHistory | null, account: UsageHistoryAccount | null): NoticeMessage[] {
    const messages: NoticeMessage[] = []
    const latest = latestObservation(account)
    if (history && error) {
      const loaded = lastLoadedAt === null ? "an earlier response" : formatDateTime(lastLoadedAt)
      messages.push({ html: `<strong>Refresh failed.</strong> Showing the last history loaded at ${escapeHtml(loaded)}; it may be out of date.`, warning: true })
    }
    if (history && account && !isActive(account) && !currentActiveHistory(history)) {
      const message = activeAccount
        ? `<strong>Active key <span dir="auto">${escapeHtml(activeAccount.label)}</span></strong> has no recorded history in this range. Showing saved key <span dir="auto">${escapeHtml(account.label)}</span>.`
        : `<strong>No active key history is available.</strong> Showing saved key <span dir="auto">${escapeHtml(account.label)}</span>.`
      messages.push({ html: message, warning: false })
    }
    if (history?.storage_error) {
      messages.push({ html: "New observations may not be saved; history can be incomplete after a restart.", warning: true })
    }
    if (history && !history.persistent) {
      messages.push({ html: "History is in memory only and is lost when the supervisor restarts.", warning: false })
    }
    if (paused) {
      messages.push({ html: "<strong>Dashboard paused.</strong> This panel is not re-reading history; the last loaded response is shown.", warning: false })
    } else if (history && latest && noRecentFetch(history, latest)) {
      const gap = span((Date.parse(history.end) - latest.end) / 1_000)
      messages.push({ html: `<strong>No recent usage fetch.</strong> The last recorded observation ended <time datetime="${escapeHtml(new Date(latest.end).toISOString())}">${escapeHtml(formatDateTime(latest.end))}</time>, ${escapeHtml(gap)} before the end of this range. History updates only when Go usage is fetched; <a href="/system">open System health</a> to record new observations.`, warning: true })
    }
    if (history && history.state === "ready" && history.accounts.length === 0 && activeAccount) {
      messages.push({ html: `<strong>Active key <span dir="auto">${escapeHtml(activeAccount.label)}</span></strong> has no recorded history in this range.`, warning: false })
    }
    return messages
  }

  function coveredText(history: SystemUsageHistory, account: UsageHistoryAccount): string {
    const state = coverage(account, history)
    return state.full
      ? "Totals cover the whole selected range."
      : `Totals cover <strong>${escapeHtml(span(state.observedSeconds))}</strong> of ${escapeHtml(span(state.spanSeconds))} with recorded observations. Unobserved time is excluded, not counted as zero.`
  }

  function footerMarkup(history: SystemUsageHistory | null, account: UsageHistoryAccount | null): string {
    if (!history) {
      if (error) return "No history response loaded."
      if (paused) return "Refresh paused."
      return "Waiting for usage history…"
    }
    const latest = latestObservation(account)
    const tracking = `<time datetime="${escapeHtml(history.tracking_since)}">${escapeHtml(formatDateTime(Date.parse(history.tracking_since)))}</time>`
    return latest
      ? `Tracking since ${tracking} · Last recorded <time datetime="${escapeHtml(new Date(latest.end).toISOString())}">${escapeHtml(formatDateTime(latest.end))}</time>`
      : `Tracking since ${tracking} · No recorded observation`
  }

  function legendItem(label: string, swatch: string): string {
    return `<span class="go-allowance-legend-item">${swatch}${escapeHtml(label)}</span>`
  }

  function seriesSwatch(window: UsageHistoryWindow): string {
    return `<i class="go-allowance-swatch ${window}" aria-hidden="true"></i>`
  }

  function renderLegend(history: SystemUsageHistory | null, account: UsageHistoryAccount | null): void {
    if (!history || !account) {
      legend.replaceChildren()
      legend.hidden = true
      return
    }
    const bands = unobservedRuns(account, history)
    const items: string[] = []
    if (view === "level") {
      for (const window of usageHistoryWindows) items.push(legendItem(usageWindowLabels[window], seriesSwatch(window)))
      items.push(legendItem("100% limit", '<i class="go-allowance-ref" aria-hidden="true"></i>'))
      if (resetIndices(account).length > 0) items.push(legendItem("Reset drop", '<span class="go-allowance-glyph reset" aria-hidden="true">↓</span>'))
      if (usageHistoryWindows.some((window) => hasLimited(account, window))) items.push(legendItem("At limit", '<span class="go-allowance-glyph" aria-hidden="true">◆</span>'))
    } else {
      const windows = scale === "all" ? usageHistoryWindows : [scale]
      for (const window of windows) items.push(legendItem(usageWindowLabels[window], seriesSwatch(window)))
      items.push(legendItem("100% = one allowance", '<i class="go-allowance-ref" aria-hidden="true"></i>'))
    }
    if (bands.length > 0) items.push(legendItem("Unobserved", '<i class="go-allowance-gap-key" aria-hidden="true"></i>'))
    legend.hidden = false
    legend.dataset.view = view
    legend.innerHTML = items.join("")
  }

  function placeholder(title: string, detail: string, busy: boolean): void {
    chart.innerHTML = `<div class="chart-placeholder">${busy ? loadingIndicator(title) : `<div><strong>${escapeHtml(title)}</strong><span>${escapeHtml(detail)}</span></div>`}</div>`
    chart.setAttribute("aria-busy", String(busy))
    chart.setAttribute("aria-label", `${title} ${detail}`.trim())
    chart.dataset.view = view
    tooltip.hidden = true
    layout = null
    activeIndex = null
    pinned = null
    lastWidth = 0
    lastHeight = 0
  }

  function emptyPlaceholder(history: SystemUsageHistory | null): void {
    if (!snapshotReady || !range) {
      placeholder("Loading recorded Go allowance history…", "", true)
      return
    }
    if (currentlyLoading()) {
      placeholder("Loading recorded Go allowance history…", "", true)
      return
    }
    if (error) {
      placeholder("Usage history is unavailable.", `${error} Refresh the dashboard to retry; open System health to record history.`, false)
      return
    }
    if (history?.state === "not_configured") {
      placeholder("OpenCode Go is not configured for this dashboard.", "Configure a Go account in OpenCode and open System health to record history.", false)
      return
    }
    if (history) {
      placeholder("No recorded Go allowance history in this range.", "History appears after Go usage is fetched, primarily while System health is open.", false)
      return
    }
    if (paused) {
      placeholder("Refresh paused", "Resume the dashboard to read history for this range.", false)
      return
    }
    placeholder("Usage history is unavailable.", "Refresh the dashboard to retry; open System health to record history.", false)
  }

  function tooltipHtml(history: SystemUsageHistory, account: UsageHistoryAccount, index: number): string {
    const bucket = account.buckets[index]
    if (!bucket) return ""
    const start = Date.parse(bucket.start)
    const end = bucketEnd(bucket, history)
    const time = `<div class="tooltip-time">${escapeHtml(formatBucketWindow(start, end, history.bucket_seconds * 1_000))}</div>`
    const coverageText = `Coverage: ${formatBucketCoverage(bucket.seconds, (end - start) / 1_000)} · ${bucket.samples.toLocaleString()} samples`
    if (bucket.samples <= 0) {
      const rows = usageHistoryWindows.map((window) => `<div class="go-allowance-tooltip-row"><span class="go-allowance-tooltip-window">${escapeHtml(usageWindowLabels[window])}</span><span class="go-allowance-tooltip-value">No observation</span></div>`).join("")
      return `${time}<p class="go-allowance-tooltip-gap"><strong>Gap</strong> — no observation in this bucket. Not zero consumption.</p><div class="go-allowance-tooltip-rows">${rows}</div><p class="go-allowance-tooltip-note">Coverage: no samples</p>`
    }
    if (view === "level") {
      const rows = usageHistoryWindows.map((window) => {
        const point = bucket[window]
        const level = point.level_percent_x100 === null ? "—" : formatPercentX100(point.level_percent_x100)
        const used = formatPercentX100(point.consumed_percent_x100)
        return `<div class="go-allowance-tooltip-row"><span class="go-allowance-tooltip-window">${escapeHtml(usageWindowLabels[window])}</span><span class="go-allowance-tooltip-value"><b>${escapeHtml(level)} level</b>${point.limited ? " · at limit" : ""} · ${escapeHtml(used)} used</span></div>`
      }).join("")
      const resets = usageHistoryWindows.map((window) => {
        const value = bucket[window].resets_at
        return `${usageWindowLabels[window]} ${value ? formatDateTime(Date.parse(value)) : "—"}`
      }).join(" · ")
      return `${time}<div class="go-allowance-tooltip-rows">${rows}</div><p class="go-allowance-tooltip-meta">Next reset: ${escapeHtml(resets)}</p><p class="go-allowance-tooltip-note">${escapeHtml(coverageText)}</p>`
    }
    const cumulative = buildCumulative(account)
    const rows = usageHistoryWindows.map((window) => {
      const point = bucket[window]
      return `<div class="go-allowance-tooltip-row"><span class="go-allowance-tooltip-window">${escapeHtml(usageWindowLabels[window])}</span><span class="go-allowance-tooltip-value">${escapeHtml(formatPercentX100(point.consumed_percent_x100))} used${point.limited ? " · at limit" : ""} · <b>${escapeHtml(formatPercentX100(cumulative[window][index]!))}</b> cumulative</span></div>`
    }).join("")
    return `${time}<div class="go-allowance-tooltip-rows">${rows}</div><p class="go-allowance-tooltip-meta">Cumulative totals cover recorded buckets only.</p><p class="go-allowance-tooltip-note">${escapeHtml(coverageText)}</p>`
  }

  function showTooltip(index: number): void {
    if (!layout) return
    const history = historyForRange()
    const account = accountFor(history)
    if (!history || !account || index < 0 || index >= layout.count) return
    activeIndex = index
    tooltip.innerHTML = tooltipHtml(history, account, index)
    tooltip.hidden = false
    const width = tooltip.offsetWidth || 240
    const chartWidth = chart.clientWidth || layout.width
    const x = (layout.xCenter(index) / layout.width) * chartWidth
    tooltip.style.left = `${Math.max(8, Math.min(chartWidth - width - 8, x - width / 2)).toFixed(1)}px`
    tooltip.style.top = "8px"
    const cursor = chart.querySelector<SVGLineElement>("line.go-allowance-cursor")
    if (cursor) {
      const xValue = layout.xCenter(index).toFixed(1)
      cursor.setAttribute("x1", xValue)
      cursor.setAttribute("x2", xValue)
      cursor.style.display = ""
    }
  }

  function hideTooltip(): void {
    tooltip.hidden = true
    activeIndex = null
    const cursor = chart.querySelector<SVGLineElement>("line.go-allowance-cursor")
    if (cursor) cursor.style.display = "none"
  }

  function firstObservedIndex(): number {
    return layout?.observedIndices[0] ?? -1
  }

  function drawChart(history: SystemUsageHistory, account: UsageHistoryAccount): void {
    const width = Math.max(minimumChartWidth, chart.clientWidth || chart.parentElement?.clientWidth || maximumChartWidth)
    const height = Math.max(minimumChartHeight, chart.clientHeight || desktopChartHeight)
    const left = width < 520 ? 46 : 56
    const right = width - 14
    const top = 18
    const bottom = height - 30
    const plotWidth = right - left
    const plotHeight = bottom - top
    const startMs = Date.parse(history.start)
    const endMs = Date.parse(history.end)
    const bucketMs = history.bucket_seconds * 1_000
    const spanMs = Math.max(1, endMs - startMs)
    const count = account.buckets.length
    const xTime = (at: number) => left + Math.max(0, Math.min(1, (at - startMs) / spanMs)) * plotWidth
    const xCenter = (index: number) => {
      const bucket = account.buckets[index]
      if (!bucket) return left
      const start = Date.parse(bucket.start)
      return xTime(start + (observedEnd(bucket, history) - start) / 2)
    }
    const observedIndices = account.buckets
      .map((bucket, index) => bucket.samples > 0 ? index : -1)
      .filter((index) => index >= 0)
    const cumulativeScale = view === "cumulative" ? niceScale(0, scaleMaximum(account, scale), 4) : null
    const y = view === "level"
      ? (value: number) => bottom - Math.max(0, Math.min(100, value)) / 100 * plotHeight
      : (value: number) => bottom - (value - (cumulativeScale?.min ?? 0)) / Math.max(1, (cumulativeScale?.max ?? 100) - (cumulativeScale?.min ?? 0)) * plotHeight
    const bands = unobservedRuns(account, history)
    const bandMarkup = bands.map((band) => {
      const x1 = xTime(band.start)
      const x2 = xTime(band.end)
      const bandWidth = x2 - x1
      if (bandWidth <= 0.5) return ""
      const label = bandLabel(band, bandWidth)
      const text = label
        ? `<text class="go-allowance-band-label" x="${((x1 + x2) / 2).toFixed(1)}" y="${(top + 11).toFixed(1)}" text-anchor="middle">${escapeHtml(label)}</text>`
        : ""
      return `<rect class="go-allowance-band" x="${x1.toFixed(1)}" y="${top}" width="${bandWidth.toFixed(1)}" height="${plotHeight}"/><line class="go-allowance-band-edge" x1="${x1.toFixed(1)}" x2="${x1.toFixed(1)}" y1="${top}" y2="${bottom}"/>${text}`
    }).join("")
    const ticks = view === "level" ? [...levelTicks] : cumulativeScale?.ticks ?? []
    const grid = ticks.map((value) => {
      const position = y(value)
      return `<line class="chart-grid" x1="${left}" x2="${right}" y1="${position.toFixed(1)}" y2="${position.toFixed(1)}"/><text class="chart-axis" x="${left - 8}" y="${(position + 3.5).toFixed(1)}" text-anchor="end">${escapeHtml(formatAxisPercent(value))}</text>`
    }).join("")
    const limitY = y(100)
    const limitLabel = view === "level" ? "100% limit" : "100% = one allowance"
    const limitLabelY = Math.max(top + 10, Math.min(bottom - 4, limitY - 4))
    const limitLine = `<line class="go-allowance-limit" x1="${left}" x2="${right}" y1="${limitY.toFixed(1)}" y2="${limitY.toFixed(1)}"/><text class="go-allowance-limit-label" x="${right}" y="${limitLabelY.toFixed(1)}" text-anchor="end">${escapeHtml(limitLabel)}</text>`
    const zeroLine = view === "cumulative" ? `<line class="chart-zero" x1="${left}" x2="${right}" y1="${y(0).toFixed(1)}" y2="${y(0).toFixed(1)}"/>` : ""
    let seriesMarkup = ""
    const hits: ChartHit[] = []
    if (view === "level") {
      for (const window of usageHistoryWindows) {
        const points: { index: number; level: number }[] = []
        for (const index of observedIndices) {
          const level = account.buckets[index]![window].level_percent_x100
          if (level !== null) points.push({ index, level })
        }
        let path = ""
        let connectors = ""
        let previous: ChartHit | null = null
        for (const { index, level } of points) {
          const x = xCenter(index)
          const position = y(level / 100)
          if (previous !== null && index !== previous.index + 1) {
            connectors += `M${previous.x.toFixed(1)},${previous.y.toFixed(1)}L${x.toFixed(1)},${position.toFixed(1)}`
          }
          path += `${previous !== null && index === previous.index + 1 ? "L" : "M"}${x.toFixed(1)},${position.toFixed(1)}`
          previous = { index, x, y: position }
          hits.push(previous)
        }
        const dots = points.map(({ index, level }) => `<circle class="go-allowance-dot ${window}" cx="${xCenter(index).toFixed(1)}" cy="${y(level / 100).toFixed(1)}" r="3"/>`).join("")
        const diamonds = points
          .filter(({ index }) => account.buckets[index]![window].limited === true)
          .map(({ index, level }) => {
            const x = xCenter(index)
            const position = y(level / 100)
            return `<path class="go-allowance-limit-dot" d="M${x.toFixed(1)},${(position - 4).toFixed(1)} L${(x + 4).toFixed(1)},${position.toFixed(1)} L${x.toFixed(1)},${(position + 4).toFixed(1)} L${(x - 4).toFixed(1)},${position.toFixed(1)} Z"/>`
          }).join("")
        seriesMarkup += `<path class="go-allowance-series ${window}" d="${path}"/>${connectors ? `<path class="go-allowance-series gap-connector ${window}" d="${connectors}"/>` : ""}${dots}${diamonds}`
      }
      seriesMarkup += resetIndices(account).map((index) => {
        const x = xTime(Date.parse(account.buckets[index]!.start))
        return `<line class="go-allowance-reset-tick" x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${top}" y2="${bottom}"/>`
      }).join("")
    } else {
      const windows = scale === "all" ? usageHistoryWindows : [scale]
      const cumulative = buildCumulative(account)
      for (const window of windows) {
        let path = ""
        let connectors = ""
        let previous: { index: number; endX: number; endY: number } | null = null
        for (const index of observedIndices) {
          const bucket = account.buckets[index]!
          const after = cumulative[window][index]!
          const before = after - bucket[window].consumed_percent_x100
          const startX = xTime(Date.parse(bucket.start))
          const endX = xTime(observedEnd(bucket, history))
          const beforeY = y(before / 100)
          const afterY = y(after / 100)
          if (previous === null) path += `M${startX.toFixed(1)},${beforeY.toFixed(1)}`
          else if (index === previous.index + 1) path += `L${startX.toFixed(1)},${beforeY.toFixed(1)}`
          else {
            connectors += `M${previous.endX.toFixed(1)},${previous.endY.toFixed(1)} H${startX.toFixed(1)}`
            path += `M${startX.toFixed(1)},${beforeY.toFixed(1)}`
          }
          path += `L${endX.toFixed(1)},${afterY.toFixed(1)}`
          previous = { index, endX, endY: afterY }
        }
        const lastIndex = observedIndices[observedIndices.length - 1]
        const lastEnd = lastIndex === undefined
          ? ""
          : `<circle class="go-allowance-end-dot ${window}" cx="${xTime(observedEnd(account.buckets[lastIndex]!, history)).toFixed(1)}" cy="${y(cumulative[window][lastIndex]! / 100).toFixed(1)}" r="3.2"/>`
        seriesMarkup += `<path class="go-allowance-series ${window}" d="${path}"/>${connectors ? `<path class="go-allowance-series gap-connector ${window}" d="${connectors}"/>` : ""}${lastEnd}`
      }
    }
    const labelIndices = axisIndices(count, width < 420 ? 4 : width < 720 ? 5 : 7)
    const xLabels = labelIndices.map((index, position, all) => {
      const bucket = account.buckets[index]
      if (!bucket) return ""
      const at = all.length === 1
        ? startMs
        : position === 0
          ? Date.parse(bucket.start)
          : position === all.length - 1
            ? endMs
            : Date.parse(bucket.start) + bucketMs / 2
      const x = position === 0 ? left : position === all.length - 1 ? right : xCenter(index)
      const anchor = position === 0 ? "start" : position === all.length - 1 ? "end" : "middle"
      return `<text class="chart-axis" x="${x.toFixed(1)}" y="${(height - 10).toFixed(1)}" text-anchor="${anchor}">${escapeHtml(formatAxisLabel(at, spanMs))}</text>`
    }).join("")
    const empty = observedIndices.length === 0
      ? `<text class="go-allowance-empty" x="${((left + right) / 2).toFixed(1)}" y="${((top + bottom) / 2).toFixed(1)}" text-anchor="middle">No recorded observations</text>`
      : ""
    chart.innerHTML = `<svg viewBox="0 0 ${width} ${height}" preserveAspectRatio="xMidYMid meet" aria-hidden="true">
      <defs><pattern id="${hatchID}" width="5" height="5" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="5" height="5" fill="transparent"/><line x1="0" y1="0" x2="0" y2="5" stroke="var(--subtle)" stroke-width="1.2"/></pattern></defs>
      ${bandMarkup}${grid}${zeroLine}${limitLine}${seriesMarkup}${xLabels}${empty}<line class="go-allowance-cursor" x1="0" x2="0" y1="${top}" y2="${bottom}" style="display:none"/>
    </svg>`
    chart.dataset.view = view
    chart.setAttribute("aria-busy", "false")
    chart.setAttribute("aria-label", chartAriaLabel({
      account,
      history,
      rangeLabel: range?.label ?? "Selected range",
      view,
      scale,
      paused,
      error,
    }))
    layout = { width, height, left, right, startMs, endMs, bucketMs, count, xCenter, observedIndices, hits }
    lastWidth = width
    lastHeight = height
    const previous = activeIndex
    if (previous !== null && previous < count) showTooltip(previous)
    else hideTooltip()
  }

  function updateControls(): void {
    for (const button of viewButtons) {
      button.setAttribute("aria-pressed", String(button.dataset.goAllowanceView === view))
    }
    scaleGroup.hidden = view !== "cumulative"
    for (const button of scaleButtons) {
      button.setAttribute("aria-pressed", String(button.dataset.goAllowanceScale === scale))
    }
    chartTitleElement.textContent = chartTitle(view)
    chartDescriptionElement.textContent = chartDescription(view, scale)
    chartNoteElement.textContent = chartNote(view)
  }

  function paint(options: { focusAccountSummary?: boolean } = {}): void {
    const history = historyForRange()
    const account = accountFor(history)
    const loadingActive = currentlyLoading()
    subtitle.textContent = `${range?.label ?? "Selected range"} · recorded observations, not live`
    summary.setAttribute("aria-busy", String(!snapshotReady || loadingActive))
    const placeholderValue = summaryPlaceholder()
    for (const window of usageHistoryWindows) {
      const value = account && history ? formatPercentX100(account.totals[window].consumed_percent_x100) : "—"
      const unit = account && history ? formatAllowanceUnit(account.totals[window].consumed_percent_x100) : placeholderValue
      if (totalValues[window].textContent !== value) totalValues[window].textContent = value
      if (totalUnits[window].textContent !== unit) totalUnits[window].textContent = unit
    }
    const info = statusInfo(history, account)
    status.textContent = info.label
    status.className = `status-pill ${info.tone}`
    renderAccounts(history, account, options.focusAccountSummary ?? false)
    if (history && account) {
      coverageElement.hidden = false
      coverageElement.innerHTML = coveredText(history, account)
    } else {
      let text = ""
      if (!snapshotReady || loadingActive) text = "Reading recorded allowance history…"
      else if (error) text = "Usage history is unavailable."
      else if (history?.state === "not_configured") text = ""
      else if (history) text = "No recorded observations in this range."
      else if (paused) text = "Refresh paused."
      coverageElement.hidden = text === ""
      coverageElement.textContent = text
    }
    const messages = noticesFor(history, account)
    notice.hidden = messages.length === 0
    notice.classList.toggle("warning", messages.some((message) => message.warning))
    const nextNoticeMarkup = messages.map((message) => `<p${message.warning ? ' class="is-warning"' : ""}>${message.html}</p>`).join("")
    if (nextNoticeMarkup !== noticeMarkup) {
      const focused = notice.contains(document.activeElement)
      notice.innerHTML = nextNoticeMarkup
      noticeMarkup = nextNoticeMarkup
      if (focused) (notice.querySelector<HTMLAnchorElement>("a") ?? panelTitle).focus()
    }
    updateControls()
    renderLegend(history, account)
    if (history && account && history.state === "ready") drawChart(history, account)
    else emptyPlaceholder(history)
    footerState.innerHTML = footerMarkup(history, account)
  }

  async function load(force: boolean): Promise<void> {
    if (!snapshotReady || !range || destroyed) return
    const key = activeKey
    if (!force && (paused || dataKey === key || pendingKey === key || failureKey === key)) return
    controller?.abort()
    const currentController = new AbortController()
    controller = currentController
    const identifier = ++request
    pendingKey = key
    loading = true
    error = ""
    if (dataKey !== key) paint()
    const requestedRange = range
    let next: SystemUsageHistory | null = null
    let failure = ""
    try {
      next = await fetchUsageHistory(requestedRange, AbortSignal.any([currentController.signal, AbortSignal.timeout(7_000)]))
    } catch (cause) {
      const name = failureName(cause)
      if (name === "AbortError" || name === "TimeoutError") failure = "Usage history took too long to respond."
      else if (cause instanceof Error) failure = cause.message
      else throw cause
    }
    if (destroyed || identifier !== request || key !== activeKey) return
    pendingKey = ""
    loading = false
    if (next) {
      data = next
      dataKey = key
      failureKey = ""
      error = ""
      lastLoadedAt = Date.now()
    } else {
      error = failure
      if (dataKey !== key) failureKey = key
    }
    paint()
  }

  function render(snapshot: Snapshot | null, nextRange: TrafficRange | null, isPaused: boolean, nextActiveAccount?: ActiveGoAccount): void {
    if (destroyed) return
    snapshotReady = snapshot !== null
    paused = isPaused
    activeAccount = nextActiveAccount ?? null
    if (!snapshot || !nextRange) {
      range = null
      paint()
      return
    }
    range = nextRange
    const key = rangeKey(nextRange)
    if (key !== activeKey) {
      activeKey = key
      error = ""
      failureKey = ""
      if (pendingKey && pendingKey !== key) {
        controller?.abort()
        request++
        pendingKey = ""
        loading = false
      }
    }
    paint()
    if (!paused && dataKey !== activeKey && pendingKey !== activeKey && failureKey !== activeKey) void load(false)
  }

  function chartIndex(event: PointerEvent): number {
    if (!layout) return -1
    const rect = chart.getBoundingClientRect()
    const scaleX = layout.width / (rect.width || layout.width)
    const scaleY = layout.height / (rect.height || layout.height)
    const x = (event.clientX - rect.left) * scaleX
    if (view === "level") {
      const pointerY = (event.clientY - rect.top) * scaleY
      let nearest = -1
      let distance = hitRadius
      for (const hit of layout.hits) {
        const offset = Math.hypot(hit.x - x, hit.y - pointerY)
        if (offset <= distance) {
          nearest = hit.index
          distance = offset
        }
      }
      return nearest
    }
    if (x < layout.left || x > layout.right) return -1
    const ratio = (x - layout.left) / Math.max(1, layout.right - layout.left)
    const at = layout.startMs + ratio * (layout.endMs - layout.startMs)
    return Math.max(0, Math.min(layout.count - 1, Math.floor((at - layout.startMs) / layout.bucketMs)))
  }

  function resize(): void {
    if (resizeFrame || !historyForRange()) return
    resizeFrame = schedule(() => {
      resizeFrame = 0
      const history = historyForRange()
      const account = accountFor(history)
      const width = chart.clientWidth || chart.parentElement?.clientWidth || maximumChartWidth
      const height = chart.clientHeight || desktopChartHeight
      if (history && account && (width !== lastWidth || height !== lastHeight)) drawChart(history, account)
    }) as unknown as number
  }

  accounts.addEventListener("change", (event) => {
    const input = event.target instanceof Element ? event.target.closest<HTMLInputElement>("input[data-go-allowance-account]") : null
    if (!input?.checked) return
    selectedAccountId = input.dataset.goAllowanceAccount ?? null
    const chooser = input.closest<HTMLDetailsElement>("details")
    if (chooser) chooser.open = false
    paint({ focusAccountSummary: true })
  })

  accounts.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || !(event.target instanceof Element)) return
    const chooser = event.target.closest<HTMLDetailsElement>("details")
    if (!chooser?.open) return
    event.preventDefault()
    chooser.open = false
    chooser.querySelector<HTMLElement>("summary")?.focus()
  })

  for (const button of viewButtons) {
    button.addEventListener("click", () => {
      const next = button.dataset.goAllowanceView
      if (!goAllowanceViews.includes(next as GoAllowanceView)) return
      view = next as GoAllowanceView
      paint()
    })
  }

  for (const button of scaleButtons) {
    button.addEventListener("click", () => {
      const next = button.dataset.goAllowanceScale
      if (!goAllowanceScales.includes(next as GoAllowanceScale)) return
      scale = next as GoAllowanceScale
      paint()
    })
  }

  chart.addEventListener("pointermove", (event) => {
    if (pinned !== null || (event.pointerType && event.pointerType !== "mouse")) return
    const index = chartIndex(event)
    if (index < 0) hideTooltip()
    else showTooltip(index)
  })
  chart.addEventListener("pointerdown", (event) => {
    const index = chartIndex(event)
    if (index < 0) return
    pinned = index
    showTooltip(index)
  })
  chart.addEventListener("pointerleave", () => {
    if (pinned === null) hideTooltip()
  })
  chart.addEventListener("focus", () => {
    if (activeIndex !== null) return
    const index = firstObservedIndex()
    if (index >= 0) showTooltip(index)
  })
  chart.addEventListener("blur", () => {
    pinned = null
    hideTooltip()
  })
  chart.addEventListener("keydown", (event) => {
    if (!layout) return
    const current = activeIndex ?? firstObservedIndex()
    if (current < 0) return
    let next = current
    if (event.key === "ArrowLeft") next = Math.max(0, current - 1)
    else if (event.key === "ArrowRight") next = Math.min(layout.count - 1, current + 1)
    else if (event.key === "Home") next = 0
    else if (event.key === "End") next = layout.count - 1
    else if (event.key === "Escape") {
      pinned = null
      hideTooltip()
      return
    } else return
    event.preventDefault()
    pinned = null
    showTooltip(next)
  })

  const ResizeObserverCtor = (viewWindow as unknown as { ResizeObserver?: typeof ResizeObserver } | null)?.ResizeObserver
  if (ResizeObserverCtor) {
    observer = new ResizeObserverCtor(resize)
    observer.observe(chart)
  } else if (viewWindow) {
    windowResize = resize
    viewWindow.addEventListener("resize", windowResize)
  }

  paint()

  return {
    render,
    refresh() {
      if (destroyed || !range) return
      failureKey = ""
      void load(true)
    },
    destroy() {
      destroyed = true
      request++
      controller?.abort()
      observer?.disconnect()
      observer = null
      if (viewWindow && windowResize) viewWindow.removeEventListener("resize", windowResize)
      if (viewWindow?.cancelAnimationFrame && resizeFrame) viewWindow.cancelAnimationFrame(resizeFrame)
      tooltip.hidden = true
    },
  }
}
