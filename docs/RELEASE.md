# Releases, profiles, and development

DeltaRelay can run in two modes:

- **Source mode** — `uv run ./deltarelay ...` from a checkout. Use it for
  development, debugging, and tests.
- **Release mode** — `.release/current/bin/deltarelay ...`. Production and the
  isolated test instance use this mode. The release contains binaries, the
  packaged OpenCode plugin, and configuration; it does not need the source tree
  at runtime.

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
    plugin/opencode-deltarelay/  # packaged OpenCode plugin (package.json, index.mjs)
  config/deltarelay/
    supervisor.toml         # private production profile
    setup-provider.toml     # private SSH provider profile
```

`.release` is git-ignored and mode `0700`. It holds no captures, history,
tokens, or other runtime data; those stay under `.runtime`.

## Build and update

Run from a checkout on `main` with explicit output locations (the builder has
no output defaults):

```sh
make release-deps   # one-time: pinned PyInstaller in .venv-release
make release RELEASE_OUT=/path/to/.release RELEASE_DIST=/path/to/dist
make release-local RELEASE_OUT=/path/to/.release
```

`RELEASE_OUT` is the installed release root and `RELEASE_DIST` is the portable
tarball directory; both are required (`RELEASE_DIST` unless `release-local` is
used). The build compiles the dashboard into the Go engine, builds the Python
bundle with the embedded remote helpers, packages the OpenCode plugin, creates
`<out>/versions/<utc>-<sha>/`, switches `current` atomically, and keeps the last
three versions. It never writes the release configuration directory or
`.runtime`.

Running services keep their current version until restarted. Use the CLI to
start or stop them when you want to pick up a new build. Release profiles point
OpenCode at `<out>/current/plugin/opencode-deltarelay`; the source checkout is
not part of the release runtime.

The portable `<dist>/deltarelay-<id>-linux-amd64.tar.gz` contains the three
binaries, the packaged OpenCode plugin, and a README. It can be extracted
anywhere; first run creates release-local configuration and state.

## Profiles on this machine

| | Production | Development |
| --- | --- | --- |
| Config | `.release/config/deltarelay/supervisor.toml` | `.runtime/profiles/release-test/config/supervisor.toml` |
| Data | `.runtime/codespace-test` | `.runtime/profiles/release-test/state` |
| Dashboard | `8790` | `19790` |
| Gateway | `18788` | `19788` |
| Gate | `18789` | `19799` |
| Local tunnel | `18787` | `19787` |
| Remote | `/home/<user>/.local/share/deltarelay`, port `8787` | `/home/<user>/.local/share/deltarelay/release-test`, port `18787` |

Both profiles execute the same `.release/current` binaries. The development
profile has its own tokens, state, logs, ports, and remote directory. It reads
the production OpenCode service file read-only so gate/dashboard checks can run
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

Development:

```sh
.release/current/bin/deltarelay status --config .runtime/profiles/release-test/config/supervisor.toml
.release/current/bin/deltarelay start-local --config .runtime/profiles/release-test/config/supervisor.toml
.release/current/bin/deltarelay component recover relay --config .runtime/profiles/release-test/config/supervisor.toml --yes --wait
.release/current/bin/deltarelay stop-local --config .runtime/profiles/release-test/config/supervisor.toml --yes
```

The development stack is kept **off locally and remotely** and is ready to
start. Start the local services, then recover the remote development relay so
the tunnel can connect:

```sh
.release/current/bin/deltarelay start-local --config .runtime/profiles/release-test/config/supervisor.toml
.release/current/bin/deltarelay component recover relay --config .runtime/profiles/release-test/config/supervisor.toml --yes --wait
```

`stop-local` leaves the remote relay running, matching production semantics.
Stop the remote development relay explicitly:

```sh
ssh deltarelay-vps "pkill -f '[r]elease-test/deltarelay serve' || true"
```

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

To deliver changes, merge the feature branch into `dev`, push `dev`, merge `dev`
into `main`, push `main`, and build the release from the main checkout on
`main`:

```sh
git push origin dev
git push backup dev

git switch main
git pull --ff-only origin main
git merge --no-ff dev -m "merge: describe the change"
git push origin main
git push backup main

make release RELEASE_OUT=/path/to/.release RELEASE_DIST=/path/to/dist
# or, without the portable tarball:
make release-local RELEASE_OUT=/path/to/.release

git switch dev
```

Production's `.release` and `.runtime` stay in the main checkout; a feature
worktree has its own ignored copies and cannot update the live release. Both
`origin` and the `backup` GitHub remote are push targets for delivery.

Source mode remains available for debugging against the development profile:

```sh
uv run ./deltarelay start --config .runtime/profiles/release-test/config/supervisor.toml --no-frontend
```

`@engine`, `@assets`, `@provider-ssh`, and `@openchamber` resolve to the source
engine/assets/provider when run from source, and to the release bundle when run
from a release. Configuration files stay portable between the two.

## Configuration and path hygiene

- Keep secrets and machine state under `.runtime` or `.release/config`; both are
  git-ignored.
- Release profiles store the OpenCode plugin path and user workspace explicitly;
  they do not reference the source checkout. `setup.project` is source-mode-only
  and is omitted from release configuration.
- Tracked files and documentation must not contain local home paths. Use
  relative paths, `$PWD`, or placeholders in examples.
- Before publishing, check the tree:

  ```sh
  git grep -n "/home/$(id -un)/"
  git status --short
  ```

- Release builds and profile commands never rewrite production configuration.
  Update profile files only with an explicit profile/seed command.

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
