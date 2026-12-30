"""The shared server starts with an allow-list of variables, kept in
``vibe/cli-rust/src/shared_server/server_env.rs``. What the Python server reads
from its own process environment, for itself, must be on that list, or a
shared server silently loses it: a proxy, the TLS trust, its logging.
"""

from __future__ import annotations

from pathlib import Path
import re

from vibe.core.proxy_setup import SUPPORTED_PROXY_VARS

_SERVER_ENV = (
    Path(__file__).resolve().parents[2]
    / "vibe"
    / "cli-rust"
    / "src"
    / "shared_server"
    / "server_env.rs"
)

# The server's own reads of ``os.environ``, outside any session.
_SERVER_READS = (
    # vibe.observability.logging
    "LOG_LEVEL",
    "LOG_MAX_BYTES",
    "DEBUG_MODE",
    # vibe.observability.sentry
    "SENTRY_DSN",
    # vibe.core.paths._agents_home
    "AGENTS_HOME",
    # vibe.utils.vibe_home
    "VIBE_HOME",
    # vibe.utils.http: TLS trust, with the proxy variables below.
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    # vibe.setup.auth._oidc_credentials
    "XDG_RUNTIME_DIR",
    "USERNAME",
    # vibe.utils.platform, on Windows.
    "PATHEXT",
    "COMSPEC",
    "SystemRoot",
    "ProgramFiles",
    "ProgramFiles(x86)",
    "LOCALAPPDATA",
)

# Never the server's: a session's work reads them from its own client.
_SESSION_ONLY = (
    "MISTRAL_API_KEY",
    "GITHUB_TOKEN",
    "SSH_AUTH_SOCK",
    "GIT_PYTHON_GIT_EXECUTABLE",
    "PYTHONPATH",
    "UV_PUBLISH_TOKEN",
)


def _rust_list(source: str, name: str) -> set[str]:
    match = re.search(rf"const {name}: &\[&str\] = &\[(.*?)\];", source, re.DOTALL)
    assert match is not None, f"{name} not found in {_SERVER_ENV}"
    body = "\n".join(line.split("//", 1)[0] for line in match.group(1).splitlines())
    return set(re.findall(r'"([^"]+)"', body))


def _allowed(name: str) -> bool:
    source = _SERVER_ENV.read_text(encoding="utf-8")
    names = {kept.upper() for kept in _rust_list(source, "NAMES")}
    prefixes = {kept.upper() for kept in _rust_list(source, "PREFIXES")}
    upper = name.upper()
    return upper in names or any(upper.startswith(prefix) for prefix in prefixes)


def test_what_the_server_reads_for_itself_reaches_a_shared_server() -> None:
    missing = [
        name for name in (*SUPPORTED_PROXY_VARS, *_SERVER_READS) if not _allowed(name)
    ]
    assert missing == []


def test_a_session_s_variables_never_reach_a_shared_server() -> None:
    assert [name for name in _SESSION_ONLY if _allowed(name)] == []
