import { span } from "./metrics.js"
import { formatDateTime } from "./traffic.js"
import {
  usageHistoryWindows,
  type SystemUsageHistory,
  type UsageHistoryAccount,
  type UsageHistoryWindow,
} from "./usage-history.js"

export const goAllowanceViews = ["level", "cumulative"] as const
export type GoAllowanceView = typeof goAllowanceViews[number]

export const goAllowanceScales = ["all", ...usageHistoryWindows] as const
export type GoAllowanceScale = typeof goAllowanceScales[number]

export const usageWindowLabels: Record<UsageHistoryWindow, string> = {
  rolling: "5-hour",
  weekly: "Week",
  monthly: "Month",
}

const fullAllowanceX100 = 10_000
const noRecentFetchIntervals = 2
export const levelTicks = [0, 25, 50, 75, 100] as const

export interface LatestObservation {
  index: number
  end: number
}

export interface UsageCoverage {
  observedSeconds: number
  spanSeconds: number
  full: boolean
}

export type UnobservedBandKind = "before" | "leading" | "gap" | "trailing"

export interface UnobservedBand {
  start: number
  end: number
  kind: UnobservedBandKind
  label: "Before tracking" | "No observation" | "Gap"
}

export interface ChartAriaInput {
  account: UsageHistoryAccount
  history: SystemUsageHistory
  rangeLabel: string
  view: GoAllowanceView
  scale: GoAllowanceScale
  paused: boolean
  error: string
}

export function formatPercentX100(value: number): string {
  if (value === 0) return "0%"
  if (value > 0 && value < 10) return "<0.1%"
  return `${(value / 100).toLocaleString(undefined, { maximumFractionDigits: 1 })}%`
}

export function formatAllowanceRatio(value: number): string {
  const ratio = value / fullAllowanceX100
  const digits = ratio >= 10 ? 1 : 2
  return `${ratio.toLocaleString(undefined, {
    maximumFractionDigits: digits,
    minimumFractionDigits: ratio >= 10 ? 1 : ratio >= 1 ? 2 : 0,
  })}× allowance`
}

export function formatAllowanceUnit(value: number): string {
  return value > fullAllowanceX100 ? formatAllowanceRatio(value) : "of one allowance"
}

export function formatBucketCoverage(observedSeconds: number, bucketSeconds: number): string {
  const trim = (value: number) => value.toFixed(1).replace(/\.0$/, "")
  if (bucketSeconds >= 86_400) return `${trim(observedSeconds / 3_600)} of ${trim(bucketSeconds / 3_600)} h`
  if (bucketSeconds >= 3_600) return `${Math.round(observedSeconds / 60)} of ${Math.round(bucketSeconds / 60)} min`
  return `${Math.round(observedSeconds)} of ${Math.round(bucketSeconds)} s`
}

export function latestObservation(account: UsageHistoryAccount | null): LatestObservation | null {
  if (!account) return null
  let latest: LatestObservation | null = null
  for (const [index, bucket] of account.buckets.entries()) {
    if (bucket.samples <= 0) continue
    const end = Date.parse(bucket.start) + bucket.seconds * 1_000
    if (!latest || end > latest.end) latest = { index, end }
  }
  return latest
}

export function noRecentFetch(history: SystemUsageHistory, latest: LatestObservation | null): boolean {
  if (!latest) return false
  const end = Date.parse(history.end)
  return end - latest.end > history.sample_seconds * 1_000 * noRecentFetchIntervals
}

export function coverage(account: UsageHistoryAccount, history: SystemUsageHistory): UsageCoverage {
  const spanSeconds = Math.max(0, (Date.parse(history.end) - Date.parse(history.start)) / 1_000)
  const observedSeconds = account.totals.observed_seconds
  return { observedSeconds, spanSeconds, full: observedSeconds >= spanSeconds }
}

export function selectAccount(accounts: readonly UsageHistoryAccount[], selectedId: string | null, activeId: string | null = null): UsageHistoryAccount | null {
  if (accounts.length === 0) return null
  const selected = selectedId ? accounts.find((account) => account.id === selectedId) : undefined
  if (selected) return selected
  if (activeId) return accounts.find((account) => account.id === activeId) ?? accounts[0] ?? null
  return accounts.find((account) => account.active) ?? accounts[0] ?? null
}

export function hasLimited(account: UsageHistoryAccount, window: UsageHistoryWindow): boolean {
  return account.buckets.some((bucket) => bucket.samples > 0 && bucket[window].limited === true)
}

export function resetIndices(account: UsageHistoryAccount): number[] {
  const indices = new Set<number>()
  for (const window of usageHistoryWindows) {
    let previous: { resets: number; level: number } | null = null
    for (const [index, bucket] of account.buckets.entries()) {
      if (bucket.samples <= 0) continue
      const point = bucket[window]
      if (point.resets_at === null || point.level_percent_x100 === null) continue
      const resets = Date.parse(point.resets_at)
      if (previous && resets > previous.resets && point.level_percent_x100 < previous.level) indices.add(index)
      previous = { resets, level: point.level_percent_x100 }
    }
  }
  return [...indices].sort((left, right) => left - right)
}

export function buildCumulative(account: UsageHistoryAccount): Record<UsageHistoryWindow, number[]> {
  const result: Record<UsageHistoryWindow, number[]> = { rolling: [], weekly: [], monthly: [] }
  for (const window of usageHistoryWindows) {
    let total = 0
    for (const bucket of account.buckets) {
      total += bucket[window].consumed_percent_x100
      result[window].push(total)
    }
  }
  return result
}

export function scaleMaximum(account: UsageHistoryAccount, scale: GoAllowanceScale): number {
  const windows = scale === "all" ? usageHistoryWindows : [scale]
  let maximum = 100
  for (const window of windows) maximum = Math.max(maximum, account.totals[window].consumed_percent_x100 / 100)
  return maximum
}

export function unobservedRuns(account: UsageHistoryAccount, history: SystemUsageHistory): UnobservedBand[] {
  const start = Date.parse(history.start)
  const end = Date.parse(history.end)
  if (!(end > start)) return []
  const tracking = Math.max(start, Math.min(Date.parse(history.tracking_since), end))
  const observed = account.buckets
    .map((bucket, index) => ({ bucket, index }))
    .filter((entry) => entry.bucket.samples > 0)
  const bands: UnobservedBand[] = []
  if (observed.length === 0) {
    if (tracking > start) bands.push({ start, end: tracking, kind: "before", label: "Before tracking" })
    bands.push({ start: tracking, end, kind: "leading", label: "No observation" })
    return bands
  }
  const first = observed[0]!
  const last = observed[observed.length - 1]!
  const firstStart = Date.parse(first.bucket.start)
  const lastEnd = Math.min(end, Date.parse(last.bucket.start) + last.bucket.seconds * 1_000)
  const beforeEnd = Math.min(tracking, firstStart)
  if (beforeEnd > start) bands.push({ start, end: beforeEnd, kind: "before", label: "Before tracking" })
  const leadingStart = Math.max(start, tracking)
  if (firstStart > leadingStart) bands.push({ start: leadingStart, end: firstStart, kind: "leading", label: "No observation" })
  let gapStart: number | null = null
  for (let index = first.index + 1; index < last.index; index++) {
    const bucket = account.buckets[index]!
    if (bucket.samples === 0) {
      if (gapStart === null) gapStart = Date.parse(bucket.start)
    } else if (gapStart !== null) {
      bands.push({ start: gapStart, end: Date.parse(bucket.start), kind: "gap", label: "Gap" })
      gapStart = null
    }
  }
  if (gapStart !== null) bands.push({ start: gapStart, end: Date.parse(last.bucket.start), kind: "gap", label: "Gap" })
  if (lastEnd < end) bands.push({ start: lastEnd, end, kind: "trailing", label: "No observation" })
  return bands.filter((band) => band.end > band.start)
}

export function chartTitle(view: GoAllowanceView): string {
  return view === "level" ? "Meter level at each recorded bucket" : "Cumulative allowance consumed in this range"
}

export function chartDescription(view: GoAllowanceView, scale: GoAllowanceScale): string {
  if (view === "level") return "Meter level as recorded at each bucket (0–100%). A downward jump is a reset; dashed segments cross unobserved time, which is not 0%."
  const base = "Sum of recorded bucket consumption. 100% = one allowance. A reset inside the range can push the total above 100%; unobserved time is excluded."
  if (scale === "all") {
    const names = usageHistoryWindows.map((window) => usageWindowLabels[window])
    return `${base} Shared scale. Choose ${names.slice(0, -1).join(", ")}, or ${names[names.length - 1]} to scale one allowance by itself.`
  }
  return `${base} Scaled to the ${usageWindowLabels[scale]} allowance; 100% = one allowance. Other totals remain above.`
}

export function chartNote(view: GoAllowanceView): string {
  return view === "level"
    ? "Hatched bands are unobserved time; dashed lines cross gaps to join recorded levels. Dotted verticals mark reset drops; diamonds mark observations at the limit."
    : "Dashed segments cross unobserved gaps and carry the recorded total, not a zero. The line ends at the recorded total."
}

export function chartAriaLabel(input: ChartAriaInput): string {
  const { account, history, rangeLabel, view, scale, paused, error } = input
  const totals = usageHistoryWindows
    .map((window) => `${usageWindowLabels[window]} ${formatPercentX100(account.totals[window].consumed_percent_x100)} of one allowance`)
    .join(", ")
  const latest = latestObservation(account)
  const state = coverage(account, history)
  const coverageText = state.full
    ? "Coverage is the whole range."
    : `Observed ${span(state.observedSeconds)} of ${span(state.spanSeconds)}; totals cover observed buckets only.`
  const latestText = latest ? `Latest recorded observation ended ${formatDateTime(latest.end)}.` : "No recorded observation."
  const chartText = view === "level"
    ? "Chart shows meter level at each recorded bucket from 0 to 100 percent; dashed lines join recorded levels across unobserved gaps."
    : scale === "all"
      ? "Chart shows cumulative consumption for all allowances on a shared scale."
      : `Chart shows cumulative consumption for the ${usageWindowLabels[scale]} allowance only, with 100% at one allowance.`
  const stateText = [
    noRecentFetch(history, latest) ? "No recent usage fetch." : "",
    paused ? "Dashboard paused." : "",
    error,
  ].filter(Boolean).join(" ")
  return `${account.label}. ${rangeLabel}. Recorded OpenCode Go allowance history. ${chartText} Consumed in this range: ${totals}. ${latestText} ${coverageText} ${stateText}`
    .replace(/\s+/g, " ")
    .trim()
}
