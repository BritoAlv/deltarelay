# Architecture and ownership

This document is the short map of DeltaRelay's packages, data/control flows,
lifecycle ownership, and dependency direction. The normative relay contract is
[PROTOCOL.md](PROTOCOL.md). There is one supported API with unversioned URLs.

## Non-negotiable boundaries

- Request bodies are reconstructed exactly; provider response bytes, SSE
  framing, and tool events are never rewritten.
- A request ID is durably claimed before provider dispatch. Neither transport
  retries nor recovery can automatically generate a second provider response.
- Relay identity is fail-closed. Existing stores, journals, mailbox records,
  fingerprints, and cancellation checkpoints are not migrated or reset.
- Provider generation is never wrapped in generic
  retries. Retries apply only to reads or operations whose idempotency the
  protocol enforces.
- Optional dashboard statistics are not durable mailbox storage.
- Request-evidence capture is separate from metadata statistics: it is enabled
  by default, stores request-side payloads only on private local disk, and is
  served only through validated read-only inspection routes. An empty
  `--capture-dir` disables it.
- The Go runtime is standard-library-only; the dashboard is static and
  framework-light.
- Release artifacts are self-contained: each installed release includes the
  OpenCode plugin under `plugin/opencode-deltarelay` and resolves execution
  placeholders inside the release tree. Release profiles do not load the plugin
  or source-only setup inputs from the checkout. `setup.project` is source-mode
  only; an optional workspace directory is an explicit user selection.

## Package ownership

| Package / path | Owns |
| --- | --- |
| `cmd/deltarelay` | CLI parsing, environment/file precedence, loopback validation, component composition, and HTTP listener shutdown. |
| `internal/protocol` | Wire versions and constants, request-ID validity, manifest/batch framing, relay capabilities, and mailbox payload types. |
| `internal/chunker` | Content-defined chunk boundaries and chunker configuration. |
| `internal/transfer` | The semantic transfer-statistics value shared by the client and telemetry. |
| `internal/client` | PC-side spooling, chunk inventory/upload, relay RPC attempts, retry policy, response resumption, checkpoints, and the offline cancellation outbox. |
| `internal/upstream` | Destination allowlist matching, DNS/private-network rejection, header filtering, and the provider HTTP client. |
| `internal/fsx` | Narrow filesystem mechanics: directory syncing, atomic replacement, JSON writes, and exclusive creation. Callers keep their own durability and overwrite policies. |
| `internal/segmentlog` | Private append-only segmented files with checksummed frames, rotation, torn-tail recovery, and exact-position reads. Callers own record schemas and retention policy. |
| `internal/inspection` | Private request/attempt evidence capture in packed segments and metadata journals, optional retention/quota accounting, crash recovery, and validated read-only inspection routes. |
| `internal/store` | Content-addressed chunk/body cache, verification, assembly, and cache quota accounting. |
| `internal/journal` | Exclusive, durable provider-dispatch claims and replay refusal. |
| `internal/mailbox` | Relay identity, request tombstones/status, checksummed response frames, retention, ACK/expiry reclamation, and response storage limits. |
| `internal/server` | VPS HTTP routes, provider-request validation/fingerprints, the request/job service, provider concurrency, cancellation, and shutdown. |
| `internal/gateway` | Loopback OpenCode gateway authentication, provider proxying, request concurrency, metadata-only accounting, saved credential-label attribution, local numeric usage observation, and request capture attachment. |
| `internal/usage` | Local-only extraction and normalization of provider token/context metadata from request and response bytes; never part of relay storage or the wire protocol. |
| `internal/gate` | Attach-only frontend health gate shared by OpenChamber and Varro/VS Code: local `/livez` supervisor proof, local service/plugin checks for forwarded requests, full relay-aware `/healthz`, fail-closed 503 responses for local failures, and authenticated HTTP/SSE/WebSocket forwarding to the shared OpenCode service. It is a health/authorization shim, never a provider proxy or service owner. |
| `internal/telemetry` | Unlimited session/request history with incremental indexes and an optional append-only segmented persistence worker plus compact manifest. |
| `internal/dashboard` | Local diagnostics proxy, static-asset serving, browser-origin protection, the narrow supervisor-control bridge, and optional local-only OpenCode session metadata for the measurement browser. |
| `testdata/contracts` | Sanitized cross-language fixtures consumed by Go, Python, and TypeScript tests. |
| `deploy/supervision` | Importable Python configuration, component lifecycle contracts, sanitized topology, observable state, process ownership, probes, network-change hints, incremental recovery coordination, persistent local state history, and control API. |
| `deploy/openchamber` | Attach-only OpenChamber Desktop launcher and bridge-registration helper: sanitizes the environment, isolates XDG/OpenChamber state under the supervisor profile, preflights gate `/livez` with the local token, passes the shared `OPENCODE_CONFIG_DIR`, registers the materialized bridge plugin in shared OpenCode config, and execs the installed application with `OPENCODE_HOST`/`OPENCODE_SKIP_START`. It never owns OpenCode lifecycle. |
| `deploy/*.py`, `deploy/providers` | Supervisor launchers, provider plugins, remote recovery helpers, and provider contract checking. |
| `integration/opencode` | OpenCode V2 plugin that routes selected providers through the local gateway without automatic retries; release builds package it as `plugin/opencode-deltarelay`. |
| `web` | Static Astro dashboard, feature controllers, pure library helpers, and DOM-level browser tests. |

## Dependency direction

Production imports point from composition and transport layers toward protocol,
value-type, and filesystem-mechanics packages. There are no package cycles.

```text
cmd/deltarelay
  ├── internal/server ──> store, mailbox, journal, upstream, protocol
  ├── internal/gateway ─> client, inspection, telemetry, upstream, transfer, protocol
  ├── internal/client ──> chunker, fsx, inspection, upstream, transfer, protocol
  ├── internal/gate ─> (standard library only)
  └── internal/dashboard ─> inspection

internal/inspection ────> fsx, segmentlog, protocol, transfer
internal/telemetry ─────> fsx, segmentlog, transfer, usage
internal/store ─────────> fsx, protocol
internal/journal ───────> fsx, protocol
internal/mailbox ───────> fsx, protocol
internal/chunker ───────> protocol
internal/upstream ──────> protocol
internal/transfer ──────> (no internal imports)
```

The client does not import the gateway or VPS server implementation. The
gateway does not receive relay-store paths or mailbox internals. The dashboard
never receives relay or provider authentication credentials. When capture is
enabled (the default), it can read captured request bodies, which may themselves
contain secrets as documented in [DASHBOARD.md](DASHBOARD.md).

## Data plane

### Chunk upload and diagnostic sync

1. `client` spools the body to a private temporary file while the chunker emits
   content-defined boundaries and the complete SHA-256.
2. `POST /missing` returns the unique chunks the relay lacks.
3. `POST /chunks` uploads only missing content in bounded batches, with
   adaptive gzip and re-inventory after ambiguous batch failures.
4. `POST /assemble` verifies every chunk, total length, and whole-body hash
   before publishing the body; `server` delegates persistence to `store`.

### Durable provider request

1. The local gateway (or `sync`) submits provider metadata plus the manifest to
   `PUT /requests/{id}`.
2. `server.jobService` acquires a provider slot, durably claims the ID in the
   journal, reconstructs the request body from verified chunks, and dispatches
   through the allowlisted `upstream` policy.
3. The response is stored synchronously as checksummed mailbox frames before it
   is advertised. The PC resumes from `GET /requests/{id}/response?offset=N`.
4. An ACK releases payload storage only after the client verifies and publishes
   its local file. The tombstone and replay protection remain.
5. Cancellation is explicit. An offline client keeps a private outbox and
   retries only the cancellation command, never generation.

The remote **Response mailbox** is separate from the request chunk cache, but
both are files owned by the relay, not separate services. `server.jobService.run`
writes provider bytes through `mailbox.Append`; `server.requestResponse` reads
verified persisted frames through `mailbox.Read`. The local gateway's client
fetches these bytes through the relay and transport, never directly from the
mailbox. Provider work can continue while the PC is disconnected, within the
configured runtime and storage limits.

Streaming alone does not acknowledge or delete the saved response. Explicit ACK
or retention expiry reclaims payloads; request tombstones and replay protection
remain. The default retention is 24 hours after completion; the CLI's
`--response-retention` can change it. Saved frames survive relay restarts, but
unfinished provider work is marked interrupted, never automatically regenerated.

### Dashboard and supervision control

- Browser diagnostics request same-origin `/api/dashboard`; the Go dashboard
  authenticates its own `GET /dashboard` to the gateway. Gateway tokens never
  enter browser storage.
- With the default `--capture-dir`, the gateway attaches request evidence to a
  metadata observation. An empty `--capture-dir` disables capture. The dashboard
  proxies only validated read-only `/api/inspection` routes, and the capture
  store keeps its own optional bounds independent of the statistics file.
  Provider response bodies are not captured.
- With `--opencode-service-file`, the dashboard may read the local OpenCode V2
  `/api/session` catalog and expose only sanitized, local-only session metadata
  through `/api/opencode/sessions`. Messages, content, credentials, cost, token
  counts, permissions, and full paths never cross that boundary. The catalog is
  optional and failure falls back to gateway-retained sessions.
- The **gateway's** optional `--opencode-service-file` is separate from the
  dashboard's catalog reader. It polls only the registered loopback credential
  list, hashes API-key secrets and OAuth access tokens in memory to attribute
  each request to its saved label, and discards the hashes/secrets. When exactly
  one saved credential maps to an upstream that still has unattributed history,
  the gateway may apply that credential once; multiple candidates remain unknown
  rather than guessed. The response path observes copies of bytes already
  downloaded, extracts supported token/context counters, and stores numeric
  metadata with the request in local history. Nothing about usage is sent to the
  relay, VPS, provider, or browser credentials. The parser is bounded and failure
  never changes forwarding or response delivery.
- `/api/system` and approved control POSTs go to the optional private supervisor
  Unix socket. They do not depend on gateway availability. `/api/system/history`
  and `/api/system/usage-history` are bounded read-only aggregates of the
  supervisor's local state and usage histories, not file proxies. Usage history
  is fed by the supervisor's background Go-key-only sampler and by the existing
  System/Health usage reads, so it requires the managed supervisor. The sampler
  performs read-only usage checks on `usage_sample_interval` (default one hour)
  and never sends a model request. Controls remain disabled when the supervisor
  is absent, stale, unmanaged, or does not support the action.
- The architecture map separates caller → service model requests and returning
  responses from control/ownership connections. Dependency arrows point toward
  the prerequisite, including transport → network. The dashed remote computer
  boundary shows the configured computer's name in its heading. The relay's
  **Request chunk cache** and **Response mailbox** appear separately, with explicit
  **Write** and **Read** arrows. Cache transfers use the request channel; mailbox
  persistence and retrieval use the response channel, independently of management
  visibility. These fixed file relationships remain drawn with older or missing
  supervisor topology, without inventing readiness or lifecycle actions. They
  represent persistence before resumable delivery, not extra forwarding services
  or direct PC-to-files connections. Dashboard → gateway diagnostics and optional
  dashboard → OpenCode session/auth metadata do not make supervisor controls
  depend on those services.
- OpenChamber and Varro/VS Code attach through the supervised loopback gate to
  the **same** shared OpenCode service Desktop/TUI use. The gate's `/livez`
  endpoint is a local token check only. Forwarded requests are gated on the
  OpenCode v2 API and optional workspace plugin, not relay readiness;
  `/healthz` additionally checks gateway forwarding. The gate forwards
  HTTP/SSE/WebSocket with the service password and fails closed with 503 when
  the local service is unavailable. During a relay outage, local sessions remain
  accessible; while the local gateway is running, prompts wait inside its
  existing recovery window. The gate never starts or restarts the service,
  gateway, relay, tunnel, or provider, and it is not a provider proxy.
- The OpenChamber launcher is a frontend adapter only. It starts from an absolute
  path, exports the gate URL and skip-start flag after a `/livez` preflight, and
  keeps app/desktop state in the profile. Its process is adopted by a
  profile-specific `match`; it never starts, stops, restarts, or updates OpenCode
  and does not own the gate or DeltaRelay transport.
- The supervisor composes configuration, process ownership, probes, recovery
  policy, provider plugins, and the control API in `deploy/supervision`.
  Startup requires an explicit executable-provider configuration or the
  first-run setup flow, supplied by `--config` or the XDG configuration file.
  No profile adaptation is performed. The gate and dashboard start independently
  of provider discovery.
- Component adapters own one resource and are never allowed to recursively repair
  a peer. `coordinator` observes, executes one permitted step, re-observes, and
  verifies. One service-changing action runs at a time; read-only probes and
  network hints continue. A bounded `topology` contract (version 1) carries
  sanitized node/edge/readiness evidence to the dashboard inside the existing
  supervisor status version 2.
- Linux `RTNETLINK` link/address/route/rule notifications plus interface, route,
  address, and DNS fingerprints detect Ethernet, Wi-Fi, VPN, and resolver path
  changes without modifying networking. Hints trigger health checks, not
  unconditional restarts.
- Intentional remote/system shutdown is persisted separately from observations.
  It suppresses automatic recovery across route changes and supervisor restarts
  while leaving the dashboard and supervisor available to resume.

## Lifecycle ownership

| Owner | Start / stop responsibility |
| --- | --- |
| `cmd/deltarelay` | Parses flags, constructs components, defers cleanup, and uses one `runHTTPServer` helper for context-driven graceful shutdown. TLS selection, listener timeouts, header limits, and component `Close` calls stay explicit at each command. |
| `server.Server` / `jobService` | Refuses new admission after shutdown, cancels running jobs, closes the mailbox, waits for terminal job records, and releases all provider slots. |
| `client.Client` | Stops the cancellation-outbox worker and closes idle HTTP connections. Persisted pending cancellations remain for the next start. |
| `gateway.Gateway` | Closes the telemetry recorder and capture store after HTTP shutdown so their bounded final flushes can run. |
| `gate.Gate` | Closes idle transport connections. The supervisor owns only the gate process; no backend lifecycle is attached to it. |
| `deploy/openchamber` launcher | Sanitizes the environment, registers the bridge plugin in shared OpenCode config, and execs one attach-only frontend. The application owns its window, tray, and self-update; the supervisor owns only the verified process and no OpenCode lifecycle. |
| `telemetry.Recorder` | One worker per persistent recorder. In-memory `Begin`/`Finish` update synchronously; dirty snapshots are coalesced and written at most about once per second. |
| `inspection.Store` | Owns one exclusive, private capture directory. Running captures expose in-memory evidence, are checkpointed about once per second, flush on shutdown, and resume interrupted captures from the last checkpoint only. |
| `dashboard.Handler` | Closes idle gateway and supervisor-connection clients. It owns no background polling. |
| Python supervisor | Serializes service operations, keeps slow probe/process work outside the state lock, and owns child process groups and bounded provider calls. |

## Optional telemetry versus durable responses

Telemetry is observability only. `Begin()` and `Finish()` update the retained
in-memory totals and recent-request list synchronously and return without disk
I/O. A persistent recorder's single background worker rewrites its private
`--stats-file` at most about once per second, retries the newest snapshot after a
failure, and exposes `persistence_error`; the visible lock is released only after
the worker's last write. Clean shutdown performs one final flush and waits at
most five seconds.

An abrupt process or machine crash can therefore lose roughly the last second
of retained statistics. That window never applies to the dispatch journal,
mailbox frames, request claims, cancellations, or ACKs: those remain synchronous
and durable on the request path. A memory-only recorder (`--stats-file ''`) has
no worker and no lock.

## Active data contracts

| Boundary | Contract |
| --- | --- |
| Chunk format | Manifest version 1, `DRLY0001` framing, chunk sizes, hashes, and batch encoding. |
| Relay API | Unversioned routes, discovery/submission version 2, capabilities, limits, fingerprint representation, states, and error codes. |
| Remote-provider plugin | v1 JSON envelope and required/optional operations. |
| Supervisor status | Only current version 2 status with `remote` metadata and remote-host actions is accepted. Optional sanitized `topology` is contract version 1. |
| Recovery run/topology | Bounded node/edge/action/readiness vocabulary, recovery checkpoints, network generation, and intent. Diagnostics only; never a command queue or relay contract. |
| Dashboard history | Version 1 metadata-only statistics snapshot with required traffic aggregates and per-host attribution/totals. Optional `capture_id` links identify retained request evidence. Optional request fields carry a sanitized credential label/opaque local saved-record reference and numeric token/context measurements; secrets, prompts, request bodies, and response bodies are excluded. |
| System state history | Private supervisor transition log and a version 1 bounded aggregate response for the dashboard. Timestamps and fixed state names only; no command output or credentials. |
| Usage history | Private supervisor append-only log of successful usage observations and a version 1 bounded aggregate response. Stored fields are limited to time, opaque account ID, label, active flag, and each window's percent/limited/reset time. A private per-install scope keeps IDs stable across restarts and fails closed rather than re-keying when existing history loses it or cannot be inspected; no keys, credential/workspace identifiers, error text, or response bodies are stored. |
| Request inspection | Optional and enabled by default. A gateway with an empty `--capture-dir` omits the status block and never reconstructs historical payloads; inspection routes remain bounded and read-only. |
| Persisted state | Mailbox identity/records/frames, exclusive journal markers, client relay pin, download checkpoints, and cancellation outbox use their existing formats. No storage migration is planned. |
| Launchers | `deploy/start_supervisor.py` launches `deploy/supervisor.py`; `deploy/supervision/build.py` owns offline builds. |

## Defaults and verification

Component defaults live with the package that owns the behavior: protocol sizes
in `internal/protocol`, transfer workers/batches/recovery in `internal/client`,
provider-job and mailbox limits in `internal/server` and `internal/mailbox`,
capture limit defaults in `internal/inspection`, and dashboard integration
defaults in `internal/dashboard`. The CLI registers flags
from those values where semantics match and keeps only composition-owned choices
(listen addresses, file locations, command-wide timeouts) locally.

The complete offline matrix, including Go race/vet/build, plugin tests, Python
supervision tests, shared contracts, dashboard type/library tests, static build,
browser smoke tests, and whitespace checks, is:

```sh
make verify
```

It uses temporary local services and mocked providers, never real accounts,
private profiles, or live deployments. `make opencode-test` (installed OpenCode)
and `make baseline-benchmark` (performance) are separate opt-ins.

After building, exercise real-binary recovery without a live provider using:

```sh
DELTARELAY_RECOVERY_TEST_BINARY="$PWD/bin/deltarelay" make recovery-test
```
