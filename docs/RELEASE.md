# Releases, profiles, and development

DeltaRelay can run in two modes:

- **Source mode** — `uv run ./deltarelay ...` from a checkout. Use it for
  development, debugging, and tests.
- **Release mode** — `.release/current/bin/deltarelay ...`. Production and the
  isolated test instance use this mode. The release contains only binaries and
  configuration; it does not need the source tree at runtime.

Both modes read the same portable TOML configuration. The selected profile
(`--config`) decides the ports, tokens, data directories, and remote host.

## Release layout

```text
.release/
  current -> versions/<utc>-<sha>/
  versions/<utc>-<sha>/
    bin/deltarelay          # native launcher; clears inherited PyInstaller state
    bin/deltarelay-python   # PyInstaller bundle: CLI, supervisor, SSH provider, OpenChamber
    bin/deltarelay-engine   # Go engine: dashboard (embedded), gate, gateway, relay
  config/deltarelay/
    supervisor.toml         # private production profile
    setup-provider.toml     # private SSH provider profile
```

`.release` is git-ignored and mode `0700`. It holds no captures, history,
tokens, or other runtime data; those stay under `.runtime`.

## Build and update

Run from a checkout on `main`:

```sh
make release-deps   # one-time: pinned PyInstaller in .venv-release
make release        # installs a new version and writes dist/
make release-local  # same, without the portable tarball
```

The build compiles the dashboard into the Go engine, builds the Python bundle
with the embedded remote helpers, creates `.release/versions/<utc>-<sha>/`,
switches `current` atomically, and keeps the last three versions. It never
writes `.release/config` or `.runtime`.

Running services keep their current version until restarted. Start/stop through
devlaunch or the CLI when you want to pick up a new build.

The portable `dist/deltarelay-<id>-linux-amd64.tar.gz` contains only the three
binaries and a README. It can be extracted anywhere; first run creates
release-local configuration and state.

## Profiles on this machine

| | Production | Test |
| --- | --- | --- |
| Config | `.release/config/deltarelay/supervisor.toml` | `.runtime/profiles/release-test/config/supervisor.toml` |
| Data | `.runtime/codespace-test` | `.runtime/profiles/release-test/state` |
| Dashboard | `8790` | `19790` |
| Gateway | `18788` | `19788` |
| Gate | `18789` | `19799` |
| Local tunnel | `18787` | `19787` |
| Remote | `/root/.local/share/deltarelay`, port `8787` | `/root/.local/share/deltarelay/release-test`, port `18787` |

Both profiles execute the same `.release/current` binaries. They have separate
tokens, state, logs, ports, and remote directories. The test profile reads the
production OpenCode service file read-only so gate/dashboard checks can run
without another OpenCode instance.

## Start and stop

Production:

```sh
.release/current/bin/deltarelay status --config .release/config/deltarelay/supervisor.toml
.release/current/bin/deltarelay start-local --config .release/config/deltarelay/supervisor.toml
.release/current/bin/deltarelay stop-local --config .release/config/deltarelay/supervisor.toml --yes
```

`start-local` / `stop-local` control the supervisor, dashboard, gate, gateway,
and tunnel. They do not start or stop OpenCode, the desktop frontend, or the
remote relay. Production therefore keeps OpenCode and the VPS relay running
when the local web entry is stopped.

Test:

```sh
.release/current/bin/deltarelay status --config .runtime/profiles/release-test/config/supervisor.toml
.release/current/bin/deltarelay start-local --config .runtime/profiles/release-test/config/supervisor.toml
.release/current/bin/deltarelay component recover relay --config .runtime/profiles/release-test/config/supervisor.toml --yes --wait
.release/current/bin/deltarelay stop-local --config .runtime/profiles/release-test/config/supervisor.toml --yes
```

The test stack is kept **off locally and remotely** and is ready to start. It
has no devlaunch entry. Start the local services, then recover the remote test
relay so the tunnel can connect:

```sh
.release/current/bin/deltarelay start-local --config .runtime/profiles/release-test/config/supervisor.toml
.release/current/bin/deltarelay component recover relay --config .runtime/profiles/release-test/config/supervisor.toml --yes --wait
```

`stop-local` leaves the remote relay running, matching production semantics.
Stop the remote test relay explicitly:

```sh
ssh deltarelay-vps "pkill -f '[r]elease-test/deltarelay serve' || true"
```

An optional devlaunch manifest is kept at
`.runtime/profiles/release-test/devlaunch.toml`. Apply it only if you want a
**DeltaRelay Test** desktop entry; applying it from a tool session and from the
desktop requires the two-store command shown below.

Devlaunch entries:

- **DeltaRelay Web** — production profile; starts/stops local services.

## Remote installation

Remote helpers are Go binaries embedded in the release. The remote machine
needs Linux and SSH only; no Python, Go, Node, or source checkout.

- `deltarelay-install` performs the one-time install from the setup archive and
  is removed afterwards.
- `deltarelay-recover` remains on the remote and starts/checks/restarts the
  relay. The provider's start and restart commands call it.

New or replacement profiles can be installed with:

```sh
.release/current/bin/deltarelay setup <ssh-host> <remote-directory> \
  --ssh-port 22 --remote-port <port> --config <profile>/supervisor.toml --wait
```

## Development and production

`main` is the stable branch and the source of release builds. `dev` is the
integration branch for work in progress. They may point at the same commit when
nothing is pending.

Because production runs from `.release`, editing tracked source files does not
affect the live services. The checkout is safe for development even while
production is connected.

For risky or long-running work, use a temporary worktree so the main checkout
and its build outputs stay untouched:

```sh
git worktree add ../deltarelay-work dev
cd ../deltarelay-work
# edit, build, test, commit
cd ../deltarelay
git worktree remove --force ../deltarelay-work
```

After merging into `dev`, merge `dev` into `main`, run `make release`, and
restart the components or the devlaunch entry. A release build does not disturb
running services.

Source mode remains available for debugging:

```sh
uv run ./deltarelay start --config .runtime/profiles/release-test/config/supervisor.toml --no-frontend
```

`@engine`, `@assets`, `@provider-ssh`, and `@openchamber` resolve to the source
engine/assets/provider when run from source, and to the release bundle when run
from a release. Configuration files stay portable between the two.

## Configuration and path hygiene

- Keep secrets and machine state under `.runtime` or `.release/config`; both are
  git-ignored.
- Tracked files and documentation must not contain local home paths. Use
  relative paths, `$PWD`, or placeholders in examples.
- Before publishing, check the tree:

  ```sh
  git grep -n "/home/$(id -un)/"
  git status --short
  ```

- Release builds and profile commands never rewrite production configuration.
  Update profile files only with an explicit profile/seed command.

## Devlaunch XDG store

`devlaunch` writes manifests and desktop entries under `XDG_DATA_HOME/devlaunch`.
An OpenCode tool session can set `XDG_DATA_HOME` to
`.runtime/codespace-test/profile/data`, while the desktop session reads
`~/.local/share/devlaunch`. Updating an entry from the tool session can
therefore update the wrong store.

Apply desktop entries with the XDG variables cleared:

```sh
env -u XDG_DATA_HOME -u XDG_CONFIG_HOME -u XDG_STATE_HOME \
  devlaunch apply --file <manifest>
```

Apply to both stores when a tool-session entry is also wanted.

## Rollback

The old source configuration is preserved at
`.runtime/codespace-test/backups/home-config-before-release/deltarelay/supervisor.json`.
The source launcher can start it if the release setup must be bypassed:

```sh
./startup.sh --config .runtime/codespace-test/backups/home-config-before-release/deltarelay/supervisor.json
```

To roll back a release build, point `current` at a previous version and restart
the services:

```sh
ln -sfn versions/<utc>-<sha> .release/current
```

The release launcher inside `bin/` clears inherited PyInstaller
`_MEI`/`LD_LIBRARY_PATH` variables before executing the Python bundle. No
wrapper outside the release is required. The frozen `install-cli` command, if
used, creates a symlink to `.release/current/bin/deltarelay` rather than to the
Python bundle.
