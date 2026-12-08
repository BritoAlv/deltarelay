# Shared contract corpus

All values are synthetic. No tokens, private profiles, provider accounts, or live
endpoints were sampled. Dates and IDs are fixed so tests do not depend on clocks.

| Fixtures | Producer / consumer checks |
| --- | --- |
| `dashboard-*.json` | Go dashboard/history/transfer serialization; TypeScript `isSnapshot` |
| `supervisor-*.json`, `system-*.json` | Python supervisor snapshot; Go validation, enrichment, and serialization; TypeScript `isSystemStatus` and action routing |
| `topology-v1.json` | Sanitized component/edge semantics; Go validation; TypeScript request/response direction and channel classification |
| `state-history-*.json` | Python supervisor aggregate producer; Go bounded validation/proxy decoding; TypeScript `isSystemHistory` |
| `usage-history-*.json` | Python supervisor usage-history producer/aggregate; Go bounded proxy decoding; TypeScript `isSystemUsageHistory` |
| `provider-*.json` | Python executable-provider response consumer and bundled-provider request consumer; published-schema field/enum/limit parity |
| `fingerprints.json` | Byte-exact JSON and SHA-256 goldens, checked against actual persisted request claims |

The `*-cases.json` manifests select a base `fixture` (or the suite's default), a
`valid` result, and named mutations. `changes` uses dot-separated object fields
and numeric array indices. A change either sets `value`, removes a field with
`remove: true`, or replaces an array with `copies` deep copies of its first item.
The latter keeps over-limit fixtures readable. Go's loader lives here and is
imported **only by tests**; Python and TypeScript load these same JSON files.

For system cases, `boundary: "both"` exercises the supervisor consumer as well as
the browser validator. `supervisor_fixture` selects the raw supervisor shape when
it differs from the browser-enriched `fixture`. Browser-only nonce/auth cases use
`boundary: "system"`. Provider cases select `request` or `response`, and response
cases carry a `method` and, where applicable, an expected fixed `error` code.

Active contract distinctions:

- Dashboard/history stay v1; relay health reports the current relay protocol
  version or zero/empty values when no discovery result is available. Running
  requests legitimately have zero transfer counters and an empty hash. Client
  cancellations are a separate `cancelled` counter in global/session totals and
  traffic buckets; rebuild the gateway and
  dashboard together when upgrading because the browser validator requires it.
- `history.traffic` is required. Hourly and daily bucket arrays must be strictly
  ordered. A declared retention of `0` means unlimited; positive legacy values
  are still accepted. Missing aggregates are rejected; neither Go nor the browser
  reconstructs them from old request entries.
- `inspection` is optional because capture can be disabled. It appears only when
  capture is enabled (the CLI default).
  `recent_requests[].capture_id`
  is also optional; an absent ID means content was not retained, not that it was
  empty.
- Only current supervisor status is accepted, with `remote`, independent internet
  probe fields, and version 2. Unsupported versions fail validation.
- Topology stays v1: traffic points from caller to service, `requires` from
  dependent to prerequisite, and `contains` from owner to resource. The relay owns
  separate `storage` (request chunk cache) and `mailbox` (durable responses) nodes.
  The mailbox returns persisted bytes to the relay for PC fetch/resume by offset,
  not a separate forwarding hop or direct PC-to-files connection. Older v1
  snapshots without the mailbox node are still accepted. The map normalizes the
  two known ownership relationships into structural, labeled write/read lanes:
  cache bytes use the request channel, mailbox bytes use the response channel.
  Missing observations remain unknown and do not acquire lifecycle actions.
  Dashboard diagnostics are read-only control-channel traffic; their readiness
  is not inferred merely from running endpoint processes.
- State history is version 1 with a fixed eight-state order, nonnegative integer
  seconds, at most 2,000 buckets, contiguous bucket starts, at most 6,000 exact
  intervals, and totals equal to the bucket sums. When `intervals_complete` is
  true the intervals must also sum to the totals; when false they must only be a
  subset. Missing aggregates, unknown state keys, or inconsistent totals are
  rejected; unknown root fields are stripped at the Go boundary.
- Usage history is version 1 with `ready`/`not_configured` states, fixed-point
  x100 percentages (10500 is 105.00%), and totals/coverage equal to the bucket
  sums. Buckets with zero samples carry zero consumption and null live fields;
  observed buckets carry non-null levels, limits, and reset times. Coverage is
  observation-capped, gaps stay uncovered, observed seconds cannot exceed
  samples times `sample_seconds`, and samples per bucket/total are at most
  1,000,000,000. Optional `sample_interval_seconds` (0 to 86,400) is the expected
  background sampling cadence; `0` means background sampling is disabled and
  consumers fall back to `sample_seconds` when the field is absent. Rolling,
  weekly, and monthly consumption is cumulative and may
  exceed 100% while reset drops remain visible in levels; a strictly later
  `resets_at` starts a new window whose consumption delta is the current
  percent. Accounts are ordered active first, then by label code point, then
  stable 32-hex IDs. The producer requires whole-second `start`/`end`
  timestamps; the `start`, `end`, and `bucket` query values and the response
  `bucket_seconds` share the 253402300799 bound. The dashboard proxy exposes
  `GET|HEAD /api/system/usage-history` with only `start`, `end`, and `bucket`.
- Counters are nonnegative integers. Encoded upload overhead can exceed raw body
  bytes; negative **calculated savings** are valid and remain separately tested.
- The provider schema is not a runtime dependency. Tests extend the existing
  schema parity checks; runtime also enforces URL/port agreement and private-file
  policies. The float-token version case characterizes Python's existing strict
  integer-token check (`1.0` is rejected even though JSON Schema treats it as an
  integral numeric value).
- Fingerprint `representation` is a literal string: do not reformat or regenerate
  it merely to make a changed hash pass. Field capitalization/order, header
  cleaning, escaping, and hashing are durable replay-protection requirements.

Run from the repository root with existing offline dependencies:

```sh
GOPROXY=off GOSUMDB=off GOTOOLCHAIN=local go test -race ./...
python3 -B -m unittest discover -s deploy -p 'test_*.py'
pnpm check
pnpm test
```

`make verify` runs the complete offline matrix, including browser DOM smoke tests.
See [the architecture guide](../../docs/ARCHITECTURE.md#defaults-and-verification)
for real-binary recovery checks.
