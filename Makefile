# vibe-rs build/run helpers for vibe/cli-rust/; run from this dir so `uv run vibe-app-server` resolves.
M = --manifest-path vibe/cli-rust/Cargo.toml
BIN = vibe/cli-rust/target/release/vibe-rs
# Extra cargo flags, e.g. CARGO_BUILD_FLAGS=--no-default-features to drop `voice`.
CARGO_BUILD_FLAGS ?=
# Cargo flags for the tested binary: without `voice`, as CI tests it (no audio devices), so goldens compare against the same feature set.
TEST_CARGO_FLAGS ?= --no-default-features
export VIBE_APP_SERVER_CWD = .

# Local overrides
-include Makefile.local

# Set HARNESS_SRC to a local harness checkout to launch the app-server against its
# editable source instead of the harness pinned in pyproject.toml (path relative to
# VIBE_APP_SERVER_CWD); the guard only activates when that checkout exists.
HARNESS_SRC ?=
HARNESS_EDITABLE = $(if $(HARNESS_SRC),$(if $(wildcard $(HARNESS_SRC)/pyproject.toml),--with-editable $(HARNESS_SRC) ,),)
start run release profile-stress: export VIBE_APP_SERVER_CMD = uv run --quiet --python cpython>=3.12+gil $(HARNESS_EDITABLE)vibe-app-server --cli-plugins

# Set QUIET=1 for quiet test output: nextest prints only failures and the
# summary, and the golden pytest run gets -q.
QUIET ?=
QUIET_FLAGS = $(if $(QUIET),-q,)
NEXTEST_QUIET = $(if $(QUIET),--status-level none --final-status-level fail,)

# CI: a `make nextest_archive` of the test binaries, which test_rust then runs
# instead of compiling them. It is extracted into vibe/cli-rust/target, where the
# binaries' compiled-in paths (env!("CARGO_BIN_EXE_vibe-rs")) point, so it only
# works in a checkout at the path it was built in.
NEXTEST_ARCHIVE ?=

.PHONY: start run build build_test build_debug release fmt fmt_check lint lint_test check clean sweep test test_rust nextest_archive test_golden store_golden profile-stress view-stress

# The golden snapshot pytest run, shared by `test` and `test_golden`.
GOLDEN_CMD = uv run --no-project --with "pyte==0.8.2" --with "rich==15.0.0" --with pytest --with pytest-timeout --with pytest-xdist \
	python -m pytest client-e2e/test_golden.py -n $(E2E_JOBS) --dist loadgroup --timeout 60 $(QUIET_FLAGS)
# Parallel workers (override with E2E_JOBS=N; loadgroup keeps a scenario's steps on one worker).
E2E_JOBS ?= 10

# `make run -- --resume`: make turns the args into goals, so swallow them with no-op rules.
RUN_ARGS = $(wordlist 2,$(words $(MAKECMDGOALS)),$(MAKECMDGOALS))
ifneq ($(filter start run release,$(firstword $(MAKECMDGOALS))),)
$(eval $(RUN_ARGS):;@:)
endif

start:          ## Run the prebuilt production binary directly
	$(BIN) $(RUN_ARGS)

run:            ## Debug build + run
	RUST_BACKTRACE=1 cargo run $(M) --bin vibe-rs -- $(RUN_ARGS)

release:        ## Optimized build + run via cargo
	cargo run $(M) --release --bin vibe-rs -- $(RUN_ARGS)

build:          ## Optimized release build only
	cargo build $(M) --release $(CARGO_BUILD_FLAGS)

build_test:     ## Release build in the CI configuration, used by every test target
	cargo build $(M) --release $(TEST_CARGO_FLAGS)

build_debug:    ## Debug build in the CI configuration, used by goldens when no release build exists
	cargo build $(M) --bins $(TEST_CARGO_FLAGS)

fmt:            ## Format
	cargo fmt $(M)

lint:           ## Clippy, warnings as errors
	cargo clippy $(M) --all-targets $(CARGO_BUILD_FLAGS) -- -D warnings

fmt_check:      ## Check formatting without writing
	cargo fmt $(M) --check

lint_test: fmt_check ## Format check + clippy in the CI configuration, with and without `voice`
	cargo clippy $(M) --all-targets $(TEST_CARGO_FLAGS) -- -D warnings
	cargo clippy $(M) --all-targets -- -D warnings

check: fmt lint ## Format + lint
	cargo check $(M) $(CARGO_BUILD_FLAGS)

clean:
	cargo clean $(M)

sweep:          ## Delete incremental sessions older than 7 days
	[ ! -d vibe/cli-rust/target/debug/incremental ] || find vibe/cli-rust/target/debug/incremental -maxdepth 1 -mindepth 1 -type d -mtime +7 -exec rm -rf {} +

test_rust:      ## Rust tests: pure `units` in one libtest process, the rest via cargo-nextest
	@cargo nextest --version >/dev/null 2>&1 || { echo "cargo-nextest missing: cargo install cargo-nextest --locked --version 0.9.146"; exit 1; }
ifeq ($(NEXTEST_ARCHIVE),)
	cargo nextest run $(M) $(TEST_CARGO_FLAGS) -E 'not binary(units)' $(NEXTEST_QUIET)
	cargo test $(M) $(TEST_CARGO_FLAGS) --test units $(QUIET_FLAGS)
else
	mkdir -p vibe/cli-rust/target/tmp
	cargo nextest run --archive-file $(NEXTEST_ARCHIVE) --workspace-remap vibe/cli-rust --extract-to vibe/cli-rust --extract-overwrite -E 'not binary(units)' $(NEXTEST_QUIET)
	cd vibe/cli-rust && set -- target/debug/deps/units-*; [ $$# -eq 1 ] || { echo "expected one units test binary, found: $$*"; exit 1; }; "./$$1" $(QUIET_FLAGS)
endif

# Line tables only: a smaller archive for CI to download, while panics and
# backtraces still carry file:line.
nextest_archive: ## CI: archive the Rust test binaries into NEXTEST_ARCHIVE (a .tar.zst) for test_rust
	@test -n "$(NEXTEST_ARCHIVE)" || { echo "set NEXTEST_ARCHIVE=<file>.tar.zst"; exit 1; }
	CARGO_PROFILE_DEV_DEBUG=line-tables-only CARGO_PROFILE_TEST_DEBUG=line-tables-only \
		cargo nextest archive $(M) $(TEST_CARGO_FLAGS) --archive-file $(NEXTEST_ARCHIVE)

test: build_test test_rust  ## Rust tests, then golden snapshots
	rm -rf client-e2e/goldens/_live
	$(GOLDEN_CMD)

test_golden: build_test ## Golden snapshot tests
	rm -rf client-e2e/goldens/_live
	$(GOLDEN_CMD)

store_golden: build_test ## Regenerate golden snapshots (all scenarios)
	uv run --no-project --with "pyte==0.8.2" --with "rich==15.0.0" python client-e2e/store_golden.py --all

STRESS_OUT ?= profile.stress.json

profile-stress: build ## Profile an interactive vibe-rs session with samply (run /stress + scroll, then quit)
	samply record --save-only -o $(STRESS_OUT) -- $(BIN)

view-stress:    ## Open the interactive-session profile in the samply server
	samply load $(STRESS_OUT)
