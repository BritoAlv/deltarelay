import test from "node:test"
import assert from "node:assert/strict"
import { json, openPage, type BrowserPage } from "./browser.js"
import { makeSnapshot, makeSystemHistory, makeUsageHistory, type UsageHistoryAccountSeed, type UsageHistoryBucketSeed, type UsageHistorySeed } from "./fixture.js"
import { startDashboard } from "../src/scripts/dashboard.js"
import { mountGoAllowanceHistory } from "../src/scripts/features/go-allowance-history.js"
import { systemObservations, type SystemObservation } from "../src/lib/state.js"
import type { TrafficRange } from "../src/lib/traffic.js"

const now = Date.parse("2026-10-28T12:15:00Z")

interface UsageRange {
  start: number
  end: number
  bucketSeconds: number
  count: number
}

function observedBucket(bucketSeconds: number, values: Partial<UsageHistoryBucketSeed> = {}): UsageHistoryBucketSeed {
  return { samples: Math.max(1, Math.ceil(bucketSeconds / 300)), seconds: bucketSeconds, ...values }
}

function accountSeed(range: UsageRange, label: string, active: boolean, totals: { rolling: number; weekly: number; monthly: number }): UsageHistoryAccountSeed {
  return {
    label,
    active,
    buckets: Array.from({ length: range.count }, (_, index) => observedBucket(range.bucketSeconds, index === range.count - 1
      ? {
          consumedPercentX100: totals,
          levelPercentX100: { rolling: 6_500, weekly: 2_100, monthly: 1_010 },
        }
      : {
          levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 },
        })),
  }
}

function resetAccountSeed(range: UsageRange, label: string, active: boolean, totals: { rolling: number; weekly: number; monthly: number }): UsageHistoryAccountSeed {
  const account = accountSeed(range, label, active, totals)
  if (!account.buckets || range.count < 2) return account
  account.buckets[range.count - 2] = {
    ...account.buckets[range.count - 2]!,
    levelPercentX100: { rolling: 10_000, weekly: 2_000, monthly: 1_000 },
    resetsAt: { rolling: new Date(range.start).toISOString() },
  }
  account.buckets[range.count - 1] = {
    ...account.buckets[range.count - 1]!,
    levelPercentX100: { rolling: 6_500, weekly: 2_100, monthly: 1_010 },
    limited: { rolling: true },
    resetsAt: { rolling: new Date(range.start + 2 * range.bucketSeconds * 1_000).toISOString() },
  }
  return account
}

function usageHistoryResponse(url: string, configure: (range: UsageRange) => Partial<UsageHistorySeed>): Response {
  const parsed = new URL(url, "http://127.0.0.1:8790")
  const start = Number(parsed.searchParams.get("start")) * 1_000
  const end = Number(parsed.searchParams.get("end")) * 1_000
  const bucketSeconds = Number(parsed.searchParams.get("bucket"))
  const count = Math.max(1, Math.ceil((end - start) / (bucketSeconds * 1_000)))
  return json(makeUsageHistory({ start, end, bucketSeconds, sampleSeconds: 300, ...configure({ start, end, bucketSeconds, count }) }))
}

function systemHistoryResponse(url: string): Response {
  const parsed = new URL(url, "http://127.0.0.1:8790")
  return json(makeSystemHistory(Number(parsed.searchParams.get("start")), Number(parsed.searchParams.get("end")), Number(parsed.searchParams.get("bucket"))))
}

function systemObservation(overrides: Partial<SystemObservation> = {}): SystemObservation {
  return {
    connection: "connected",
    systemConnected: true,
    collectedAt: new Date(now).toISOString(),
    receivedAt: Date.now(),
    stale: false,
    attempted: true,
    managed: true,
    auth: null,
    go: null,
    settings: { auto_reconnect: true, auto_wake: false },
    ...overrides,
  }
}

function overviewFetch(usage: (url: string) => Response) {
  return (url: string): Response => {
    if (url.startsWith("/api/dashboard?")) return json(makeSnapshot(now))
    if (url.startsWith("/api/system/history?")) return systemHistoryResponse(url)
    if (url.startsWith("/api/system/usage-history?")) return usage(url)
    throw new Error(`Unexpected URL ${url}`)
  }
}

async function waitFor(predicate: () => boolean, label: string): Promise<void> {
  for (let attempt = 0; attempt < 200; attempt++) {
    if (predicate()) return
    await new Promise((resolve) => setTimeout(resolve, 5))
  }
  assert.fail(label)
}

async function waitForText(node: Element | null, pattern: RegExp, label: string): Promise<void> {
  await waitFor(() => pattern.test(node?.textContent ?? ""), `${label}: ${node?.textContent ?? ""}`)
}

function keydown(page: BrowserPage, element: Element, key: string): void {
  element.dispatchEvent(new page.window.KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }) as unknown as Event)
}

test("go allowance history panel renders the summary and default cumulative chart", async () => {
  const page = openPage()
  let usageCalls = 0
  page.setFetch(overviewFetch((url) => {
    usageCalls++
    return usageHistoryResponse(url, (range) => ({
      accounts: [resetAccountSeed(range, "Build key", true, { rolling: 10_500, weekly: 300, monthly: 100 })],
    }))
  }))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    const status = doc.querySelector("#go-allowance-status")
    assert.equal(status?.textContent, "Loading")
    assert.equal(doc.querySelector("#go-allowance-chart")?.getAttribute("aria-busy"), "true")
    assert.match(doc.querySelector("#go-allowance-coverage")?.textContent ?? "", /Reading recorded allowance history/)
    assert.equal(usageCalls, 0)
    await dashboard.refresh()
    await waitForText(status, /Recorded|No recent fetch/, "usage history did not load")
    assert.equal(usageCalls, 1)
    assert.match(doc.querySelector("[data-go-allowance-subtitle]")?.textContent ?? "", /Last 30 days · (health checks only|background every)/)
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "105%")
    assert.equal(doc.querySelector('[data-go-allowance-unit="rolling"]')?.textContent, "1.05× allowance")
    assert.equal(doc.querySelector('[data-go-allowance-total="weekly"]')?.textContent, "3%")
    assert.equal(doc.querySelector('[data-go-allowance-total="monthly"]')?.textContent, "1%")
    const tileLabels = [...doc.querySelectorAll(".go-allowance-tile-label")].map((label) => label.textContent?.trim() ?? "")
    assert.match(tileLabels[0]!, /^5-hour/)
    assert.match(tileLabels[0]!, /rolling$/)
    assert.equal(tileLabels[1], "Week")
    assert.equal(tileLabels[2], "Month")
    assert.deepEqual([...doc.querySelectorAll("[data-go-allowance-scale]")].map((button) => button.textContent?.trim()), ["All", "5-hour", "Week", "Month"])
    assert.equal(doc.querySelector('[data-go-allowance-view="cumulative"]')?.getAttribute("aria-pressed"), "true")
    assert.equal(doc.querySelector<HTMLElement>("#go-allowance-scale")?.hidden, false)
    assert.match(doc.querySelector("[data-go-allowance-chart-title]")?.textContent ?? "", /Cumulative allowance consumed/)
    const chart = doc.querySelector<HTMLElement>("#go-allowance-chart")!
    assert.equal(chart.dataset.view, "cumulative")
    assert.equal(chart.querySelectorAll(".go-allowance-series").length, 3)
    assert.match(doc.querySelector("#go-allowance-coverage")?.textContent ?? "", /Recorded observations cover the whole selected range/)
    assert.match(doc.querySelector("[data-go-allowance-footer-state]")?.textContent ?? "", /Tracking since/)
    assert.match(doc.querySelector("[data-go-allowance-footer-state]")?.textContent ?? "", /Last recorded/)
    assert.match(chart.getAttribute("aria-label") ?? "", /Build key/)
    assert.match(chart.getAttribute("aria-label") ?? "", /5-hour 105% of one allowance/)
    assert.equal(doc.querySelector("#go-allowance-footer a")?.getAttribute("href"), "/system")
    assert.equal(page.fetchCalls.some((call) => call.url.startsWith("/api/dashboard/usage")), false)
    dashboard.render()
    dashboard.render()
    dashboard.render()
    await new Promise((resolve) => setTimeout(resolve, 30))
    assert.equal(usageCalls, 1)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("go allowance history switches level and cumulative scales without fetching", async () => {
  const page = openPage()
  let usageCalls = 0
  page.setFetch(overviewFetch((url) => {
    usageCalls++
    return usageHistoryResponse(url, (range) => ({
      accounts: [resetAccountSeed(range, "Build key", true, { rolling: 10_500, weekly: 300, monthly: 100 })],
    }))
  }))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const chart = doc.querySelector<HTMLElement>("#go-allowance-chart")!
    doc.querySelector<HTMLButtonElement>('[data-go-allowance-view="level"]')!.click()
    assert.equal(doc.querySelector('[data-go-allowance-view="level"]')?.getAttribute("aria-pressed"), "true")
    assert.equal(doc.querySelector<HTMLElement>("#go-allowance-scale")?.hidden, true)
    assert.equal(chart.dataset.view, "level")
    assert.ok(chart.querySelector(".go-allowance-reset-tick"))
    assert.ok(chart.querySelector(".go-allowance-limit-dot"))
    assert.match(doc.querySelector("#go-allowance-legend")?.textContent ?? "", /Reset drop/)
    assert.match(doc.querySelector("#go-allowance-legend")?.textContent ?? "", /At limit/)
    assert.match(doc.querySelector("#go-allowance-legend")?.textContent ?? "", /100% limit/)
    doc.querySelector<HTMLButtonElement>('[data-go-allowance-view="cumulative"]')!.click()
    assert.equal(doc.querySelector<HTMLElement>("#go-allowance-scale")?.hidden, false)
    doc.querySelector<HTMLButtonElement>('[data-go-allowance-scale="weekly"]')!.click()
    assert.equal(doc.querySelector('[data-go-allowance-scale="weekly"]')?.getAttribute("aria-pressed"), "true")
    assert.equal(chart.querySelectorAll(".go-allowance-series").length, 1)
    assert.ok(chart.querySelector(".go-allowance-series.weekly"))
    assert.match(doc.querySelector("[data-go-allowance-chart-description]")?.textContent ?? "", /Scaled to the Week allowance/)
    assert.match(doc.querySelector("[data-go-allowance-chart-description]")?.textContent ?? "", /Other totals remain above/)
    assert.match(chart.innerHTML, /100% = one allowance/)
    assert.match(chart.getAttribute("aria-label") ?? "", /Week allowance only/)
    assert.equal(usageCalls, 1)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("account chooser updates the panel and keeps the selection across renders and refreshes", async () => {
  const page = openPage()
  let usageCalls = 0
  page.setFetch(overviewFetch((url) => {
    usageCalls++
    return usageHistoryResponse(url, (range) => ({
      accounts: [
        accountSeed(range, "Archive key", false, { rolling: 900, weekly: 40, monthly: 10 }),
        accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 }),
      ],
    }))
  }))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "3%")
    const options = [...doc.querySelectorAll<HTMLInputElement>("input[data-go-allowance-account]")]
    assert.equal(options.length, 2)
    const archive = options.find((option) => option.closest("label")?.textContent?.includes("Archive key"))!
    archive.checked = true
    page.fire(archive, "change")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "9%")
    assert.match(doc.querySelector("#go-allowance-chart")?.getAttribute("aria-label") ?? "", /Archive key/)
    assert.equal(doc.querySelector<HTMLDetailsElement>(".go-allowance-chooser")?.open, false)
    assert.match((doc.activeElement as HTMLElement | null)?.className ?? "", /provider-account-trigger/)
    dashboard.render()
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "9%")
    assert.equal(doc.querySelector<HTMLInputElement>("input[data-go-allowance-account]:checked")?.dataset.goAllowanceAccount, archive.dataset.goAllowanceAccount)
    doc.querySelector<HTMLButtonElement>("#refresh-button")!.click()
    await waitFor(() => usageCalls >= 2, "manual refresh did not re-read usage history")
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "refresh did not settle")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "9%")
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("the panel follows the active account until the user picks one explicitly", async () => {
  const page = openPage()
  let usageCalls = 0
  let flipped = false
  page.setFetch(overviewFetch((url) => {
    usageCalls++
    return usageHistoryResponse(url, (range) => ({
      accounts: [
        { ...accountSeed(range, "Build key", !flipped, { rolling: 300, weekly: 20, monthly: 5 }), id: "1".repeat(32) },
        { ...accountSeed(range, "Archive key", flipped, { rolling: 900, weekly: 40, monthly: 10 }), id: "2".repeat(32) },
      ],
    }))
  }))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "3%")
    assert.equal(doc.querySelector<HTMLInputElement>("input[data-go-allowance-account]:checked")?.dataset.goAllowanceAccount, "1".repeat(32))
    flipped = true
    doc.querySelector<HTMLButtonElement>("#refresh-button")!.click()
    await waitFor(() => usageCalls >= 2 && doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent === "9%", "refresh did not follow the new active account")
    assert.equal(doc.querySelector<HTMLInputElement>("input[data-go-allowance-account]:checked")?.dataset.goAllowanceAccount, "2".repeat(32))
    assert.match(doc.querySelector("#go-allowance-chart")?.getAttribute("aria-label") ?? "", /Archive key/)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("an open account chooser keeps its node, open state, and scroll across unchanged renders", async () => {
  const page = openPage()
  let usageCalls = 0
  page.setFetch(overviewFetch((url) => {
    usageCalls++
    return usageHistoryResponse(url, (range) => ({
      accounts: [
        accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 }),
        accountSeed(range, "Archive key", false, { rolling: 900, weekly: 40, monthly: 10 }),
        accountSeed(range, "Lab key", false, { rolling: 600, weekly: 30, monthly: 8 }),
      ],
    }))
  }))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const chooser = doc.querySelector<HTMLDetailsElement>(".go-allowance-chooser")!
    const options = chooser.querySelector<HTMLElement>(".provider-account-options")!
    chooser.open = true
    options.scrollTop = 42
    dashboard.render()
    assert.equal(doc.querySelector(".go-allowance-chooser"), chooser)
    assert.equal(chooser.open, true)
    assert.equal(options.scrollTop, 42)
    assert.equal(usageCalls, 1)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("account chooser focus falls back to the panel heading when the list shrinks to one account", async () => {
  const page = openPage()
  let shrink = false
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: shrink
      ? [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })]
      : [
          accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 }),
          accountSeed(range, "Archive key", false, { rolling: 900, weekly: 40, monthly: 10 }),
        ],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const summary = doc.querySelector<HTMLElement>(".go-allowance-chooser summary")!
    summary.focus()
    assert.equal(doc.activeElement, summary)
    shrink = true
    doc.querySelector<HTMLButtonElement>("#refresh-button")!.click()
    await waitFor(() => doc.querySelector(".go-allowance-account-static") !== null, "single-account state did not render")
    assert.equal(doc.activeElement?.id, "go-allowance-title")
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("delayed history keeps chooser focus and lands on the heading when it shrinks", async () => {
  const page = openPage()
  let shrink = false
  let releaseUsage = () => {}
  const usageGate = new Promise<void>((resolve) => { releaseUsage = resolve })
  page.setFetch(async (url) => {
    if (url.startsWith("/api/dashboard?")) return json(makeSnapshot(now))
    if (url.startsWith("/api/system/history?")) return systemHistoryResponse(url)
    if (url.startsWith("/api/system/usage-history?")) {
      if (shrink) await usageGate
      return usageHistoryResponse(url, (range) => ({
        accounts: shrink
          ? [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })]
          : [
              accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 }),
              accountSeed(range, "Archive key", false, { rolling: 900, weekly: 40, monthly: 10 }),
            ],
      }))
    }
    throw new Error(`Unexpected URL ${url}`)
  })
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const summary = doc.querySelector<HTMLElement>(".go-allowance-chooser summary")!
    summary.focus()
    assert.equal(doc.activeElement, summary)
    shrink = true
    doc.querySelector<HTMLButtonElement>("#refresh-button")!.click()
    await new Promise((resolve) => setTimeout(resolve, 20))
    assert.ok(doc.querySelector(".go-allowance-chooser"), "chooser disappeared while history was loading")
    assert.equal(doc.activeElement, summary)
    releaseUsage()
    await waitFor(() => doc.querySelector(".go-allowance-account-static") !== null, "single-account state did not render")
    assert.equal(doc.activeElement?.id, "go-allowance-title")
  } finally {
    releaseUsage()
    dashboard.destroy()
    await page.close()
  }
})

test("an open account chooser survives a range advance and delayed history", async () => {
  const page = openPage()
  let delayUsage = false
  let releaseUsage = () => {}
  let usageGate = Promise.resolve()
  page.setFetch(async (url) => {
    if (url.startsWith("/api/dashboard?")) return json(makeSnapshot(now))
    if (url.startsWith("/api/system/history?")) return systemHistoryResponse(url)
    if (url.startsWith("/api/system/usage-history?")) {
      if (delayUsage) await usageGate
      return usageHistoryResponse(url, (range) => ({
        accounts: Array.from({ length: 8 }, (_, index) => accountSeed(
          range,
          `Key ${String(index).padStart(2, "0")}`,
          index === 0,
          { rolling: 100 + index, weekly: 10 + index, monthly: 1 + index },
        )),
      }))
    }
    throw new Error(`Unexpected URL ${url}`)
  })
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const chooser = doc.querySelector<HTMLDetailsElement>(".go-allowance-chooser")!
    const summary = chooser.querySelector<HTMLElement>("summary")!
    const options = chooser.querySelector<HTMLElement>(".provider-account-options")!
    summary.focus()
    chooser.open = true
    options.scrollTop = 42
    delayUsage = true
    usageGate = new Promise<void>((resolve) => { releaseUsage = resolve })
    const range = doc.querySelector<HTMLSelectElement>("#chart-range")!
    range.value = "24h"
    page.fire(range, "change")
    await new Promise((resolve) => setTimeout(resolve, 20))
    assert.equal(doc.querySelector(".go-allowance-chooser"), chooser)
    assert.equal(chooser.open, true)
    assert.equal(options.scrollTop, 42)
    assert.equal(doc.activeElement, summary)
    releaseUsage()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "24h history did not load")
    assert.equal(doc.querySelector(".go-allowance-chooser"), chooser)
    assert.equal(chooser.open, true)
    assert.equal(options.scrollTop, 42)
    assert.equal(doc.activeElement, summary)
  } finally {
    releaseUsage()
    dashboard.destroy()
    await page.close()
  }
})

test("zero-account history moves focus from the chooser to the panel heading", async () => {
  const page = openPage()
  let empty = false
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: empty
      ? []
      : [
          accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 }),
          accountSeed(range, "Archive key", false, { rolling: 900, weekly: 40, monthly: 10 }),
        ],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const summary = doc.querySelector<HTMLElement>(".go-allowance-chooser summary")!
    summary.focus()
    empty = true
    doc.querySelector<HTMLButtonElement>("#refresh-button")!.click()
    await waitForText(doc.querySelector("#go-allowance-status"), /No history/, "empty state did not load")
    assert.equal(doc.querySelector<HTMLElement>("#go-allowance-accounts")?.hidden, true)
    assert.equal(doc.activeElement?.id, "go-allowance-title")
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("an active key missing from history is explained without a warning", async () => {
  const page = openPage()
  let usageCalls = 0
  page.setFetch(overviewFetch((url) => {
    usageCalls++
    return usageHistoryResponse(url, (range) => ({
      accounts: [accountSeed(range, "Saved key", false, { rolling: 300, weekly: 20, monthly: 5 })],
    }))
  }))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Saved key/, "saved-key state did not load")
    assert.match(doc.querySelector("#go-allowance-notice")?.textContent ?? "", /No active key history is available\. Showing saved key Saved key/)
    const observation: SystemObservation = {
      connection: "connected",
      systemConnected: true,
      collectedAt: new Date(now).toISOString(),
      receivedAt: Date.now(),
      stale: false,
      attempted: true,
      managed: true,
      auth: null,
      go: null,
      goAccounts: [{ label: "Live key", active: true, state: "ready" }],
      settings: { auto_reconnect: true, auto_wake: false },
    }
    systemObservations.publish(observation)
    assert.match(doc.querySelector("#go-allowance-notice")?.textContent ?? "", /Active key Live key has no recorded history in this range/)
    assert.equal(doc.querySelector("#go-allowance-notice")?.classList.contains("warning"), false)
    assert.equal(usageCalls, 1)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("the panel selects and marks the current active account from system observations", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: [
      { ...accountSeed(range, "Build key", false, { rolling: 900, weekly: 40, monthly: 10 }), id: "1".repeat(32) },
      { ...accountSeed(range, "Archive key", true, { rolling: 300, weekly: 20, monthly: 5 }), id: "2".repeat(32) },
    ],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    systemObservations.publish(systemObservation({
      goAccounts: [{ id: "1".repeat(32), label: "Build key", active: true, state: "unavailable" }],
    }))
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    assert.equal(doc.querySelector("#go-allowance-status")?.textContent, "Recorded")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "9%")
    assert.equal(doc.querySelector<HTMLInputElement>("input[data-go-allowance-account]:checked")?.dataset.goAllowanceAccount, "1".repeat(32))
    const options = [...doc.querySelectorAll<HTMLLabelElement>(".provider-account-option")]
    const build = options.find((option) => option.textContent?.includes("Build key"))!
    const archive = options.find((option) => option.textContent?.includes("Archive key"))!
    assert.match(build.textContent ?? "", /Active key/)
    assert.doesNotMatch(build.textContent ?? "", /Saved/)
    assert.match(archive.textContent ?? "", /Saved/)
    assert.doesNotMatch(archive.textContent ?? "", /Active key/)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("a current active key missing from history falls back to the first history account", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: [
      { ...accountSeed(range, "First key", false, { rolling: 900, weekly: 40, monthly: 10 }), id: "1".repeat(32) },
      { ...accountSeed(range, "Second key", false, { rolling: 300, weekly: 20, monthly: 5 }), id: "2".repeat(32) },
    ],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    systemObservations.publish(systemObservation({
      goAccounts: [{ id: "3".repeat(32), label: "Live key", active: true, state: "unavailable" }],
    }))
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Saved key/, "saved-key state did not load")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "9%")
    assert.equal(doc.querySelector<HTMLInputElement>("input[data-go-allowance-account]:checked")?.dataset.goAllowanceAccount, "1".repeat(32))
    assert.equal(doc.querySelectorAll("#go-allowance-accounts .provider-usage-key-status.active").length, 0)
    const options = [...doc.querySelectorAll<HTMLLabelElement>(".provider-account-option")]
    for (const option of options) assert.match(option.textContent ?? "", /Saved/)
    assert.match(doc.querySelector("#go-allowance-notice")?.textContent ?? "", /Active key Live key has no recorded history in this range\. Showing saved key First key/)
    assert.equal(doc.querySelector("#go-allowance-notice")?.classList.contains("warning"), false)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("without a current active identity the panel uses the history active marker", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: [
      { ...accountSeed(range, "Build key", false, { rolling: 900, weekly: 40, monthly: 10 }), id: "1".repeat(32) },
      { ...accountSeed(range, "Archive key", true, { rolling: 300, weekly: 20, monthly: 5 }), id: "2".repeat(32) },
    ],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    systemObservations.publish(systemObservation())
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    assert.equal(doc.querySelector("#go-allowance-status")?.textContent, "Recorded")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "3%")
    assert.equal(doc.querySelector<HTMLInputElement>("input[data-go-allowance-account]:checked")?.dataset.goAllowanceAccount, "2".repeat(32))
    const options = [...doc.querySelectorAll<HTMLLabelElement>(".provider-account-option")]
    const build = options.find((option) => option.textContent?.includes("Build key"))!
    const archive = options.find((option) => option.textContent?.includes("Archive key"))!
    assert.match(build.textContent ?? "", /Saved/)
    assert.doesNotMatch(build.textContent ?? "", /Active key/)
    assert.match(archive.textContent ?? "", /Active key/)
    assert.equal(doc.querySelector(".provider-account-active-context"), null)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("paused range changes wait for resume and do not show the previous range", async () => {
  const page = openPage()
  let usageCalls = 0
  page.setFetch(overviewFetch((url) => {
    usageCalls++
    return usageHistoryResponse(url, (range) => ({
      accounts: [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })],
    }))
  }))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "3%")
    doc.querySelector<HTMLButtonElement>("#pause-button")!.click()
    assert.equal(doc.querySelector("#go-allowance-status")?.textContent, "Paused")
    assert.match(doc.querySelector("#go-allowance-notice")?.textContent ?? "", /Dashboard paused/)
    const range = doc.querySelector<HTMLSelectElement>("#chart-range")!
    range.value = "24h"
    page.fire(range, "change")
    await new Promise((resolve) => setTimeout(resolve, 30))
    assert.equal(usageCalls, 1)
    assert.match(doc.querySelector("#go-allowance-chart")?.textContent ?? "", /Refresh paused/)
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "—")
    doc.querySelector<HTMLButtonElement>("#pause-button")!.click()
    await waitFor(() => usageCalls >= 2, "resume did not re-read usage history")
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "resumed history did not load")
    assert.notEqual(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "—")
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("go allowance history renders empty and unconfigured states without invented data", async () => {
  const emptyPage = openPage()
  emptyPage.setFetch(overviewFetch((url) => usageHistoryResponse(url, () => ({ accounts: [] }))))
  const emptyDashboard = startDashboard(emptyPage.document, { autoStart: false })
  try {
    await emptyDashboard.refresh()
    await waitForText(emptyPage.document.querySelector("#go-allowance-status"), /No history/, "empty history state")
    assert.equal(emptyPage.document.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "—")
    assert.match(emptyPage.document.querySelector("#go-allowance-coverage")?.textContent ?? "", /No recorded observations in this range/)
    assert.match(emptyPage.document.querySelector("#go-allowance-chart")?.textContent ?? "", /No recorded Go allowance history in this range/)
    assert.match(emptyPage.document.querySelector("[data-go-allowance-footer-state]")?.textContent ?? "", /No recorded observation/)
  } finally {
    emptyDashboard.destroy()
    await emptyPage.close()
  }

  const unconfiguredPage = openPage()
  unconfiguredPage.setFetch(overviewFetch((url) => usageHistoryResponse(url, () => ({ state: "not_configured", accounts: [] }))))
  const unconfiguredDashboard = startDashboard(unconfiguredPage.document, { autoStart: false })
  try {
    await unconfiguredDashboard.refresh()
    await waitForText(unconfiguredPage.document.querySelector("#go-allowance-status"), /Not configured/, "unconfigured state")
    assert.equal(unconfiguredPage.document.querySelector<HTMLElement>("#go-allowance-accounts")?.hidden, true)
    assert.match(unconfiguredPage.document.querySelector("#go-allowance-chart")?.textContent ?? "", /OpenCode Go is not configured for this dashboard/)
    assert.match(unconfiguredPage.document.querySelector("#go-allowance-chart")?.textContent ?? "", /Configure a Go account in OpenCode and open System health/)
  } finally {
    unconfiguredDashboard.destroy()
    await unconfiguredPage.close()
  }
})

test("go allowance history reports unavailable, storage, and in-memory states", async () => {
  const errorPage = openPage()
  errorPage.setFetch(overviewFetch(() => json({ error: "supervisor_unavailable" }, 503)))
  const errorDashboard = startDashboard(errorPage.document, { autoStart: false })
  try {
    await errorDashboard.refresh()
    await waitForText(errorPage.document.querySelector("#go-allowance-status"), /Unavailable/, "unavailable state")
    assert.match(errorPage.document.querySelector("#go-allowance-coverage")?.textContent ?? "", /Usage history is unavailable/)
    assert.match(errorPage.document.querySelector("#go-allowance-chart")?.textContent ?? "", /local supervisor is unavailable/)
    assert.match(errorPage.document.querySelector("#go-allowance-chart")?.textContent ?? "", /System health/)
  } finally {
    errorDashboard.destroy()
    await errorPage.close()
  }

  const storagePage = openPage()
  storagePage.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    storageError: true,
    accounts: [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })],
  }))))
  const storageDashboard = startDashboard(storagePage.document, { autoStart: false })
  try {
    await storageDashboard.refresh()
    await waitForText(storagePage.document.querySelector("#go-allowance-status"), /Storage error/, "storage error state")
    assert.match(storagePage.document.querySelector("#go-allowance-notice")?.textContent ?? "", /New observations may not be saved/)
    assert.equal(storagePage.document.querySelector("#go-allowance-notice")?.classList.contains("warning"), true)
  } finally {
    storageDashboard.destroy()
    await storagePage.close()
  }

  const memoryPage = openPage()
  memoryPage.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    persistent: false,
    accounts: [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })],
  }))))
  const memoryDashboard = startDashboard(memoryPage.document, { autoStart: false })
  try {
    await memoryDashboard.refresh()
    await waitForText(memoryPage.document.querySelector("#go-allowance-status"), /In memory/, "in-memory state")
    assert.match(memoryPage.document.querySelector("#go-allowance-notice")?.textContent ?? "", /History is in memory only and is lost when the supervisor restarts/)
  } finally {
    memoryDashboard.destroy()
    await memoryPage.close()
  }
})

test("a timed-out usage-history request reports the timeout message", async () => {
  const page = openPage()
  page.setFetch((url) => {
    if (url.startsWith("/api/dashboard?")) return json(makeSnapshot(now))
    if (url.startsWith("/api/system/history?")) return systemHistoryResponse(url)
    if (url.startsWith("/api/system/usage-history?")) throw { name: "TimeoutError", message: "The operation timed out." }
    throw new Error(`Unexpected URL ${url}`)
  })
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Unavailable/, "timed-out state")
    assert.match(doc.querySelector("#go-allowance-chart")?.textContent ?? "", /Usage history took too long to respond/)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("a failed manual refresh keeps the last history and says it may be out of date", async () => {
  const page = openPage()
  let fail = false
  page.setFetch(overviewFetch((url) => fail
    ? json({ error: "supervisor_unavailable" }, 503)
    : usageHistoryResponse(url, (range) => ({
        accounts: [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })],
      }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "3%")
    fail = true
    doc.querySelector<HTMLButtonElement>("#refresh-button")!.click()
    await waitForText(doc.querySelector("#go-allowance-status"), /Refresh failed/, "refresh failure state")
    assert.equal(doc.querySelector('[data-go-allowance-total="rolling"]')?.textContent, "3%")
    assert.match(doc.querySelector("#go-allowance-notice")?.textContent ?? "", /Showing the last history loaded at/)
    assert.ok(doc.querySelector("#go-allowance-chart svg"))
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("notice links keep their node and focus across a no-op repaint", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    trackingSince: range.start,
    accounts: [{
      label: "Build key",
      active: true,
      buckets: Array.from({ length: range.count }, (_, index) => index < 2
        ? observedBucket(range.bucketSeconds, { levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 }, consumedPercentX100: { rolling: 100, weekly: 10, monthly: 1 } })
        : { samples: 0 }),
    }],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /No recent fetch/, "stale history did not load")
    const notice = doc.querySelector<HTMLElement>("#go-allowance-notice")!
    const link = notice.querySelector<HTMLAnchorElement>("a")!
    assert.ok(link)
    link.focus()
    assert.equal(doc.activeElement, link)
    const markup = notice.innerHTML
    dashboard.render()
    assert.equal(doc.querySelector("#go-allowance-notice a"), link)
    assert.equal(doc.activeElement, link)
    assert.equal(notice.innerHTML, markup)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("quoted account labels do not re-render the notice on no-op paints", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: [accountSeed(range, "Saved key's", false, { rolling: 300, weekly: 20, monthly: 5 })],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Saved key/, "saved-key state did not load")
    const notice = doc.querySelector<HTMLElement>("#go-allowance-notice")!
    const message = notice.firstElementChild
    assert.ok(message)
    assert.match(notice.textContent ?? "", /Saved key's/)
    dashboard.render()
    assert.equal(notice.firstElementChild, message)
    assert.match(notice.textContent ?? "", /Saved key's/)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("unrecorded buckets are skipped by pointer and keyboard inspection", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    trackingSince: range.start,
    accounts: [{
      label: "Build key",
      active: true,
      buckets: Array.from({ length: range.count }, (_, index) => index === 1 || index === 3
        ? observedBucket(range.bucketSeconds, { levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 }, consumedPercentX100: { rolling: 100, weekly: 10, monthly: 1 } })
        : { samples: 0 }),
    }],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /No recent fetch/, "gap history did not load")
    const chart = doc.querySelector<HTMLElement>("#go-allowance-chart")!
    assert.equal(chart.querySelectorAll(".go-allowance-band").length, 0)
    assert.doesNotMatch(doc.querySelector("#go-allowance-legend")?.textContent ?? "", /Unobserved/)
    chart.focus()
    const tooltip = doc.querySelector<HTMLElement>("#go-allowance-tooltip")!
    assert.equal(tooltip.hidden, false)
    assert.match(tooltip.textContent ?? "", /used/)
    keydown(page, chart, "ArrowRight")
    assert.match(tooltip.textContent ?? "", /used/)
    assert.doesNotMatch(tooltip.textContent ?? "", /Gap|No observation/)
    const lastObserved = tooltip.textContent
    keydown(page, chart, "ArrowRight")
    assert.equal(tooltip.textContent, lastObserved)
    keydown(page, chart, "Home")
    assert.match(tooltip.textContent ?? "", /used/)
    keydown(page, chart, "End")
    assert.equal(tooltip.textContent, lastObserved)
    keydown(page, chart, "Escape")
    assert.equal(tooltip.hidden, true)
    chart.dispatchEvent(new page.window.MouseEvent("pointermove", { clientX: 290, clientY: 118, bubbles: true }) as unknown as Event)
    assert.equal(tooltip.hidden, true)
    const dot = chart.querySelector<SVGCircleElement>(".go-allowance-dot.rolling")!
    chart.dispatchEvent(new page.window.MouseEvent("pointermove", {
      clientX: Number(dot.getAttribute("cx")),
      clientY: Number(dot.getAttribute("cy")),
      bubbles: true,
    }) as unknown as Event)
    assert.equal(tooltip.hidden, false)
    assert.doesNotMatch(tooltip.textContent ?? "", /Gap|No observation/)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("level view joins observed points across gaps and only dots are pointer-inspectable", async () => {
  const page = openPage()
  const start = Date.parse("2026-10-27T12:00:00Z")
  const end = start + 6 * 3_600_000
  const bucketSeconds = 600
  const count = (end - start) / (bucketSeconds * 1_000)
  const history = makeUsageHistory({
    start,
    end,
    bucketSeconds,
    sampleSeconds: 300,
    trackingSince: start,
    accounts: [{
      label: "Build key",
      active: true,
      buckets: Array.from({ length: count }, (_, index) => index === 1 || index === 4
        ? observedBucket(bucketSeconds, { levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 }, consumedPercentX100: { rolling: 100, weekly: 10, monthly: 1 } })
        : { samples: 0 }),
    }],
  })
  page.setFetch(() => json(history))
  const root = page.document.querySelector<HTMLElement>("#overview-go-allowance")!
  const feature = mountGoAllowanceHistory(root)
  const range: TrafficRange = { start, end, bucketMs: bucketSeconds * 1_000, preset: "last", label: "Last 6 hours" }
  const doc = page.document
  try {
    feature.render(makeSnapshot(now), range, false)
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded|No recent fetch/, "gap history did not load")
    doc.querySelector<HTMLButtonElement>('[data-go-allowance-view="level"]')!.click()
    const chart = doc.querySelector<HTMLElement>("#go-allowance-chart")!
    const solid = chart.querySelector<SVGPathElement>(".go-allowance-series.rolling")!
    const commands = solid.getAttribute("d") ?? ""
    assert.equal((commands.match(/M/g) ?? []).length, 1)
    assert.match(commands, /M[\d.]+,[\d.]+L[\d.]+,[\d.]+/)
    assert.equal(chart.querySelectorAll(".go-allowance-series.gap-connector").length, 0)
    assert.equal(chart.querySelectorAll(".go-allowance-band").length, 0)
    assert.equal(chart.querySelectorAll(".go-allowance-dot").length, 6)
    assert.doesNotMatch(doc.querySelector("#go-allowance-legend")?.textContent ?? "", /Unobserved/)
    assert.match(doc.querySelector("[data-go-allowance-chart-note]")?.textContent ?? "", /Lines join recorded levels/)
    const tooltip = doc.querySelector<HTMLElement>("#go-allowance-tooltip")!
    chart.dispatchEvent(new page.window.MouseEvent("pointermove", { clientX: 110, clientY: 118, bubbles: true }) as unknown as Event)
    assert.equal(tooltip.hidden, true)
    chart.dispatchEvent(new page.window.MouseEvent("pointermove", { clientX: 142, clientY: 118, bubbles: true }) as unknown as Event)
    assert.equal(tooltip.hidden, false)
    assert.match(tooltip.textContent ?? "", /used/)
  } finally {
    feature.destroy()
    await page.close()
  }
})

test("cumulative lines join observed buckets across unrecorded buckets", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    trackingSince: range.start,
    accounts: [{
      label: "Build key",
      active: true,
      buckets: Array.from({ length: range.count }, (_, index) => index === 1 || index === 3
        ? observedBucket(range.bucketSeconds, { levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 }, consumedPercentX100: { rolling: 100, weekly: 10, monthly: 1 } })
        : { samples: 0 }),
    }],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /No recent fetch|Recorded/, "gap history did not load")
    const chart = doc.querySelector<HTMLElement>("#go-allowance-chart")!
    const rolling = chart.querySelector<SVGPathElement>(".go-allowance-series.rolling")!
    const commands = rolling.getAttribute("d") ?? ""
    assert.equal((commands.match(/M/g) ?? []).length, 1)
    assert.equal((commands.match(/L/g) ?? []).length, 3)
    assert.equal(chart.querySelectorAll(".go-allowance-series.gap-connector").length, 0)
    assert.equal(chart.querySelectorAll(".go-allowance-band").length, 0)
    assert.equal(chart.querySelectorAll(".go-allowance-dot.rolling").length, 2)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("partial last-bucket coverage uses the actual bucket duration", async () => {
  const page = openPage()
  const start = Date.parse("2026-10-27T12:00:00Z")
  const end = Date.parse("2026-10-28T12:15:00Z")
  const bucketSeconds = 3_600
  const count = Math.ceil((end - start) / (bucketSeconds * 1_000))
  const lastSeconds = (end - (start + (count - 1) * bucketSeconds * 1_000)) / 1_000
  const history = makeUsageHistory({
    start,
    end,
    bucketSeconds,
    sampleSeconds: 300,
    accounts: [{
      label: "Build key",
      active: true,
      buckets: Array.from({ length: count }, (_, index) => observedBucket(bucketSeconds, index === count - 1
        ? { seconds: lastSeconds, samples: Math.max(1, Math.ceil(lastSeconds / 300)), levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 } }
        : { levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 } })),
    }],
  })
  page.setFetch(() => json(history))
  const root = page.document.querySelector<HTMLElement>("#overview-go-allowance")!
  const feature = mountGoAllowanceHistory(root)
  const range: TrafficRange = { start, end, bucketMs: bucketSeconds * 1_000, preset: "last", label: "Last 24 hours" }
  try {
    feature.render(makeSnapshot(now), range, false)
    await waitForText(page.document.querySelector("#go-allowance-status"), /Recorded|No recent fetch/, "partial history did not load")
    const chart = page.document.querySelector<HTMLElement>("#go-allowance-chart")!
    chart.focus()
    keydown(page, chart, "End")
    const tooltip = page.document.querySelector<HTMLElement>("#go-allowance-tooltip")!
    assert.match(tooltip.textContent ?? "", new RegExp(`Coverage: ${Math.round(lastSeconds)} of ${Math.round(lastSeconds)} s`))
  } finally {
    feature.destroy()
    await page.close()
  }
})

test("pointer taps pin the tooltip until Escape dismisses it", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const chart = doc.querySelector<HTMLElement>("#go-allowance-chart")!
    const dot = chart.querySelector<SVGCircleElement>(".go-allowance-dot.rolling")!
    chart.dispatchEvent(new page.window.MouseEvent("pointerdown", {
      clientX: Number(dot.getAttribute("cx")),
      clientY: Number(dot.getAttribute("cy")),
      bubbles: true,
    }) as unknown as Event)
    const tooltip = doc.querySelector<HTMLElement>("#go-allowance-tooltip")!
    assert.equal(tooltip.hidden, false)
    chart.dispatchEvent(new page.window.MouseEvent("pointerleave", { bubbles: true }) as unknown as Event)
    assert.equal(tooltip.hidden, false)
    keydown(page, chart, "Escape")
    assert.equal(tooltip.hidden, true)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("a pinned tooltip survives a no-op panel repaint", async () => {
  const page = openPage()
  page.setFetch(overviewFetch((url) => usageHistoryResponse(url, (range) => ({
    accounts: [accountSeed(range, "Build key", true, { rolling: 300, weekly: 20, monthly: 5 })],
  }))))
  const dashboard = startDashboard(page.document, { autoStart: false })
  const doc = page.document
  try {
    await dashboard.refresh()
    await waitForText(doc.querySelector("#go-allowance-status"), /Recorded/, "usage history did not load")
    const chart = doc.querySelector<HTMLElement>("#go-allowance-chart")!
    const dot = chart.querySelector<SVGCircleElement>(".go-allowance-dot.rolling")!
    chart.dispatchEvent(new page.window.MouseEvent("pointerdown", {
      clientX: Number(dot.getAttribute("cx")),
      clientY: Number(dot.getAttribute("cy")),
      bubbles: true,
    }) as unknown as Event)
    const tooltip = doc.querySelector<HTMLElement>("#go-allowance-tooltip")!
    assert.equal(tooltip.hidden, false)
    const text = tooltip.textContent
    dashboard.render()
    assert.equal(tooltip.hidden, false)
    assert.equal(tooltip.textContent, text)
  } finally {
    dashboard.destroy()
    await page.close()
  }
})

test("a partial final observation ends before the bucket boundary", async () => {
  const page = openPage()
  const start = Date.parse("2026-10-27T12:00:00Z")
  const end = Date.parse("2026-10-28T13:00:00Z")
  const bucketSeconds = 3_600
  const count = 25
  const history = makeUsageHistory({
    start,
    end,
    bucketSeconds,
    sampleSeconds: 300,
    accounts: [{
      label: "Build key",
      active: true,
      buckets: Array.from({ length: count }, (_, index) => observedBucket(bucketSeconds, index === count - 1
        ? { seconds: 1_800, samples: 6, levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 } }
        : { levelPercentX100: { rolling: 5_000, weekly: 2_000, monthly: 1_000 } })),
    }],
  })
  page.setFetch(() => json(history))
  const root = page.document.querySelector<HTMLElement>("#overview-go-allowance")!
  const feature = mountGoAllowanceHistory(root)
  const range: TrafficRange = { start, end, bucketMs: bucketSeconds * 1_000, preset: "last", label: "Last 25 hours" }
  try {
    feature.render(makeSnapshot(now), range, false)
    await waitForText(page.document.querySelector("#go-allowance-status"), /No recent fetch/, "partial final history did not load")
    const chart = page.document.querySelector<HTMLElement>("#go-allowance-chart")!
    const svg = chart.querySelector("svg")!
    const width = Number(svg.getAttribute("viewBox")?.split(" ")[2])
    const left = width < 520 ? 46 : 56
    const right = width - 14
    const expected = left + ((count - 1) * bucketSeconds + 1_800) / ((end - start) / 1_000) * (right - left)
    const dots = chart.querySelectorAll<SVGCircleElement>(".go-allowance-dot.rolling")
    const dot = dots[dots.length - 1]!
    assert.ok(Math.abs(Number(dot.getAttribute("cx")) - expected) < 1)
  } finally {
    feature.destroy()
    await page.close()
  }
})
