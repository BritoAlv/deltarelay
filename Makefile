.PHONY: build test race vet benchmark baseline-benchmark plugin-test plugin-config opencode-test recovery-test dashboard-install dashboard-build dashboard-test dashboard-browser-test install-cli uninstall-cli release release-deps release-local verify

build:
	go build -trimpath -o bin/deltarelay ./cmd/deltarelay

test:
	go test ./...

race:
	go test -race ./...

vet:
	go vet ./...

benchmark:
	go test ./internal/chunker -run '^$$' -bench BenchmarkSplit -benchmem

baseline-benchmark:
	go test ./internal/server -run '^$$' -bench '^BenchmarkGatewayRequestStartup$$' -benchtime=50x -count=3 -cpu=2 -benchmem

plugin-test:
	node --test integration/opencode/*.test.mjs

plugin-config:
	node integration/opencode/config.mjs

recovery-test:
	python3 -B -m unittest discover -s deploy -p 'test_*.py'

opencode-test:
	DELTARELAY_TEST_OPENCODE=1 go test -v ./internal/gateway -run TestInstalledOpenCodePlugin -count=1

dashboard-install:
	pnpm install --offline --frozen-lockfile --trust-lockfile

dashboard-build:
	pnpm build

dashboard-test:
	pnpm check
	pnpm test

dashboard-browser-test:
	pnpm test:browser

install-cli:
	uv run ./deltarelay install-cli

uninstall-cli:
	uv run ./deltarelay install-cli --uninstall

# Manual release: requires explicit RELEASE_OUT and RELEASE_DIST paths; no
# output defaults. Never writes bin/ or a production checkout.
release:
	python3 tools/release.py --out "$(RELEASE_OUT)" --dist "$(RELEASE_DIST)"

# Same build without the portable tarball; requires explicit RELEASE_OUT.
release-local:
	python3 tools/release.py --out "$(RELEASE_OUT)" --skip-dist

# Isolated, pinned PyInstaller environment used by tools/release.py.
release-deps:
	uv venv .venv-release --no-config
	uv pip install --python .venv-release/bin/python --no-config -r tools/release-requirements.txt

# Full offline matrix. Requires Go, Node, Python, and the documented pnpm
# offline store; never uses real accounts, private profiles, or live services.
# Optional installed-OpenCode (make opencode-test) and performance
# (make baseline-benchmark) checks stay separate.
verify:
	$(MAKE) build
	$(MAKE) race
	$(MAKE) vet
	$(MAKE) plugin-test
	DELTARELAY_RECOVERY_TEST_BINARY="$(CURDIR)/bin/deltarelay" $(MAKE) recovery-test
	$(MAKE) dashboard-install
	$(MAKE) dashboard-build
	$(MAKE) dashboard-test
	$(MAKE) dashboard-browser-test
	git diff --check
