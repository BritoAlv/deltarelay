import { object, timestamp } from "./validation.js"

export interface BuildInfo {
  version: string
  commit?: string
  commit_time?: string
  modified: boolean
}

const versionPattern = /^v?\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$/
const commitPattern = /^[0-9a-f]{7,64}$/i

export function parseBuildInfo(value: unknown): BuildInfo | null {
  if (!object(value)) return null
  const { version, commit, commit_time, modified } = value
  if (typeof version !== "string" || !versionPattern.test(version)) return null
  if (commit !== undefined && (typeof commit !== "string" || !commitPattern.test(commit))) return null
  if (commit_time !== undefined && !timestamp(commit_time)) return null
  if (modified !== undefined && typeof modified !== "boolean") return null
  return { version, commit, commit_time, modified: modified === true }
}

function versionLabel(value: string): string {
  return value.startsWith("v") ? value : `v${value}`
}

export function shortCommit(value: string): string {
  return value.slice(0, 7)
}

export interface BuildParts {
  version: string
  meta: string
  details: string
}

export function buildParts(info: BuildInfo | null): BuildParts | null {
  if (!info) return null
  const meta: string[] = []
  if (info.commit) meta.push(`${shortCommit(info.commit)}${info.modified ? "+" : ""}`)
  if (info.commit_time) meta.push(info.commit_time.slice(0, 10))
  return { version: versionLabel(info.version), meta: meta.join(" · "), details: buildDetails(info) }
}

export function buildDetails(info: BuildInfo | null): string {
  if (!info) return "DeltaRelay version unavailable"
  const details = [`DeltaRelay ${versionLabel(info.version)}`]
  if (info.commit) details.push(`commit ${info.commit}`)
  if (info.commit_time) details.push(`committed ${info.commit_time}`)
  if (info.modified) details.push("working tree modified at build time")
  return details.join(" · ")
}
