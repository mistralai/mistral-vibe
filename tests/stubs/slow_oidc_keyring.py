from __future__ import annotations

import threading
import time
from typing import Self

from keyring.errors import KeyringError
import pytest

from vibe.setup.auth import _oidc_credentials
from vibe.setup.auth._oidc_credentials import OidcTokens, clear_oidc_token_cache
from vibe.utils.token_store import TOKEN_STORE_ENV_VAR


class SlowOidcKeyring:
    """The CLI OIDC session's keyring entry, holding ``tokens`` and taking
    ``delay_s`` to answer any read, as a locked Keychain does.

    Patched where the credential store reads the keyring, so the real keyring
    is never reached. Records the thread each read ran on. ``failing`` makes
    reads fail until it is cleared.
    """

    def __init__(self, tokens: OidcTokens | None, *, delay_s: float = 0.5) -> None:
        self._raw = tokens.model_dump_json() if tokens is not None else None
        self._delay_s = delay_s
        self.failing = False
        self.read_threads: list[threading.Thread] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Self:
        monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        monkeypatch.setattr(_oidc_credentials, "_is_storage_disabled", lambda: False)
        monkeypatch.setattr(_oidc_credentials, "read_keyring_secret", self._read)
        clear_oidc_token_cache()
        return self

    def store(self, tokens: OidcTokens) -> None:
        self._raw = tokens.model_dump_json()

    def _read(self, service: str, username: str) -> str | None:
        self.read_threads.append(threading.current_thread())
        time.sleep(self._delay_s)
        if self.failing:
            raise KeyringError("The Keychain is locked")
        if (service, username) != (
            _oidc_credentials._KEYRING_SERVICE,
            _oidc_credentials._KEYRING_ENTRY,
        ):
            return None
        return self._raw
