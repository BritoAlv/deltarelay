import { isHealthDiagnostics } from "./api.js"
import { isAuthStatus, isConnectionState, isGoAccountUsage, isGoAllowance, type AuthStatus, type ConnectionState, type GoAccountUsage, type GoAllowance, type SystemStatus } from "./system.js"
import type { HealthDiagnostics } from "./types.js"
import { nullableTimestamp, object, timestamp } from "./validation.js"

const summaryLabels = {
  sampling: "Loading diagnostics…",
  unavailable: "Gateway diagnostics unavailable",
  stale: "Stale · last observed states below",
  not_ready: "System not connected",
  remote_stopped: "Remote host stopped",
  no_internet: "No internet",
  unreachable: "Remote host needs attention",
  forwarding_disabled: "Forwarding is disabled",
  attention: "Attention needed",
  ok: "All system checks passed",
}

interface Observation {
  state: "sampling" | "unavailable" | "ready" | "stale" | "not_configured"
  checked_at: string | null
  error: string
}

export interface SystemHealth {
  contract_version: 1
  collected_at: string
  connection: ConnectionState
  /** Absent from older supervisors; the combined relay and local-readiness check. */
  system_connected?: boolean
  network: Pick<SystemStatus, "collected_at" | "internet_state" | "internet_checked_at" | "relay_state" | "remote" | "recovery" | "settings"> | null
  summary: keyof typeof summaryLabels
  storage_near_capacity: boolean
  diagnostics: Observation & { snapshot: HealthDiagnostics | null }
  auth: AuthStatus
  go_usage: Observation & { allowance: GoAllowance | null; accounts: GoAccountUsage[] }
}

function isObservation(value: unknown): value is Observation & Record<string, unknown> {
  return object(value) && typeof value.error === "string" && nullableTimestamp(value.checked_at)
    && typeof value.state === "string" && ["sampling", "unavailable", "ready", "stale", "not_configured"].includes(value.state)
}

function isNetwork(value: unknown): boolean {
  return value === null || object(value) && timestamp(value.collected_at) && typeof value.internet_state === "string"
    && nullableTimestamp(value.internet_checked_at) && typeof value.relay_state === "string" && object(value.remote)
    && typeof value.remote.label === "string" && typeof value.remote.host_state === "string"
    && object(value.recovery) && typeof value.recovery.busy === "boolean" && typeof value.recovery.last_error === "string"
    && nullableTimestamp(value.recovery.next_retry_at) && object(value.settings)
    && typeof value.settings.auto_reconnect === "boolean" && typeof value.settings.auto_wake === "boolean"
}

export function isSystemHealth(value: unknown): value is SystemHealth {
  if (!object(value) || value.contract_version !== 1 || !timestamp(value.collected_at) || !isConnectionState(value.connection)
    || value.system_connected !== undefined && typeof value.system_connected !== "boolean"
    || !isNetwork(value.network) || typeof value.summary !== "string" || !Object.hasOwn(summaryLabels, value.summary)
    || typeof value.storage_near_capacity !== "boolean" || !isAuthStatus(value.auth)) return false
  const { diagnostics, go_usage: usage } = value
  return isObservation(diagnostics)
    && (diagnostics.state === "ready" || diagnostics.state === "stale" ? isHealthDiagnostics(diagnostics.snapshot) : diagnostics.snapshot === null)
    && isObservation(usage) && (usage.allowance === null || isGoAllowance(usage.allowance))
    && Array.isArray(usage.accounts) && usage.accounts.every(isGoAccountUsage)
}

export function healthSummary(health: SystemHealth): string {
  return summaryLabels[health.summary]
}

export async function fetchSystemHealth(signal: AbortSignal): Promise<SystemHealth> {
  const response = await fetch("/api/system/health", { signal, cache: "no-store", credentials: "same-origin", redirect: "error" })
  const data: unknown = await response.json()
  if (!response.ok || !isSystemHealth(data)) throw new Error("System health is unavailable or incompatible. Restart the updated services.")
  return data
}
