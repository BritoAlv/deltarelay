import { emptyTotals } from "../src/lib/metrics.js"
import { usageHistoryWindows, type SystemUsageHistory, type UsageHistoryAccount, type UsageHistoryBucket, type UsageHistoryWindow, type UsageWindowPoint } from "../src/lib/usage-history.js"
import type { OpenCodeSession, OpenCodeSessions, RelayRequest, Session, Snapshot, Traffic, TrafficBucket } from "../src/lib/types.js"

function bucketAt(value: number, daily: boolean): number {
  const date = new Date(value)
  if (daily) date.setHours(0, 0, 0, 0)
  else date.setMinutes(0, 0, 0)
  return date.getTime()
}

function addFixtureBucket(buckets: Map<string, TrafficBucket>, at: number, daily: boolean, host: string, body: number, encoded: number, reused: number, failed = false, response = 8_192, duration = 5_000, cancelled = false): void {
  const key = `${bucketAt(at, daily)}\u0000${host}`
  const bucket = buckets.get(key) ?? { host, start: new Date(bucketAt(at, daily)).toISOString(), requests: 0, failed: 0, cancelled: 0, body_bytes: 0, uploaded_chunk_bytes: 0, encoded_upload_bytes: 0, reused_body_bytes: 0, response_bytes: 0, duration_ms: 0 }
  bucket.requests++
  bucket.failed += Number(failed)
  bucket.cancelled += Number(cancelled)
  bucket.body_bytes += body
  bucket.encoded_upload_bytes += encoded
  bucket.reused_body_bytes += reused
  bucket.uploaded_chunk_bytes += Math.round(encoded * 2)
  bucket.response_bytes += response
  bucket.duration_ms += duration
  buckets.set(key, bucket)
}

// Test-only fixture. The dashboard never ships illustrative data.
export function makeSnapshot(now = Date.now()): Snapshot {
  const sessions: Session[] = ["ses_7fd82a_relay-dashboard", "ses_a93f10_api-refactor", "ses_2c817d_test-suite", "ses_8b12e6_docs-update", "ses_4d903a_cache-worker", "ses_1e77b4_release-check"].map((id, i) => ({
    ...emptyTotals(), host: i < 3 ? "alpha" : "beta", clients: [i % 3 === 0 ? "cli" : i % 3 === 1 ? "desktop" : "vscode"], id, upstream: i % 3 === 0 ? "openai" : "opencode-go", started_at: new Date(now - (24 - i * 2) * 3_600_000).toISOString(), updated_at: new Date(now - i * 17 * 60_000).toISOString(), last_status: i === 4 ? 503 : 200, last_error: i === 4 ? "relay_unreachable" : undefined, last_request_id: "",
  }))
  const requests: RelayRequest[] = []
  const hourly = new Map<string, TrafficBucket>()
  const daily = new Map<string, TrafficBucket>()
  const totals = emptyTotals()
  for (let i = 0; i < 72; i++) {
    const session = sessions[i % sessions.length]!
    const body = (3 + i % 8) * 1024 * 1024 + i * 7919
    const encoded = Math.round(body * (i < 6 ? .19 : .012 + (i % 7) * .003))
    const failed = i === 64
    const cancelled = i === 70
    const at = now - (72 - i) * 18 * 60_000
    const transfer = { hash: "0".repeat(64), body_bytes: body, chunks: Math.ceil(body / 16384), unique_chunks: Math.ceil(body / 16384), uploaded_chunks: 8, uploaded_chunk_bytes: encoded * 2, missing_chunk_bytes: encoded * 2, reused_body_bytes: Math.round(body * .965), request_body_bytes_sent: encoded, requests: 5, duration_ms: 1700 + i * 11 }
    const request: RelayRequest = { host: session.host, client: session.clients?.[0], sequence: i + 1, id: `fixture-request-${String(i + 1).padStart(4, "0")}`, session_id: session.id, upstream: session.upstream, kind: i % 12 === 0 ? "compaction" : "primary", started_at: new Date(at).toISOString(), finished_at: new Date(at + 17_000).toISOString(), state: failed ? "failed" : cancelled ? "cancelled" : "completed", status: failed ? 503 : cancelled ? 499 : 200, error_code: failed ? "relay_unreachable" : cancelled ? "request_cancelled" : undefined, transfer, response_bytes: 42_000, duration_ms: 17_000 + i * 327 }
    requests.push(request)
    addFixtureBucket(hourly, at + 17_000, false, session.host!, body, encoded, transfer.reused_body_bytes, failed, request.response_bytes, request.duration_ms, cancelled)
    addFixtureBucket(daily, at + 17_000, true, session.host!, body, encoded, transfer.reused_body_bytes, failed, request.response_bytes, request.duration_ms, cancelled)
    for (const target of [session, totals]) {
      target.requests++
      target.failed += Number(failed)
      target.cancelled += Number(cancelled)
      target.body_bytes += body
      target.encoded_upload_bytes += encoded
      target.uploaded_chunk_bytes += transfer.uploaded_chunk_bytes
      target.reused_body_bytes += transfer.reused_body_bytes
      target.response_bytes += request.response_bytes
      target.duration_ms += request.duration_ms
    }
    session.last_request_id = request.id
  }
  sessions[0]!.requests++
  sessions[0]!.active++
  totals.requests++
  totals.active++
  requests.push({ host: sessions[0]!.host, client: sessions[0]!.clients?.[0], sequence: 73, id: "fixture-request-active", session_id: sessions[0]!.id, upstream: "openai", kind: "primary", started_at: new Date(now - 12_000).toISOString(), state: "running", status: 0, transfer: { hash: "", body_bytes: 0, chunks: 0, unique_chunks: 0, uploaded_chunks: 0, uploaded_chunk_bytes: 0, missing_chunk_bytes: 0, reused_body_bytes: 0, request_body_bytes_sent: 0, requests: 0, duration_ms: 0 }, response_bytes: 0, duration_ms: 0 })
  for (let day = 1; day <= 89; day++) {
    const at = now - day * 86_400_000
    const body = 1024 * 1024 + day * 1024
    const encoded = 32 * 1024
    const reused = 900 * 1024
    const failed = day % 17 === 0
    const host = day % 2 ? "alpha" : "beta"
    addFixtureBucket(daily, at, true, host, body, encoded, reused, failed)
    if (day <= 29) addFixtureBucket(hourly, at - 6 * 3_600_000, false, host, body, encoded, reused, failed)
  }
  const sortTraffic = (buckets: Map<string, TrafficBucket>) => [...buckets.values()].sort((a, b) => Date.parse(a.start) - Date.parse(b.start) || (a.host ?? "").localeCompare(b.host ?? ""))
  const hostTotals: Record<string, ReturnType<typeof emptyTotals>> = {}
  for (const session of sessions) {
    const host = session.host || "local"
    const hostTotal = hostTotals[host] ?? emptyTotals()
    for (const key of Object.keys(hostTotal) as (keyof ReturnType<typeof emptyTotals>)[]) hostTotal[key] = (hostTotal[key] ?? 0) + (session[key] ?? 0)
    hostTotals[host] = hostTotal
  }
  const traffic: Traffic = {
    hourly: { since: new Date(now - 90 * 86_400_000).toISOString(), bucket_seconds: 3_600, retention_seconds: 0, buckets: sortTraffic(hourly) },
    daily: { since: new Date(now - 90 * 86_400_000).toISOString(), bucket_seconds: 86_400, retention_seconds: 0, buckets: sortTraffic(daily) },
  }
  return {
    version: 1, collected_at: new Date(now).toISOString(),
    gateway: { started_at: new Date(now - 90 * 24 * 3_600_000).toISOString(), active: 1, concurrency: 8, pending_cancellations: 0 },
    relay: { reachable: true, latency_ms: 42, health: { version: 2, state_id: "c7a41b9f8e2d".repeat(5) + "c7a4", forwarding: true, cache_bytes: 241_000_000, max_cache_bytes: 10 * 1024 ** 3, response_storage_bytes: 18_400_000, max_response_storage_bytes: 4 * 1024 ** 3, pending_cancellations: 0 } },
    providers: [{ name: "openai", active: 1, last_status: 200, last_seen: new Date(now - 40_000).toISOString() }, { name: "opencode-go", active: 0, last_status: 200, last_seen: new Date(now - 120_000).toISOString() }],
    history: { version: 1, host: "alpha", since: new Date(now - 90 * 24 * 3_600_000).toISOString(), totals, host_totals: hostTotals, sessions, recent_requests: requests, traffic, session_limit: 0, request_limit: 0, evicted_sessions: 0, dropped_requests: 0, persistent: true, persistence_error: false },
  }
}

// Representative usage data is confined to tests/previews, never production UI.
export function makeUsageSnapshot(now = Date.now()): Snapshot {
  const snapshot = makeSnapshot(now)
  for (const [i,r] of snapshot.history.recent_requests.entries()) {
    if (i < 4) continue // Legacy requests have neither attribution nor tokens.
    r.api_key = i % 5 < 3 ? {id:"a".repeat(32),name:"Personal Go"} : {id:"b".repeat(32),name:"Work tools"}
    if (r.state === "running") continue
    const input = i % 12 === 0 ? 12_000 + i*80 : 18_000 + (i % 12)*6_300 + i*190
    r.usage = {
      version:1, state:i % 11 === 0 ? "partial" : "complete", source:r.upstream === "openai" ? "openai.responses" : "openai.chat",
      model:r.upstream === "openai" ? "gpt-5" : "deepseek-v4.1-flash", response_model:r.upstream === "openai" ? "gpt-5" : "deepseek-v4.1-flash",
      input_tokens:input, output_tokens:800+i*37, total_tokens:input+800+i*37, cache_read_tokens:Math.round(input*.75), reasoning_tokens:i*11,
      messages:8+i, tools:14, max_output_tokens:8192, first_response_ms:850+i*31,
    }
    if (i % 13 === 0) r.usage = {version:1,state:"unavailable",reason:"usage_not_reported",model:r.usage.model}
  }
  return snapshot
}

export interface FixtureHistory {
  version: 1
  tracking_since: string
  generated_at: string
  start: string
  end: string
  bucket_seconds: number
  states: string[]
  buckets: { start: string; seconds: Record<string, number> }[]
  intervals: { start: string; end: string; state: string }[]
  intervals_complete: boolean
  totals: Record<string, number>
  current: { state: string; since: string }
  persistent: boolean
  storage_error: boolean
}

// Test-only state-history response for a requested bounded window. The real
// supervisor derives the same buckets and exact intervals from its transition log.
export function makeSystemHistory(startSeconds: number, endSeconds: number, bucketSeconds: number, state = "connected"): FixtureHistory {
  const states = ["connected", "recovering", "unreachable", "host_stopped", "no_internet", "stopped", "off", "unknown"]
  const count = Math.ceil((endSeconds - startSeconds) / bucketSeconds)
  const totals = Object.fromEntries(states.map((name) => [name, 0]))
  const buckets = []
  for (let index = 0; index < count; index++) {
    const start = startSeconds + index * bucketSeconds
    const seconds = Math.min(bucketSeconds, endSeconds - start)
    const values = Object.fromEntries(states.map((name) => [name, name === state ? seconds : 0]))
    totals[state] = (totals[state] ?? 0) + seconds
    buckets.push({ start: new Date(start * 1000).toISOString(), seconds: values })
  }
  return {
    version: 1,
    tracking_since: new Date(startSeconds * 1000).toISOString(),
    generated_at: new Date(endSeconds * 1000).toISOString(),
    start: new Date(startSeconds * 1000).toISOString(),
    end: new Date(endSeconds * 1000).toISOString(),
    bucket_seconds: bucketSeconds,
    states,
    buckets,
    intervals: [{ start: new Date(startSeconds * 1000).toISOString(), end: new Date(endSeconds * 1000).toISOString(), state }],
    intervals_complete: true,
    totals,
    current: { state, since: new Date(startSeconds * 1000).toISOString() },
    persistent: true,
    storage_error: false,
  }
}

export interface UsageHistoryBucketSeed {
  samples?: number
  seconds?: number
  consumedPercentX100?: Partial<Record<UsageHistoryWindow, number>>
  levelPercentX100?: Partial<Record<UsageHistoryWindow, number | null>>
  limited?: Partial<Record<UsageHistoryWindow, boolean>>
  resetsAt?: Partial<Record<UsageHistoryWindow, string | null>>
}

export interface UsageHistoryAccountSeed {
  id?: string
  label: string
  active?: boolean
  buckets?: UsageHistoryBucketSeed[]
}

export interface UsageHistorySeed {
  start: number
  end: number
  bucketSeconds?: number
  sampleSeconds?: number
  sampleIntervalSeconds?: number
  trackingSince?: number
  generatedAt?: number
  state?: "ready" | "not_configured"
  persistent?: boolean
  storageError?: boolean
  accounts?: UsageHistoryAccountSeed[]
}

function compareText(left: string, right: string): number {
  return left < right ? -1 : left > right ? 1 : 0
}

export function makeUsageHistory(seed: UsageHistorySeed): SystemUsageHistory {
  const start = Math.floor(seed.start / 1000) * 1000
  const end = Math.max(start + 1000, Math.floor(seed.end / 1000) * 1000)
  const bucketSeconds = seed.bucketSeconds ?? 3600
  const sampleSeconds = seed.sampleSeconds ?? 300
  const bucketMs = bucketSeconds * 1000
  const count = Math.max(1, Math.ceil((end - start) / bucketMs))
  const emptyPoint = (): UsageWindowPoint => ({ consumed_percent_x100: 0, level_percent_x100: null, limited: null, resets_at: null })
  const accounts: UsageHistoryAccount[] = (seed.state === "not_configured" ? [] : seed.accounts ?? []).map((account, accountIndex) => {
    const id = account.id ?? (accountIndex + 1).toString(16).padStart(32, "0")
    const buckets: UsageHistoryBucket[] = []
    const consumed: Record<UsageHistoryWindow, number> = { rolling: 0, weekly: 0, monthly: 0 }
    let observedSeconds = 0
    let samples = 0
    for (let index = 0; index < count; index++) {
      const bucketStart = start + index * bucketMs
      const definition = account.buckets?.[index]
      const bucketSamples = Math.max(0, Math.floor(definition?.samples ?? 0))
      if (bucketSamples === 0) {
        buckets.push({
          start: new Date(bucketStart).toISOString(),
          seconds: 0,
          samples: 0,
          rolling: emptyPoint(),
          weekly: emptyPoint(),
          monthly: emptyPoint(),
        })
        continue
      }
      const limitSeconds = Math.min(bucketSeconds, (end - bucketStart) / 1000)
      const seconds = Math.max(0, Math.min(limitSeconds, definition?.seconds ?? bucketSamples * sampleSeconds))
      const points = {} as Record<UsageHistoryWindow, UsageWindowPoint>
      for (const window of usageHistoryWindows) {
        const value = definition?.consumedPercentX100?.[window] ?? 0
        const level = definition?.levelPercentX100?.[window] ?? 0
        const resets = definition?.resetsAt?.[window] ?? new Date(end + 86_400_000).toISOString()
        points[window] = {
          consumed_percent_x100: value,
          level_percent_x100: level,
          limited: definition?.limited?.[window] ?? false,
          resets_at: resets,
        }
        consumed[window] += value
      }
      observedSeconds += seconds
      samples += bucketSamples
      buckets.push({
        start: new Date(bucketStart).toISOString(),
        seconds,
        samples: bucketSamples,
        rolling: points.rolling,
        weekly: points.weekly,
        monthly: points.monthly,
      })
    }
    if (observedSeconds > samples * sampleSeconds) throw new Error("Usage history fixture samples do not cover observed seconds")
    return {
      id,
      label: account.label,
      active: Boolean(account.active),
      buckets,
      totals: {
        rolling: { consumed_percent_x100: consumed.rolling },
        weekly: { consumed_percent_x100: consumed.weekly },
        monthly: { consumed_percent_x100: consumed.monthly },
        observed_seconds: observedSeconds,
        samples,
      },
    }
  }).sort((left, right) => Number(right.active) - Number(left.active) || compareText(left.label, right.label) || compareText(left.id, right.id))
  return {
    version: 1,
    state: seed.state ?? "ready",
    tracking_since: new Date(seed.trackingSince ?? start).toISOString(),
    generated_at: new Date(seed.generatedAt ?? end).toISOString(),
    start: new Date(start).toISOString(),
    end: new Date(end).toISOString(),
    bucket_seconds: bucketSeconds,
    sample_seconds: sampleSeconds,
    ...(seed.sampleIntervalSeconds === undefined ? {} : { sample_interval_seconds: seed.sampleIntervalSeconds }),
    accounts,
    persistent: seed.persistent ?? true,
    storage_error: seed.storageError ?? false,
  }
}

export function makeOpenCodeSessions(now = Date.now()): OpenCodeSessions {  const titles = ["Relay dashboard measurement", "API refactor", "Test suite", "Docs update", "Cache worker", "Release check"]
  const sessions: OpenCodeSession[] = ["ses_7fd82a_relay-dashboard", "ses_a93f10_api-refactor", "ses_2c817d_test-suite", "ses_8b12e6_docs-update", "ses_4d903a_cache-worker", "ses_1e77b4_release-check"].map((id, index) => ({
    id,
    title: titles[index],
    created_at: new Date(now - (24 - index * 2) * 3_600_000).toISOString(),
    updated_at: new Date(now - index * 17 * 60_000).toISOString(),
    project: "deltarelay",
    agent: index % 2 ? "build" : "plan",
    model: index % 3 === 0 ? "openai/gpt-5" : "opencode-go/deepseek-v4.1-flash",
  }))
  sessions.push(
    { id: "ses_unmeasured_recent", title: "Pre-gateway experiment", created_at: new Date(now - 72 * 3_600_000).toISOString(), updated_at: new Date(now - 70 * 3_600_000).toISOString(), project: "sandbox", agent: "build", model: "openai/gpt-5" },
    { id: "ses_unmeasured_older", title: "Old migration notes", created_at: new Date(now - 120 * 3_600_000).toISOString(), updated_at: new Date(now - 118 * 3_600_000).toISOString(), project: "archive", agent: "plan", model: "opencode-go/glm" },
    { id: "ses_unmeasured_extra_one", title: "Early prototype", created_at: new Date(now - 144 * 3_600_000).toISOString(), updated_at: new Date(now - 142 * 3_600_000).toISOString(), project: "sandbox", agent: "build", model: "openai/gpt-5" },
    { id: "ses_unmeasured_extra_two", title: "Archived scratchpad", created_at: new Date(now - 168 * 3_600_000).toISOString(), updated_at: new Date(now - 166 * 3_600_000).toISOString(), project: "archive", agent: "plan", model: "opencode-go/glm" },
  )
  return { version: 1, checked_at: new Date(now).toISOString(), sessions, truncated: false, stale: false }
}
