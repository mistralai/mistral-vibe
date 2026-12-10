"""Keep the processes a test spawns off the internet.

They inherit the test's environment and hold fake keys: a request to the real
Mistral API is a 401 that counts toward its per-IP rate limits, which every CI
job shares. Only local hosts, such as the tests' mock servers, stay reachable.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest

# Nothing listens on the discard port, so a request sent through this proxy
# fails at once instead of reaching the internet.
_DEAD_PROXY = "http://127.0.0.1:9"
_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY")
OFFLINE_ENV: Mapping[str, str] = {
    **dict.fromkeys(_PROXY_NAMES, _DEAD_PROXY),
    "NO_PROXY": "127.0.0.1,localhost,::1",
    # uv would otherwise try the package index through the dead proxy.
    "UV_OFFLINE": "1",
}
# The lowercase spellings win over the uppercase ones where both are set.
_SHADOWING_NAMES = tuple(name.lower() for name in (*_PROXY_NAMES, "NO_PROXY"))


def offline_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` for a child process that must stay off the internet."""
    environment = {
        name: value for name, value in environ.items() if name not in _SHADOWING_NAMES
    }
    environment.update(OFFLINE_ENV)
    return environment


def keep_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the processes this test spawns from now on off the internet."""
    for name in _SHADOWING_NAMES:
        monkeypatch.delenv(name, raising=False)
    for name, value in OFFLINE_ENV.items():
        monkeypatch.setenv(name, value)
