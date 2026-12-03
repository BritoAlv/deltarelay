import test from "node:test"
import assert from "node:assert/strict"
import { iconDefinition, iconMarkup, type IconName } from "../src/lib/icons.js"
import { mapNodes } from "../src/lib/topology-layout.js"
import { startSystemStatus } from "../src/scripts/system.js"
import { readContract } from "./contracts.js"
import { isSystemStatus } from "../src/lib/system.js"
import { json, openPage } from "./browser.js"

test("every architecture component has a real SVG and branded components use identity marks", () => {
  for (const node of mapNodes) {
    assert.match(iconMarkup(node.icon), /^<svg /)
    assert.ok(iconDefinition(node.icon).body)
  }
  for (const [id, icon] of [["vscode", "vscode"], ["desktop", "opencode"], ["openchamber", "openchamber"], ["opencode", "opencode"]]) {
    assert.equal(mapNodes.find((node) => node.id === id)?.icon, icon)
  }
  for (const name of ["vscode", "openai", "opencode", "openchamber"] as const) {
    assert.equal(iconDefinition(name).brand, true)
    assert.match(iconMarkup(name), /stroke="none"/)
  }
  assert.throws(() => iconMarkup("misspelled" as IconName), /Unknown dashboard icon/)
})

test("SVG icons retain intrinsic geometry and decorative accessibility attributes", () => {
  assert.match(iconMarkup("opencode", 18), /viewBox="0 0 240 300"/)
  assert.match(iconMarkup("openchamber", 18), /viewBox="0 0 32 32"/)
  assert.match(iconMarkup("play", 17), /width="17" height="17"/)
  assert.match(iconMarkup("chevron"), /aria-hidden="true" focusable="false"/)
  assert.throws(() => iconMarkup("play", NaN), /Invalid icon size/)
})

test("OpenChamber uses the official favicon geometry without a runtime asset reference", () => {
  const mark = iconDefinition("openchamber")
  assert.equal(mark.viewBox, "0 0 32 32")
  assert.equal(mark.brand, true)
  assert.match(mark.body, /stroke="currentColor"/)
  assert.match(mark.body, /fill="currentColor"/)
  assert.doesNotMatch(mark.body, /<style|:root|#111111|#f5f5f5|<svg/)
})

test("dashboard icon controls use SVG instead of text glyphs on all routes", async () => {
  for (const route of ["index", "sessions", "measurement", "controls", "system"] as const) {
    const page = openPage(route)
    try {
      for (const selector of [".brand-symbol", ".topbar-brand"]) {
        const logo = page.document.querySelector(selector)!
        const svg = logo.querySelector("svg")!
        assert.ok(svg, `${route}: original DeltaRelay identity as SVG`)
        assert.equal(svg.getAttribute("viewBox"), "0 0 2048 2048")
        assert.equal(svg.querySelector("path")?.getAttribute("d"), iconDefinition("deltarelay").body.match(/d="([^"]+)"/)?.[1])
        assert.equal(svg.getAttribute("stroke"), "none")
        assert.equal(svg.querySelector("text"), null)
        assert.equal(logo.getAttribute("aria-hidden"), "true")
      }
      for (const selector of [".page-footer a", ".icon-button", ".mobile-tab"]) {
        for (const element of page.document.querySelectorAll(selector)) assert.ok(element.querySelector("svg"), `${route}: ${selector}`)
      }
      if (route === "controls") {
        for (const selector of ["#map-zoom-in", "#map-zoom-out", ".component-name", "#node-inspector-close"]) {
          for (const element of page.document.querySelectorAll(selector)) assert.ok(element.querySelector("svg"), selector)
        }
      }
    } finally { await page.close() }
  }
})

test("controls use the same computer icon before and after provider status loads", async () => {
  const page = openPage("controls")
  let app: ReturnType<typeof startSystemStatus> | undefined
  try {
    const system = readContract("system-v2.json")
    assert.ok(isSystemStatus(system))
    page.setFetch(() => json(system))
    app = startSystemStatus(page.document, { autoStart: false })
    const cardIcon = page.document.querySelector<HTMLElement>('[data-component-id="remote"] .component-icon')!
    const mapIcon = page.document.querySelector<HTMLElement>("#map-remote-host [data-remote-host-icon]")!
    const cardMarkup = cardIcon.innerHTML
    const mapMarkup = mapIcon.innerHTML
    assert.equal(cardIcon.querySelectorAll("svg rect").length, 2)
    assert.equal(mapIcon.querySelectorAll("svg rect").length, 2)
    for (const remote of [
      { id: "custom", label: "My computer" },
      { id: "ssh", label: "Linux VPS" },
    ]) {
      Object.assign(system.remote, remote)
      await app.refresh()
      assert.notEqual(page.document.getElementById("control-connection")!.textContent, "Checking…")
      assert.equal(page.document.getElementById("architecture-data-state")!.textContent, "Live supervisor data")
      assert.equal(cardIcon.innerHTML, cardMarkup)
      assert.equal(mapIcon.innerHTML, mapMarkup)
    }
  } finally { app?.destroy(); await page.close() }
})
