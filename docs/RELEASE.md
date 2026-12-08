# Manual releases and isolated profiles

DeltaRelay can run from a self-contained release instead of the source checkout.
The release contains three binaries and TOML configuration; it does not need
the source tree at runtime.

## Build a release

```sh
make release-deps   # one-time: pinned PyInstaller in .venv-release
make release        # .release/versions/<id>/bin/{deltarelay,deltarelay-python,deltarelay-engine}
                    # plus dist/deltarelay-<id>-linux-amd64.tar.gz
make release-local  # same, without the portable tarball
```

Run the build from a source checkout. It builds the dashboard into `web/dist`
so the Go engine can embed it; it never writes `bin/` and never restarts a
running supervisor.

The production checkout uses the same command to update its own `.release`
directory. A separate development worktree can build a test release with:

```sh
python3 tools/release.py --out .release-test --dist .release-dist \
  --version-id test
```

`.release/config/` is never rewritten by a release build. Update it only with
an explicit profile/seed command.

## Profiles

Configurations are TOML. A profile is selected with `--config`; the same
binaries serve every profile.

This machine has two profiles:

- **production** — `.release/config/deltarelay/supervisor.toml`, state under
  `.runtime/codespace-test`, ports `8790/18788/18789/18787`, remote relay on
  `8787`.
- **release-test** — `.runtime/profiles/release-test/config/supervisor.toml`,
  separate state/tokens, ports `19790/19788/19799/19787`, isolated remote
  directory `/root/.local/share/deltarelay/release-test` on port `18787`.

The desktop launcher exposes both as **DeltaRelay Web** and
**DeltaRelay Test**. Use the release launcher directly; it is the command:

```sh
.release/current/bin/deltarelay status --config <profile>/supervisor.toml
.release/current/bin/deltarelay start  --config <profile>/supervisor.toml --no-frontend
```

Local start/stop pairs are available without touching OpenCode or the remote
host:

```sh
.release/current/bin/deltarelay stop-local  --config <profile>/supervisor.toml --yes
.release/current/bin/deltarelay start-local --config <profile>/supervisor.toml
```

For the test bundle, replace `.release` with `.release-test`.

A missing explicit config path is initialized on first `start`. Use separate
config directories for separate tokens/state, and choose non-conflicting ports
when running profiles at the same time.

## Portable installation

The `dist/` tarball contains only:

```text
bin/deltarelay
bin/deltarelay-python
bin/deltarelay-engine
README.txt
```

`bin/deltarelay` is a native launcher. It removes inherited PyInstaller
`_PYI_*`, `_MEIPASS`, `PYTHONHOME`, and `PYTHONPATH` variables, strips only
`_MEI` entries from `LD_LIBRARY_PATH`, sets
`PYINSTALLER_RESET_ENVIRONMENT=1`, and then executes its sibling
`bin/deltarelay-python`. This makes the launcher safe even when an OpenCode
shell was started by an older release supervisor and still carries a stale
runtime path.

Extract it anywhere and run `bin/deltarelay start`. First run creates
`config/` and `state/` under the extracted folder and opens the dashboard for
remote setup. The local machine does not need Python, Go, Node, or the source
checkout. The remote machine needs Linux and SSH; the embedded Go installer and
recovery helper mean it does not need Python.

## Source development

The same test profile can run from source for development:

```sh
uv run ./deltarelay start \
  --config .runtime/profiles/release-test/config/supervisor.toml \
  --no-frontend
```

`@engine`, `@assets`, `@provider-ssh`, and `@openchamber` placeholders resolve
to the source engine/assets/provider when run from source, and to the release
bundle when run from a release. Configuration files remain portable between
the two.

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

## Cutover and rollback

`tools/cutover.py` performs the local source-to-release cutover with a dry-run
by default. The cutover restarts the local gateway, so it can disconnect the
OpenCode session that starts it. Run the detached form from a real terminal:

```sh
setsid -f python3 tools/cutover.py --execute >/dev/null 2>&1
```

It writes a log and result under the release root. The old source configuration
is preserved in the project at
`.runtime/codespace-test/backups/home-config-before-release/deltarelay/supervisor.json`;
the source launcher at `./deltarelay` is the rollback path. Nothing needs to
remain under `~/.config/deltarelay`.

The release launcher inside `bin/` clears inherited PyInstaller
`_MEI`/`LD_LIBRARY_PATH` variables before executing the bundle. No wrapper
outside the release is required. A stale `_MEI` path in a shell started by an
older supervisor is harmless: the launcher discards it before Python starts.
The frozen `install-cli` command, if used, creates a symlink to
`.release/current/bin/deltarelay` rather than to the Python bundle.
