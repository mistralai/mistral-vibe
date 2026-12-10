# Contributing to Mistral Vibe

Thank you for your interest in Mistral Vibe! We appreciate your enthusiasm and support.

## We Do Not Accept Pull Requests

**Mistral Vibe does not accept pull requests from the community.** Only maintainers can open pull requests on this repository.

Instead, tell us what you need, and our team will take it from there:

- **Found a bug?** [Open an issue](https://github.com/mistralai/mistral-vibe/issues/new/choose).
- **Want a feature or a documentation improvement?** [Open a feature request](https://github.com/mistralai/mistral-vibe/issues/new?template=feature-request.yml).

**We especially encourage**:

- **Bug reports** – Help us uncover and squash issues
- **Feedback & ideas** – Tell us what works, what doesn't, and what could be even better
- **Documentation improvements** – Suggest clarity improvements or highlight missing pieces

Mistral Vibe is in active development and our team iterates quickly, so we may take some time to answer issues.

## How to Provide Feedback

### Bug Reports

If you encounter a bug, please open an issue with the following information:

1. **Description**: A clear description of the bug
2. **Steps to Reproduce**: Detailed steps to reproduce the issue
3. **Expected Behavior**: What you expected to happen
4. **Actual Behavior**: What actually happened
5. **Environment**:
   - Python version
   - Operating system
   - Vibe version
6. **Error Messages**: Any error messages or stack traces
7. **Configuration**: Relevant parts of your `config.toml` (redact any sensitive information)

### Feature Requests and Feedback

We'd love to hear your ideas! When submitting feedback or a feature request:

1. **Avoid duplicates**: Check open issues before creating a new one
2. **Clear Description**: Explain what you'd like to see or improve
3. **Use Case**: Describe your use case and why this would be valuable
4. **Alternatives**: If applicable, mention any alternatives you've considered

## Development Setup

This section is for developers who want to set up the repository for local development, for example to reproduce a bug before reporting it. We do not accept pull requests.

### Prerequisites

- Python 3.12 or higher
- [uv](https://github.com/astral-sh/uv) - Modern Python package manager
- [Rust](https://rustup.rs) - Builds the `vibe-rs` terminal UI

### Setup

1. Clone the repository:

   ```bash
   git clone <repository-url>
   cd mistral-vibe
   ```

2. Install dependencies:

   ```bash
   uv sync --all-extras
   ```

   This will install both runtime and development dependencies.

3. (Optional) Install pre-commit hooks:

   ```bash
   uv run pre-commit install
   ```

   Pre-commit hooks will automatically run checks before each commit.

4. Run Vibe:

   ```bash
   uv run vibe
   ```

   In a source checkout, the first run builds the `vibe-rs` terminal UI from
   `vibe/cli-rust` with cargo. After changing the Rust sources, rebuild it with
   `make build`.

### Building distributions

`uv build --wheel` produces one platform-specific wheel containing the Python
package (`vibe-acp` and `vibe-app-server`), the Rust terminal UI, and the
Unified Harness runtime. The build requires a working Rust toolchain and fails
if either native component cannot be built.
On glibc Linux, a wheel built from a checkout defaults to portable
`manylinux_2_28`: the terminal UI is linked with zig for glibc 2.28. On native
musl Linux, it defaults to `musllinux_1_2` without zig or a ziglang build dependency. The primary musl
wheel target is x86_64, tested on Alpine 3.21 with CPython 3.12; the combined
wheel includes the Local Harness extension and the Rust CLI.

To build an x86_64 musl wheel on a musl build host, with its native Rust target
and C/C++ development toolchain installed:

```bash
CARGO_BUILD_FLAGS=--no-default-features \
MATURIN_PEP517_ARGS="--target x86_64-unknown-linux-musl --compatibility musllinux_1_2" \
uv build --wheel --python 3.12
```

Install a matching wheel with `uv pip install /path/to/mistral_vibe-*.whl` in
an activated environment. The wheel bundles both native components, so using
it does not require Rust; building from source still needs Python 3.12+, uv,
Rust, and the platform's usual compiler, linker and development headers.
Chimera Linux source/archive support is deferred, not covered by this target.

The backend resolves the target from Maturin's `--target`, then
`CARGO_BUILD_TARGET`, then `rustc -vV` (with an interpreter-loader fallback
when rustc is unavailable). Both native components use that same target.
For 32-bit Python on AMD64 Windows, Maturin selects `i686-pc-windows-msvc`
for both components; conflicting target overrides fail before building.
The backend passes the resolved target explicitly even for native builds,
overriding `[build].target` in Cargo configuration rather than parsing it.
A custom or unresolved target present only in Cargo config is therefore
ignored, not rejected: to request another target, use the inputs below.
Set it through `MATURIN_PEP517_ARGS` or `uv build --config-setting
maturin.build-args="--target x86_64-unknown-linux-musl --compatibility musllinux_1_2"`.
Maturin's `maturin.build-args` config key is preferred over legacy `build-args`;
either replaces, rather than appends to, `MATURIN_PEP517_ARGS`. A conflicting
CLI-only `--target` in `CARGO_BUILD_FLAGS` fails before building. Custom Cargo
JSON targets are not supported by the combined backend.
`CARGO_BUILD_FLAGS` accepts `cargo build` options only, not arguments after
`--`; pass compiler options through `RUSTFLAGS` instead.

On glibc Linux, voice mode needs no audio development package: miniaudio loads
ALSA or PulseAudio at runtime. Static-musl CLI builds cannot load those audio
libraries; the musl release and qualification scripts therefore use
`CARGO_BUILD_FLAGS=--no-default-features` to build the terminal UI without
voice mode. Explicit Cargo features are passed through unchanged; audio on
musl is not qualified by these builds.

`VIBE_SKIP_RUST_TUI=1` may be used by development-only checks that do not need
the terminal binary, and by test-only vibe-acp bundles that skip the setup
wizard (vibe-acp bundles the terminal binary for `--setup`). Public releases always build both native
components. The source distribution bundles both Rust sources, so building from
it needs Rust.

### Python worker stacks on musl

On musl-linked Linux Python (for example Alpine), Vibe configures future Python
worker threads before app-server or ACP configuration and worker startup. The
unset default is **1,048,576 bytes (1 MiB)**; an existing explicit Python stack
policy at least that large is preserved. Other interpreters ignore this policy,
including an invalid musl-only override.

Set `VIBE_MUSL_THREAD_STACK_SIZE` in the launching process's environment, in
ASCII decimal **bytes**, not `config.toml` or a CLI flag. Values loaded later
from `$VIBE_HOME/.env` do not control this startup policy:

```bash
VIBE_MUSL_THREAD_STACK_SIZE=2097152 vibe -p "Describe this project"
VIBE_MUSL_THREAD_STACK_SIZE=0 vibe-acp
```

A positive override is honored even when smaller than the default. It must be
at least 32,768 bytes. Empty, signed, suffixed, malformed or too-small values,
and values Python rejects when setting the policy, fail startup clearly on
stderr. If Python rejects the default policy, startup also fails; set
`VIBE_MUSL_THREAD_STACK_SIZE=0` to leave the existing policy unchanged. `0` opts
out without resetting another caller's existing choice. Accepting a policy does
not guarantee later thread allocation: very large accepted sizes or resource
limits can still prevent workers from starting.

The default was qualified against a real nested-schema MCP turn and a larger
catalog, plus bounded recursive validation up to its structured recursion guard.
It is not a guarantee for every schema or recursion depth; undersizing an
explicit override can still crash. Stacks reserve virtual address space and
commit physical pages as used, so physical-memory overhead varies. This only
sizes future Python-created threads: it cannot resize existing or main threads,
or independent Rust/V8 threads. The single-channel app-server executor remains
capped at eight workers.

### Logging Configuration

Logs are written to `~/.vibe/logs/vibe.log` by default. Control logging via environment variables:

| Variable | Description | Default |
|----------|-------------|---------|
| `LOG_LEVEL` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`) | `WARNING` |
| `LOG_MAX_BYTES` | Max log file size in bytes before rotation | `10485760` (10 MB) |
| `DEBUG_MODE` | When `true`, forces `DEBUG` logging | - |

Example:

```bash
LOG_LEVEL=DEBUG uv run vibe
```

#### Runtime log level

You can change the log level at runtime without restarting:

```text
/log-level                       # show current levels (session, env, config, effective)
/log-level set DEBUG             # override for this process
/log-level set-global INFO       # also persist to config.toml
/log-level unset                 # clear the session override
```

You can also set `log_level` in `config.toml` (optional, defaults to `WARNING` when absent):

```toml
log_level = "DEBUG"
```

Precedence: session override > `LOG_LEVEL` env var > `log_level` in config.toml > default.

The debug console (`Ctrl+\`) streams the file log in real time — change the level with `/log-level` and new entries appear immediately.

#### Logging conventions for contributors

- Import the logger from `vibe.observability.logging`:
  ```python
  from vibe.observability.logging import logger
  ```
- Pass variables as `%s` positional args, not f-string interpolation — this defers formatting to the logging framework (skipped entirely when the level gates the message out):
  ```python
  logger.info("Model call completed model=%s duration_ms=%d", alias, duration_ms)
  ```
- Use `DEBUG` for "about to do X" diagnostics and `INFO` for "here's what happened" outcomes with metadata (duration, token counts, error type). Never log raw model messages, tool arguments, or tool output — only metadata.

### Running Tests

Run all tests:

```bash
uv run pytest
```

By default, local runs use `max(1, ceil(available CPUs / 2) - 1)` workers to
leave resources available for the rest of the machine. CI runners (detected via
`BUILDKITE` or `GITHUB_ACTIONS`) use every available CPU so the full suite stays
fast; the generic `CI` variable is deliberately ignored because it is often set
in developer shells. Set `PYTEST_XDIST_AUTO_NUM_WORKERS` to a positive integer
to override either default:

```bash
PYTEST_XDIST_AUTO_NUM_WORKERS=4 uv run pytest
```

Run tests with verbose output:

```bash
uv run pytest -v
```

Run a specific test file:

```bash
uv run pytest tests/test_agent_tool_call.py
```

### Linting and Type Checking

#### Ruff (Linting and Formatting)

Check for linting issues (without fixing):

```bash
uv run ruff check .
```

Auto-fix linting issues:

```bash
uv run ruff check --fix .
```

Format code:

```bash
uv run ruff format .
```

Check formatting without modifying files (useful for CI):

```bash
uv run ruff format --check .
```

#### Pyright (Type Checking)

Run type checking:

```bash
uv run pyright
```

#### Pre-commit Hooks

Run all pre-commit hooks manually:

```bash
uv run pre-commit run --all-files
```

The pre-commit hooks include:

- Ruff (linting and formatting)
- Pyright (type checking)
- Typos (spell checking)
- YAML/TOML validation
- Action validator (for GitHub Actions)

### Code Style

- **Line length**: 88 characters (Black-compatible)
- **Type hints**: Required for all functions and methods
- **Docstrings**: Follow Google-style docstrings
- **Formatting**: Use Ruff for both linting and formatting
- **Type checking**: Use Pyright (configured in `pyproject.toml`)

See `pyproject.toml` for detailed configuration of Ruff and Pyright.

## Code Contributions

We do not accept code contributions, and pull requests are restricted to maintainers. To report a bug, open an issue; to propose an improvement, start a discussion in the Ideas category. Give as much context as possible (use case, reproduction steps, suggested approach).

## Questions?

If you have questions about using Mistral Vibe, please check the [README](README.md) first. For other inquiries, feel free to open a discussion.

Thank you for helping make Mistral Vibe better! 🙏
