# Remote computer profiles

DeltaRelay keeps one private connection profile per remote computer.
Switching computers changes a single active-profile pointer. The shared OpenCode
profile, local token, gateway address, and plugin configuration stay the same.

Everything described here is private runtime state. Keep the profile root
outside Git and never commit tokens, identity pins, captures, or host names.

## Layout

```text
.runtime/
  local-profile/                  # shared local profile: OpenCode, frontends, control
    dashboard-stats.json          # shared history manifest (+ .segments/)
    captures/                     # request evidence for every host
    openchamber/                  # optional OpenChamber app/desktop state
  current -> remote-hosts/alpha   # active remote computer
  remote-hosts/
    alpha/
      provider.json               # settings for the configured connection provider
      relay.token                 # shared PC <-> remote relay secret
      state/relay-state.json      # pinned remote relay identity
    beta/
      ...
```

New layouts use `.runtime/remote-hosts/`. An existing `.runtime/current`
pointer to a private profile directory can keep using that directory in place.
Keep the configured shared `profile` path even if you change connection profiles.

- `provider.json`, `relay.token`, `state/relay-state.json`, and the state
  directory are private regular files/directories (`0600` files, `0700`
  directories).
- Dashboard history is **not** per host. The gateway writes one shared
  `dashboard-stats.json` and capture directory in the shared local profile,
  labelling each session, request, and traffic bucket with the active host.
  Switching hosts therefore accumulates history instead of resetting it, and
  the dashboard can filter retained data by host.
- `relay.token` and `state/relay-state.json` are still per host and must never be
  shared between profiles. A relay identity belongs to exactly one deployment.
- The shared local profile contains `local.token`, `upstreams.json`, the
  OpenCode and frontend configuration, supervisor journals, dashboard history,
  and request captures. It is not tied to a remote host.
- If OpenChamber is configured, its app/desktop state lives under the supervisor
  `profile` directory's `openchamber/` (shown in the shared local profile above;
  see [OpenChamber + DeltaRelay](OPENCHAMBER.md#isolated-state)). It contains
  frontend-local projects, folder trust, cookies, and device keys, not the
  DeltaRelay relay identity. Switching hosts with `use` does not move or delete
  it; do not copy it into another profile or publish it.

On first start after an upgrade, the supervisor imports any older per-host
`stats.json` and `captures/` files into the shared history once, renames the
source statistics files with a `merged-` suffix, and leaves them as backups.

The supervisor configuration points through the pointer:

```json
{
  "relay_token_file": "/absolute/path/.runtime/current/relay.token",
  "relay_state_file": "/absolute/path/.runtime/current/state/relay-state.json",
  "remote": {
    "command": ["/usr/bin/python3", "-B", "/absolute/path/deploy/providers/ssh.py"],
    "config_file": "/absolute/path/.runtime/current/provider.json"
  },
  "components": {
    "gateway": {
      "command": [
        "/absolute/path/bin/deltarelay", "gateway",
        "--token-file", "/absolute/path/.runtime/current/relay.token",
        "--state-dir", "/absolute/path/.runtime/current/state",
        "--stats-file", "/absolute/path/.runtime/local-profile/dashboard-stats.json",
        "--capture-dir", "/absolute/path/.runtime/local-profile/captures",
        "--opencode-service-file", "/absolute/path/.local/state/opencode/service.json",
        "--history-host", "alpha"
      ]
    }
  }
}
```

Profiles selected by this supervisor use the same provider executable and local
relay URL. For example, each SSH profile can forward the same local port to a
different computer or remote port. See [provider settings](REMOTE_PROVIDERS.md).

## Selecting a profile

```sh
./deltarelay use --list
./deltarelay use alpha
```

`use` validates the target profile, stops only the local gateway and remote
connection, stops the local supervisor, atomically repoints `.runtime/current`,
then starts the local supervisor and verifies the new connection. It does not
stop the previous remote host or delete any profile.

To update the pointer without starting services:

```sh
./deltarelay use alpha --no-start
```

The default supervisor configuration is
`${XDG_CONFIG_HOME:-$HOME/.config}/deltarelay/supervisor.json`. Use `--config`
when the private supervisor file lives elsewhere.

## Remote shutdown

Use the dashboard **Shut down system…** action or the same operation from a
script:

```sh
./deltarelay stop --yes
# Stop the remote computer and its local tunnel, when the provider supports it:
./deltarelay stop --yes --remote-only
```

If the supervisor is not running, use the computer's own management interface
to shut it down. The command does not start the supervisor.

The command asks the running supervisor to persist stopped intent, disable
automatic reconnect and wake, cancel any recovery in progress, stop the local
tunnel, and, if the provider supports `host.stop`, request power-off and check
status until stopped. On timeout it reports that shutdown is unconfirmed and
compute charges may continue. Storage charges may continue after compute stops.
Resuming requires an explicit **Start system** or wake confirmation.

The bundled SSH and HTTPS providers do not control machine power. For those
connections, manage power separately from the supervisor.

## Creating a new profile

1. Complete remote setup for the new host, as described in
   [remote setup](REMOTE_SETUP.md), or install the relay manually as described
   in [OpenCode setup](SETUP.md).
2. Create `.runtime/remote-hosts/<name>/` with mode `0700` on both the root
   and the new profile directory. If `.runtime/current` already selects a
   profile, add the new one under the same private root.
3. Save the host's provider configuration as `provider.json` with mode `0600`.
4. Write a new `relay.token` and `state/relay-state.json` for that deployment
   with mode `0600`. Never reuse another host's token or identity.
5. Select it with `./deltarelay use <name>`.

Installing a relay or changing a profile does not activate the OpenCode plugin;
that remains a separate local step. See [OpenCode setup](SETUP.md).

## Security and cleanup

- Treat every profile as containing secrets: relay tokens, capture files, and
  request history. Keep the profile directory private and out of Git.
- A host's cache and saved responses live on the remote host, not in the local
  profile. Removing a local profile does not remove the remote deployment.
- Removing a profile is an explicit operator action. DeltaRelay never deletes
  profiles automatically.
- The dashboard request-capture directory contains plaintext prompts and
  responses. It is retained indefinitely by default. Use `--capture-dir ""` to
  disable captures, or set explicit `--capture-max-*` bounds, if that is not
  desired.
