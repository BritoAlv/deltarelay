# Development workflow

Every behavior change (feature, fix or refactor) has a Gitea issue that records
its plan and the commits that delivered it. Implement it in a git worktree
created from `dev`, merge the feature branch back into `dev`, deliver `dev` to
`main`, then close the issue with the commit trail. Documentation-only changes
may be committed directly to `dev`; the issue and worktree steps are for
behavior changes.

The Gitea project is the `origin` remote (`localhost:3000`). The `backup` GitHub
remote is a publishing mirror; it is not used for issues or day-to-day delivery.

## 1. Open the tracking issue

Open an issue in the repository's Gitea project once the plan is ready. Derive
the issue page from the `origin` remote instead of hardcoding an instance URL:

```bash
remote=$(git remote get-url origin)
echo "${remote%.git}/issues/new"
```

If `origin` is an SSH remote (`git@host:owner/repo.git`), open the equivalent
`https://host/owner/repo/issues/new` in the browser.

Paste the plan into the description:

- the problem or goal and why it matters,
- the proposed approach and the alternatives that were ruled out,
- the Go packages, `web/` application areas, `deploy/` scripts, or docs expected
  to change,
- how the change will be verified (commands, tests, manual walkthrough),
- anything explicitly out of scope.

Use the eventual commit summary as the title, for example
`feat(dashboard): show the running build in the footer` or
`fix(gateway): reject invalid targets`. The issue stays open until the work is
merged and pushed.

## 2. Create the worktree

Keep worktrees under the runtime directory, outside the main checkout:

```bash
repo_name="$(basename "$(git rev-parse --show-toplevel)")"
runtime_dir="${XDG_STATE_HOME:-$HOME/.local/state}/$repo_name"
worktree="$runtime_dir/worktrees/$repo_name-<feature>"

git fetch origin
git switch dev
git pull --ff-only origin dev
mkdir -p "$runtime_dir/worktrees"
git worktree add "$worktree" -b feature/<feature> dev
```

`$XDG_STATE_HOME` is the runtime area of the active OpenCode/OpenChamber
profile, so the worktree lands under that profile instead of next to the main
checkout.

Move the OpenCode session to the new worktree, so OpenChamber registers it as
its own project:

```text
session.move({ directory: "<absolute worktree path>" })
```

`opencode.session.move` is the Code Mode tool; the SDK exposes the same
operation as `session.move`. The move applies at the next safe boundary, so
check the session directory before running destination-dependent commands.

## 3. Implement and verify

Development uses Node `26.15.1` (pinned in `.nvmrc`) and `pnpm` 12.30.1 with the
shared pnpm v11 store. The project supports Node `>=22.22.2` and pnpm `>=11`
(declared in `package.json`). Work inside the worktree. The first build installs
the pinned dashboard dependencies from the offline pnpm store:

```bash
cd "$worktree"
nvm use
make verify
```

`make verify` is the merge gate. It builds the Go binary, runs the race tests and
vet, exercises the OpenCode plugin and Python supervision tests, installs and
tests the dashboard, runs the static build and browser smoke tests, and checks
whitespace. It uses local services and mock providers only; it never uses real
accounts or live deployments. It requires the cached pnpm store and a C
compiler for the race tests.

Use narrower commands while iterating:

```bash
make build
make test
make race
make vet
make plugin-test
make recovery-test
make dashboard-test
make dashboard-browser-test
git diff --check
```

`make opencode-test` (installed OpenCode) and `make baseline-benchmark`
(performance) are separate opt-ins, not part of `make verify`.

Never develop against the production profile. The repository keeps a separate
development profile at `.runtime/profiles/release-test/config/supervisor.toml`
with its own configuration, tokens, database, runtime state, ports, and remote
directory. Point source-mode runs and manual checks at it:

```bash
main_checkout="$(git worktree list --porcelain | sed -n '1s/^worktree //p')"
./startup.sh --config "$main_checkout/.runtime/profiles/release-test/config/supervisor.toml"
```

The production profile under `.release/config/deltarelay` must stay undisturbed.
Stop a running development stack before starting the worktree build against the
same profile. Alternatively create a private copy under the worktree's ignored
`.runtime/`. Never commit profile files, tokens, or state.

`bin/`, `node_modules/`, `web/dist/`, `dist/`, `.release/`, `.runtime/` and
`.venv-release/` are per-checkout, so a fresh worktree starts without them.
Production's `.release` and `.runtime` belong to the main checkout.

Commit with [Conventional Commits](https://www.conventionalcommits.org/) messages
that reference the issue, so the history points back to the plan:

```bash
git add <files>
git commit -m "feat(<scope>): describe the change" -m "Refs #<issue>"
```

If the implementation departs from the plan, add a comment to the issue
describing what changed and why; the issue is the memory of the work. Do not
commit generated binaries, `web/dist/`, `node_modules/`, `.release/`,
`.runtime/`, or secrets.

## 4. Merge into `dev`

From the main checkout:

```bash
cd <main-checkout>
git switch dev
git merge --no-ff feature/<feature> -m "merge: describe the change"
```

## 5. Deliver to `main`

Push `dev`, merge it into `main`, push `main`, and rebuild the release from the
main checkout:

```bash
git push origin dev

git switch main
git pull --ff-only origin main
git merge --no-ff dev -m "merge: describe the change"
git push origin main

make release
# or, without the portable tarball:
make release-local

git switch dev
```

Run `make release` from the main checkout on `main`; a worktree has its own
ignored `.release` and cannot update production. The first release on a machine
needs `make release-deps` once to create the pinned PyInstaller environment.

The build installs a new `.release/versions/<utc>-<sha>/`, switches
`.release/current` atomically, writes `dist/deltarelay-<id>-linux-amd64.tar.gz`,
and keeps the last three versions. It never writes `.release/config` or
`.runtime`. Running services keep their current binaries until they are stopped
and started again; restart the affected services when you want production to
use the new build. The development profile shares the same release binaries.

Do not push the `backup` GitHub remote as part of delivery. Sync it separately
when publishing.

## 6. Close the issue and remove the worktree

Move the session back to the main checkout first, otherwise OpenChamber keeps a
project pointing at a deleted directory:

```text
session.move({ directory: "<main checkout>" })
```

Collect the commits that reference the issue, then remove the worktree (the
`$worktree` path from step 2) and the merged feature branch:

```bash
git log --oneline --grep="#<issue>" dev
git worktree remove "$worktree"
git branch -d feature/<feature>
```

Post the commits as the final issue comment, note the pull requests or
deviations, and close the issue. For example:

```text
Implemented in <feature-commit>, merged to dev in <dev-merge>,
delivered in <main-merge>.
```

A commit pushed to the default branch that says `Closes #<issue>` also closes
the issue automatically, but the closing comment keeps the trail readable.

`git worktree remove` refuses a dirty worktree; commit or stash its changes
first. If the feature is dropped instead of merged, close the issue as
cancelled, move the session back, remove the worktree with
`git worktree remove --force` and delete the branch with `git branch -D`.
