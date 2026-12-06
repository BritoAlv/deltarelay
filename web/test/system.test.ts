import test from "node:test"
import assert from "node:assert/strict"
import { connectionState, countdown, desktopLaunchState, isSystemStatus, fetchSystem, recoveryStatus, sendControl, shutdownInProgress, shutdownStatus, supportsRemote, type SystemStatus } from "../src/lib/system.js"
import { brandStatus } from "../src/scripts/features/brand-status.js"

const status: SystemStatus = {
  version: 2, managed: true, collected_at: "2026-10-28T12:00:00Z", csrf_token: "a".repeat(64),
  settings: { auto_reconnect: true, auto_wake: false }, relay_state: "unreachable", internet_state: "connected", internet_checked_at: null,
  remote: { id: "example", label: "Example host", host_state: "stopped", capabilities: ["host.wake", "host.stop"] },
  recovery: { busy: false, attempts: 0, phase: "monitoring", last_error: "", next_retry_at: null, last_connected_at: null },
  components: [{ id: "gateway", label: "Gateway", state: "stopped", can_start: true, can_restart: true }],
  auth: { state: "valid", stale: false, expires_at: "2026-10-28T13:00:00Z" },
}

test("brand status reflects verified connection, recovery, shutdown, and unavailable observations", () => {
  assert.equal(brandStatus(null, false), "unknown")
  assert.equal(brandStatus({ ...status, relay_state: "connected" }, true), "unknown")
  assert.equal(brandStatus({ ...status, error: "supervisor_unavailable" }, false), "unknown")
  assert.equal(brandStatus({ ...status, relay_state: "connected" }, false), "connected")
  assert.equal(brandStatus({ ...status, recovery: { ...status.recovery, busy: true } }, false), "recovering")
  assert.equal(brandStatus({ ...status, recovery: { ...status.recovery, next_retry_at: "2026-10-28T12:01:00Z" } }, false), "recovering")
  assert.equal(brandStatus(status, false), "stopped")
  assert.equal(brandStatus({ ...status, remote: { ...status.remote, host_state: "running" }, recovery: { ...status.recovery, last_error: "system_stopped" } }, false), "stopped")
  assert.equal(brandStatus({ ...status, remote: { ...status.remote, host_state: "running" } }, false), "disconnected")
})

test("a connected relay is not reported as a connected system when a local dependency is unready", () => {
  const connected = { ...status, relay_state: "connected" as const }
  assert.equal(connectionState(connected), "connected")
  assert.equal(connectionState({ ...connected, system_connected: false }), "not_ready")
  assert.equal(connectionState({ ...connected, system_connected: true }), "connected")
  assert.equal(connectionState({ ...status, system_connected: true }), "connected")
  assert.match(recoveryStatus({ ...connected, system_connected: false, topology: {
    version: 1, nodes: [], edges: [], intent: { system: "running", remote: "running" }, network: { generation: 0, changed_at: null },
    shutdown_blockers: [], run: null,
  } }), /Relay reachable\. A local dependency is not ready\. See System controls for details/)
  const reachableHost = { ...connected, remote: { ...connected.remote, host_state: "running" as const } }
  assert.equal(brandStatus({ ...reachableHost, system_connected: false }, false), "disconnected")
  assert.equal(brandStatus({ ...connected, system_connected: true }, false), "connected")
  assert.equal(brandStatus({ ...status, system_connected: true }, false), "connected")
})

test("countdown is absolute, clamps expired tokens, and handles long lifetimes", () => {
  const now = Date.parse("2026-10-28T12:00:00Z")
  assert.equal(countdown("2026-10-28T13:01:00Z", now), "1h 1m")
  assert.equal(countdown("2026-10-30T13:01:00Z", now), "2d 1h 1m")
  assert.equal(countdown("2026-10-28T12:01:02Z", now), "1m 2s")
  assert.equal(countdown("2026-10-28T12:00:00Z", now), "Expired · awaiting refresh")
  assert.equal(countdown("2026-10-27T12:00:00Z", now), "Expired · awaiting refresh")
  assert.equal(countdown("invalid", now), "Unknown")
})

test("control snapshots validate schemas, components, timestamps, and ephemeral nonces", () => {
  assert.equal(isSystemStatus(status), true)
  assert.equal(isSystemStatus({ ...status, managed: false, components: [] }), true)
  for (const change of [{ version: 3 }, { csrf_token: "" }, { internet_state: 1 }, { internet_checked_at: "bad" }, { auth: { state: "valid", stale: false, expires_at: "bad" } }, { settings: { auto_reconnect: "true", auto_wake: false } }, { components: [{ ...status.components[0], id: "arbitrary-command" }] }, { recovery: { ...status.recovery, attempts: NaN } }]) {
    assert.equal(isSystemStatus({ ...status, ...change }), false)
  }
})

test("control snapshots validate Go allowance meters", () => {
  const go = {
    rolling: { percent: 8, limited: false, resets_at: "2026-10-28T13:00:00Z" },
    weekly: { percent: 22, limited: false, resets_at: "2026-10-30T13:00:00Z" },
    monthly: { percent: 11, limited: false, resets_at: "2026-11-28T13:00:00Z" },
    checked_at: "2026-10-28T12:00:00Z",
    stale: false,
  }
  assert.equal(isSystemStatus({ ...status, go }), true)
  for (const change of [
    { go: { ...go, rolling: { ...go.rolling, percent: -1 } } },
    { go: { ...go, weekly: { ...go.weekly, percent: 101 } } },
    { go: { ...go, monthly: { ...go.monthly, limited: "no" } } },
    { go: { ...go, rolling: { ...go.rolling, resets_at: "bad" } } },
    { go: { ...go, checked_at: "bad" } },
    { go: { ...go, stale: 1 } },
    { go: { ...go, weekly: undefined } },
  ]) {
    assert.equal(isSystemStatus({ ...status, ...change }), false)
  }
})

test("control snapshots validate per-key Go usage and isolated failures", () => {
  const allowance = {
    rolling: { percent: 8, limited: false, resets_at: "2026-10-28T13:00:00Z" },
    weekly: { percent: 22, limited: false, resets_at: "2026-10-30T13:00:00Z" },
    monthly: { percent: 11, limited: false, resets_at: "2026-11-28T13:00:00Z" },
    checked_at: "2026-10-28T12:00:00Z",
    stale: false,
  }
  const account = { label: "Personal", active: true, state: "ready", allowance }
  const validate = (go_accounts: unknown) => isSystemStatus({ ...status, go_accounts })
  assert.equal(validate([]), true)
  assert.equal(validate([account, { ...account, label: "Saved account", active: false }]), true)
  assert.equal(validate([{ ...account, id: "a".repeat(32) }]), true)
  assert.equal(validate([{ id: "b".repeat(32), label: "Live key", active: true, state: "unavailable" }]), true)
  for (const state of ["unavailable", "invalid_key", "forbidden"]) {
    assert.equal(validate([{ label: "Saved", active: false, state }]), true)
  }
  assert.equal(validate([{ ...account, state: "unavailable", allowance: { ...allowance, stale: true } }]), true)
  for (const invalid of [
    null, {}, [null],
    [{ ...account, id: "cred_private" }],
    [{ ...account, id: null }],
    [{ ...account, label: "" }],
    [{ ...account, label: "x".repeat(81) }],
    [{ ...account, label: "private\nlabel" }],
    [{ ...account, active: 1 }],
    [{ ...account, state: "unknown" }],
    [{ ...account, allowance: undefined }],
    [{ ...account, allowance: { ...allowance, rolling: { ...allowance.rolling, percent: 101 } } }],
    [{ ...account, state: "unavailable" }],
    [{ ...account, state: "forbidden" }],
  ]) assert.equal(validate(invalid), false)
})

test("gate is a bounded managed component and the inventory limit is eight", () => {
  const gate = { id: "gate", label: "Frontend health gate", state: "running", can_start: true, can_restart: true }
  assert.equal(isSystemStatus({ ...status, components: [...status.components, gate] }), true)
  const full = ["dashboard", "gate", "gateway", "tunnel", "relay", "opencode", "desktop", "openchamber"].map((id) => ({ id, label: id, state: "unmanaged", can_start: false, can_restart: false }))
  assert.equal(isSystemStatus({ ...status, components: full }), true)
  assert.equal(isSystemStatus({ ...status, components: [...full, gate] }), false)
  assert.equal(isSystemStatus({ ...status, components: [{ ...gate, id: "vscode" }] }), false)
  assert.equal(isSystemStatus({ ...status, components: [{ ...gate, id: "openchamber", label: "OpenChamber" }] }), true)
})

test("connection state only blames the internet when the separate check also failed", () => {
  const running = { ...status, remote: { ...status.remote, host_state: "running" as const } }
  assert.equal(connectionState({ ...running, relay_state: "connected", internet_state: "unreachable" }), "connected")
  assert.equal(connectionState({ ...running, relay_state: "unreachable", internet_state: "connected" }), "vps_unreachable")
  assert.equal(connectionState({ ...running, relay_state: "unreachable", internet_state: "unreachable" }), "no_internet")
  assert.equal(connectionState({ ...running, relay_state: "unreachable", internet_state: "unknown" }), "unknown")
  assert.equal(connectionState({ ...running, relay_state: "authentication_failed", internet_state: "connected" }), "unknown")
})

test("a stopped host is reported as stopped even with automatic reconnect enabled", () => {
  const stopped = { ...status, settings: { auto_reconnect: true, auto_wake: false } }
  assert.equal(connectionState(stopped), "remote_stopped")
  assert.match(recoveryStatus(stopped), /remote host is stopped.*automatic reconnect is on.*automatic wake is off/i)
  assert.equal(connectionState({ ...stopped, relay_state: "connected" }), "connected")
  assert.equal(connectionState({ ...stopped, remote: { ...stopped.remote, host_state: "running" } }), "vps_unreachable")
})

test("recovery status shows the actual failure instead of masking it as VPS unreachable", () => {
  const running = { ...status, remote: { ...status.remote, host_state: "running" as const } }
  const failed = { ...running, recovery: { ...running.recovery, last_error: "relay_ssh_timeout" } }
  assert.match(recoveryStatus(failed), /SSH.*timed out/)
  assert.match(recoveryStatus({ ...failed, recovery: { ...failed.recovery, last_error: "relay_recovery_failed" } }), /SSH\/relay recovery failed/)
  assert.match(recoveryStatus({ ...failed, recovery: { ...failed.recovery, last_error: "host_stopped" } }), /Wake it manually/)
  assert.match(recoveryStatus({ ...failed, recovery: { ...failed.recovery, last_error: "command_failed" } }), /service command failed/)
  assert.match(recoveryStatus({ ...failed, recovery: { ...failed.recovery, busy: true, phase: "recovering_remote_relay" } }), /In progress: recovering remote relay/)
  assert.match(recoveryStatus({ ...failed, error: "supervisor_unavailable" }), /local supervisor is unavailable/)
  assert.match(recoveryStatus({ ...failed, internet_state: "unreachable" }), /no internet connection/)
  assert.match(recoveryStatus({ ...running, recovery: { ...running.recovery, last_error: "unreachable" } }), /Internet works, but/)
  assert.match(recoveryStatus({ ...running, relay_state: "connected" }), /Authenticated relay is reachable/)
  assert.doesNotMatch(recoveryStatus({ ...failed, recovery: { ...failed.recovery, last_error: "untrusted diagnostic" } }), /untrusted diagnostic/)
})

test("intentional remote shutdown is shown as stopped, not a VPS fault", () => {
  const stopped = { ...status, settings: { auto_reconnect: false, auto_wake: false } }
  assert.equal(connectionState(stopped), "remote_stopped")
  assert.equal(connectionState({ ...stopped, relay_state: "connected" }), "connected")
  assert.equal(connectionState({ ...stopped, relay_state: "identity_mismatch" }), "unknown")
  assert.match(recoveryStatus(stopped), /remote host is stopped.*reconnect and wake are off/)
  assert.match(recoveryStatus({ ...stopped, relay_state: "connected" }), /Authenticated relay is reachable/)
  assert.match(recoveryStatus({ ...stopped, internet_state: "unreachable" }), /remote host is stopped/)
  assert.match(recoveryStatus({ ...stopped, recovery: { ...stopped.recovery, busy: true, phase: "stop_remote" } }), /In progress: stop remote/)
  assert.match(recoveryStatus({ ...status, remote: { ...status.remote, host_state: "stopping" }, recovery: { ...status.recovery, last_error: "host_stop_timeout" } }), /shutdown was not confirmed.*reconnect and wake remain off/)
})

test("shutdown status distinguishes in-progress, confirmed, and unconfirmed compute billing", () => {
  const withIntent = (intent: { system: "running" | "stopped"; remote: "running" | "stopped" }, changes: Partial<SystemStatus> = {}): SystemStatus => ({
    ...status,
    ...changes,
    topology: {
      version: 1, nodes: [], edges: [], intent, shutdown_blockers: [],
      network: { generation: 0, changed_at: null },
      run: null,
    },
  })
  const stopped = withIntent({ system: "stopped", remote: "stopped" }, {
    settings: { auto_reconnect: false, auto_wake: false }, remote: { ...status.remote, host_state: "stopped" },
  })
  assert.match(recoveryStatus(stopped), /Remote shutdown confirmed by Example host/)
  assert.match(recoveryStatus(stopped), /Recovery and wake remain off|Automatic recovery and wake remain off/)
  assert.match(recoveryStatus(stopped), /Storage charges may continue/)
  const stopping = withIntent({ system: "stopped", remote: "stopped" }, {
    settings: { auto_reconnect: false, auto_wake: false }, remote: { ...status.remote, host_state: "stopping" },
    recovery: { ...status.recovery, busy: true, phase: "stopping_remote_host" },
  })
  assert.match(recoveryStatus(stopping), /Shutdown in progress/)
  assert.match(recoveryStatus(stopping), /Compute charges may continue until confirmation/)
  assert.equal(shutdownInProgress(stopping), true)
  const unconfirmed = withIntent({ system: "stopped", remote: "stopped" }, {
    settings: { auto_reconnect: false, auto_wake: false }, remote: { ...status.remote, host_state: "running" },
  })
  assert.match(recoveryStatus(unconfirmed), /unconfirmed — compute charges may continue/)
  assert.equal(shutdownInProgress(unconfirmed), false)
  assert.match(recoveryStatus({ ...stopped, remote: { ...stopped.remote, capabilities: [] } }), /power-off is unsupported.*billing may continue/)
  const remoteOnly = withIntent({ system: "running", remote: "stopped" }, {
    settings: { auto_reconnect: false, auto_wake: false }, remote: { ...status.remote, host_state: "stopped" },
  })
  assert.match(recoveryStatus(remoteOnly), /Remote shutdown confirmed/)
})

test("wake progress distinguishes a running host from a verified relay connection", () => {
  for (const [phase, detail] of [
    ["waking_remote_host", /connecting and verifying the relay comes next/],
    ["waiting_for_remote_host", /Relay connectivity is not confirmed/],
    ["connecting_tunnel", /running host alone is not a working connection/],
    ["verifying_connection", /even if remote SSH recovery timed out/],
  ] as const) {
    const progress = recoveryStatus({ ...status, recovery: { ...status.recovery, busy: true, phase } })
    assert.match(progress, /^In progress:/)
    assert.match(progress, detail)
    assert.doesNotMatch(progress, /Automatic recovery is off/)
  }
})

test("paused recovery is explicit even after the host resumes or a provider check fails", () => {
  const paused = { ...status, settings: { auto_reconnect: false, auto_wake: false }, remote: { ...status.remote, host_state: "running" as const } }
  assert.equal(connectionState(paused), "vps_unreachable")
  assert.match(recoveryStatus(paused), /Internet works.*Automatic recovery is off.*Start \/ recover system/)
  assert.match(recoveryStatus({ ...paused, recovery: { ...paused.recovery, last_error: "provider_timeout" } }), /plugin timed out.*Automatic recovery is off/)
  assert.match(recoveryStatus({ ...paused, relay_state: "protocol_mismatch", recovery: { ...paused.recovery, last_error: "protocol_mismatch" } }), /Deploy matching relay, gateway, OpenCode plugin, and dashboard/)
  assert.match(recoveryStatus({ ...paused, relay_state: "connected" }), /reachable.*Automatic recovery is off/)
  assert.doesNotMatch(recoveryStatus({ ...paused, relay_state: "connected" }), /monitored in the background/)
  assert.doesNotMatch(recoveryStatus(status), /Automatic recovery is off/)
})

test("remote stop sends an explicitly confirmed action through the protected control API", async (t) => {
  const mock = t.mock.method(globalThis, "fetch", async (input: string | URL | Request, options?: RequestInit) => {
    assert.equal(input, "/api/system/action")
    assert.equal(options?.method, "POST")
    assert.equal(options?.credentials, "same-origin")
    assert.deepEqual(options?.headers, { "Content-Type": "application/json", "X-DeltaRelay-Control": status.csrf_token })
    assert.deepEqual(JSON.parse(String(options?.body)), { component: "remote", action: "stop", confirmed: true })
    return Response.json({ accepted: true }, { status: 202 })
  })
  await sendControl("action", { component: "remote", action: "stop", confirmed: true }, status.csrf_token)
  assert.equal(mock.mock.callCount(), 1)
})

test("Desktop launch requires fresh managed status and a configured launcher, not a reachable VPS", () => {
  const configured = { ...status, components: [{ id: "desktop", label: "Isolated Desktop", state: "stopped", can_start: true, can_restart: true }] }
  assert.equal(desktopLaunchState(configured).disabled, false)
  assert.equal(desktopLaunchState({ ...configured, internet_state: "unreachable" }).disabled, false)
  for (const unavailable of [null, status, { ...configured, managed: false }, { ...configured, components: [{ ...configured.components[0]!, can_start: false }] }]) {
    assert.equal(desktopLaunchState(unavailable).disabled, true)
  }
  assert.equal(desktopLaunchState(configured, true).disabled, true)
  assert.equal(desktopLaunchState(configured, false, true).disabled, true)
  assert.equal(desktopLaunchState({ ...configured, recovery: { ...status.recovery, busy: true } }).disabled, true)
  assert.match(desktopLaunchState(status).detail, /private supervisor configuration/)
  assert.match(desktopLaunchState({ ...configured, managed: false, error: "supervisor_unavailable" }).detail, /supervisor is unavailable/)
})

test("Desktop launch prevents duplicate instances while starting or running", () => {
  for (const state of ["starting", "started", "running"]) {
    const configured = { ...status, components: [{ id: "desktop", label: "Isolated Desktop", state, can_start: true, can_restart: true }] }
    const launch = desktopLaunchState(configured)
    assert.equal(launch.disabled, true)
    assert.match(launch.detail, /already running|is starting/)
  }
})

test("Desktop launch uses the existing protected start action, never restart or remote recovery", async (t) => {
  const mock = t.mock.method(globalThis, "fetch", async (input: string | URL | Request, options?: RequestInit) => {
    assert.equal(input, "/api/system/action")
    assert.equal(options?.method, "POST")
    assert.equal(options?.credentials, "same-origin")
    assert.equal(options?.redirect, "error")
    assert.deepEqual(options?.headers, { "Content-Type": "application/json", "X-DeltaRelay-Control": status.csrf_token })
    assert.deepEqual(JSON.parse(String(options?.body)), { component: "desktop", action: "start" })
    return Response.json({ accepted: true }, { status: 202 })
  })
  await sendControl("action", { component: "desktop", action: "start" }, status.csrf_token)
  assert.equal(mock.mock.callCount(), 1)
})

test("control API uses same-origin POST with nonce, never credentials in URLs", async (t) => {
  const mock = t.mock.method(globalThis, "fetch", async (input: string | URL | Request, options?: RequestInit) => {
    if (input === "/api/system") return Response.json(status)
    assert.equal(input, "/api/system/action")
    assert.equal(options?.method, "POST")
    assert.equal(options?.credentials, "same-origin")
    assert.equal(options?.redirect, "error")
    assert.deepEqual(options?.headers, { "Content-Type": "application/json", "X-DeltaRelay-Control": status.csrf_token })
    assert.deepEqual(JSON.parse(String(options?.body)), { component: "tunnel", action: "start" })
    return Response.json({ accepted: true }, { status: 202 })
  })
  assert.equal((await fetchSystem(new AbortController().signal)).remote.host_state, "stopped")
  await sendControl("action", { component: "tunnel", action: "start" }, status.csrf_token)
  mock.mock.mockImplementation(async () => Response.json({ error: "host_stopped" }, { status: 409 }))
  await assert.rejects(sendControl("action", {}, status.csrf_token), /Wake it manually/)
  mock.mock.mockImplementation(async () => Response.json({ version: 999 }))
  await assert.rejects(fetchSystem(new AbortController().signal), /incompatible/)
})

test("remote capabilities are vendor-independent and only current snapshots are accepted", () => {
  assert.equal(supportsRemote(status, "host.wake"), true)
  assert.equal(supportsRemote(status, "relay.restart"), false)
  assert.equal(supportsRemote(null, "host.stop"), false)
  assert.equal(supportsRemote({ ...status, remote: { ...status.remote, capabilities: [] } }, "host.wake"), false)
  assert.equal(isSystemStatus({ ...status, version: 1 }), false)
  for (const remote of [null, { ...status.remote, id: "bad id" }, { ...status.remote, host_state: "Available" },
    { ...status.remote, label: "secret\nline" }, { ...status.remote, capabilities: ["execute"] },
    { ...status.remote, capabilities: ["host.wake", "host.wake"] }]) {
    assert.equal(isSystemStatus({ ...status, remote }), false)
  }
  assert.match(recoveryStatus({ ...status, settings: { auto_reconnect: false, auto_wake: false }, remote: { ...status.remote, capabilities: [] } }), /hosting provider/)
})
