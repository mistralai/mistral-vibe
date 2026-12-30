from __future__ import annotations

import os
from pathlib import Path
import shlex
import sys

# Kept intentionally tiny: the `vibe` console script lands here and only execs
# the Rust TUI, so it must not import the rest of the Python package.

if sys.platform == "win32":
    _BIN_NAME = "vibe-rs.exe"
    _APP_SERVER_SCRIPT = "vibe-app-server.exe"
else:
    _BIN_NAME = "vibe-rs"
    _APP_SERVER_SCRIPT = "vibe-app-server"

# vibe/
#   _bin/                <-- Exists if the Rust CLI is bundled in the wheel.
#     vibe-rs(.exe)
#   cli/
#     launcher.py        <-- This file
#   cli-rust/            <-- Source checkout only (excluded from the wheel).
#     Cargo.toml
#     target/
#       release/
#         vibe-rs(.exe)  <-- Exists after a release build in the source checkout.
_PKG_ROOT = Path(__file__).resolve().parents[1]
_BUNDLED_BIN = _PKG_ROOT / "_bin" / _BIN_NAME
_MANIFEST = _PKG_ROOT / "cli-rust" / "Cargo.toml"
_RELEASE_BIN = _PKG_ROOT / "cli-rust" / "target" / "release" / _BIN_NAME
# The Python project root, where `uv run vibe-app-server` resolves.
_PROJECT_ROOT = _PKG_ROOT.parent
# NTSTATUS for a process Windows could not load because a DLL it imports is missing.
_STATUS_DLL_NOT_FOUND = 0xC0000135
_APP_SERVER_ENV_KEYS = (
    "VIBE_APP_SERVER_CMD",
    "VIBE_APP_SERVER_BIN",
    "VIBE_APP_SERVER_CWD",
    "VIBE_APP_SERVER_BUILD",
)
# The shared app server (ADR 0023): the build id `vibe-rs` keys it by, set only
# when no app-server override reached the launcher.
_BUILD_ENV = "VIBE_APP_SERVER_BUILD"
_MANUAL_OVERRIDES = (
    "VIBE_APP_SERVER_CMD",
    "VIBE_APP_SERVER_BIN",
    "VIBE_REPLAY_BIN",
    "VIBE_REPLAY_FIXTURE",
)
_FROM_SOURCE_ENV = "VIBE_SHARED_APP_SERVER_FROM_SOURCE"
_FLAG_ENV = "VIBE_EXPERIMENTAL_SHARED_APP_SERVER"
_STARTUP_CACHE = "ui_startup_config.json"
_TRUE = frozenset({"1", "true", "yes", "on", "t", "y"})
_INVOCATION_BIN_ENV = "VIBE_INVOCATION_BIN"


def main() -> None:
    exec_rust_cli(sys.argv[1:])


def exec_rust_cli(
    passthrough: list[str],
    *,
    extra_env: dict[str, str] | None = None,
    app_server_cmd: list[str] | None = None,
) -> None:
    """Run the Rust TUI in the caller's cwd; `app_server_cmd` sets its app-server."""
    env = {**os.environ, **(extra_env or {})}
    invocation = env.get(_INVOCATION_BIN_ENV) or _invocation_bin(env)
    if invocation:
        env[_INVOCATION_BIN_ENV] = invocation
    binary = _rust_cli_binary()
    bundled = binary == _BUNDLED_BIN
    selected = _app_server_env(env, app_server_cmd, bundled=bundled)
    if app_server_cmd is None:
        selected.update(_shared_build_env(env, bundled=bundled))
    # Stale values from the parent env must not shadow the selected app-server.
    for name in _APP_SERVER_ENV_KEYS:
        env.pop(name, None)
    env.update(selected)
    if sys.platform == "win32":
        # execvpe does not overlay the process on Windows; run and forward the code.
        import subprocess

        argv = [str(binary), *passthrough]
        returncode = subprocess.run(argv, env=env).returncode
        # Windows reports the NTSTATUS unsigned here and signed in shells.
        if returncode & 0xFFFFFFFF == _STATUS_DLL_NOT_FOUND:
            print(
                f"{binary} could not start: Windows could not find a DLL it needs.",
                file=sys.stderr,
            )
        sys.exit(returncode)
    # Preserve the user-facing invocation as argv[0] across exec so tools
    # inspecting /proc/<pid>/cmdline see the launched command rather than _bin/vibe-rs.
    argv = [invocation or str(binary), *passthrough]
    os.execvpe(str(binary), argv, env)


def _invocation_bin(env: dict[str, str]) -> str | None:
    if not sys.argv:
        return None
    raw = sys.argv[0]
    if not raw or raw.startswith("-"):
        return None
    if "/" in raw or "\\" in raw:
        path = Path(raw)
        if not path.is_absolute():
            path = Path.cwd() / path
        normalized = os.path.normpath(str(path))
        # Console scripts receive their resolved path in sys.argv[0] even when
        # invoked by bare name on PATH; prefer the bare name when PATH resolves
        # back to the exact same entry.
        if bare := _bare_name_on_path(normalized, env.get("PATH")):
            return bare
        return normalized
    return raw


def _bare_name_on_path(normalized: str, path_env: str | None) -> str | None:
    name = Path(normalized).name
    if not name or name.startswith("-") or not path_env:
        return None
    for entry in path_env.split(os.pathsep):
        if not entry:
            continue
        candidate = os.path.join(entry, name)
        if not os.path.isfile(candidate) or not os.access(candidate, os.X_OK):
            continue
        try:
            if os.path.samefile(candidate, normalized):
                return name
        except OSError:
            pass
        # First executable match on PATH shadows anything later in PATH.
        return None
    return None


def installed_rust_cli_binary() -> Path | None:
    """The Rust TUI this install execs, without building it; None when it has
    none yet. The shared app server accepts `connect` from this file only.
    """
    for binary in (_BUNDLED_BIN, _RELEASE_BIN):
        if binary.exists():
            return binary
    return None


def _rust_cli_binary() -> Path:
    # The file the shared app server accepts as this build's CLI: one lookup.
    if (binary := installed_rust_cli_binary()) is not None:
        return binary
    if not _MANIFEST.exists():
        sys.exit(
            f"Rust CLI not bundled at {_BUNDLED_BIN} and no source checkout at "
            f"{_MANIFEST}."
        )
    _build_release()
    return _RELEASE_BIN


def _app_server_env(
    env: dict[str, str], app_server_cmd: list[str] | None, *, bundled: bool
) -> dict[str, str]:
    if app_server_cmd is not None:
        return {"VIBE_APP_SERVER_CMD": shlex.join(app_server_cmd)}
    if bundled:
        # Wheel install: point the Rust client at the installed vibe-app-server.
        script = Path(sys.argv[0]).resolve().parent / _APP_SERVER_SCRIPT
        return {"VIBE_APP_SERVER_BIN": str(script)}
    # Source checkout: the Makefile's command, if any, runs from the project root.
    selected = {"VIBE_APP_SERVER_CWD": str(_PROJECT_ROOT)}
    if cmd := env.get("VIBE_APP_SERVER_CMD"):
        selected["VIBE_APP_SERVER_CMD"] = cmd
    return selected


def _shared_build_env(env: dict[str, str], *, bundled: bool) -> dict[str, str]:
    """`VIBE_APP_SERVER_BUILD` for `vibe-rs`, which shares a server only with it.

    Empty with an override set by hand, an editable install without the
    bundled runtime, or a source checkout that did not opt in; and when the
    flag cannot be on, so a launch with it off never pays for the hash.
    """
    if any(env.get(name) for name in _MANUAL_OVERRIDES):
        return {}
    if env.get("VIBE_EXTERNAL_HARNESS") == "1":
        return {}
    if not bundled and env.get(_FROM_SOURCE_ENV, "").lower() not in _TRUE:
        return {}
    if not _flag_may_be_on(env):
        return {}
    from vibe import __version__
    from vibe.core.build_id import compute_build_id

    build = compute_build_id(_PKG_ROOT, __version__)
    return {_BUILD_ENV: build} if build else {}


def _flag_may_be_on(env: dict[str, str]) -> bool:
    """The variable, or the startup cache `vibe-rs` decides from, may turn
    the shared server on: for any account the cache keeps, as only `vibe-rs`
    knows which one this launch uses. `vibe-rs` applies the real precedence;
    a wrong yes here only costs the hash.
    """
    if env.get(_FLAG_ENV, "").lower() in _TRUE:
        return True
    home = env.get("VIBE_HOME") or os.path.join(os.path.expanduser("~"), ".vibe")
    try:
        with open(os.path.join(os.path.expanduser(home), _STARTUP_CACHE), "rb") as file:
            cache = file.read(1 << 20)
    except OSError:
        return False
    key = b'"sharedAppServer"'
    start = cache.find(key)
    while start >= 0:
        rest = cache[start + len(key) :].lstrip()
        if rest.startswith(b":") and rest[1:].lstrip().startswith(b"true"):
            return True
        start = cache.find(key, start + len(key))
    return False


def _build_release() -> None:
    import subprocess

    print("Building vibe-rs (first run, this may take a while)...", file=sys.stderr)
    cmd = [
        "cargo",
        "build",
        "--release",
        "--manifest-path",
        str(_MANIFEST),
        "--bin",
        "vibe-rs",
        *shlex.split(os.environ.get("CARGO_BUILD_FLAGS", "")),
    ]
    try:
        result = subprocess.run(cmd, cwd=_PROJECT_ROOT)
    except FileNotFoundError:
        sys.exit(
            "cargo not found; install Rust (https://rustup.rs) to run vibe from a "
            "source checkout."
        )
    if result.returncode != 0 or not _RELEASE_BIN.exists():
        sys.exit("Failed to build vibe-rs.")
