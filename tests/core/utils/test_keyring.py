from __future__ import annotations

from collections.abc import Iterator
import configparser
import errno
import os
import subprocess
import sys
from threading import Event, Thread
import types
from typing import Literal, NoReturn

import keyring
from keyring.backend import KeyringBackend
import keyring.backends.chainer
import keyring.backends.fail
import keyring.backends.macOS
import keyring.backends.null
from keyring.backends.SecretService import Keyring as SecretServiceKeyring
from keyring.errors import (
    KeyringError,
    KeyringLocked,
    NoKeyringError,
    PasswordDeleteError,
)
import pytest

from tests.stubs.fake_keyring import FakeWindowsCredentialError, FakeWindowsKeyring
from vibe.utils.api_keys import keyring_read_problem, resolve_api_key
import vibe.utils.keyring as keyring_utils
from vibe.utils.keyring import (
    KeyringSecretTooLargeError,
    delete_api_key_from_keyring,
    get_api_key_from_keyring,
    keyring_has_api_key,
    keyring_holds_api_key,
    keyring_read_failure,
    probe_api_key_from_keyring,
    set_api_key_in_keyring,
)

_CURRENT_SERVICE = "ai.mistral.vibe"
_RELEASED_LEGACY_SERVICE = "vibe"
_LEGACY_SERVICES = (_RELEASED_LEGACY_SERVICE,)
_ALL_SERVICES = (_CURRENT_SERVICE, *_LEGACY_SERVICES)


def test_set_writes_to_current_vibe_service_and_deletes_legacy_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes: list[tuple[str, str, str]] = []
    deletes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, password: writes.append((
            service,
            username,
            password,
        )),
    )
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: deletes.append((service, username)),
    )

    set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    assert writes == [(_CURRENT_SERVICE, "CUSTOM_API_KEY", "new-key")]
    assert deletes == [(service, "CUSTOM_API_KEY") for service in _LEGACY_SERVICES]


def test_set_ignores_legacy_deletion_errors_after_successful_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writes: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, password: writes.append((
            service,
            username,
            password,
        )),
    )

    def _delete_failed(service: str, username: str) -> None:
        raise KeyringError("delete failed")

    monkeypatch.setattr(keyring, "delete_password", _delete_failed)

    set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    assert writes == [(_CURRENT_SERVICE, "CUSTOM_API_KEY", "new-key")]
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "new-key"


def test_set_populates_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        keyring, "set_password", lambda service, username, password: None
    )

    set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    # A subsequent read is served from cache without consulting the backend.
    def _fail(service: str, username: str) -> str | None:
        raise AssertionError("keyring must not be consulted; value is cached")

    monkeypatch.setattr(keyring, "get_password", _fail)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "new-key"


def test_get_does_not_overwrite_concurrent_cache_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_started = Event()
    allow_read_to_finish = Event()
    results: list[str | None] = []
    errors: list[BaseException] = []

    def _get(service: str, username: str) -> str | None:
        if service != _CURRENT_SERVICE:
            return None
        read_started.set()
        assert allow_read_to_finish.wait(timeout=5)
        return "old-key"

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(
        keyring, "set_password", lambda service, username, password: None
    )
    monkeypatch.setattr(keyring, "delete_password", lambda service, username: None)

    def _read_key() -> None:
        try:
            results.append(get_api_key_from_keyring("CUSTOM_API_KEY"))
        except BaseException as exc:
            errors.append(exc)

    reader = Thread(target=_read_key)
    reader.start()
    assert read_started.wait(timeout=5)

    set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")
    allow_read_to_finish.set()
    reader.join(timeout=5)

    assert not reader.is_alive()
    if errors:
        raise errors[0]
    assert results == ["new-key"]
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "new-key"


def test_disabled_keyring_get_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")

    def _fail(service: str, username: str) -> str | None:
        raise AssertionError("disabled keyring must not be consulted")

    monkeypatch.setattr(keyring, "get_password", _fail)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_disabled_keyring_set_raises_and_forgets_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        keyring, "set_password", lambda service, username, password: None
    )
    set_api_key_in_keyring("CUSTOM_API_KEY", "cached-key")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")

    with pytest.raises(KeyringError):
        set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING")
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_disabled_keyring_delete_forgets_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        keyring, "set_password", lambda service, username, password: None
    )
    set_api_key_in_keyring("CUSTOM_API_KEY", "cached-key")
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")

    delete_api_key_from_keyring("CUSTOM_API_KEY")

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING")
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_set_forgets_stale_cache_and_propagates_on_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Seed the cache with a stale value.
    monkeypatch.setattr(keyring, "get_password", lambda service, username: "stale")
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "stale"

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "set_password", _unavailable)

    with pytest.raises(KeyringError):
        set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    # The stale entry was dropped, so the next read consults the backend again.
    reads: list[tuple[str, str]] = []

    def _get(service: str, username: str) -> str | None:
        reads.append((service, username))
        return None

    monkeypatch.setattr(keyring, "get_password", _get)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None
    assert reads == [
        (_CURRENT_SERVICE, "CUSTOM_API_KEY"),
        (_RELEASED_LEGACY_SERVICE, "CUSTOM_API_KEY"),
    ]


def test_get_prefers_current_service(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[tuple[str, str]] = []

    def _get(service: str, username: str) -> str | None:
        reads.append((service, username))
        if service == _CURRENT_SERVICE:
            return "current-key"
        return "legacy-key"

    monkeypatch.setattr(keyring, "get_password", _get)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "current-key"
    assert reads == [(_CURRENT_SERVICE, "CUSTOM_API_KEY")]


def test_probe_reports_legacy_service_value_without_migrating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/status is read-only: a value found under a legacy service is reported
    as-is, without the migration write a resolving read performs.
    """
    writes: list[tuple[str, str, str]] = []
    deletes: list[tuple[str, str]] = []

    def _get(service: str, username: str) -> str | None:
        return "legacy-key" if service == _RELEASED_LEGACY_SERVICE else None

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, password: writes.append((
            service,
            username,
            password,
        )),
    )
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: deletes.append((service, username)),
    )

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") == "legacy-key"
    assert writes == []
    assert deletes == []


def test_probe_raises_when_the_keyring_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreadable keyring is an inspection failure, not a silent "no
    credential": the caller that must distinguish the two gets the error.
    """

    def _get(service: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _get)

    with pytest.raises(KeyringError):
        probe_api_key_from_keyring("CUSTOM_API_KEY")


def test_probe_raises_on_a_cached_read_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    lookups: list[str] = []

    def _get(service: str, username: str) -> str | None:
        lookups.append(service)
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _get)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None

    with pytest.raises(KeyringError, match="keychain locked"):
        probe_api_key_from_keyring("CUSTOM_API_KEY")
    assert lookups == [_CURRENT_SERVICE]


def test_probe_serves_the_cached_value_without_touching_the_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_api_key_in_keyring("CUSTOM_API_KEY", "cached-key")

    def _fail(service: str, username: str) -> str | None:
        raise AssertionError("a cached answer must not touch the backend")

    monkeypatch.setattr(keyring, "get_password", _fail)

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") == "cached-key"


def test_probe_does_not_populate_the_cache_with_a_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """/status must not change what a later model call sends: a probe miss is
    never stored, so a key added after the probe is still found by resolution.
    """
    backend: dict[str, str | None] = {"value": None}
    monkeypatch.setattr(
        keyring, "get_password", lambda service, username: backend["value"]
    )

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") is None

    backend["value"] = "added-later"
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "added-later"


def test_probe_does_not_suppress_the_legacy_migration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A legacy value the probe reported must not be served from a cache the
    probe never filled: the first resolving read still migrates it.
    """
    writes: list[tuple[str, str, str]] = []

    def _get(service: str, username: str) -> str | None:
        return "legacy-key" if service == _RELEASED_LEGACY_SERVICE else None

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, password: writes.append((
            service,
            username,
            password,
        )),
    )
    monkeypatch.setattr(keyring, "delete_password", lambda service, username: None)

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") == "legacy-key"

    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "legacy-key"
    assert writes == [(_CURRENT_SERVICE, "CUSTOM_API_KEY", "legacy-key")]


def test_probe_reads_no_credential_when_keyring_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disabled keyring is checked-and-empty, not unavailable: the source
    is omitted from /status rather than marked `· unavailable`.
    """
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")

    def _fail(service: str, username: str) -> str | None:
        raise AssertionError("a disabled keyring must not touch the backend")

    monkeypatch.setattr(keyring, "get_password", _fail)

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_probe_reads_no_credential_when_no_keyring_backend_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host with no keyring backend is checked-and-empty, not unavailable:
    the store cannot hold a key, so resolution and the view agree on "no key".
    """

    def _no_backend(service: str, username: str) -> str | None:
        raise NoKeyringError("no recommended backend was available")

    monkeypatch.setattr(keyring, "get_password", _no_backend)

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_no_keyring_backend_is_not_recorded_as_a_read_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_backend(service: str, username: str) -> str | None:
        raise NoKeyringError("no recommended backend was available")

    monkeypatch.setattr(keyring, "get_password", _no_backend)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None
    assert keyring_read_failure("CUSTOM_API_KEY") is None
    assert probe_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_probe_treats_an_unloadable_backend_as_no_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend that fails to import is a missing keyring, not a broken one."""

    def _unloadable(service: str, username: str) -> str | None:
        raise ImportError("No module named 'dbus")

    monkeypatch.setattr(keyring, "get_password", _unloadable)

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_probe_absent_value_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)

    assert probe_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_has_api_key_finds_a_legacy_macos_item_without_reading_its_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    calls: list[list[str]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        service = args[args.index("-s") + 1]
        if "-w" in args or service != _RELEASED_LEGACY_SERVICE:
            raise subprocess.CalledProcessError(44, args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert keyring_has_api_key("CUSTOM_API_KEY") is True
    assert [args[args.index("-s") + 1] for args in calls] == list(_ALL_SERVICES)
    assert all("-w" not in args for args in calls)


def test_has_api_key_is_false_when_no_macos_item_exists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> NoReturn:
        raise subprocess.CalledProcessError(44, args)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert keyring_has_api_key("CUSTOM_API_KEY") is False


def test_has_api_key_raises_when_the_keychain_cannot_be_searched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> NoReturn:
        raise subprocess.CalledProcessError(51, args, stderr="interaction not allowed")

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    with pytest.raises(KeyringError, match="interaction not allowed"):
        keyring_has_api_key("CUSTOM_API_KEY")
    assert keyring_holds_api_key("CUSTOM_API_KEY") is False


def test_has_api_key_serves_the_cached_value_without_touching_the_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_api_key_in_keyring("CUSTOM_API_KEY", "cached-key")
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> NoReturn:
        raise AssertionError("a cached answer must not touch the backend")

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert keyring_has_api_key("CUSTOM_API_KEY") is True


def test_has_api_key_keychain_timeout_fails_the_next_read_without_waiting_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    calls: list[list[str]] = []

    def _run(args: list[str], **kwargs: object) -> NoReturn:
        calls.append(args)
        raise subprocess.TimeoutExpired(args, keyring_utils.SECURITY_TIMEOUT_SECONDS)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    with pytest.raises(KeyringError, match="did not answer"):
        keyring_has_api_key("MISTRAL_API_KEY")
    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert len(calls) == 1


def test_has_api_key_off_macos_reads_through_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend: dict[str, str | None] = {"value": ""}
    monkeypatch.setattr(
        keyring,
        "get_password",
        lambda service, username: (
            backend["value"] if service == _RELEASED_LEGACY_SERVICE else None
        ),
    )

    assert keyring_has_api_key("CUSTOM_API_KEY") is False
    backend["value"] = "legacy-key"
    assert keyring_has_api_key("CUSTOM_API_KEY") is True


def test_get_skips_legacy_services_when_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[tuple[str, str]] = []

    def _get(service: str, username: str) -> str | None:
        reads.append((service, username))
        return "legacy-key" if service == _RELEASED_LEGACY_SERVICE else None

    monkeypatch.setattr(keyring, "get_password", _get)

    assert (
        get_api_key_from_keyring("CUSTOM_API_KEY", search_legacy_services=False) is None
    )
    assert reads == [(_CURRENT_SERVICE, "CUSTOM_API_KEY")]


@pytest.mark.parametrize("legacy_service", _LEGACY_SERVICES)
def test_get_migrates_legacy_service_value(
    monkeypatch: pytest.MonkeyPatch, legacy_service: str
) -> None:
    reads: list[tuple[str, str]] = []
    writes: list[tuple[str, str, str]] = []
    deletes: list[tuple[str, str]] = []

    def _get(service: str, username: str) -> str | None:
        reads.append((service, username))
        if service == legacy_service:
            return "legacy-key"
        return None

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda service, username, password: writes.append((
            service,
            username,
            password,
        )),
    )
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: deletes.append((service, username)),
    )

    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "legacy-key"
    expected_services = _ALL_SERVICES[: _ALL_SERVICES.index(legacy_service) + 1]
    assert reads == [(service, "CUSTOM_API_KEY") for service in expected_services]
    assert writes == [(_CURRENT_SERVICE, "CUSTOM_API_KEY", "legacy-key")]
    assert deletes == [(legacy_service, "CUSTOM_API_KEY")]


@pytest.mark.parametrize("legacy_service", _LEGACY_SERVICES)
def test_get_returns_legacy_value_when_migration_write_fails(
    monkeypatch: pytest.MonkeyPatch, legacy_service: str
) -> None:
    deletes: list[tuple[str, str]] = []

    def _get(service: str, username: str) -> str | None:
        if service == legacy_service:
            return "legacy-key"
        return None

    def _unavailable(service: str, username: str, password: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(keyring, "set_password", _unavailable)
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: deletes.append((service, username)),
    )

    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "legacy-key"
    assert deletes == []


@pytest.mark.parametrize("legacy_service", _LEGACY_SERVICES)
def test_get_ignores_legacy_deletion_error_after_migration(
    monkeypatch: pytest.MonkeyPatch, legacy_service: str
) -> None:
    def _get(service: str, username: str) -> str | None:
        if service == legacy_service:
            return "legacy-key"
        return None

    def _delete_failed(service: str, username: str) -> None:
        raise KeyringError("delete failed")

    monkeypatch.setattr(keyring, "get_password", _get)
    monkeypatch.setattr(
        keyring, "set_password", lambda service, username, password: None
    )
    monkeypatch.setattr(keyring, "delete_password", _delete_failed)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "legacy-key"


def test_delete_uses_current_and_legacy_vibe_services_and_forgets_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Seed the cache.
    monkeypatch.setattr(keyring, "get_password", lambda service, username: "cached")
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "cached"

    deleted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: deleted.append((service, username)),
    )

    delete_api_key_from_keyring("CUSTOM_API_KEY")

    assert deleted == [(service, "CUSTOM_API_KEY") for service in _ALL_SERVICES]
    # Cache entry dropped: the next read consults the backend.
    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_delete_forgets_cache_even_when_backend_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring, "get_password", lambda service, username: "cached")
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "cached"

    def _unavailable(service: str, username: str) -> None:
        raise KeyringError("no keyring")

    monkeypatch.setattr(keyring, "delete_password", _unavailable)

    with pytest.raises(KeyringError):
        delete_api_key_from_keyring("CUSTOM_API_KEY")

    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_delete_attempts_legacy_service_when_current_service_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted: list[tuple[str, str]] = []

    def _delete(service: str, username: str) -> None:
        deleted.append((service, username))
        if service == _CURRENT_SERVICE:
            raise KeyringError("delete failed")

    monkeypatch.setattr(keyring, "delete_password", _delete)

    with pytest.raises(KeyringError):
        delete_api_key_from_keyring("CUSTOM_API_KEY")

    assert deleted == [(service, "CUSTOM_API_KEY") for service in _ALL_SERVICES]


def _raise_unloadable_backend(*_args: str) -> None:
    # Mirrors keyring.get_keyring() failing because PYTHON_KEYRING_BACKEND points
    # at a backend module absent from Vibe's venv (e.g. flyte._keyring.file).
    raise ModuleNotFoundError("No module named 'flyte'")


def test_get_returns_none_when_backend_module_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring, "get_password", _raise_unloadable_backend)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None


def test_set_converts_backend_import_error_to_keyring_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring, "set_password", _raise_unloadable_backend)
    with pytest.raises(KeyringError):
        set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")


def test_set_converts_windows_credential_error_to_keyring_error() -> None:
    keyring.set_keyring(FakeWindowsKeyring())
    oversized = "x" * (FakeWindowsKeyring.MAX_SECRET_LENGTH + 1)

    with pytest.raises(KeyringSecretTooLargeError, match="1783"):
        set_api_key_in_keyring("CUSTOM_API_KEY", oversized)


def test_set_reraises_windows_errors_from_other_calls_than_credwrite(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = FakeWindowsKeyring()
    keyring.set_keyring(backend)

    def _fail(service: str, username: str, password: str) -> None:
        raise FakeWindowsCredentialError(1783, "RegSetValueEx", "bad data")

    monkeypatch.setattr(backend, "set_password", _fail)

    with pytest.raises(FakeWindowsCredentialError):
        set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")


def test_delete_converts_windows_credential_error_to_keyring_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = FakeWindowsKeyring()
    keyring.set_keyring(backend)

    def _fail(service: str, username: str) -> None:
        raise FakeWindowsCredentialError(5, "CredDelete", "Access is denied.")

    monkeypatch.setattr(backend, "delete_password", _fail)

    with pytest.raises(KeyringError, match="Access is denied"):
        delete_api_key_from_keyring("CUSTOM_API_KEY")


@pytest.mark.parametrize("method", ["get_password", "set_password", "delete_password"])
def test_windows_credread_errors_become_keyring_errors(
    monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    backend = FakeWindowsKeyring()
    keyring.set_keyring(backend)

    def _fail(*args: str) -> None:
        raise FakeWindowsCredentialError(1312, "CredRead", "No logon session.")

    monkeypatch.setattr(backend, method, _fail)
    calls = {
        "get_password": lambda: keyring_utils.read_keyring_secret(
            _CURRENT_SERVICE, "CUSTOM_API_KEY"
        ),
        "set_password": lambda: set_api_key_in_keyring("CUSTOM_API_KEY", "new-key"),
        "delete_password": lambda: delete_api_key_from_keyring("CUSTOM_API_KEY"),
    }

    with pytest.raises(KeyringError, match="No logon session") as exc_info:
        calls[method]()
    assert not isinstance(exc_info.value, KeyringSecretTooLargeError)


def test_delete_converts_backend_import_error_to_keyring_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring, "delete_password", _raise_unloadable_backend)
    with pytest.raises(KeyringError):
        delete_api_key_from_keyring("CUSTOM_API_KEY")


def test_delete_prefers_operation_error_over_missing_entry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted: list[tuple[str, str]] = []

    def _delete(service: str, username: str) -> None:
        deleted.append((service, username))
        if service == _CURRENT_SERVICE:
            raise PasswordDeleteError()
        if service == _RELEASED_LEGACY_SERVICE:
            raise KeyringError("delete failed")
        raise PasswordDeleteError()

    monkeypatch.setattr(keyring, "delete_password", _delete)

    with pytest.raises(KeyringError, match="delete failed"):
        delete_api_key_from_keyring("CUSTOM_API_KEY")

    assert deleted == [(service, "CUSTOM_API_KEY") for service in _ALL_SERVICES]


def test_delete_ignores_missing_entries_after_successful_delete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted: list[tuple[str, str]] = []

    def _delete(service: str, username: str) -> None:
        deleted.append((service, username))
        if service != _RELEASED_LEGACY_SERVICE:
            raise PasswordDeleteError()

    monkeypatch.setattr(keyring, "delete_password", _delete)

    delete_api_key_from_keyring("CUSTOM_API_KEY")

    assert deleted == [(service, "CUSTOM_API_KEY") for service in _ALL_SERVICES]


def test_delete_raises_missing_when_all_services_are_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted: list[tuple[str, str]] = []

    def _delete(service: str, username: str) -> None:
        deleted.append((service, username))
        raise PasswordDeleteError()

    monkeypatch.setattr(keyring, "delete_password", _delete)

    with pytest.raises(PasswordDeleteError):
        delete_api_key_from_keyring("CUSTOM_API_KEY")

    assert deleted == [(service, "CUSTOM_API_KEY") for service in _ALL_SERVICES]


def test_macos_set_recreates_item_with_security_argv_and_unrestricted_acl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    assert len(calls) == 3
    delete_args, delete_kwargs = calls[0]
    assert delete_args == [
        "/usr/bin/security",
        "delete-generic-password",
        "-s",
        _CURRENT_SERVICE,
        "-a",
        "CUSTOM_API_KEY",
    ]
    assert "new-key" not in delete_args
    assert "input" not in delete_kwargs

    args, kwargs = calls[1]
    assert args == [
        "/usr/bin/security",
        "add-generic-password",
        "-s",
        _CURRENT_SERVICE,
        "-a",
        "CUSTOM_API_KEY",
        "-w",
        "new-key",
        "-A",
    ]
    assert kwargs["timeout"] == keyring_utils.SECURITY_TIMEOUT_SECONDS
    assert "input" not in kwargs
    assert "-U" not in args
    assert [call[0] for call in calls[2:]] == [
        [
            "/usr/bin/security",
            "delete-generic-password",
            "-s",
            _RELEASED_LEGACY_SERVICE,
            "-a",
            "CUSTOM_API_KEY",
        ]
    ]


def test_macos_set_passes_token_verbatim_as_single_argv_element(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression for VIBE-4008: OAuth tokens contain quotes, newlines and are
    # large. The old `security -i` + shlex.join path misparsed them. The token
    # must reach `security` as one exact exec argument, immune to tokenization.
    token = '{"access_token": "a\'b\\nc", "payload": "' + "x" * 4096 + '"}'
    add_args: list[list[str]] = []
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[1] == "add-generic-password":
            add_args.append(args)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    set_api_key_in_keyring("CUSTOM_API_KEY", token)

    assert len(add_args) == 1
    assert add_args[0][add_args[0].index("-w") + 1] == token


def test_macos_set_ignores_missing_item_before_recreate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] == "delete-generic-password":
            raise subprocess.CalledProcessError(
                44,
                args,
                stderr="The specified item could not be found in the keychain.",
            )
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    assert calls == [
        [
            "/usr/bin/security",
            "delete-generic-password",
            "-s",
            _CURRENT_SERVICE,
            "-a",
            "CUSTOM_API_KEY",
        ],
        [
            "/usr/bin/security",
            "add-generic-password",
            "-s",
            _CURRENT_SERVICE,
            "-a",
            "CUSTOM_API_KEY",
            "-w",
            "new-key",
            "-A",
        ],
        [
            "/usr/bin/security",
            "delete-generic-password",
            "-s",
            _RELEASED_LEGACY_SERVICE,
            "-a",
            "CUSTOM_API_KEY",
        ],
    ]


def test_macos_get_uses_security_find_password(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[list[str], dict[str, object]]] = []
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, 0, stdout="stored-key\n")

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "stored-key"
    assert calls == [
        (
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                _CURRENT_SERVICE,
                "-a",
                "CUSTOM_API_KEY",
                "-w",
            ],
            {"timeout": keyring_utils.SECURITY_TIMEOUT_SECONDS},
        )
    ]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX posix_spawn path")
def test_macos_security_uses_posix_spawn_with_atomic_fd_close_and_no_fork(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable, Mapping
    from typing import cast

    from vibe.utils import _posix_spawn as posix_spawn

    assert sys.platform != "win32"
    real_posix_spawn = cast(Callable[..., int], os.posix_spawn)
    seen_file_actions: list[list[tuple[int, ...]]] = []

    def fail_subprocess(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("POSIX /usr/bin/security must use os.posix_spawn")

    read_fd, write_fd = os.pipe()
    os.set_inheritable(read_fd, True)
    try:

        def intercept_spawn(
            _path: os.PathLike[str] | str,
            _argv: list[str],
            env: Mapping[str, str],
            **kwargs: object,
        ) -> int:
            actions = cast(list[tuple[int, ...]], kwargs.get("file_actions", []))
            seen_file_actions.append(list(actions))
            check_cmd = (
                f"if [ -e /dev/fd/{read_fd} ] 2>/dev/null || "
                f"[ -e /proc/self/fd/{read_fd} ] 2>/dev/null; then "
                "printf leaked >&2; exit 9; fi; printf 'stored-key\\n'"
            )
            return real_posix_spawn(
                "/bin/sh", ["/bin/sh", "-c", check_cmd], env, **kwargs
            )

        posix_spawn.reset_posix_spawn_refused()
        monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
        monkeypatch.setattr(keyring_utils, "_SECURITY_EXECUTABLE", "/bin/sh")
        monkeypatch.setattr(os, "posix_spawn", intercept_spawn)
        monkeypatch.setattr(keyring_utils.subprocess, "run", fail_subprocess)

        assert get_api_key_from_keyring("CUSTOM_API_KEY") == "stored-key"
        assert seen_file_actions
        assert (os.POSIX_SPAWN_CLOSE, read_fd) in seen_file_actions[0]
    finally:
        os.close(read_fd)
        os.close(write_fd)
        posix_spawn.reset_posix_spawn_refused()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX posix_spawn path")
def test_macos_security_posix_spawn_maps_errors_and_redaction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.utils import _posix_spawn as posix_spawn

    assert sys.platform != "win32"
    posix_spawn.reset_posix_spawn_refused()
    monkeypatch.setattr(
        posix_spawn,
        "run_posix_captured",
        lambda _argv, **_kwargs: (44, b"", b"item not found"),
    )
    with pytest.raises(subprocess.CalledProcessError) as cpe_info:
        keyring_utils._run_security(["find-generic-password"])
    assert cpe_info.value.returncode == 44
    assert cpe_info.value.stderr == "item not found"

    monkeypatch.setattr(
        posix_spawn, "run_posix_captured", lambda _argv, **_kwargs: None
    )
    with pytest.raises(keyring_utils._KeychainTimeoutError) as to_info:
        keyring_utils._run_security(["add-generic-password"], redact_exception=True)
    assert to_info.value.__cause__ is None

    def missing_exec(*_args: object, **_kwargs: object) -> NoReturn:
        raise FileNotFoundError(errno.ENOENT, "missing", "/usr/bin/security")

    monkeypatch.setattr(posix_spawn, "run_posix_captured", missing_exec)
    with pytest.raises(KeyringError, match="Can't run macOS Keychain") as fnf_info:
        keyring_utils._run_security(["add-generic-password"], redact_exception=True)
    assert fnf_info.value.__cause__ is None

    def unknown_reap_status(*_args: object, **_kwargs: object) -> NoReturn:
        raise posix_spawn.PosixReapStatusUnknownError(12345)

    monkeypatch.setattr(posix_spawn, "run_posix_captured", unknown_reap_status)
    with pytest.raises(KeyringError, match="Can't tell whether") as unknown_info:
        keyring_utils._run_security(["add-generic-password"], redact_exception=True)
    assert unknown_info.value.__cause__ is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX posix_spawn path")
def test_macos_security_falls_back_to_subprocess_run_with_close_fds_when_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.utils import _posix_spawn as posix_spawn

    assert sys.platform != "win32"
    seen_close_fds: list[object] = []

    def refuse_spawn(*_args: object, **_kwargs: object) -> NoReturn:
        raise NotImplementedError("posix_spawn refused")

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_close_fds.append(kwargs.get("close_fds"))
        return subprocess.CompletedProcess(args, 0, stdout="fallback-key\n")

    posix_spawn.reset_posix_spawn_refused()
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    monkeypatch.setattr(posix_spawn, "run_posix_captured", refuse_spawn)
    monkeypatch.setattr(keyring_utils.subprocess, "run", fake_run)
    try:
        assert get_api_key_from_keyring("CUSTOM_API_KEY") == "fallback-key"
        assert seen_close_fds == [True]
        assert posix_spawn.posix_spawn_refused() is True
    finally:
        posix_spawn.reset_posix_spawn_refused()


def test_macos_get_gives_up_when_keychain_does_not_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timeouts: list[object] = []
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        timeouts.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(args, keyring_utils.SECURITY_TIMEOUT_SECONDS)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None
    assert timeouts == [keyring_utils.SECURITY_TIMEOUT_SECONDS]
    failure = keyring_read_failure("CUSTOM_API_KEY")
    assert failure is not None
    assert "did not answer" in failure


def test_a_keychain_timeout_fails_the_next_key_without_waiting_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    elapsed = [0.0]
    real_monotonic = keyring_utils.time.monotonic
    monkeypatch.setattr(
        keyring_utils.time, "monotonic", lambda: real_monotonic() + elapsed[0]
    )
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    read_keys: list[str] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        read_keys.append(args[args.index("-a") + 1])
        raise subprocess.TimeoutExpired(args, keyring_utils.SECURITY_TIMEOUT_SECONDS)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert get_api_key_from_keyring("FOO_API_KEY") is None
    failure = keyring_read_failure("FOO_API_KEY")
    assert failure is not None
    assert "did not answer" in failure
    assert read_keys == ["MISTRAL_API_KEY"]

    elapsed[0] = keyring_utils.READ_FAILURE_TTL_SECONDS
    assert get_api_key_from_keyring("FOO_API_KEY") is None
    assert read_keys == ["MISTRAL_API_KEY", "FOO_API_KEY"]


def test_failed_read_is_cached_and_shared_by_concurrent_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookups: list[str] = []
    in_backend = Event()
    release = Event()
    results: list[str | None] = []

    def _locked(service: str, username: str) -> str | None:
        lookups.append(service)
        in_backend.set()
        assert release.wait(timeout=5)
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked)

    def _read() -> None:
        results.append(get_api_key_from_keyring("CUSTOM_API_KEY"))

    first = Thread(target=_read)
    first.start()
    assert in_backend.wait(timeout=5)
    second = Thread(target=_read)
    second.start()
    release.set()
    first.join(timeout=5)
    second.join(timeout=5)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None
    assert results == [None, None]
    assert lookups == [_CURRENT_SERVICE]
    assert keyring_read_failure("CUSTOM_API_KEY") == "keychain locked"


def test_probe_waits_for_an_in_flight_read_instead_of_starting_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lookups: list[str] = []
    in_backend = Event()
    release = Event()
    probed: list[str | None] = []

    def _slow(service: str, username: str) -> str | None:
        lookups.append(service)
        in_backend.set()
        assert release.wait(timeout=5)
        return "stored-key"

    monkeypatch.setattr(keyring, "get_password", _slow)

    reader = Thread(target=lambda: get_api_key_from_keyring("CUSTOM_API_KEY"))
    reader.start()
    assert in_backend.wait(timeout=5)
    prober = Thread(
        target=lambda: probed.append(probe_api_key_from_keyring("CUSTOM_API_KEY"))
    )
    prober.start()
    release.set()
    reader.join(timeout=5)
    prober.join(timeout=5)

    assert probed == ["stored-key"]
    assert lookups == [_CURRENT_SERVICE]


def test_probe_after_a_keychain_timeout_raises_without_waiting_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    read_keys: list[str] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        read_keys.append(args[args.index("-a") + 1])
        raise subprocess.TimeoutExpired(args, keyring_utils.SECURITY_TIMEOUT_SECONDS)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    with pytest.raises(KeyringError, match="did not answer"):
        probe_api_key_from_keyring("FOO_API_KEY")
    assert read_keys == ["MISTRAL_API_KEY"]


def test_a_probe_keychain_timeout_fails_the_next_read_without_waiting_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    read_keys: list[str] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        read_keys.append(args[args.index("-a") + 1])
        raise subprocess.TimeoutExpired(args, keyring_utils.SECURITY_TIMEOUT_SECONDS)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    with pytest.raises(KeyringError, match="did not answer"):
        probe_api_key_from_keyring("MISTRAL_API_KEY")
    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert read_keys == ["MISTRAL_API_KEY"]


def test_macos_get_returns_none_when_item_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(
            44, args, stderr="The specified item could not be found in the keychain."
        )

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert keyring_utils._get_password(_CURRENT_SERVICE, "CUSTOM_API_KEY") is None


def test_macos_get_checks_legacy_service_when_current_item_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[1] in {"find-generic-password", "delete-generic-password"} and (
            args[3] == _CURRENT_SERVICE
        ):
            raise subprocess.CalledProcessError(
                44,
                args,
                stderr="The specified item could not be found in the keychain.",
            )
        return subprocess.CompletedProcess(args, 0, stdout="legacy-key\n")

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "legacy-key"
    assert calls[:2] == [
        [
            "/usr/bin/security",
            "find-generic-password",
            "-s",
            _CURRENT_SERVICE,
            "-a",
            "CUSTOM_API_KEY",
            "-w",
        ],
        [
            "/usr/bin/security",
            "find-generic-password",
            "-s",
            _RELEASED_LEGACY_SERVICE,
            "-a",
            "CUSTOM_API_KEY",
            "-w",
        ],
    ]


def test_macos_set_wraps_security_failure_and_forgets_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(keyring, "get_password", lambda service, username: "stale")
    assert get_api_key_from_keyring("CUSTOM_API_KEY") == "stale"

    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[1] == "delete-generic-password":
            return subprocess.CompletedProcess(args, 0)
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)

    with pytest.raises(KeyringError):
        set_api_key_in_keyring("CUSTOM_API_KEY", "new-key")

    monkeypatch.setattr(keyring, "get_password", lambda service, username: None)
    assert get_api_key_from_keyring("CUSTOM_API_KEY") is None


class _FakeSecretStorageError(Exception):
    pass


class _FakeItemNotFoundError(_FakeSecretStorageError):
    pass


class _FakeLockedError(_FakeSecretStorageError):
    pass


class _FakeDBusError(Exception):
    pass


class _FakeDBusConnection:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


_Found = list[object] | dict[str, list[object]] | Exception
_CollectionState = Literal["unlocked", "locked", "missing"]


class _FakeCollection:
    def __init__(
        self, *, locked: bool, is_locked_error: Exception | None = None
    ) -> None:
        self.locked = locked
        self.is_locked_error = is_locked_error

    def is_locked(self) -> bool:
        if self.is_locked_error is not None:
            raise self.is_locked_error
        return self.locked


class _FakeSecretStorage(types.ModuleType):
    SecretStorageException = _FakeSecretStorageError
    ItemNotFoundException = _FakeItemNotFoundError
    LockedException = _FakeLockedError

    def __init__(
        self,
        found: _Found,
        collection: _CollectionState,
        *,
        dbus_error: Exception | None = None,
        collection_error: Exception | None = None,
        is_locked_error: Exception | None = None,
    ) -> None:
        super().__init__("secretstorage")
        self.found = found
        self.collection = collection
        self.dbus_error = dbus_error
        self.collection_error = collection_error
        self.is_locked_error = is_locked_error
        self.opened: list[str | None] = []
        self.searches: list[dict[str, str]] = []
        self.connections: list[_FakeDBusConnection] = []

    def dbus_init(self) -> _FakeDBusConnection:
        if self.dbus_error is not None:
            raise self.dbus_error
        conn = _FakeDBusConnection()
        self.connections.append(conn)
        return conn

    def Collection(
        self, connection: _FakeDBusConnection, path: str | None = None
    ) -> _FakeCollection:
        self.opened.append(path)
        if self.collection_error is not None:
            raise self.collection_error
        if self.collection == "missing":
            raise _FakeItemNotFoundError("no default collection")
        return _FakeCollection(
            locked=self.collection == "locked", is_locked_error=self.is_locked_error
        )

    def search_items(
        self, connection: _FakeDBusConnection, attributes: dict[str, str]
    ) -> Iterator[object]:
        self.searches.append(attributes)
        if isinstance(self.found, Exception):
            raise self.found
        if isinstance(self.found, dict):
            return iter(self.found.get(attributes["service"], []))
        return iter(self.found)


class _FakeJeepneyWrappers(types.ModuleType):
    DBusErrorResponse = _FakeDBusError


class _RecordingSecretServiceKeyring(SecretServiceKeyring):
    def __init__(
        self, stored: str | None, preferred_collection: str | None = None
    ) -> None:
        super().__init__()
        self.stored = stored
        self.preferred_collection = preferred_collection
        self.reads: list[tuple[str, str]] = []
        self.writes: list[tuple[str, str, str]] = []
        self.deletes: list[tuple[str, str]] = []

    def get_password(self, service: str, username: str) -> str | None:
        self.reads.append((service, username))
        return self.stored

    def set_password(self, service: str, username: str, password: str) -> None:
        self.writes.append((service, username, password))

    def delete_password(self, service: str, username: str) -> None:
        self.deletes.append((service, username))


def _install_linux_secret_service(
    monkeypatch: pytest.MonkeyPatch,
    backend: _RecordingSecretServiceKeyring,
    *,
    collection: _CollectionState,
    found: _Found | None = None,
    dbus_error: Exception | None = None,
    collection_error: Exception | None = None,
    is_locked_error: Exception | None = None,
) -> _FakeSecretStorage:
    secretstorage = _FakeSecretStorage(
        [] if found is None else found,
        collection,
        dbus_error=dbus_error,
        collection_error=collection_error,
        is_locked_error=is_locked_error,
    )
    monkeypatch.setitem(sys.modules, "secretstorage", secretstorage)
    monkeypatch.setitem(sys.modules, "jeepney", types.ModuleType("jeepney"))
    monkeypatch.setitem(
        sys.modules, "jeepney.wrappers", _FakeJeepneyWrappers("jeepney.wrappers")
    )
    monkeypatch.setattr(keyring_utils.sys, "platform", "linux")
    keyring.set_keyring(backend)
    return secretstorage


def test_linux_secret_service_read_skips_the_prompt_when_the_collection_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored="created-key")
    _install_linux_secret_service(monkeypatch, backend, collection="missing")

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert keyring_read_failure("MISTRAL_API_KEY") is None
    assert backend.reads == []


def test_linux_secret_service_read_fails_without_unlocking_a_locked_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored="unlocked-key")
    secretstorage = _install_linux_secret_service(
        monkeypatch, backend, collection="locked"
    )

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert keyring_read_failure("MISTRAL_API_KEY") == "The system keyring is locked"
    assert backend.reads == []
    assert secretstorage.searches == [
        {"username": "MISTRAL_API_KEY", "service": service} for service in _ALL_SERVICES
    ]


def test_linux_secret_service_read_unlocks_a_locked_collection_holding_the_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored="stored-key")
    _install_linux_secret_service(
        monkeypatch, backend, collection="locked", found=[object()]
    )

    assert get_api_key_from_keyring("MISTRAL_API_KEY") == "stored-key"
    assert backend.reads == [(_CURRENT_SERVICE, "MISTRAL_API_KEY")]


def test_linux_secret_service_read_finds_a_legacy_item_in_a_locked_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored="legacy-key")
    secretstorage = _install_linux_secret_service(
        monkeypatch,
        backend,
        collection="locked",
        found={_RELEASED_LEGACY_SERVICE: [object()]},
    )

    # Real SecretService.Keyring.get_password() unlocks the collection before
    # returning the secret, so the follow-up migration write sees it unlocked.
    original_get_password = backend.get_password

    def _unlocking_get(service: str, username: str) -> str | None:
        secretstorage.collection = "unlocked"
        return original_get_password(service, username)

    monkeypatch.setattr(backend, "get_password", _unlocking_get)

    assert get_api_key_from_keyring("MISTRAL_API_KEY") == "legacy-key"
    assert backend.reads == [(_RELEASED_LEGACY_SERVICE, "MISTRAL_API_KEY")]
    assert backend.writes == [(_CURRENT_SERVICE, "MISTRAL_API_KEY", "legacy-key")]


def test_linux_secret_service_read_skips_legacy_migration_when_default_collection_stays_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored="legacy-key")
    _install_linux_secret_service(
        monkeypatch,
        backend,
        collection="locked",
        found={_RELEASED_LEGACY_SERVICE: [object()]},
    )

    assert get_api_key_from_keyring("MISTRAL_API_KEY") == "legacy-key"
    assert backend.reads == [(_RELEASED_LEGACY_SERVICE, "MISTRAL_API_KEY")]
    assert backend.writes == []


def test_linux_secret_service_write_fails_closed_without_prompt_when_default_collection_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored=None)
    secretstorage = _install_linux_secret_service(
        monkeypatch, backend, collection="missing"
    )

    for write_call in (
        lambda: keyring_utils.write_keyring_secret(
            _CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"
        ),
        lambda: set_api_key_in_keyring("MISTRAL_API_KEY", "sk-secret"),
    ):
        with pytest.raises(keyring_utils.KeyringNoDefaultCollectionError) as exc_info:
            write_call()
        assert isinstance(exc_info.value, keyring_utils._SecretServiceLockedError)
        assert isinstance(exc_info.value, KeyringLocked)
        assert keyring_utils.classify_keyring_error(exc_info.value) == "secret_service"

    assert backend.writes == []
    assert secretstorage.opened == [None, None]
    assert len(secretstorage.connections) == 2
    assert all(conn.closed for conn in secretstorage.connections)


@pytest.mark.parametrize(
    "preferred_collection",
    [None, "/org/freedesktop/secrets/collection/work"],
    ids=["default_collection", "preferred_collection"],
)
def test_linux_secret_service_write_fails_closed_without_prompt_when_collection_locked(
    monkeypatch: pytest.MonkeyPatch, preferred_collection: str | None
) -> None:
    backend = _RecordingSecretServiceKeyring(
        stored=None, preferred_collection=preferred_collection
    )
    secretstorage = _install_linux_secret_service(
        monkeypatch, backend, collection="locked"
    )

    for write_call in (
        lambda: keyring_utils.write_keyring_secret(
            _CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"
        ),
        lambda: set_api_key_in_keyring("MISTRAL_API_KEY", "sk-secret"),
    ):
        with pytest.raises(keyring_utils._SecretServiceLockedError) as exc_info:
            write_call()
        assert isinstance(exc_info.value, KeyringLocked)
        assert keyring_utils.classify_keyring_error(exc_info.value) == "secret_service"

    assert backend.writes == []
    assert secretstorage.opened == [preferred_collection, preferred_collection]
    assert len(secretstorage.connections) == 2
    assert all(conn.closed for conn in secretstorage.connections)


def test_linux_secret_service_write_succeeds_when_collection_unlocked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored=None)
    secretstorage = _install_linux_secret_service(
        monkeypatch, backend, collection="unlocked"
    )

    keyring_utils.write_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret")
    set_api_key_in_keyring("OTHER_API_KEY", "sk-other")

    assert backend.writes == [
        (_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"),
        (_CURRENT_SERVICE, "OTHER_API_KEY", "sk-other"),
    ]
    assert secretstorage.opened[:2] == [None, None]
    assert all(conn.closed for conn in secretstorage.connections)


def test_linux_secret_service_write_respects_custom_preferred_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = "/org/freedesktop/secrets/collection/work"
    backend = _RecordingSecretServiceKeyring(stored=None, preferred_collection=work)
    secretstorage = _install_linux_secret_service(
        monkeypatch, backend, collection="unlocked"
    )

    keyring_utils.write_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret")
    assert secretstorage.opened == [work]
    assert backend.writes == [(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret")]
    assert all(conn.closed for conn in secretstorage.connections)

    # A missing custom preferred_collection fails as a non-locked KeyringError
    # without calling keyring.set_password.
    backend_missing = _RecordingSecretServiceKeyring(
        stored=None, preferred_collection=work
    )
    secretstorage_missing = _install_linux_secret_service(
        monkeypatch, backend_missing, collection="missing"
    )
    with pytest.raises(KeyringError) as exc_info:
        keyring_utils.write_keyring_secret(
            _CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"
        )
    assert not isinstance(exc_info.value, KeyringLocked)
    assert keyring_utils.classify_keyring_error(exc_info.value) == "secret_service"
    assert backend_missing.writes == []
    assert secretstorage_missing.opened == [work]
    assert all(conn.closed for conn in secretstorage_missing.connections)


@pytest.mark.parametrize(
    "stage", ["dbus_init", "collection", "is_locked"], ids=["dbus", "open", "locked"]
)
@pytest.mark.parametrize(
    ("error", "expected_type", "expected_category"),
    [
        (_FakeSecretStorageError("no secret service"), KeyringError, "secret_service"),
        (_FakeLockedError("collection locked"), KeyringLocked, "secret_service"),
        (
            _FakeDBusError("org.freedesktop.DBus.Error.ServiceUnknown"),
            KeyringError,
            "dbus",
        ),
        (
            ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
            KeyringError,
            "os_error",
        ),
    ],
    ids=["secret_storage_error", "locked_exception", "dbus_error", "os_error"],
)
def test_linux_secret_service_write_normalizes_precheck_errors_without_calling_set_password(
    monkeypatch: pytest.MonkeyPatch,
    stage: Literal["dbus_init", "collection", "is_locked"],
    error: Exception,
    expected_type: type[KeyringError],
    expected_category: str,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored=None)
    secretstorage = _install_linux_secret_service(
        monkeypatch,
        backend,
        collection="unlocked",
        dbus_error=error if stage == "dbus_init" else None,
        collection_error=error if stage == "collection" else None,
        is_locked_error=error if stage == "is_locked" else None,
    )

    with pytest.raises(expected_type) as exc_info:
        keyring_utils.write_keyring_secret(
            _CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"
        )
    if expected_type is KeyringError:
        assert not isinstance(exc_info.value, KeyringLocked)
    assert keyring_utils.classify_keyring_error(exc_info.value) == expected_category
    assert backend.writes == []
    assert all(conn.closed for conn in secretstorage.connections)


def test_secret_service_write_precheck_skips_non_secret_service_backends_and_non_linux(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.stubs.fake_keyring import FakeKeyring

    monkeypatch.delitem(sys.modules, "secretstorage", raising=False)
    monkeypatch.delitem(sys.modules, "jeepney", raising=False)
    monkeypatch.delitem(sys.modules, "jeepney.wrappers", raising=False)

    # Non-SecretService backend on Linux passes straight through without
    # importing secretstorage/jeepney.
    monkeypatch.setattr(keyring_utils.sys, "platform", "linux")
    fake = FakeKeyring()
    keyring.set_keyring(fake)
    keyring_utils.write_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-linux")
    assert fake.store[(_CURRENT_SERVICE, "MISTRAL_API_KEY")] == "sk-linux"
    assert "secretstorage" not in sys.modules
    assert "jeepney" not in sys.modules

    # Non-Linux platform passes through untouched even with SecretServiceKeyring.
    monkeypatch.setattr(keyring_utils.sys, "platform", "win32")
    ss_backend = _RecordingSecretServiceKeyring(stored=None)
    keyring.set_keyring(ss_backend)
    keyring_utils.write_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-win")
    assert ss_backend.writes == [(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-win")]
    assert "secretstorage" not in sys.modules
    assert "jeepney" not in sys.modules


@pytest.mark.parametrize("collection_state", ["missing", "locked"])
def test_linux_secret_service_write_precheck_unwraps_chainer_backend_first_target(
    monkeypatch: pytest.MonkeyPatch, collection_state: Literal["missing", "locked"]
) -> None:
    from jaraco.classes import properties
    from keyring.backends.chainer import ChainerBackend

    from tests.stubs.fake_keyring import FakeKeyring

    ss_backend = _RecordingSecretServiceKeyring(stored=None)
    fallback_backend = FakeKeyring()

    class _StubChainer(ChainerBackend):
        @properties.classproperty
        def backends(cls) -> list[KeyringBackend]:
            return [ss_backend, fallback_backend]

    secretstorage = _install_linux_secret_service(
        monkeypatch, ss_backend, collection=collection_state
    )
    keyring.set_keyring(_StubChainer())

    expected_exc = (
        keyring_utils.KeyringNoDefaultCollectionError
        if collection_state == "missing"
        else keyring_utils._SecretServiceLockedError
    )
    with pytest.raises(expected_exc) as exc_info:
        keyring_utils.write_keyring_secret(
            _CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"
        )
    assert isinstance(exc_info.value, KeyringLocked)
    assert keyring_utils.classify_keyring_error(exc_info.value) == "secret_service"
    assert ss_backend.writes == []
    assert fallback_backend.store == {}
    assert all(conn.closed for conn in secretstorage.connections)


def test_linux_secret_service_write_precheck_allows_chainer_with_higher_priority_backend_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jaraco.classes import properties
    from keyring.backends.chainer import ChainerBackend

    from tests.stubs.fake_keyring import FakeKeyring

    higher_priority = FakeKeyring()
    ss_backend = _RecordingSecretServiceKeyring(stored=None)

    class _StubChainer(ChainerBackend):
        @properties.classproperty
        def backends(cls) -> list[KeyringBackend]:
            return [higher_priority, ss_backend]

    secretstorage = _install_linux_secret_service(
        monkeypatch, ss_backend, collection="locked"
    )
    keyring.set_keyring(_StubChainer())

    keyring_utils.write_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret")
    assert higher_priority.store[(_CURRENT_SERVICE, "MISTRAL_API_KEY")] == "sk-secret"
    assert ss_backend.writes == []
    assert secretstorage.connections == []


def test_linux_secret_service_write_precheck_normalizes_jeepney_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeAuthError(Exception):
        pass

    fake_jeepney_auth = types.ModuleType("jeepney.auth")
    fake_jeepney_auth.AuthenticationError = _FakeAuthError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jeepney.auth", fake_jeepney_auth)

    backend = _RecordingSecretServiceKeyring(stored=None)
    _install_linux_secret_service(
        monkeypatch,
        backend,
        collection="unlocked",
        dbus_error=_FakeAuthError("EXTERNAL auth rejected"),
    )

    with pytest.raises(KeyringError) as exc_info:
        keyring_utils.write_keyring_secret(
            _CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"
        )
    assert not isinstance(exc_info.value, KeyringLocked)
    assert keyring_utils.classify_keyring_error(exc_info.value) == "dbus"
    assert backend.writes == []


def test_linux_secret_service_read_checks_the_preferred_collection_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = "/org/freedesktop/secrets/collection/work"
    backend = _RecordingSecretServiceKeyring(stored=None, preferred_collection=work)
    secretstorage = _install_linux_secret_service(
        monkeypatch, backend, collection="unlocked"
    )

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert keyring_read_failure("MISTRAL_API_KEY") is None
    assert secretstorage.opened == [work] * 2
    assert secretstorage.searches == []
    assert backend.reads == [(service, "MISTRAL_API_KEY") for service in _ALL_SERVICES]


@pytest.mark.parametrize(
    "error", [_FakeSecretStorageError("no service"), _FakeDBusError("denied")]
)
def test_linux_secret_service_read_falls_back_to_keyring_when_the_search_fails(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    backend = _RecordingSecretServiceKeyring(stored="stored-key")
    _install_linux_secret_service(
        monkeypatch, backend, collection="locked", found=error
    )

    assert get_api_key_from_keyring("MISTRAL_API_KEY") == "stored-key"
    assert backend.reads == [(_CURRENT_SERVICE, "MISTRAL_API_KEY")]


def test_linux_secret_service_read_lets_keyring_report_a_missing_preferred_collection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    work = "/org/freedesktop/secrets/collection/work"
    backend = _RecordingSecretServiceKeyring(stored=None, preferred_collection=work)
    _install_linux_secret_service(monkeypatch, backend, collection="missing")

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert backend.reads == [(service, "MISTRAL_API_KEY") for service in _ALL_SERVICES]


def test_linux_read_treats_an_unloadable_keyring_backend_as_no_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _missing_backend() -> NoReturn:
        raise ModuleNotFoundError("No module named 'keyrings'")

    monkeypatch.setattr(keyring_utils.sys, "platform", "linux")
    monkeypatch.setattr(keyring, "get_keyring", _missing_backend)

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None


@pytest.mark.parametrize(
    "operation", ["get", "set", "delete"], ids=["get", "set", "delete"]
)
@pytest.mark.parametrize(
    ("error", "expected_type"),
    [
        (_FakeItemNotFoundError("Item does not exist!"), KeyringError),
        (_FakeSecretStorageError("Secret Service failure"), KeyringError),
        (_FakeLockedError("Collection is locked"), KeyringLocked),
        (_FakeDBusError("org.freedesktop.DBus.Error.ServiceUnknown"), KeyringError),
        (PermissionError(13, "Permission denied", "keyringrc.cfg"), KeyringError),
        (TimeoutError("D-Bus reply timed out"), KeyringError),
        (
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
            KeyringError,
        ),
    ],
    ids=[
        "item_not_found",
        "secret_storage_error",
        "locked_exception",
        "dbus_error",
        "permission_error",
        "timeout_error",
        "unicode_decode_error",
    ],
)
def test_linux_secret_service_and_os_errors_are_normalized_to_keyring_error(
    monkeypatch: pytest.MonkeyPatch,
    operation: Literal["get", "set", "delete"],
    error: Exception,
    expected_type: type[KeyringError],
) -> None:
    backend = _RecordingSecretServiceKeyring(stored=None)
    _install_linux_secret_service(monkeypatch, backend, collection="unlocked")

    def _boom(*_args: object) -> NoReturn:
        raise error

    method = {"get": "get_password", "set": "set_password", "delete": "delete_password"}
    monkeypatch.setattr(backend, method[operation], _boom)

    with pytest.raises(expected_type) as exc_info:
        if operation == "get":
            keyring_utils.read_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY")
        elif operation == "set":
            keyring_utils.write_keyring_secret(
                _CURRENT_SERVICE, "MISTRAL_API_KEY", "sk-secret"
            )
        else:
            keyring_utils.delete_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY")
    if isinstance(error, keyring_utils.KEYRING_CONFIG_ERRORS):
        assert exc_info.value.__cause__ is None
        if isinstance(error, OSError):
            assert keyring_utils.classify_keyring_error(exc_info.value) == "os_error"
    else:
        assert exc_info.value.__cause__ is error


def test_linux_error_normalization_resolves_secretstorage_exceptions_submodule_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``secretstorage.exceptions`` in ``sys.modules`` without ``secretstorage``
    binding ``.exceptions`` must still normalize ``LockedException`` to
    ``KeyringLocked`` and other ``SecretStorageException`` subclasses to
    ``KeyringError``.
    """
    monkeypatch.delitem(sys.modules, "secretstorage", raising=False)
    fake_exc_mod = types.ModuleType("secretstorage.exceptions")
    fake_exc_mod.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
    fake_exc_mod.LockedException = _FakeLockedError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_exc_mod)

    def _raise_locked(*_args: object) -> NoReturn:
        raise _FakeLockedError("locked")

    monkeypatch.setattr(keyring, "set_password", _raise_locked)
    with pytest.raises(KeyringLocked):
        keyring_utils.write_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk")

    def _raise_missing(*_args: object) -> NoReturn:
        raise _FakeItemNotFoundError("Item does not exist!")

    monkeypatch.setattr(keyring, "set_password", _raise_missing)
    with pytest.raises(KeyringError) as exc_info:
        keyring_utils.write_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY", "sk")
    assert type(exc_info.value) is KeyringError


def test_linux_secret_service_delete_skips_prompt_when_collection_missing_and_fails_closed_when_locked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored=None)
    _install_linux_secret_service(monkeypatch, backend, collection="missing")
    with pytest.raises(PasswordDeleteError):
        keyring_utils.delete_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY")

    _install_linux_secret_service(monkeypatch, backend, collection="locked")
    with pytest.raises(KeyringLocked):
        keyring_utils.delete_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY")


def test_linux_secret_service_delete_api_key_legacy_succeeds_despite_locked_miss_on_current_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored=None)
    _install_linux_secret_service(
        monkeypatch,
        backend,
        collection="locked",
        found={_RELEASED_LEGACY_SERVICE: [object()]},
    )

    delete_api_key_from_keyring("MISTRAL_API_KEY")
    assert backend.deletes == [(_RELEASED_LEGACY_SERVICE, "MISTRAL_API_KEY")]

    # When neither service is visible in a locked collection, deletion still fails closed.
    backend_empty = _RecordingSecretServiceKeyring(stored=None)
    _install_linux_secret_service(
        monkeypatch, backend_empty, collection="locked", found=[]
    )
    with pytest.raises(KeyringLocked):
        delete_api_key_from_keyring("MISTRAL_API_KEY")
    assert backend_empty.deletes == []


def test_linux_get_api_key_degrades_cleanly_on_secret_service_item_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    backend = _RecordingSecretServiceKeyring(stored=None)
    _install_linux_secret_service(monkeypatch, backend, collection="unlocked")

    def _boom(service: str, username: str) -> NoReturn:
        raise _FakeItemNotFoundError("Item does not exist!")

    monkeypatch.setattr(backend, "get_password", _boom)

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    failure = keyring_read_failure("MISTRAL_API_KEY")
    assert failure is not None
    assert "Item does not exist!" in failure


def test_linux_error_normalization_does_not_import_secretstorage_jeepney_or_configparser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(sys.modules, "secretstorage", raising=False)
    monkeypatch.delitem(sys.modules, "secretstorage.exceptions", raising=False)
    monkeypatch.delitem(sys.modules, "jeepney", raising=False)
    monkeypatch.delitem(sys.modules, "jeepney.wrappers", raising=False)
    monkeypatch.delitem(sys.modules, "jeepney.auth", raising=False)
    monkeypatch.delitem(sys.modules, "configparser", raising=False)

    def _fail(*_args: object) -> NoReturn:
        raise RuntimeError("unrelated error")

    monkeypatch.setattr(keyring, "set_password", _fail)
    with pytest.raises(RuntimeError, match="unrelated error"):
        set_api_key_in_keyring("MISTRAL_API_KEY", "sk-secret")

    assert "secretstorage" not in sys.modules
    assert "jeepney" not in sys.modules
    assert "configparser" not in sys.modules
    assert (
        keyring_utils.classify_keyring_error(KeyringError("plain")) == "keyring_error"
    )
    assert keyring_utils.classify_keyring_error(OSError("socket")) == "os_error"
    assert "secretstorage" not in sys.modules
    assert "jeepney" not in sys.modules


# Taken at import, before the autouse fixture pins it to False for each test.
_real_should_use_macos_security = keyring_utils._should_use_macos_security


def _simulate_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(keyring_utils.sys, "platform", "darwin")
    monkeypatch.setattr(
        keyring_utils, "_should_use_macos_security", _real_should_use_macos_security
    )
    monkeypatch.delenv("PYTHON_KEYRING_BACKEND", raising=False)


def test_macos_uses_security_when_no_keyring_backend_was_chosen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _simulate_macos(monkeypatch)
    monkeypatch.setattr(keyring.core, "_keyring_backend", None)

    assert keyring_utils._should_use_macos_security() is True


@pytest.mark.parametrize(
    "backend_class",
    [
        keyring.backends.macOS.Keyring,
        keyring.backends.chainer.ChainerBackend,
        keyring.backends.null.Keyring,
        keyring.backends.fail.Keyring,
    ],
)
def test_macos_uses_security_with_a_backend_shipped_with_keyring(
    monkeypatch: pytest.MonkeyPatch, backend_class: type[KeyringBackend]
) -> None:
    _simulate_macos(monkeypatch)
    keyring.set_keyring(backend_class())

    assert keyring_utils._should_use_macos_security() is True


def test_macos_keeps_security_after_keyring_loads_the_env_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Many developers export this to silence keyring prompts in pip and Poetry.
    _simulate_macos(monkeypatch)
    monkeypatch.setattr(keyring.core, "_keyring_backend", None)
    monkeypatch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")

    assert keyring_utils._should_use_macos_security() is True
    keyring.get_keyring()
    assert keyring_utils._should_use_macos_security() is True


def test_macos_installed_backend_keeps_every_operation_off_the_real_keychain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.stubs.fake_keyring import FakeKeyring

    def _run(args: list[str], **kwargs: object) -> NoReturn:
        raise AssertionError(f"reached the real Keychain: {args[:2]}")

    _simulate_macos(monkeypatch)
    monkeypatch.setattr(keyring_utils, "_exec_security", _run)
    fake = FakeKeyring()
    keyring.set_keyring(fake)

    set_api_key_in_keyring("MISTRAL_API_KEY", "fake-key")
    keyring_utils.clear_api_key_keyring_cache()
    assert get_api_key_from_keyring("MISTRAL_API_KEY") == "fake-key"
    delete_api_key_from_keyring("MISTRAL_API_KEY")

    assert fake.store == {}
    assert (_CURRENT_SERVICE, "MISTRAL_API_KEY") in fake.reads


@pytest.mark.parametrize(
    ("error", "expected_category"),
    [
        (
            PermissionError(
                errno.EACCES,
                "Permission denied",
                "/home/user/.config/python_keyring/keyringrc.cfg",
            ),
            "os_error",
        ),
        (
            configparser.MissingSectionHeaderError("keyringrc.cfg", 1, "garbage"),
            "keyring_error",
        ),
        (
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
            "keyring_error",
        ),
    ],
    ids=["permission_error", "configparser_error", "unicode_decode_error"],
)
def test_keyringrc_config_error_during_backend_load_degrades_reads_writes_and_fails_closed_on_delete(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected_category: str
) -> None:
    def _fail_get_keyring() -> NoReturn:
        raise error

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_keyring", _fail_get_keyring)

    for call in (
        lambda: keyring_utils._get_password(_CURRENT_SERVICE, "MISTRAL_API_KEY"),
        lambda: keyring_utils._set_password(
            _CURRENT_SERVICE, "MISTRAL_API_KEY", "secret"
        ),
    ):
        with pytest.raises(NoKeyringError) as exc_info:
            call()
        assert exc_info.value.__cause__ is None
        assert "keyringrc.cfg" not in str(exc_info.value)
        assert "Permission denied" not in str(exc_info.value)
        assert "garbage" not in str(exc_info.value)

    assert get_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert keyring_read_failure("MISTRAL_API_KEY") is None
    assert probe_api_key_from_keyring("MISTRAL_API_KEY") is None
    assert keyring_has_api_key("MISTRAL_API_KEY") is False
    assert resolve_api_key("MISTRAL_API_KEY", allow_oidc=False) is None
    assert keyring_read_problem("MISTRAL_API_KEY") is None

    with pytest.raises(NoKeyringError):
        set_api_key_in_keyring("MISTRAL_API_KEY", "secret")

    # Deletes must fail closed as a sanitized KeyringError (not NoKeyringError)
    # so sign-out never mistakes a broken keyringrc.cfg for an absent backend.
    for delete_call in (
        lambda: keyring_utils._delete_password(_CURRENT_SERVICE, "MISTRAL_API_KEY"),
        lambda: keyring_utils.delete_keyring_secret(
            _CURRENT_SERVICE, "MISTRAL_API_KEY"
        ),
        lambda: delete_api_key_from_keyring("MISTRAL_API_KEY"),
    ):
        with pytest.raises(KeyringError) as del_exc:
            delete_call()
        assert not isinstance(del_exc.value, NoKeyringError)
        assert del_exc.value.__cause__ is None
        assert "keyringrc.cfg" not in str(del_exc.value)
        assert "Permission denied" not in str(del_exc.value)
        assert "garbage" not in str(del_exc.value)
        assert keyring_utils.classify_keyring_error(del_exc.value) == expected_category


@pytest.mark.parametrize(
    ("backend", "load_error"),
    [
        (keyring.backends.null.Keyring(), None),
        (keyring.backends.fail.Keyring(), None),
        (None, NoKeyringError("no recommended backend")),
        (None, ImportError("missing optional backend")),
    ],
    ids=["null_backend", "fail_backend", "no_keyring_error", "import_error"],
)
def test_delete_raises_no_keyring_error_when_backend_is_missing_or_disabled(
    monkeypatch: pytest.MonkeyPatch,
    backend: KeyringBackend | None,
    load_error: Exception | None,
) -> None:
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: False)
    if backend is not None:
        keyring.set_keyring(backend)
    else:
        assert load_error is not None

        def _fail_get_keyring() -> NoReturn:
            raise load_error

        monkeypatch.setattr(keyring, "get_keyring", _fail_get_keyring)

    with pytest.raises(NoKeyringError):
        keyring_utils.delete_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY")
    with pytest.raises(NoKeyringError):
        delete_api_key_from_keyring("MISTRAL_API_KEY")


def test_delete_invokes_patched_delete_password_when_default_backend_is_fail_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On headless Linux hosts where ``keyring.get_keyring()`` returns
    ``fail.Keyring``, ``_delete_password`` must still delegate to
    ``keyring.delete_password`` instead of short-circuiting before it.
    """
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: False)
    keyring.set_keyring(keyring.backends.fail.Keyring())
    deleted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda service, username: deleted.append((service, username)),
    )

    keyring_utils.delete_keyring_secret(_CURRENT_SERVICE, "MISTRAL_API_KEY")
    assert deleted == [(_CURRENT_SERVICE, "MISTRAL_API_KEY")]


@pytest.mark.parametrize(
    "error",
    [
        PermissionError(
            errno.EACCES,
            "Permission denied",
            "/home/user/.local/share/python_keyring/keyring_pass.cfg",
        ),
        configparser.MissingSectionHeaderError(
            "/home/user/.local/share/python_keyring/keyring_pass.cfg",
            1,
            "top-secret-token-value",
        ),
        UnicodeDecodeError(
            "utf-8", b"\xfftop-secret-token-value", 0, 1, "invalid start byte"
        ),
    ],
    ids=["permission_error", "configparser_error", "unicode_decode_error"],
)
def test_backend_io_and_parse_errors_become_sanitized_keyring_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def _fail(*_args: str) -> NoReturn:
        raise error

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring, "get_password", _fail)
    monkeypatch.setattr(keyring, "set_password", _fail)
    monkeypatch.setattr(keyring, "delete_password", _fail)

    with pytest.raises(KeyringError) as get_exc:
        keyring_utils._get_password(_CURRENT_SERVICE, "MISTRAL_API_KEY")
    assert not isinstance(get_exc.value, NoKeyringError)
    assert get_exc.value.__cause__ is None
    assert "keyring_pass.cfg" not in str(get_exc.value)
    assert "Permission denied" not in str(get_exc.value)
    assert "top-secret-token-value" not in str(get_exc.value)

    assert resolve_api_key("MISTRAL_API_KEY", allow_oidc=False) is None
    problem = keyring_read_problem("MISTRAL_API_KEY")
    assert problem == "Can't get password from system keyring"
    assert keyring_read_failure("MISTRAL_API_KEY") == problem

    with pytest.raises(KeyringError) as set_exc:
        set_api_key_in_keyring("MISTRAL_API_KEY", "secret")
    assert not isinstance(set_exc.value, NoKeyringError)
    assert set_exc.value.__cause__ is None
    assert "keyring_pass.cfg" not in str(set_exc.value)
    assert "top-secret-token-value" not in str(set_exc.value)

    with pytest.raises(KeyringError) as del_exc:
        delete_api_key_from_keyring("MISTRAL_API_KEY")
    assert not isinstance(del_exc.value, NoKeyringError)
    assert del_exc.value.__cause__ is None
    assert "keyring_pass.cfg" not in str(del_exc.value)
    assert "top-secret-token-value" not in str(del_exc.value)


def test_windows_credential_error_precedes_os_error_normalization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _WindowsOSError(OSError):
        def __init__(self, winerror: int, funcname: str, strerror: str) -> None:
            super().__init__(winerror, strerror)
            self.winerror = winerror
            self.funcname = funcname

    backend = FakeWindowsKeyring()
    keyring.set_keyring(backend)

    def _fail_write(service: str, username: str, password: str) -> NoReturn:
        raise _WindowsOSError(1783, "CredWrite", "The stub received bad data.")

    def _fail_read(service: str, username: str) -> NoReturn:
        raise _WindowsOSError(1312, "CredRead", "No logon session.")

    monkeypatch.setattr(backend, "set_password", _fail_write)
    monkeypatch.setattr(backend, "get_password", _fail_read)

    with pytest.raises(KeyringSecretTooLargeError, match="1783"):
        set_api_key_in_keyring("CUSTOM_API_KEY", "secret")
    with pytest.raises(KeyringError, match="No logon session") as read_exc:
        keyring_utils.read_keyring_secret(_CURRENT_SERVICE, "CUSTOM_API_KEY")
    assert not isinstance(read_exc.value, KeyringSecretTooLargeError)


def test_keyring_locked_and_password_delete_error_propagate_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _locked(*_args: str) -> NoReturn:
        raise KeyringLocked("locked")

    monkeypatch.setattr(keyring, "get_password", _locked)
    monkeypatch.setattr(keyring, "set_password", _locked)
    monkeypatch.setattr(keyring, "delete_password", _locked)

    with pytest.raises(KeyringLocked):
        keyring_utils._get_password(_CURRENT_SERVICE, "CUSTOM_API_KEY")
    with pytest.raises(KeyringLocked):
        keyring_utils._set_password(_CURRENT_SERVICE, "CUSTOM_API_KEY", "secret")
    with pytest.raises(KeyringLocked):
        keyring_utils._delete_password(_CURRENT_SERVICE, "CUSTOM_API_KEY")

    def _missing(*_args: str) -> NoReturn:
        raise PasswordDeleteError("missing")

    monkeypatch.setattr(keyring, "delete_password", _missing)
    with pytest.raises(PasswordDeleteError):
        keyring_utils._delete_password(_CURRENT_SERVICE, "CUSTOM_API_KEY")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("1", True),
        ("true", True),
        ("YES", True),
        (" on ", True),
    ],
)
def test_is_keyring_sign_out_skipped_parses_env_var(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: bool
) -> None:
    if raw is None:
        monkeypatch.delenv(keyring_utils.SKIP_KEYRING_SIGN_OUT_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(keyring_utils.SKIP_KEYRING_SIGN_OUT_ENV_VAR, raw)
    assert keyring_utils.is_keyring_sign_out_skipped() is expected


def test_is_keyring_sign_out_skipped_uses_session_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    monkeypatch.delenv(keyring_utils.SKIP_KEYRING_SIGN_OUT_ENV_VAR, raising=False)
    with using_session_environment(
        SessionEnvironment.from_client({
            keyring_utils.SKIP_KEYRING_SIGN_OUT_ENV_VAR: "1"
        })
    ):
        assert keyring_utils.is_keyring_sign_out_skipped() is True

    monkeypatch.setenv(keyring_utils.SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    with using_session_environment(SessionEnvironment.from_client({})):
        assert keyring_utils.is_keyring_sign_out_skipped() is False


@pytest.mark.parametrize(
    ("platform", "windows", "legacy", "expected"),
    [
        ("darwin", False, (), "Keychain Access (ai.mistral.vibe.oidc)"),
        ("darwin", False, ("vibe",), "Keychain Access (ai.mistral.vibe / legacy vibe)"),
        ("win32", True, (), "Credential Manager (ai.mistral.vibe.oidc)"),
        (
            "linux",
            False,
            (),
            "Seahorse or `secret-tool clear service ai.mistral.vibe.oidc`",
        ),
        (
            "linux",
            False,
            ("vibe",),
            "Seahorse or `secret-tool clear service ai.mistral.vibe` or "
            "`secret-tool clear service vibe`",
        ),
        (
            "freebsd",
            False,
            (),
            "Keychain Access (ai.mistral.vibe.oidc on macOS), "
            "Credential Manager (ai.mistral.vibe.oidc on Windows), or "
            "Seahorse / `secret-tool clear service ai.mistral.vibe.oidc` (Linux)",
        ),
    ],
)
def test_format_keyring_manual_delete_hint(
    platform: str, windows: bool, legacy: tuple[str, ...], expected: str
) -> None:
    service = "ai.mistral.vibe" if legacy else "ai.mistral.vibe.oidc"
    assert (
        keyring_utils.format_keyring_manual_delete_hint(
            service, legacy_services=legacy, platform=platform, windows=windows
        )
        == expected
    )


def test_read_api_key_from_keyring_service_is_uncached_and_read_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import keyring

    from tests.stubs.fake_keyring import FakeKeyring

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    backend = FakeKeyring()
    backend.store[(keyring_utils.API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = "key-a"
    backend.store[
        (keyring_utils.LEGACY_API_KEY_KEYRING_SERVICES[0], "MISTRAL_API_KEY")
    ] = "key-b"
    keyring.set_keyring(backend)
    keyring_utils.clear_api_key_keyring_cache()

    # Warm the process cache with key-a.
    assert keyring_utils.get_api_key_from_keyring("MISTRAL_API_KEY") == "key-a"

    # Mutate backend directly (simulating another client saving a replacement key).
    backend.store[(keyring_utils.API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = "key-c"

    assert (
        keyring_utils.read_api_key_from_keyring_service(
            keyring_utils.API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY"
        )
        == "key-c"
    )
    assert (
        keyring_utils.read_api_key_from_keyring_service(
            keyring_utils.LEGACY_API_KEY_KEYRING_SERVICES[0], "MISTRAL_API_KEY"
        )
        == "key-b"
    )


def test_delete_matching_api_key_from_keyring_deletes_only_matching_services(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib

    import keyring

    from tests.stubs.fake_keyring import FakeKeyring

    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    legacy_service = keyring_utils.LEGACY_API_KEY_KEYRING_SERVICES[0]
    backend = FakeKeyring()
    backend.store[(keyring_utils.API_KEY_KEYRING_SERVICE, "MISTRAL_API_KEY")] = (
        "rejected-key-a"
    )
    backend.store[(legacy_service, "MISTRAL_API_KEY")] = "workspace-key-b"
    keyring.set_keyring(backend)
    keyring_utils.clear_api_key_keyring_cache()

    expected_sha256 = hashlib.sha256(b"rejected-key-a").digest()
    deleted = keyring_utils.delete_matching_api_key_from_keyring(
        "MISTRAL_API_KEY", expected_sha256
    )

    assert deleted is True
    assert (
        keyring_utils.API_KEY_KEYRING_SERVICE,
        "MISTRAL_API_KEY",
    ) not in backend.store
    assert backend.store[(legacy_service, "MISTRAL_API_KEY")] == "workspace-key-b"

    # Calling again with the same digest is a no-op and preserves key-b.
    assert (
        keyring_utils.delete_matching_api_key_from_keyring(
            "MISTRAL_API_KEY", expected_sha256
        )
        is False
    )
    assert backend.store[(legacy_service, "MISTRAL_API_KEY")] == "workspace-key-b"
