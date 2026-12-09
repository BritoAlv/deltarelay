import test from "node:test"
import assert from "node:assert/strict"
import { buildDetails, formatBuild, parseBuildInfo, shortCommit } from "../src/lib/build.js"

const commit = "a2a24c2a33d7a0a1b6e726303c25e9b50af90af3"

test("build metadata shows the semantic version, short commit and commit date", () => {
  const info = parseBuildInfo({ version: "0.3.0", commit, commit_time: "2026-12-08T22:25:12Z", modified: false })
  assert.deepEqual(info, { version: "0.3.0", commit, commit_time: "2026-12-08T22:25:12Z", modified: false })
  assert.equal(shortCommit(commit), "a2a24c2")
  assert.equal(formatBuild(info), "DeltaRelay v0.3.0 · a2a24c2 · 2026-12-08")
  assert.match(buildDetails(info), /commit a2a24c2a33d7a0a1b6e726303c25e9b50af90af3/)
  assert.match(buildDetails(info), /committed 2026-12-08T22:25:12Z/)
})

test("modified builds are marked and an existing v prefix is not doubled", () => {
  const info = parseBuildInfo({ version: "v1.2.3", commit, commit_time: "2026-12-08T22:25:12Z", modified: true })
  assert.equal(formatBuild(info), "DeltaRelay v1.2.3 · a2a24c2+ · 2026-12-08")
  assert.match(buildDetails(info), /working tree modified at build time/)
})

test("partial and unavailable build metadata degrade safely", () => {
  assert.equal(formatBuild(parseBuildInfo({ version: "0.3.0" })), "DeltaRelay v0.3.0")
  assert.equal(formatBuild(null), "DeltaRelay")
  assert.equal(buildDetails(null), "DeltaRelay version unavailable")
})

test("invalid build metadata is rejected", () => {
  for (const value of [
    null,
    [],
    {},
    { version: "" },
    { version: "0.3" },
    { version: "0.3.0", commit: "not-a-commit" },
    { version: "0.3.0", commit: "abc" },
    { version: "0.3.0", commit_time: "2026-12-08" },
    { version: "0.3.0", modified: "yes" },
  ]) {
    assert.equal(parseBuildInfo(value), null, JSON.stringify(value))
  }
})
