import { nonnegativeInteger, nullableTimestamp, object, timestamp } from "./validation.js"

export const usageHistoryStates = ["ready", "not_configured"] as const

export type UsageHistoryState = typeof usageHistoryStates[number]

export const usageHistoryWindows = ["rolling", "weekly", "monthly"] as const

export type UsageHistoryWindow = typeof usageHistoryWindows[number]

const windowSeconds: Record<UsageHistoryWindow, number> = {
  rolling: 5 * 3600,
  weekly: 7 * 86_400,
  monthly: 28 * 86_400,
}

const maxAccounts = 100
const maxBuckets = 2000
const maxHistoryQueryValue = 253_402_300_799
const maxSpanSeconds = 3660 * 86_400
const minSampleSeconds = 30
const maxSampleSeconds = 300
const maxSampleIntervalSeconds = 86_400
const maxLevelPercent = 10_000
const maxSamples = 1_000_000_000
const maxLabelCharacters = 80

export interface UsageWindowPoint {
  consumed_percent_x100: number
  level_percent_x100: number | null
  limited: boolean | null
  resets_at: string | null
}

export interface UsageHistoryBucket {
  start: string
  seconds: number
  samples: number
  rolling: UsageWindowPoint
  weekly: UsageWindowPoint
  monthly: UsageWindowPoint
}

export interface UsageWindowTotal {
  consumed_percent_x100: number
}

export interface UsageHistoryTotals {
  rolling: UsageWindowTotal
  weekly: UsageWindowTotal
  monthly: UsageWindowTotal
  observed_seconds: number
  samples: number
}

export interface UsageHistoryAccount {
  id: string
  label: string
  active: boolean
  buckets: UsageHistoryBucket[]
  totals: UsageHistoryTotals
}

export interface SystemUsageHistory {
  version: 1
  state: UsageHistoryState
  tracking_since: string
  generated_at: string
  start: string
  end: string
  bucket_seconds: number
  sample_seconds: number
  /** Expected interval between background samples; 0 means health checks only. */
  sample_interval_seconds?: number
  accounts: UsageHistoryAccount[]
  persistent: boolean
  storage_error: boolean
}

const requiredRootKeys = [
  "version",
  "state",
  "tracking_since",
  "generated_at",
  "start",
  "end",
  "bucket_seconds",
  "sample_seconds",
  "accounts",
  "persistent",
  "storage_error",
] as const

function exactObject(value: unknown, keys: readonly string[]): value is Record<string, unknown> {
  return object(value) && Object.keys(value).length === keys.length && keys.every((key) => Object.hasOwn(value, key))
}

function safeInteger(value: unknown): value is number {
  return nonnegativeInteger(value) && Number.isSafeInteger(value)
}

function isUsageState(value: unknown): value is UsageHistoryState {
  return typeof value === "string" && (usageHistoryStates as readonly string[]).includes(value)
}

function wholeSecondTimestamp(value: unknown): value is string {
  if (!timestamp(value)) return false
  const fraction = /\.(\d+)/.exec(value)
  return fraction === null || /^0+$/.test(fraction[1]!)
}

function validLabel(value: unknown): value is string {
  if (typeof value !== "string") return false
  const characters = Array.from(value)
  if (characters.length < 1 || characters.length > maxLabelCharacters) return false
  return characters.every((character) => {
    const code = character.codePointAt(0)!
    return !(code <= 0x1f || code >= 0x7f && code <= 0x9f)
  })
}

function compareCodePoints(left: string, right: string): number {
  const a = Array.from(left)
  const b = Array.from(right)
  for (let index = 0; index < Math.min(a.length, b.length); index++) {
    const difference = a[index]!.codePointAt(0)! - b[index]!.codePointAt(0)!
    if (difference !== 0) return difference
  }
  return a.length - b.length
}

function consumedLimit(length: number, windowLength: number): number {
  return Math.floor((length + 2 * windowLength) * maxLevelPercent / windowLength)
}

function usageAccountID(value: unknown): value is string {
  return typeof value === "string" && /^[a-f0-9]{32}$/.test(value)
}

function isWindowPoint(value: unknown, samples: number, length: number, windowLength: number): value is UsageWindowPoint {
  if (!exactObject(value, ["consumed_percent_x100", "level_percent_x100", "limited", "resets_at"])) return false
  const consumed = value.consumed_percent_x100
  const level = value.level_percent_x100
  const limited = value.limited
  const resets = value.resets_at
  if (!safeInteger(consumed) || consumed > consumedLimit(length, windowLength)) return false
  if (level !== null && (!safeInteger(level) || level > maxLevelPercent)) return false
  if (limited !== null && typeof limited !== "boolean") return false
  if (!nullableTimestamp(resets)) return false
  if (samples === 0) return consumed === 0 && level === null && limited === null && resets === null
  return level !== null && limited !== null && resets !== null
}

function isWindowTotal(value: unknown, span: number, windowLength: number): value is UsageWindowTotal {
  if (!exactObject(value, ["consumed_percent_x100"])) return false
  return safeInteger(value.consumed_percent_x100) && value.consumed_percent_x100 <= consumedLimit(span, windowLength)
}

function isTotals(
  value: unknown,
  span: number,
  observedSeconds: number,
  samples: number,
  consumed: Record<UsageHistoryWindow, number>,
): value is UsageHistoryTotals {
  if (!exactObject(value, ["rolling", "weekly", "monthly", "observed_seconds", "samples"])) return false
  for (const window of usageHistoryWindows) {
    const total = value[window]
    if (!isWindowTotal(total, span, windowSeconds[window]) || total.consumed_percent_x100 !== consumed[window]) return false
  }
  if (!safeInteger(value.observed_seconds) || value.observed_seconds > span || value.observed_seconds !== observedSeconds) return false
  return safeInteger(value.samples) && value.samples <= maxSamples && value.samples === samples
}

function readBucket(value: unknown, index: number, start: number, span: number, bucketSeconds: number): UsageHistoryBucket | null {
  if (!exactObject(value, ["start", "seconds", "samples", "rolling", "weekly", "monthly"])) return null
  if (!timestamp(value.start) || Date.parse(value.start) !== start + index * bucketSeconds * 1000) return null
  const limit = Math.min(bucketSeconds, span - index * bucketSeconds)
  const seconds = value.seconds
  const samples = value.samples
  if (!safeInteger(seconds) || seconds > limit || !safeInteger(samples) || samples > maxSamples) return null
  const points: Partial<Record<UsageHistoryWindow, UsageWindowPoint>> = {}
  for (const window of usageHistoryWindows) {
    const point = value[window]
    if (!isWindowPoint(point, samples, limit, windowSeconds[window])) return null
    points[window] = point
  }
  return {
    start: value.start,
    seconds,
    samples,
    rolling: points.rolling!,
    weekly: points.weekly!,
    monthly: points.monthly!,
  }
}

function readAccount(
  value: unknown,
  start: number,
  span: number,
  bucketSeconds: number,
  bucketCount: number,
  sampleSeconds: number,
): UsageHistoryAccount | null {
  if (!exactObject(value, ["id", "label", "active", "buckets", "totals"])) return null
  if (!usageAccountID(value.id) || !validLabel(value.label) || typeof value.active !== "boolean") return null
  const buckets = value.buckets
  if (!Array.isArray(buckets) || buckets.length !== bucketCount || buckets.length > maxBuckets) return null
  const parsed: UsageHistoryBucket[] = []
  const consumed: Record<UsageHistoryWindow, number> = { rolling: 0, weekly: 0, monthly: 0 }
  let observedSeconds = 0
  let samples = 0
  for (const [index, bucketValue] of buckets.entries()) {
    const bucket = readBucket(bucketValue, index, start, span, bucketSeconds)
    if (!bucket) return null
    parsed.push(bucket)
    for (const window of usageHistoryWindows) consumed[window] += bucket[window].consumed_percent_x100
    observedSeconds += bucket.seconds
    samples += bucket.samples
    if (!Number.isSafeInteger(observedSeconds) || !Number.isSafeInteger(samples)) return null
  }
  if (observedSeconds > span || samples === 0) return null
  if (!isTotals(value.totals, span, observedSeconds, samples, consumed)) return null
  if (value.totals.observed_seconds > value.totals.samples * sampleSeconds) return null
  return {
    id: value.id,
    label: value.label,
    active: value.active,
    buckets: parsed,
    totals: value.totals,
  }
}

export function isSystemUsageHistory(value: unknown): value is SystemUsageHistory {
  if (!object(value) || !requiredRootKeys.every((key) => Object.hasOwn(value, key)) ||
      value.version !== 1 || !isUsageState(value.state) ||
      !timestamp(value.tracking_since) || !timestamp(value.generated_at) ||
      !wholeSecondTimestamp(value.start) || !wholeSecondTimestamp(value.end) ||
      typeof value.persistent !== "boolean" || typeof value.storage_error !== "boolean") return false
  const bucket = value.bucket_seconds
  const sample = value.sample_seconds
  if (!safeInteger(bucket) || bucket < 1 || bucket > maxHistoryQueryValue) return false
  if (!safeInteger(sample) || sample < minSampleSeconds || sample > maxSampleSeconds) return false
  if (value.sample_interval_seconds !== undefined &&
      (!safeInteger(value.sample_interval_seconds) || value.sample_interval_seconds > maxSampleIntervalSeconds)) return false
  const start = Date.parse(value.start)
  const end = Date.parse(value.end)
  const generated = Date.parse(value.generated_at)
  const tracking = Date.parse(value.tracking_since)
  if (!(end > start) || tracking > generated) return false
  const spanSeconds = (end - start) / 1000
  if (spanSeconds > maxSpanSeconds) return false
  const bucketCount = Math.ceil(spanSeconds / bucket)
  if (bucketCount < 1 || bucketCount > maxBuckets) return false
  const accounts = value.accounts
  if (!Array.isArray(accounts) || accounts.length > maxAccounts) return false
  if (value.state === "not_configured" && accounts.length !== 0) return false
  const ids = new Set<string>()
  const parsed: UsageHistoryAccount[] = []
  for (const account of accounts) {
    const item = readAccount(account, start, spanSeconds, bucket, bucketCount, sample)
    if (!item || ids.has(item.id)) return false
    ids.add(item.id)
    parsed.push(item)
  }
  for (let index = 1; index < parsed.length; index++) {
    const previous = parsed[index - 1]!
    const current = parsed[index]!
    if (previous.active !== current.active) {
      if (!previous.active) return false
      continue
    }
    const order = previous.label === current.label
      ? compareCodePoints(previous.id, current.id)
      : compareCodePoints(previous.label, current.label)
    if (order >= 0) return false
  }
  return true
}

function usageHistoryError(code: string): string {
  const messages: Record<string, string> = {
    controls_not_configured: "Usage history needs the local supervisor.",
    supervisor_unavailable: "The local supervisor is unavailable, so usage history is paused.",
    supervisor_upgrade_required: "Restart the updated local supervisor to collect usage history.",
    invalid_request: "The usage-history request was rejected. Refresh the page and try again.",
    invalid_supervisor_response: "The local supervisor returned incompatible usage history. Restart the updated supervisor and dashboard.",
  }
  return messages[code] ?? "Usage history is unavailable."
}

export async function fetchUsageHistory(
  range: { start: number; end: number; bucketMs: number },
  signal: AbortSignal,
): Promise<SystemUsageHistory> {
  const start = Math.floor(range.start / 1000)
  const end = Math.max(start + 1, Math.floor(range.end / 1000))
  const bucket = Math.max(1, Math.ceil(range.bucketMs / 1000))
  const query = new URLSearchParams({ start: String(start), end: String(end), bucket: String(bucket) })
  const response = await fetch(`/api/system/usage-history?${query}`, {
    signal, cache: "no-store", credentials: "same-origin", redirect: "error",
  })
  const data: unknown = await response.json().catch(() => null)
  if (!response.ok) throw new Error(usageHistoryError(object(data) && typeof data.error === "string" ? data.error : ""))
  if (!isSystemUsageHistory(data)) throw new Error(usageHistoryError("invalid_supervisor_response"))
  if (Date.parse(data.start) !== start * 1000 || Date.parse(data.end) !== end * 1000 || data.bucket_seconds !== bucket) {
    throw new Error(usageHistoryError("invalid_supervisor_response"))
  }
  return data
}
