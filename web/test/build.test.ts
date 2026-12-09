import test from "node:test"
import assert from "node:assert/strict"
import { buildParts, parseBuildInfo, shortCommit } from "../src/lib/build.js"

const commit = "a2a24c2a33d7a0a1b6e726303c25e9b50af90af3"

test("build metadata shows the semantic version, short commit and commit date", () => {
  const info = parseBuildInfo({ version: "0.3.0", commit, commit_time: "2026-12-08T22:25:12Z", modified: false })
  assert.deepEqual(info, { version: "0.3.0", commit, commit_time: "2026-12-08T22:25:12Z", modified: false })
  assert.equal(shortCommit(commit), "a2a24c2")
  assert.deepEqual(buildParts(info), {
    version: "v0.3.0",
    meta: "a2a24c2 · 2026-12-08",
    details: `DeltaRelay v0.3.0 · commit ${commit} · committed 2026-12-08T22:25:12Z`,
  })
})

test("modified builds are marked and an existing v prefix is not doubled", () => {
  const info = parseBuildInfo({ version: "v1.2.3", commit, commit_time: "2026-12-08T22:25:12Z", modified: true })
  assert.deepEqual(buildParts(info), {
    version: "v1.2.3",
    meta: "a2a24c2+ · 2026-12-08",
    details: `DeltaRelay v1.2.3 · commit ${commit} · committed 2026-12-08T22:25:12Z · working tree modified at build time`,
  })
})

test("partial and unavailable build metadata degrade safely", () => {
  assert.deepEqual(buildParts(parseBuildInfo({ version: "0.3.0" })), {
    version: "v0.3.0",
    meta: "",
    details: "DeltaRelay v0.3.0",
  })
  assert.equal(buildParts(null), null)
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
