import test from "node:test"
import assert from "node:assert/strict"
import { fetchUsageHistory, isSystemUsageHistory, usageHistoryStates, usageHistoryWindows } from "../src/lib/usage-history.js"
import type { SystemUsageHistory, UsageHistoryBucket, UsageWindowPoint } from "../src/lib/usage-history.js"
import { contractCases, contractPayload, readContract } from "./contracts.js"

const maxHistoryQueryValue = 253_402_300_799

for (const c of contractCases("usage-history-cases.json")) {
  test(`usage-history-cases.json: ${c.name}`, () => {
    assert.equal(isSystemUsageHistory(contractPayload(c, "usage-history-v1.json")), c.valid)
  })
}

test("usage history fixture demonstrates resets, coverage, and cumulative usage", () => {
  const history = readContract("usage-history-v1.json")
  assert.ok(isSystemUsageHistory(history))
  assert.deepEqual(usageHistoryStates, ["ready", "not_configured"])
  assert.deepEqual(usageHistoryWindows, ["rolling", "weekly", "monthly"])
  assert.equal(history.accounts.length, 2)
  assert.deepEqual(history.accounts.map((account) => account.active), [true, false])
  assert.deepEqual(history.accounts.map((account) => account.label), ["Build key", "Archive key"])
  const [build, archive] = history.accounts
  assert.ok(build)
  assert.ok(archive)
  assert.equal(build.totals.rolling.consumed_percent_x100, 10_500)
  assert.ok(build.totals.rolling.consumed_percent_x100 > 10_000)
  assert.deepEqual(build.buckets.map((bucket) => bucket.rolling.level_percent_x100), [10_000, 6_500, null])
  assert.deepEqual(build.buckets.map((bucket) => bucket.samples), [30, 25, 0])
  assert.equal(Date.parse(build.buckets[1]!.rolling.resets_at!), Date.parse("2026-11-01T16:30:00Z"))
  assert.ok(Date.parse(build.buckets[1]!.rolling.resets_at!) > Date.parse(build.buckets[0]!.rolling.resets_at!))
  assert.equal(build.buckets[2]!.rolling.consumed_percent_x100, 0)
  assert.equal(build.buckets[2]!.rolling.level_percent_x100, null)
  assert.equal(build.buckets[2]!.rolling.limited, null)
  assert.equal(build.buckets[2]!.rolling.resets_at, null)
  for (const account of history.accounts) {
    assert.equal(account.totals.observed_seconds, account.buckets.reduce((total, bucket) => total + bucket.seconds, 0))
    assert.equal(account.totals.samples, account.buckets.reduce((total, bucket) => total + bucket.samples, 0))
    assert.equal(account.totals.rolling.consumed_percent_x100, account.buckets.reduce((total, bucket) => total + bucket.rolling.consumed_percent_x100, 0))
  }
  assert.equal(archive.totals.observed_seconds, 3000)
  assert.equal(archive.totals.samples, 25)
})

test("usage history fetch only requests the bounded local endpoint", async (t) => {
  const history = readContract("usage-history-v1.json")
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original })
  let requested = ""
  globalThis.fetch = ((input: string | URL | Request) => {
    requested = String(input)
    return Promise.resolve(Response.json(history))
  }) as typeof fetch
  const result = await fetchUsageHistory(
    { start: Date.parse("2026-11-01T10:00:00Z"), end: Date.parse("2026-11-01T12:30:00Z"), bucketMs: 3_600_000 },
    AbortSignal.timeout(1000),
  )
  assert.equal(result.version, 1)
  assert.match(requested, /^\/api\/system\/usage-history\?/)
  assert.match(requested, /start=1793527200/)
  assert.match(requested, /end=1793536200/)
  assert.match(requested, /bucket=3600/)
})

test("usage history fetch rejects a response for a different range", async (t) => {
  const history = readContract("usage-history-v1.json")
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original })
  globalThis.fetch = (() => Promise.resolve(Response.json(history))) as typeof fetch
  await assert.rejects(
    fetchUsageHistory(
      { start: Date.parse("2026-11-01T13:00:00Z"), end: Date.parse("2026-11-01T16:00:00Z"), bucketMs: 3_600_000 },
      AbortSignal.timeout(1000),
    ),
    /incompatible usage history/,
  )
})

test("usage history fetch maps supervisor availability errors", async (t) => {
  const original = globalThis.fetch
  t.after(() => { globalThis.fetch = original })
  globalThis.fetch = (() => Promise.resolve(Response.json({ error: "supervisor_upgrade_required" }, { status: 503 }))) as typeof fetch
  await assert.rejects(
    fetchUsageHistory({ start: 1_000, end: 2_000, bucketMs: 1_000 }, AbortSignal.timeout(1000)),
    /Restart the updated local supervisor/,
  )
})

test("usage history validation rejects nested extras, nulls, and coverage mismatches", () => {
  const fixture = readContract("usage-history-v1.json") as SystemUsageHistory
  const mutate = (change: (value: SystemUsageHistory) => void): unknown => {
    const value = structuredClone(fixture)
    change(value)
    return value
  }
  assert.equal(isSystemUsageHistory({ ...fixture, version: 2 }), false)
  assert.equal(isSystemUsageHistory({ ...fixture, state: "sleeping" }), false)
  assert.equal(isSystemUsageHistory({ ...fixture, accounts: null }), false)
  assert.equal(isSystemUsageHistory({ ...fixture, persistent: "yes" }), false)
  assert.equal(isSystemUsageHistory({ ...fixture, private: "ignored" }), true)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.totals.samples = 54 })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.totals.observed_seconds = 1 })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.buckets[0]!.seconds = 3601 })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.buckets[2]!.rolling.level_percent_x100 = 0 })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.buckets[2]!.rolling.resets_at = "2026-12-01T00:00:00Z" })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.buckets[0]!.rolling.level_percent_x100 = 10_001 })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.label = "" })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[0]!.id = "0123456789ABCDEF0123456789ABCDEF" })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => { value.accounts[1]!.id = value.accounts[0]!.id })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => {
    ;(value.accounts[0]!.buckets[0]!.rolling as unknown as Record<string, unknown>).extra = 1
  })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => {
    ;(value.accounts[0]!.totals as unknown as Record<string, unknown>).extra = 1
  })), false)
  assert.equal(isSystemUsageHistory(mutate((value) => {
    value.accounts[1]!.active = true
    value.accounts[0]!.label = "Zulu key"
    value.accounts[1]!.label = "Alpha key"
  })), false)
  assert.equal(isSystemUsageHistory(null), false)
})

function generatedUsageHistory(accounts: number, buckets: number): SystemUsageHistory {
  const start = Date.parse("2026-11-01T10:00:00Z")
  const bucketSeconds = 6
  const end = start + buckets * bucketSeconds * 1000
  const iso = (milliseconds: number): string => new Date(milliseconds).toISOString()
  const point: UsageWindowPoint = { consumed_percent_x100: 1, level_percent_x100: 0, limited: false, resets_at: iso(end) }
  const zero: UsageWindowPoint = { consumed_percent_x100: 0, level_percent_x100: null, limited: null, resets_at: null }
  const result: SystemUsageHistory = {
    version: 1,
    state: "ready",
    tracking_since: iso(start),
    generated_at: iso(end),
    start: iso(start),
    end: iso(end),
    bucket_seconds: bucketSeconds,
    sample_seconds: 120,
    accounts: [],
    persistent: true,
    storage_error: false,
  }
  for (let accountIndex = 0; accountIndex < accounts; accountIndex++) {
    const bucketList: UsageHistoryBucket[] = []
    for (let bucketIndex = 0; bucketIndex < buckets; bucketIndex++) {
      bucketList.push({
        start: iso(start + bucketIndex * bucketSeconds * 1000),
        seconds: 0,
        samples: 0,
        rolling: { ...zero },
        weekly: { ...zero },
        monthly: { ...zero },
      })
    }
    bucketList[0] = { ...bucketList[0]!, seconds: bucketSeconds, samples: 1, rolling: point, weekly: point, monthly: point }
    result.accounts.push({
      id: (accountIndex + 1).toString(16).padStart(32, "0"),
      label: `Key ${String(accountIndex).padStart(3, "0")}`,
      active: false,
      buckets: bucketList,
      totals: {
        rolling: { consumed_percent_x100: 1 },
        weekly: { consumed_percent_x100: 1 },
        monthly: { consumed_percent_x100: 1 },
        observed_seconds: bucketSeconds,
        samples: 1,
      },
    })
  }
  return result
}

test("usage history accepts generated account and bucket boundaries and rejects overflow", () => {
  assert.equal(isSystemUsageHistory(generatedUsageHistory(100, 1)), true)
  assert.equal(isSystemUsageHistory(generatedUsageHistory(101, 1)), false)
  assert.equal(isSystemUsageHistory(generatedUsageHistory(1, 2000)), true)
  assert.equal(isSystemUsageHistory(generatedUsageHistory(1, 2001)), false)
})

test("usage history orders same-label accounts by ascending ID", () => {
  const fixture = readContract("usage-history-v1.json") as SystemUsageHistory
  const ascending = structuredClone(fixture)
  ascending.accounts[0]!.active = true
  ascending.accounts[1]!.active = true
  ascending.accounts[1]!.label = ascending.accounts[0]!.label
  assert.equal(isSystemUsageHistory(ascending), true)
  const descending = structuredClone(ascending)
  descending.accounts[0]!.id = ascending.accounts[1]!.id
  descending.accounts[1]!.id = ascending.accounts[0]!.id
  assert.equal(isSystemUsageHistory(descending), false)
})

function singleBucketUsageHistory(
  bucketSeconds: number,
  start = Date.parse("2026-11-01T10:00:00Z"),
  end = start + 1000,
): SystemUsageHistory {
  const iso = (milliseconds: number): string => new Date(milliseconds).toISOString()
  const point: UsageWindowPoint = { consumed_percent_x100: 1, level_percent_x100: 0, limited: false, resets_at: iso(end) }
  return {
    version: 1,
    state: "ready",
    tracking_since: iso(start),
    generated_at: iso(end),
    start: iso(start),
    end: iso(end),
    bucket_seconds: bucketSeconds,
    sample_seconds: 120,
    accounts: [{
      id: "00000000000000000000000000000001",
      label: "Key 001",
      active: false,
      buckets: [{
        start: iso(start),
        seconds: 1,
        samples: 1,
        rolling: point,
        weekly: point,
        monthly: point,
      }],
      totals: {
        rolling: { consumed_percent_x100: 1 },
        weekly: { consumed_percent_x100: 1 },
        monthly: { consumed_percent_x100: 1 },
        observed_seconds: 1,
        samples: 1,
      },
    }],
    persistent: true,
    storage_error: false,
  }
}

test("usage history bucket seconds and range share the query domain", () => {
  const start = Date.parse("2026-11-01T10:00:00Z")
  assert.equal(isSystemUsageHistory(singleBucketUsageHistory(maxHistoryQueryValue)), true)
  assert.equal(isSystemUsageHistory(singleBucketUsageHistory(maxHistoryQueryValue + 1)), false)
  assert.equal(isSystemUsageHistory(singleBucketUsageHistory(3600, start + 500, start + 1500)), false)
  assert.equal(isSystemUsageHistory(singleBucketUsageHistory(3600, start, start + 1500)), false)
  const zeroFraction = singleBucketUsageHistory(3600)
  zeroFraction.start = "2026-11-01T10:00:00.000Z"
  assert.equal(isSystemUsageHistory(zeroFraction), true)
  const subMillisecondStart = singleBucketUsageHistory(3600)
  subMillisecondStart.start = "2026-11-01T10:00:00.0001Z"
  assert.equal(isSystemUsageHistory(subMillisecondStart), false)
  const subMicrosecondEnd = singleBucketUsageHistory(3600)
  subMicrosecondEnd.end = "2026-11-01T10:00:01.0000001Z"
  assert.equal(isSystemUsageHistory(subMicrosecondEnd), false)
  const fractional = singleBucketUsageHistory(3600, start, start + 1000)
  fractional.tracking_since = new Date(start - 3_600_000 + 500).toISOString()
  fractional.generated_at = new Date(start + 1_800_000 + 500).toISOString()
  assert.equal(isSystemUsageHistory(fractional), true)
})

test("usage history validation requires own properties for exact objects and root", () => {
  const fixture = readContract("usage-history-v1.json") as SystemUsageHistory
  const point = fixture.accounts[0]!.buckets[0]!.rolling
  const clone = (): SystemUsageHistory => structuredClone(fixture)
  const inheritedExtra = Object.create({ extra: 1 }) as Record<string, unknown>
  Object.assign(inheritedExtra, point)
  const withInheritedExtra = clone()
  ;(withInheritedExtra.accounts[0]!.buckets[0] as unknown as Record<string, unknown>).rolling = inheritedExtra
  assert.equal(isSystemUsageHistory(withInheritedExtra), true)

  const inheritedResets = Object.create({ resets_at: point.resets_at }) as Record<string, unknown>
  Object.assign(inheritedResets, {
    consumed_percent_x100: point.consumed_percent_x100,
    level_percent_x100: point.level_percent_x100,
    limited: point.limited,
    extra: 1,
  })
  const withInheritedResets = clone()
  ;(withInheritedResets.accounts[0]!.buckets[0] as unknown as Record<string, unknown>).rolling = inheritedResets
  assert.equal(isSystemUsageHistory(withInheritedResets), false)

  assert.equal(isSystemUsageHistory(Object.create(fixture)), false)
})

