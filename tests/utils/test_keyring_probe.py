"""What the probe of a key tells ``cached_probe_answer`` (``keyring_holds_api_key``)."""

from __future__ import annotations

import threading

from keyring.errors import PasswordDeleteError
import pytest

import vibe.utils.keyring as keyring_utils
from vibe.utils.keyring import (
    cached_probe_answer,
    delete_api_key_from_keyring,
    keyring_holds_api_key,
)

_ENV_KEY = "MISTRAL_API_KEY"


class _Keyring:
    """A keyring holding ``_ENV_KEY``, patched below the cache so the real one
    is never reached. ``hold`` keeps every read waiting until it is set.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.stored = {_ENV_KEY: "sk-stored"}
        self.hold = threading.Event()
        self.hold.set()
        self.reading = threading.Event()
        monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
        monkeypatch.setattr(keyring_utils, "_get_uncached_password", self._read)
        monkeypatch.setattr(keyring_utils, "_delete_password", self._delete)

    def _read(self, username: str, **_kwargs: object) -> str | None:
        self.reading.set()
        self.hold.wait(5)
        return self.stored.get(username)

    def _delete(self, service: str, username: str) -> None:
        del service
        if self.stored.pop(username, None) is None:
            raise PasswordDeleteError("not found")


def test_deleting_the_key_makes_the_probe_due_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: a probe that found the key.
    _Keyring(monkeypatch)
    assert keyring_holds_api_key(_ENV_KEY)
    found = cached_probe_answer(_ENV_KEY)

    # Do
    delete_api_key_from_keyring(_ENV_KEY)

    # Assert: never "still held" after the delete; probed again instead.
    assert found == (True, False)
    assert cached_probe_answer(_ENV_KEY) == (None, True)


def test_a_probe_that_ends_after_the_key_is_deleted_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: a probe reading the key, held up until the delete is done.
    keyring = _Keyring(monkeypatch)
    keyring.hold.clear()
    probe = threading.Thread(target=keyring_holds_api_key, args=(_ENV_KEY,))
    probe.start()
    assert keyring.reading.wait(5)

    # Do: the key is deleted while the probe reads; the read then answers
    # what it found before the delete.
    delete_api_key_from_keyring(_ENV_KEY)
    keyring.stored[_ENV_KEY] = "sk-stored"
    keyring.hold.set()
    probe.join(5)

    # Assert: that stale answer is dropped; the key is probed again.
    assert not probe.is_alive()
    assert cached_probe_answer(_ENV_KEY) == (None, True)
