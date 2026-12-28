# DeltaRelay

> **AI-authored project:** Repository content is written by AI agents, and setup
> is intended for an AI agent with human oversight. Review commands, configuration,
> and security implications before deploying.

## 1 - What problem does this tool solve?

DeltaRelay is designed for people using OpenCode over **slow, upload-limited, or
unstable internet connections**, who can run a trusted remote relay while keeping
OpenCode V2 and their workspace local. It addresses two problems:

- **Repeated uploads on limited bandwidth:** conversations using stateless LLM
  APIs resend earlier context with each request, including unchanged messages,
  instructions, and tool definitions. DeltaRelay uploads only the chunks the
  remote relay is missing, plus control metadata, rather than sending all that
  unchanged content again. The relay rebuilds and verifies the exact request
  before forwarding it to the provider.
- **Interrupted response delivery:** once the relay accepts your request, it
  communicates with the model provider independently of your PC's connection and
  durably stores received response bytes. If your connection drops, generation
  can continue remotely, and your client can reconnect and resume downloading
  from the last verified byte without submitting the same request to the
  provider again.

This separates the provider connection from your unreliable local connection.
It does not make your internet faster; it reduces repeated uploads and makes
interrupted transfers recoverable. It does not summarize or modify requests,
reduce model token usage, or reduce provider billing. Benefits depend on repeated
content and the relay's connectivity, storage, and retention limits—not a
guarantee of faster responses or permanent response storage.

## 2 - Results of the proposed solution

**6.6 GiB of request bodies. 172.4 MiB uploaded.**

**97.4% less uploaded** in the dashboard's captured **Last 7 days** view below.

![Dashboard seven-day upload composition and cache-reuse charts: 6.6 GiB original, 172.4 MiB uploaded, 6.4 GiB saved, and 96.1% cache reuse.](docs/images/dashboard-savings.png)

Actual local dashboard capture, November 12, 2026 (local time), with rounded
display values. The chart reports finished requests only: 6,256 requests,
including 10 failed and 170 cancelled in that window. **This is an observed
sample, not a benchmark or a speed guarantee.**

Reduction is `1 - encoded upload bytes / original body bytes`. It combines chunk
reuse and compression, includes upload control metadata, and excludes HTTP
headers, TLS/TCP/IP overhead, responses, and network retransmissions. The baseline
is the original body, not a separately compressed direct upload. Results depend
on the workload and cache availability. **The provider still receives the full
request; this mechanism does not reduce token usage or provider billing.**
See [measurement details](docs/DASHBOARD.md).

## 3 - Why the problem exists: API behavior and evidence

**Stateless conversation APIs receive the history the client wants the model to
use in each request—not just the newest question.** Retaining that history means
uploading earlier messages again, often alongside unchanged instructions and tool
definitions. This is a documented API pattern, not a requirement of every LLM
service or client:

- **OpenAI Chat Completions** (`POST /v1/chat/completions`): the
  [official API definition][openai-history] requires `messages`, described as
  “A list of messages comprising the conversation so far.”
- **Anthropic/Claude Messages** (`POST /v1/messages`): the
  [official API definition][anthropic-history] says you specify “the prior
  conversational turns with the `messages` parameter.” Its
  [Messages documentation in the official SDK][anthropic-stateless] explicitly
  calls this “stateless multi-turn” conversation.
- **OpenCode Go:** its [official endpoint table][go-endpoints] lists
  `/inference/go/openai/v1/chat/completions` and
  `/inference/go/anthropic/v1/messages`, including the corresponding AI SDK
  packages. These are the client-supplied-history API paths described above.
  OpenCode's [V2 compaction documentation][opencode-compaction] also explicitly
  describes “Sending the full conversation” to reuse “the normal request's
  prompt cache,” and shows the system prompt and conversation in the request.
  Together, these document the repeated-context case for OpenCode using Go's
  stateless paths; they do not establish that every Go API mode resends history.

**Provider-side prompt caching is not upload deduplication.** OpenAI's
[official caching example][openai-caching] appends to the existing `messages`
array and sends it again on the second call, even with a cache hit. Go's
[session-header documentation][go-sessions] describes `x-opencode-session` as
helping routing and prompt-cache reuse, not as a replacement for request history.
DeltaRelay instead deduplicates bytes on the **PC-to-relay** connection; the relay
still forwards the complete, verified request body to the provider.

**Exceptions matter:** OpenAI Responses supports server-managed history through
[`conversation`][openai-conversation] or
[`previous_response_id`][openai-previous-response], so clients using those features
need not re-upload all earlier messages. Go also exposes Responses; its endpoint
listing alone does not prove support for every state-management feature.
OpenCode compaction replaces older context with a summary or checkpoint, so
“history” means the context selected for the current request, not necessarily
everything ever said. Savings depend on how much content is actually repeated.

Sources checked November 7, 2026. SDK and cookbook links below are pinned to the
reviewed revisions so the cited evidence does not move with their default branch.

[openai-history]: https://github.com/openai/openai-python/blob/a1175a35ba6aa2d6bf98d26088a572ab0c5f4453/src/openai/types/chat/completion_create_params.py#L41-L54
[anthropic-history]: https://github.com/anthropics/anthropic-sdk-python/blob/4c7b598466b88559583f98216139be8e9b34c1fc/src/anthropic/types/message_create_params.py#L50-L61
[anthropic-stateless]: https://github.com/anthropics/anthropic-sdk-python/blob/4c7b598466b88559583f98216139be8e9b34c1fc/src/anthropic/resources/messages/messages.py#L152-L156
[go-endpoints]: https://opencode.ai/v2/docs/console/go#endpoints
[opencode-compaction]: https://opencode.ai/v2/docs/compaction#how-it-works
[openai-caching]: https://github.com/openai/openai-cookbook/blob/2d5b1a9b6e706a732b03048d701c7086fda5f010/examples/Prompt_Caching101.ipynb
[go-sessions]: https://opencode.ai/v2/docs/console/harnesses#sessions
[openai-conversation]: https://github.com/openai/openai-python/blob/a1175a35ba6aa2d6bf98d26088a572ab0c5f4453/src/openai/types/responses/response_create_params.py#L59-L66
[openai-previous-response]: https://github.com/openai/openai-python/blob/a1175a35ba6aa2d6bf98d26088a572ab0c5f4453/src/openai/types/responses/response_create_params.py#L152-L159

## 4 - Architecture of the proposed solution

The OpenCode V2 integration keeps your UI, files, tools, sessions, and sign-ins
local. Only model requests pass through the trusted relay; responses stream back,
with no automatic direct-provider fallback.

### Request flow and integrity checks

1. **On your PC:** compute the original request body's SHA-256 and byte length,
   and split it into content-defined chunks.
2. **Across the connection:** upload only chunks the relay is missing.
3. **On the remote computer:** verify the chunks, rebuild the body in order, and
   compare its SHA-256 and length with the original manifest.
4. **Only after verification:** forward the reconstructed body to the provider.
   An integrity mismatch stops the request.

### Response storage and recovery on unstable connections

```text
Local client <-- fetch / resume by offset --> Remote relay <--> Model provider
                                                  | ^
                                          persist | | read
                                                  v |
                                            Response mailbox
                                        (relay-owned remote files)
```

The remote relay owns the provider connection, so a dropped PC-to-relay connection
does not cancel generation. It writes received provider bytes to a checksummed,
durable **response mailbox**, separate from the request chunk cache, before making
them available to your client. The client fetches and verifies response segments
as they arrive; after a connection loss, downloads resume from the last verified
byte offset. Upload retries likewise send only
chunks still missing at the relay. Retrying the same logical request does not
dispatch it to the provider again.

This protects delivery from interruptions on your local connection, not from
every possible failure. Automatic transport retries have a configured window
(default one hour). Unacknowledged responses expire after the configured retention
period (default 24 hours after completion, failure, or cancellation); acknowledged
response payloads are removed. Relay failures, provider failures, runtime limits,
and storage limits can still interrupt requests. Generation may continue and
incur provider charges while your PC is offline; an offline cancellation cannot
reach the relay until reconnection. See the [protocol guarantees](docs/PROTOCOL.md#1-guarantees)
and [retention and limits](docs/PROTOCOL.md#6-retention-and-limits).

### Local workspace, remote relay, and controls

![Dashboard architecture map showing local frontends and OpenCode, an encrypted tunnel to the remote computer and its relay, cache, and response mailbox, plus the model provider and the independent control plane.](docs/images/dashboard-architecture.png)

This example shows the dashboard's read-only architecture view using test data.
In a running deployment, the map shows the supervisor's topology: select a
component to highlight its connections or use the **Controls** tab for lifecycle
actions. The map distinguishes model traffic from checks, recovery, and
management. See [architecture](docs/ARCHITECTURE.md).

The local dashboard can also group retained requests by the saved OpenCode
credential **label** used for each call — API keys and OAuth access tokens — and
record numeric token/context measurements from responses already received on
this computer. This usage accounting is local-only: it adds nothing to the relay
protocol or remote storage, does not change the active key, and is not a provider
invoice. Missing counters remain unavailable rather than estimated. See
[the dashboard guide](docs/DASHBOARD.md).

OpenChamber Desktop is an optional attach-only graphical frontend for the
**same** shared OpenCode service: `OpenChamber → shared frontend gate → OpenCode
service`. When `components.openchamber` is configured with a launchable command,
the supervisor lists it as a managed component but never opens it automatically;
start it from the dashboard's component controls. A configured OpenCode Desktop
is manual-only on the same basis. OpenChamber never starts, stops, restarts, or
updates OpenCode. Installing its `.deb` does not configure or start it. See
[OpenChamber + DeltaRelay](docs/OPENCHAMBER.md).

On PCs that use VS Code, Varro attaches through the same supervisor-managed
loopback health gate to the shared OpenCode service:
`VS Code/Varro → gate → OpenCode service`, alongside
`Desktop/TUI → OpenCode service`. The gate is default-on and never starts,
restarts, or replaces the backend. If the relay is unavailable, Varro can still
open and browse local sessions; while the local gateway is running, a submitted
prompt stays loading inside the gateway's recovery window. Install Varro in a
dedicated profile, keep
`varro.server.port` at `18789` with `autoStart` and `autoUpdate` off, then launch
that profile. See the [Varro quick
integration](docs/VARRO_VSCODE.md#quick-integration) for the full sequence.
OpenChamber and Varro can attach at the same time.

### Security and limitations

- Trust the remote host with request content and forwarded provider credentials.
  This is a single-tenant relay, not a shared public service.
- Use SSH or verified HTTPS. Do not expose a plaintext listener publicly.
- Cache files, temporary spools, and diagnostic captures contain plaintext.
  Dashboard request capture is enabled by default; use `--capture-dir ""` to
  disable it. See [dashboard security](docs/DASHBOARD.md).
- Keep tokens, configuration, and logs outside Git, either outside the checkout
  or in ignored `.runtime/`. Never commit secrets or place tokens in URLs.
- A cold or lost cache requires uploading missing content again. Storage is
  bounded but not automatically evicted; capacity failures stop requests rather
  than bypassing the relay.

## 5 - Instructions to install

Installation has three core parts: build the local tool and dashboard, set up an
existing trusted remote host, and enable the OpenCode plugin. Varro in VS Code
and OpenChamber Desktop are optional frontends for the same shared OpenCode
service; both frontend applications are opened explicitly through the system
controls.

### Requirements

- **Build:** Go 1.24+ in a Linux/POSIX environment.
- **Dashboard:** Python 3, Node.js 22.22.2+, pnpm 11+, and cached dependencies for
  [offline installation](docs/DASHBOARD.md#build-entirely-offline).
- **Launcher:** uv and an existing Python 3.14 installation for the checkout workflow.
  The optional installed `deltarelay` command pins that interpreter and does not
  need uv at runtime. Downloads are disabled.
- **Remote setup:** An existing trusted Linux amd64/arm64 computer with Python 3,
  noninteractive SSH authentication, and a trusted host key.
- **OpenCode integration:** OpenCode V2, a working provider connection, and Node.js
  22+. The plugin has no npm dependencies. The current Debian/Ubuntu package
  installs the CLI at `/usr/share/opencode/opencode-cli` and Desktop at
  `/usr/bin/opencode`; see [OpenCode CLI location](docs/SETUP.md#opencode-cli-location).
- **Frontend:** OpenCode Desktop, TUI, or the optional OpenChamber Desktop. All
  attach to the same OpenCode service.
- **Varro integration (optional):** VS Code 1.107+ and a Varro build with
  attach-only/v2 support (0.34.6 was checked). The supervisor starts the shared
  loopback gate; Varro must not manage a separate OpenCode server.
- **OpenChamber integration (optional):** Ubuntu/Debian with a graphical session,
  OpenChamber Desktop 2.12.1 from the official `.deb`, `curl`, and a private local
  token. The supervisor gate and OpenCode service must be healthy. The package
  does not configure or start OpenChamber by itself.

### Build and first-time setup

```sh
git clone https://github.com/BritoAlv/deltarelay.git
cd deltarelay
go build -trimpath -o bin/deltarelay ./cmd/deltarelay
```

To install the `deltarelay` command in `~/.local/bin` and use it from any
directory, run `uv run ./deltarelay install-cli`; see
[Manage DeltaRelay from the terminal](#manage-deltarelay-from-the-terminal).

To set up from the terminal:

```sh
uv run ./deltarelay start --no-dashboard --no-frontend
uv run ./deltarelay setup user@your-host '~/.local/share/deltarelay' --wait
```

To use the web setup form, prepare the [dashboard dependencies](docs/DASHBOARD.md)
and start the launcher with the dashboard enabled:

```sh
uv run ./deltarelay start --no-frontend
```

Open **http://127.0.0.1:8790/controls → Set up remote computer** and enter its
SSH address and a new private remote directory. Setup builds and transfers the
relay and saves private credentials and connection configuration.
It does not create machines, install system packages, or provision public TLS.
See the [remote setup guide](docs/REMOTE_SETUP.md).

Next, follow the [OpenCode setup guide](docs/SETUP.md) to enable the plugin and
verify routing. **Building the project or setting up a host does not activate the
plugin.** That guide also covers manual setup and direct HTTPS.

To use Varro in VS Code, install it in a dedicated profile and point it at the
gate as described in [Varro + VS Code](docs/VARRO_VSCODE.md). The supervisor
starts the gate by default; you do not run a separate gate command. The
dashboard's **Open** action can launch VS Code — an empty window by default, or
the configured Varro profile — once `vscode.open_command` is set.

To use OpenChamber Desktop, install the official `.deb`, verify its SHA-256, add
`components.openchamber` to the private supervisor configuration, and restart
the supervisor. When configured, it is listed as a managed component but is
opened explicitly with its component control or `./deltarelay component start openchamber`.
Normal startup and **Start system** never open either OpenChamber or OpenCode Desktop.
See [OpenChamber + DeltaRelay](docs/OPENCHAMBER.md).

## 6 - Instructions to run

### Start an existing installation

After completing setup and enabling the OpenCode plugin, run the following from
your DeltaRelay checkout to start your existing deployment:

```sh
cd /path/to/deltarelay
uv run ./deltarelay start
```

By default, startup reads
`${XDG_CONFIG_HOME:-$HOME/.config}/deltarelay/supervisor.json`. If you saved your
configuration elsewhere, specify its path instead:

```sh
uv run ./deltarelay start --config /private/supervisor.json
```

Replace `/private/supervisor.json` with your actual configuration file. To start
the local controls and network recovery without launching OpenCode, add
`--no-frontend` to either command. `--no-desktop` remains a supported alias.
Either flag skips the initial OpenCode launch and leaves it out of automatic
startup; frontend applications are always manual-only and are never opened by
normal startup or **Start system**. It does not stop an already running
frontend and does not disable the shared frontend health gate, which still
starts with the supervisor and never starts or restarts the OpenCode backend.

Open **http://127.0.0.1:8790/controls** (or your configured dashboard address) to
check connection status. Local startup readiness does not guarantee that the
remote host is connected. You do not need to repeat remote setup for normal
startup; credentials and Desktop profiles are not included in a fresh clone.
See [supervision and controls](docs/SUPERVISION.md) for configuration and service
management details.

### Manage DeltaRelay from the terminal

Install a `deltarelay` command once (no package index, root access, or network
required):

```sh
uv run ./deltarelay install-cli
```

The installer writes a small launcher to `~/.local/bin/deltarelay` that points at
this checkout and the underlying Python 3 interpreter used for installation.
Ensure that directory is on `PATH`:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

Add that line to your shell profile to keep it. Both forms now use the same
checkout, supervisor, and private configuration:

```sh
deltarelay start --no-dashboard
deltarelay status
deltarelay health --json

# Still available from the checkout:
uv run ./deltarelay status
```

This mode skips the dashboard server and web build on startup. The CLI and dashboard
share one system API for component actions, recovery settings, and health diagnostics.
Use `status --watch` for live status, `resume --wait` to start an intentionally
stopped system, and `component restart gateway --wait` for a targeted restart.
See [the CLI and system API reference](docs/SUPERVISION.md#terminal-controls).

Re-run `install-cli` after moving the checkout or changing Python. Use
`install-cli --bin-dir DIR`, `--name NAME`, `--python PATH`, or `--uninstall`
as needed. The installer refuses to replace a file it does not manage. If
`~/.local/bin/deltarelay` is already the Go gateway binary used by the optional
systemd unit, either install the CLI with another name or point the unit at the
checkout's absolute `bin/deltarelay`.

To stop managed local services, use **Shut down system…** in System controls
or the same operation from a script. If the remote provider supports power
management, this also requests and confirms remote shutdown:

```sh
uv run ./deltarelay stop --yes
```

This disables automatic reconnect and wake before cancelling recovery and stopping
the tunnel. With a provider that can stop the remote computer, a shutdown timeout
is reported as unconfirmed and compute charges may continue. See
[remote shutdown](docs/REMOTE_PROFILES.md#remote-shutdown).

### Optional: quick local trial without a model account

No model account is needed. Set the **same long random token** in both terminals
(generate one with `openssl rand -hex 32`).

Terminal 1:

```sh
export DELTARELAY_TOKEN='<same-long-random-token>'
./bin/deltarelay serve --data ./data --listen 127.0.0.1:8787
```

Terminal 2, using any request-body file:

```sh
export DELTARELAY_TOKEN='<same-long-random-token>'
./bin/deltarelay sync --input request.json
./bin/deltarelay sync --input request.json
```

The second sync should report `uploaded_chunks: 0`; control metadata is still
sent. To check the reconstructed body yourself, use the `hash` returned by sync:

```sh
./bin/deltarelay fetch --hash '<hash-from-sync>' --output reconstructed.json
sha256sum request.json reconstructed.json
cmp request.json reconstructed.json
```

The SHA-256 values should match, and `cmp` should exit successfully with no output.
Use a new output path: `fetch` refuses to overwrite an existing file. Change the
input and sync again to measure reuse; use a subcommand's `-h` for options.

## Development

For the issue, worktree, branch, verification and delivery process, see
[development workflow](DEVELOPMENT_WORKFLOW.md). Behavior changes follow the
issue and worktree flow; documentation-only changes can go directly to `dev`.

For the manual `.release` build, production and isolated development profiles,
the portable tarball, and the source/release parity workflow, see
[releases and profiles](docs/RELEASE.md). Production and development share the
same release binaries and select their ports, state, and remote through
`--config`.
A release uses `bin/deltarelay` as a native launcher for the packaged
`bin/deltarelay-python` bundle; the launcher clears inherited PyInstaller
`_MEI` state, so no shell wrapper outside `.release` is needed.

Run the complete offline test matrix with:

```sh
make verify
```

This requires the cached dashboard dependencies and a C compiler for Go race
tests. It is the merge gate before a feature reaches `dev`. Tests use local
services and mock providers, not real model accounts. Installed-OpenCode tests
(`make opencode-test`) and performance comparisons (`make baseline-benchmark`)
are opt-in.

## Documentation

- [Development workflow](DEVELOPMENT_WORKFLOW.md)
- [OpenCode Desktop and remote computer setup](docs/SETUP.md)
- [OpenChamber + DeltaRelay](docs/OPENCHAMBER.md)
- [Varro + VS Code integration](docs/VARRO_VSCODE.md)
- [Automatic remote setup](docs/REMOTE_SETUP.md)
- [Per-host profiles](docs/REMOTE_PROFILES.md)
- [Dashboard, offline builds, and measurements](docs/DASHBOARD.md)
- [Automatic recovery and service controls](docs/SUPERVISION.md)
- [Architecture](docs/ARCHITECTURE.md)
- [Protocol, storage, limits, and recovery](docs/PROTOCOL.md)
- [Remote-host providers](docs/REMOTE_PROVIDERS.md)
- [Recovery acceptance testing](docs/RECOVERY_TESTING.md)

## Limitations

### Client integration

DeltaRelay is currently designed for **OpenCode V2, including OpenCode Desktop
and OpenChamber as a desktop frontend**. The installation instructions and
plugin integration target this service. OpenChamber and Varro are frontends, not
separate relay integrations.

The relay's underlying protocol is provider-independent, but that does **not**
make it a drop-in replacement for every coding agent or chat interface. Clients
such as **Claude Code, Codex CLI, and Pi** could potentially use the same approach,
but would need a compatible integration that routes their requests through
DeltaRelay and correctly handles response delivery, authentication, streaming,
and recovery.

**Compatibility with these other clients is not currently established.** Do not
assume that changing their provider URL alone is sufficient.

## License

Copyright (C) 2026 DeltaRelay contributors.

GPL-3.0-only. See [`LICENSE`](LICENSE), [`COPYRIGHT`](COPYRIGHT), and
[`THIRD_PARTY_NOTICES`](THIRD_PARTY_NOTICES).
