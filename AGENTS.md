# AGENTS.md

## Project

DeltaRelay is a Go relay and local gateway for OpenCode on slow or unstable
connections, with a static Astro dashboard, a Python supervisor and release
layer, and an OpenCode V2 plugin. Production and an isolated test profile share
the release binaries and select ports, state, and remote hosts through
`--config`.

Key paths:

- `cmd/deltarelay` — CLI, composition root, and HTTP listener lifecycle.
- `internal/` — protocol, chunking, client, store, journal, mailbox, server,
  gateway, gate, dashboard, inspection, telemetry, and usage packages.
- `web/` — static Astro dashboard, browser scripts, and DOM-level tests.
- `deploy/` — Python supervisor, providers, remote recovery helpers, and
  release and runtime support.
- `integration/opencode/` — OpenCode V2 plugin and its Node tests.
- `tools/release.py` — manual release builder.
- `testdata/contracts/` — sanitized cross-language fixtures.
- `docs/` — architecture, protocol, release, dashboard, and operations guides.

`README.md` explains the product and setup. `docs/ARCHITECTURE.md` owns package
boundaries and dependency direction; `docs/PROTOCOL.md` owns the relay contract;
`docs/RELEASE.md` owns releases, profiles, and release-mode operation.

## Build, test, lint

```bash
make build       # bin/deltarelay
make test        # go test ./...
make race        # go test -race ./...
make vet         # go vet ./...
make verify      # complete offline matrix
```

`make verify` is the merge gate. It includes the dashboard install, build, type
checks, unit and browser smoke tests, plugin tests, Python supervision tests, and
`git diff --check`. It uses the offline pnpm store and mock providers only; never
real accounts, private profiles, or live deployments. The store and a C compiler
must already be available. The installed-OpenCode test (`make opencode-test`) and
the performance benchmark (`make baseline-benchmark`) are separate opt-ins.

Keep `pnpm-lock.yaml` and `uv.lock` committed when dependencies change. The Go
runtime is standard-library-only.

## Dashboard changes

Install the pinned dashboard dependencies once per checkout or worktree with
`make dashboard-install`; it never downloads because pnpm runs offline. Use
`make dashboard-test` for type and unit tests and `make dashboard-browser-test`
for the happy-dom smoke tests. These tests render static pages into a
lightweight DOM and do not replace a real-browser check.

For hot-reloaded assets, run the Go dashboard without assets and `pnpm dev` in a
second terminal as described in [docs/DASHBOARD.md](docs/DASHBOARD.md). Keep the
credential-bearing API in Go, bind the development server to loopback, and never
put tokens in URLs or browser-side environment variables. Update
`docs/DASHBOARD.md` when routes, metrics, retention, or visible behavior change.

## Release safety

`main` is the stable branch and the source of release builds; `dev` is the
integration branch. Production runs from `.release` in the main checkout. Always
run `make release` or `make release-local` from the main checkout on `main`,
never from a feature worktree: each worktree has its own ignored `.release` and
cannot update production.

A release switches `.release/current` atomically but does not disturb running
services; restart the affected services to apply it. Use the isolated
development profile at `.runtime/profiles/release-test/config/supervisor.toml`,
never the production profile, for source-mode runs and manual checks.
`.release/`, `.runtime/`, `.venv-release/`, `bin/`, `web/dist/`, `dist/`, and
`node_modules/` are machine state and git-ignored.

## Privacy and repository hygiene

Tests use local services and mocked providers. Keep secrets, tokens, private
profiles, and runtime state under `.runtime/` or `.release/`; never commit them.
Tracked files must not contain local home paths; use relative paths, `$PWD`, or
placeholders in examples. Before publishing, run `git grep -n "/home/$(id -un)/"`
and `git status --short`.

## Git workflow

Commit messages follow Conventional Commits, for example
`feat(dashboard): ...`, `fix(gateway): ...`, or `docs: ...`.

Documentation-only changes can be committed directly to `dev`; behavior
changes follow the issue and worktree flow. To know how to do the development
workflow, read [`DEVELOPMENT_WORKFLOW.md`](DEVELOPMENT_WORKFLOW.md).
