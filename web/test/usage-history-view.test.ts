import test from "node:test"
import assert from "node:assert/strict"
import { isSystemUsageHistory, usageHistoryWindows } from "../src/lib/usage-history.js"
import {
  buildCumulative,
  chartAriaLabel,
  chartDescription,
  chartNote,
  chartTitle,
  coverage,
  formatAllowanceRatio,
  formatAllowanceUnit,
  formatBucketCoverage,
  formatPercentX100,
  formatSampleInterval,
  hasLimited,
  latestObservation,
  noRecentFetch,
  resetIndices,
  sampleIntervalSeconds,
  scaleMaximum,
  selectAccount,
} from "../src/lib/usage-history-view.js"
import { readContract } from "./contracts.js"
import { makeUsageHistory } from "./fixture.js"

const start = Date.parse("2026-11-01T10:00:00Z")

test("allowance totals format as percentages and whole-allowance ratios", () => {
  assert.equal(formatPercentX100(0), "0%")
  assert.equal(formatPercentX100(1), "<0.1%")
  assert.equal(formatPercentX100(9), "<0.1%")
  assert.equal(formatPercentX100(10), "0.1%")
  assert.equal(formatPercentX100(10_500), "105%")
  assert.equal(formatPercentX100(133_240), "1,332.4%")
  assert.equal(formatAllowanceRatio(10_500), "1.05× allowance")
  assert.equal(formatAllowanceRatio(16_200), "1.62× allowance")
  assert.equal(formatAllowanceRatio(133_240), "13.3× allowance")
  assert.equal(formatAllowanceUnit(9_999), "of one allowance")
  assert.equal(formatAllowanceUnit(10_000), "of one allowance")
  assert.equal(formatAllowanceUnit(10_500), "1.05× allowance")
})

test("bucket coverage reports observed time against the bucket window", () => {
  assert.equal(formatBucketCoverage(54_000, 86_400), "15 of 24 h")
  assert.equal(formatBucketCoverage(3_600, 3_600), "60 of 60 min")
  assert.equal(formatBucketCoverage(900, 900), "900 of 900 s")
  assert.equal(formatBucketCoverage(15, 60), "15 of 60 s")
})

test("latest observation ignores empty buckets and no-recent-fetch measures the tail to the range end", () => {
  const latestEnd = start + 2 * 3_600_000
  const buckets = [
    { samples: 30, levelPercentX100: { rolling: 4_000, weekly: 2_000, monthly: 1_000 } },
    { samples: 30, levelPercentX100: { rolling: 6_000, weekly: 2_100, monthly: 1_010 } },
    { samples: 0 },
  ]
  const boundary = makeUsageHistory({
    start,
    end: latestEnd + 2 * 120_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    generatedAt: latestEnd + 86_400_000,
    accounts: [{ label: "Build key", active: true, buckets }],
  })
  const account = boundary.accounts[0]!
  const latest = latestObservation(account)
  assert.equal(latest?.index, 1)
  assert.equal(latest?.end, latestEnd)
  assert.equal(latestObservation(null), null)
  assert.equal(noRecentFetch(boundary, latest), false)
  const stale = makeUsageHistory({
    start,
    end: latestEnd + 2 * 120_000 + 1_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    generatedAt: latestEnd + 86_400_000,
    accounts: [{ label: "Build key", active: true, buckets }],
  })
  assert.equal(noRecentFetch(stale, latestObservation(stale.accounts[0]!)), true)
  assert.equal(noRecentFetch(stale, null), false)
  const historical = makeUsageHistory({
    start,
    end: latestEnd,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    generatedAt: latestEnd + 86_400_000,
    accounts: [{ label: "Build key", active: true, buckets }],
  })
  assert.equal(noRecentFetch(historical, latestObservation(historical.accounts[0]!)), false)
})

test("no-recent-fetch follows the background sampling interval", () => {
  const latestEnd = start + 3_600_000
  const buckets = [{ samples: 30 }]
  const history = makeUsageHistory({
    start,
    end: latestEnd + 30 * 60_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    sampleIntervalSeconds: 3_600,
    accounts: [{ label: "Build key", active: true, buckets }],
  })
  const latest = latestObservation(history.accounts[0]!)
  assert.equal(sampleIntervalSeconds(history), 3_600)
  assert.equal(noRecentFetch(history, latest), false)
  const stale = makeUsageHistory({
    start,
    end: latestEnd + 3 * 3_600_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    sampleIntervalSeconds: 3_600,
    accounts: [{ label: "Build key", active: true, buckets }],
  })
  assert.equal(noRecentFetch(stale, latestObservation(stale.accounts[0]!)), true)
  const disabled = makeUsageHistory({
    start,
    end: latestEnd + 30 * 60_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    sampleIntervalSeconds: 0,
    accounts: [{ label: "Build key", active: true, buckets }],
  })
  assert.equal(sampleIntervalSeconds(disabled), 120)
  assert.equal(noRecentFetch(disabled, latestObservation(disabled.accounts[0]!)), true)
  assert.equal(formatSampleInterval(120), "2min")
  assert.equal(formatSampleInterval(3_600), "1h")
})

test("coverage uses observed seconds and the full history span", () => {
  const history = makeUsageHistory({
    start,
    end: start + 3 * 3_600_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    accounts: [{ label: "Build key", active: true, buckets: [{ samples: 30, seconds: 2_400 }, { samples: 30, seconds: 3_600 }] }],
  })
  const account = history.accounts[0]!
  assert.deepEqual(coverage(account, history), { observedSeconds: 6_000, spanSeconds: 10_800, full: false })
  const fullHistory = makeUsageHistory({
    start,
    end: start + 2 * 3_600_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    accounts: [{ label: "Build key", active: true, buckets: [{ samples: 30 }, { samples: 30 }] }],
  })
  assert.equal(coverage(fullHistory.accounts[0]!, fullHistory).full, true)
})

test("account selection prefers explicit, then current active id, then history active", () => {
  const history = makeUsageHistory({
    start,
    end: start + 3_600_000,
    bucketSeconds: 3_600,
    accounts: [
      { id: "a".repeat(32), label: "Saved key", active: false, buckets: [{ samples: 30 }] },
      { id: "b".repeat(32), label: "Active key", active: true, buckets: [{ samples: 30 }] },
    ],
  })
  const active = history.accounts.find((account) => account.active)!
  const saved = history.accounts.find((account) => !account.active)!
  const ordered = [saved, active]
  assert.equal(selectAccount(ordered, null)?.id, active.id)
  assert.equal(selectAccount(ordered, saved.id)?.id, saved.id)
  assert.equal(selectAccount(ordered, saved.id, active.id)?.id, saved.id)
  assert.equal(selectAccount(ordered, null, active.id)?.id, active.id)
  assert.equal(selectAccount(ordered, null, "f".repeat(32))?.id, saved.id)
  assert.equal(selectAccount(ordered, null, null)?.id, active.id)
  assert.equal(selectAccount([], null), null)
  assert.equal(selectAccount([], null, active.id), null)
})

test("limited observations and reset drops are detected per window", () => {
  const history = makeUsageHistory({
    start,
    end: start + 2 * 3_600_000,
    bucketSeconds: 3_600,
    sampleSeconds: 120,
    accounts: [{
      label: "Build key",
      active: true,
      buckets: [
        {
          samples: 30,
          levelPercentX100: { rolling: 10_000, weekly: 2_000, monthly: 1_000 },
          limited: { rolling: true },
          resetsAt: { rolling: "2026-11-01T11:30:00Z", weekly: "2026-11-08T00:00:00Z", monthly: "2026-12-01T00:00:00Z" },
        },
        {
          samples: 30,
          levelPercentX100: { rolling: 6_500, weekly: 2_100, monthly: 1_010 },
          resetsAt: { rolling: "2026-11-01T16:30:00Z", weekly: "2026-11-08T00:00:00Z", monthly: "2026-12-01T00:00:00Z" },
        },
      ],
    }],
  })
  const account = history.accounts[0]!
  assert.equal(hasLimited(account, "rolling"), true)
  assert.equal(hasLimited(account, "weekly"), false)
  assert.deepEqual(resetIndices(account), [1])
})

test("cumulative totals match account totals and exceed one allowance", () => {
  const buckets = Array.from({ length: 30 }, () => ({
    samples: 288,
    seconds: 86_400,
    consumedPercentX100: { rolling: 4_000, weekly: 100, monthly: 10 },
    levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 },
  }))
  const history = makeUsageHistory({
    start,
    end: start + 30 * 86_400_000,
    bucketSeconds: 86_400,
    sampleSeconds: 300,
    accounts: [{ label: "Build key", active: true, buckets }],
  })
  assert.equal(isSystemUsageHistory(history), true)
  const account = history.accounts[0]!
  const cumulative = buildCumulative(account)
  for (const window of usageHistoryWindows) {
    assert.equal(cumulative[window].at(-1), account.totals[window].consumed_percent_x100)
  }
  assert.equal(account.totals.rolling.consumed_percent_x100, 120_000)
  assert.equal(formatPercentX100(account.totals.rolling.consumed_percent_x100), "1,200%")
  assert.equal(scaleMaximum(account, "all"), 1_200)
  assert.equal(scaleMaximum(account, "weekly"), 100)
})

test("scale maximum always includes the one-allowance reference", () => {
  const history = makeUsageHistory({
    start,
    end: start + 3_600_000,
    bucketSeconds: 3_600,
    accounts: [{ label: "Build key", active: true, buckets: [{ samples: 30, consumedPercentX100: { rolling: 500, weekly: 0, monthly: 0 } }] }],
  })
  const account = history.accounts[0]!
  assert.equal(scaleMaximum(account, "all"), 100)
  assert.equal(scaleMaximum(account, "rolling"), 100)
  assert.equal(scaleMaximum(account, "weekly"), 100)
})

test("chart copy and aria labels describe the selected allowance and recorded state", () => {
  const contract = readContract("usage-history-v1.json")
  assert.ok(isSystemUsageHistory(contract))
  const account = contract.accounts[0]!
  assert.equal(chartTitle("level"), "Meter level at each recorded bucket")
  assert.equal(chartTitle("cumulative"), "Cumulative allowance consumed in this range")
  assert.match(chartDescription("cumulative", "all"), /Shared scale/)
  assert.match(chartDescription("cumulative", "weekly"), /Scaled to the Week allowance/)
  assert.match(chartDescription("cumulative", "weekly"), /Other totals remain above/)
  assert.match(chartDescription("level", "all"), /downward jump is a reset/)
  assert.match(chartNote("level"), /Dotted verticals mark reset drops/)
  assert.match(chartNote("cumulative"), /line ends at the latest recorded total/)
  const all = chartAriaLabel({ account, history: contract, rangeLabel: "Last 30 days", view: "cumulative", scale: "all", paused: false, error: "" })
  assert.match(all, /Build key/)
  assert.match(all, /Last 30 days/)
  assert.match(all, /5-hour 105% of one allowance/)
  assert.match(all, /Latest recorded observation ended/)
  assert.match(all, /Observed/)
  assert.match(all, /cumulative consumption for all allowances/)
  assert.doesNotMatch(all, /No recent usage sample/)
  const stale = chartAriaLabel({ account, history: { ...contract, sample_interval_seconds: 0 }, rangeLabel: "Last 30 days", view: "cumulative", scale: "all", paused: false, error: "" })
  assert.match(stale, /No recent usage sample/)
  const paused = chartAriaLabel({ account, history: contract, rangeLabel: "Last 30 days", view: "level", scale: "all", paused: true, error: "Usage history took too long to respond." })
  assert.match(paused, /Dashboard paused/)
  assert.match(paused, /meter level/)
  assert.match(paused, /Usage history took too long/)
})

test("the contract fixture maps to the view helpers", () => {
  const contract = readContract("usage-history-v1.json")
  assert.ok(isSystemUsageHistory(contract))
  const [build, archive] = contract.accounts
  assert.ok(build)
  assert.ok(archive)
  const latest = latestObservation(build)
  assert.equal(latest?.index, 1)
  assert.equal(latest?.end, Date.parse("2026-11-01T11:40:00Z"))
  assert.equal(build.totals.rolling.consumed_percent_x100, 10_500)
  assert.deepEqual(build.buckets.map((bucket) => bucket.samples), [30, 25, 0])
  assert.deepEqual(resetIndices(build), [1])
  assert.equal(hasLimited(build, "rolling"), true)
  assert.deepEqual(buildCumulative(build).rolling, [4_000, 10_500, 10_500])
  assert.equal(formatPercentX100(archive.totals.rolling.consumed_percent_x100), "15%")
  assert.equal(selectAccount(contract.accounts, archive.id)?.label, "Archive key")
})
