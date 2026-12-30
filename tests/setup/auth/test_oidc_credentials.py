from __future__ import annotations

import asyncio
import base64
from contextlib import contextmanager
import json
import logging
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
from threading import Event, get_ident
import time
import traceback
from typing import Literal

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2
import keyring
import keyring.backends.fail
from keyring.errors import (
    InitError,
    KeyringError,
    KeyringLocked,
    NoKeyringError,
    PasswordDeleteError,
    PasswordSetError,
)
from pydantic import SecretStr, ValidationError
import pytest

from tests.stubs.fake_keyring import FakeWindowsCredentialError, FakeWindowsKeyring
from vibe.core.paths import GLOBAL_ENV_FILE, OIDC_SEALED_TOKENS_FILE, OIDC_TOKENS_FILE
from vibe.setup.auth import _oidc_credentials, _oidc_key
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    _probe_stored_oidc_session,
    effective_cli_auth_mechanism,
)
from vibe.setup.auth._oidc_client import OidcClient
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcFallbackReason,
    OidcSaveOutcome,
    OidcSessionUnreadError,
    OidcSignOutIncompleteError,
    OidcStorageError,
    OidcTenant,
    OidcTokens,
    bump_oidc_slot_generation,
    clear_oidc_token_cache,
    oidc_session_generation,
    oidc_slot_generation,
)
from vibe.setup.auth._oidc_service import OidcService
from vibe.utils.api_keys import process_keyring_reads
from vibe.utils.keyring import SKIP_KEYRING_SIGN_OUT_ENV_VAR
from vibe.utils.session_environment import SessionEnvironment, using_session_environment
from vibe.utils.token_store import (
    TOKEN_STORE_ENV_VAR,
    TokenStoreError,
    reset_token_store_state,
)

_SERVICE = "ai.mistral.vibe.oidc"
_ENTRY = "cli-oidc:v1:tokens"
_FALLBACK_ENTRY = "cli-oidc:v1:tokens:fallback"
_KEY_ENTRY = "cli-oidc:v1:key"
_SEALED_ENTRY = "cli-oidc:v1:sealed-tokens"
_SECRETS = ("access-secret", "refresh-secret", "id-secret")


class FakeKeyring:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}
        self.calls: list[tuple[str, str, str]] = []
        self.thread_ids: list[int] = []

    def get_password(self, service: str, username: str) -> str | None:
        self._record("get", service, username)
        return self.values.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self._record("set", service, username)
        self.values[service, username] = password

    def delete_password(self, service: str, username: str) -> None:
        self._record("delete", service, username)
        if (service, username) not in self.values:
            raise PasswordDeleteError()
        del self.values[service, username]

    def _record(self, operation: str, service: str, username: str) -> None:
        self.calls.append((operation, service, username))
        self.thread_ids.append(get_ident())


@pytest.fixture(autouse=True)
def fake_keyring(monkeypatch: pytest.MonkeyPatch) -> FakeKeyring:
    backend = FakeKeyring()
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    for var in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(keyring, "get_password", backend.get_password)
    monkeypatch.setattr(keyring, "set_password", backend.set_password)
    monkeypatch.setattr(keyring, "delete_password", backend.delete_password)
    return backend


@pytest.fixture
def tokens() -> OidcTokens:
    return OidcTokens(
        issuer="https://auth.example.test",
        client_id="vibe-cli",
        audience="https://api.example.test",
        subject="user-123",
        access_token=SecretStr(_SECRETS[0]),
        refresh_token=SecretStr(_SECRETS[1]),
        id_token=SecretStr(_SECRETS[2]),
        expires_at=1_900_000_000.5,
    )


def test_tokens_json_contains_actual_secrets_but_python_and_repr_do_not(tokens):
    payload = json.loads(tokens.model_dump_json())

    assert payload["version"] == 1
    for field, secret in zip(
        ("access_token", "refresh_token", "id_token"), _SECRETS, strict=True
    ):
        assert payload[field] == secret
        assert tokens.model_dump(mode="json")[field] == secret
        assert isinstance(tokens.model_dump()[field], SecretStr)
        assert secret not in repr(tokens)
        assert secret not in str(tokens)
        assert secret not in str(tokens.model_dump())
    assert OidcTokens.model_validate_json(tokens.model_dump_json()) == tokens


@pytest.mark.parametrize("version", [0, 2, "1", None])
def test_tokens_reject_unsupported_versions(tokens, version):
    payload = tokens.model_dump(mode="json")
    payload["version"] = version

    with pytest.raises(ValidationError):
        OidcTokens.model_validate(payload)


def test_tokens_default_version_and_forbid_unknown_fields(tokens):
    payload = tokens.model_dump(mode="json")
    del payload["version"]
    assert OidcTokens.model_validate(payload).version == 1

    payload["unknown"] = "unexpected"
    with pytest.raises(ValidationError):
        OidcTokens.model_validate(payload)


@pytest.mark.parametrize(
    "field",
    [
        "issuer",
        "client_id",
        "audience",
        "subject",
        "access_token",
        "refresh_token",
        "id_token",
        "expires_at",
    ],
)
def test_tokens_require_bundle_fields(tokens, field):
    payload = tokens.model_dump(mode="json")
    del payload[field]

    with pytest.raises(ValidationError):
        OidcTokens.model_validate(payload)


def test_tokens_matches_config(tokens):
    config = OidcConfig(
        issuer=tokens.issuer,
        client_id=tokens.client_id,
        audience=tokens.audience,
        redirect_uri="http://127.0.0.1:8766/callback",
    )
    assert tokens.matches(config)


@pytest.mark.parametrize(
    "mismatch",
    [
        {"issuer": "https://other.example.test"},
        {"client_id": "other-client"},
        {"audience": "https://other-api.example.test"},
    ],
    ids=["issuer", "client_id", "audience"],
)
def test_tokens_matches_rejects_issuer_client_or_audience_mismatch(tokens, mismatch):
    config = OidcConfig(
        issuer=tokens.issuer,
        client_id=tokens.client_id,
        audience=tokens.audience,
        redirect_uri="http://127.0.0.1:8766/callback",
    )
    assert not tokens.model_copy(update=mismatch).matches(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_refresh_token", [True, False])
async def test_store_round_trip_and_clear(tokens, fake_keyring, has_refresh_token):
    if not has_refresh_token:
        tokens = tokens.model_copy(update={"refresh_token": None})
    store = OidcCredentialStore()
    assert await store.load() is None

    await store.save(tokens)
    raw = fake_keyring.values[_SERVICE, _ENTRY]
    payload = json.loads(raw)
    assert payload["access_token"] == _SECRETS[0]
    assert payload["refresh_token"] == (_SECRETS[1] if has_refresh_token else None)
    assert payload["id_token"] == _SECRETS[2]
    assert "**********" not in raw
    assert await OidcCredentialStore().load() == tokens

    await store.clear()
    assert await store.load() is None
    await store.clear()
    assert fake_keyring.values == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("write_fails", [False, True])
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_save_waits_for_worker_before_returning(
    tokens, fake_keyring, monkeypatch, write_fails, cancel_count
):
    started = asyncio.Event()
    release = Event()
    finished = Event()
    loop = asyncio.get_running_loop()

    def blocked_write(service, username, password):
        loop.call_soon_threadsafe(started.set)
        release.wait()
        try:
            if write_fails:
                raise KeyringError(" ".join(_SECRETS))
            fake_keyring.set_password(service, username, password)
        finally:
            finished.set()

    if write_fails:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    monkeypatch.setattr(keyring, "set_password", blocked_write)
    store = OidcCredentialStore()
    task = asyncio.create_task(store.save(tokens, complete_on_cancel=True))
    try:
        await started.wait()
        for _ in range(cancel_count):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        assert not finished.is_set()
        assert fake_keyring.values == {}

        release.set()
        if write_fails:
            with pytest.raises(OidcStorageError, match="Could not save"):
                await task
        else:
            await task
        assert not task.cancelled()

        assert finished.is_set()
        if write_fails:
            assert fake_keyring.values == {}
        else:
            assert fake_keyring.values[_SERVICE, _ENTRY] == tokens.model_dump_json()
            await store.clear()
            assert fake_keyring.values == {}
            assert fake_keyring.calls == [
                ("set", _SERVICE, _ENTRY),
                ("delete", _SERVICE, _ENTRY),
            ]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("delete_fails", [False, True])
@pytest.mark.parametrize("cancel_count", [1, 2])
async def test_cancelled_clear_holds_service_lock_until_worker_finishes(
    tokens, fake_keyring, monkeypatch, delete_fails, cancel_count
):
    store = OidcCredentialStore()
    await store.save(tokens)
    service = OidcService(
        OidcClient(
            OidcConfig(
                tokens.issuer,
                tokens.client_id,
                tokens.audience,
                "http://127.0.0.1:8766/callback",
            )
        ),
        store,
    )
    started = asyncio.Event()
    replacement_started = asyncio.Event()
    release = Event()
    finished = Event()
    loop = asyncio.get_running_loop()

    def blocked_delete(keyring_service, username):
        loop.call_soon_threadsafe(started.set)
        release.wait()
        try:
            if delete_fails:
                raise KeyringError(" ".join(_SECRETS))
            fake_keyring.delete_password(keyring_service, username)
        finally:
            finished.set()

    async def save_replacement():
        replacement_started.set()
        async with service._lock:
            assert finished.is_set()
            await store.save(tokens)

    monkeypatch.setattr(keyring, "delete_password", blocked_delete)
    clear_task = asyncio.create_task(service.clear())
    replacement_task = None
    try:
        await started.wait()
        replacement_task = asyncio.create_task(save_replacement())
        await replacement_started.wait()
        for _ in range(cancel_count):
            clear_task.cancel()
            await asyncio.sleep(0)
            assert not clear_task.done()
            assert not replacement_task.done()
            assert service._lock.locked()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await clear_task
        await replacement_task
        assert await store.load() == tokens
        assert finished.is_set()
    finally:
        release.set()
        await asyncio.gather(
            clear_task,
            *([replacement_task] if replacement_task else []),
            return_exceptions=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("nonce", [None, "original-login-nonce"])
async def test_store_persists_optional_nonce(tokens, fake_keyring, nonce):
    tokens = tokens.model_copy(update={"nonce": nonce})
    store = OidcCredentialStore()

    await store.save(tokens)

    assert json.loads(fake_keyring.values[_SERVICE, _ENTRY])["nonce"] == nonce
    assert await store.load() == tokens


@pytest.mark.asyncio
async def test_store_loads_bundle_without_nonce(tokens, fake_keyring):
    payload = tokens.model_dump(mode="json")
    del payload["nonce"]
    fake_keyring.values[_SERVICE, _ENTRY] = json.dumps(payload)

    loaded = await OidcCredentialStore().load()

    assert loaded == tokens
    assert loaded is not None
    assert loaded.nonce is None


@pytest.mark.asyncio
async def test_clear_confirms_already_absent_entry(fake_keyring):
    await OidcCredentialStore().clear()

    assert fake_keyring.calls == [
        ("delete", _SERVICE, _ENTRY),
        ("get", _SERVICE, _ENTRY),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_value", ["tokens", ""])
async def test_clear_delete_error_with_remaining_entry_is_sanitized(
    tokens, fake_keyring, monkeypatch, caplog, stored_value
):
    raw = tokens.model_dump_json() if stored_value == "tokens" else stored_value
    fake_keyring.values[_SERVICE, _ENTRY] = raw

    def fail_delete(service, username):
        # keyring 25.7 macOS.Keyring.delete_password wraps every api.Error.
        fake_keyring._record("delete", service, username)
        raise PasswordDeleteError("Access denied: " + " ".join(_SECRETS))

    monkeypatch.setattr(keyring, "delete_password", fail_delete)

    with pytest.raises(OidcStorageError, match="remove") as exc_info:
        await OidcCredentialStore().clear()

    assert fake_keyring.values[_SERVICE, _ENTRY] == raw
    assert fake_keyring.calls == [
        ("delete", _SERVICE, _ENTRY),
        ("get", _SERVICE, _ENTRY),
    ]
    rendered = "".join(traceback.format_exception(exc_info.value))
    for secret in _SECRETS:
        assert secret not in rendered
        assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [KeyringError, NoKeyringError, ImportError])
async def test_clear_delete_error_with_failed_verification_is_sanitized(
    tokens, fake_keyring, monkeypatch, caplog, error_type
):
    raw = tokens.model_dump_json()
    fake_keyring.values[_SERVICE, _ENTRY] = raw

    def fail_delete(service, username):
        fake_keyring._record("delete", service, username)
        raise PasswordDeleteError(" ".join(_SECRETS))

    def fail_read(service, username):
        fake_keyring._record("get", service, username)
        raise error_type(" ".join(_SECRETS))

    monkeypatch.setattr(keyring, "delete_password", fail_delete)
    monkeypatch.setattr(keyring, "get_password", fail_read)

    with pytest.raises(OidcStorageError, match="verify") as exc_info:
        await OidcCredentialStore().clear()

    assert fake_keyring.values[_SERVICE, _ENTRY] == raw
    assert fake_keyring.calls == [
        ("delete", _SERVICE, _ENTRY),
        ("get", _SERVICE, _ENTRY),
    ]
    rendered = "".join(traceback.format_exception(exc_info.value))
    for secret in _SECRETS:
        assert secret not in rendered
        assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement", ["clear", "login", "unchanged"])
async def test_conditional_refresh_save_respects_shared_slot(tokens, replacement):
    store = OidcCredentialStore()
    other = OidcCredentialStore()
    await store.save(tokens)
    rotated = tokens.model_copy(update={"refresh_token": SecretStr("rotated-refresh")})
    new_login = tokens.model_copy(update={"subject": "other-account"})
    if replacement == "clear":
        await other.clear()
    elif replacement == "login":
        await other.save(new_login)
    saved = await store.save_if_current(rotated, expected=tokens)
    assert saved is (replacement == "unchanged")
    expected = (
        None
        if replacement == "clear"
        else new_login
        if replacement == "login"
        else rotated
    )
    assert await store.load() == expected


@pytest.mark.asyncio
async def test_other_store_clear_waits_for_conditional_write(
    tokens, fake_keyring, monkeypatch
):
    store = OidcCredentialStore()
    other = OidcCredentialStore()
    await store.save(tokens)
    rotated = tokens.model_copy(update={"refresh_token": SecretStr("rotated-refresh")})
    writing = asyncio.Event()
    clearing = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    original_clear = other._clear_locked

    def blocked_write(service, username, raw):
        loop.call_soon_threadsafe(writing.set)
        release.wait()
        fake_keyring.set_password(service, username, raw)

    def record_clear():
        loop.call_soon_threadsafe(clearing.set)
        original_clear()

    monkeypatch.setattr(keyring, "set_password", blocked_write)
    monkeypatch.setattr(other, "_clear_locked", record_clear)
    refresh = asyncio.create_task(store.save_if_current(rotated, expected=tokens))
    clear = None
    try:
        await asyncio.wait_for(writing.wait(), 2)
        clear = asyncio.create_task(other.clear())
        await asyncio.wait_for(clearing.wait(), 2)
        assert not clear.done()
        release.set()
        assert await asyncio.wait_for(refresh, 2)
        await asyncio.wait_for(clear, 2)
        assert await other.load() is None
    finally:
        release.set()
        await asyncio.gather(
            refresh, *([clear] if clear else []), return_exceptions=True
        )


@pytest.mark.asyncio
async def test_store_keeps_slot_in_memory_until_reload(tokens, fake_keyring):
    store = OidcCredentialStore()
    assert await store.load() is None
    await store.save(tokens)
    reads = fake_keyring.calls.count(("get", _SERVICE, _ENTRY))
    assert await OidcCredentialStore().load() == tokens
    assert fake_keyring.calls.count(("get", _SERVICE, _ENTRY)) == reads

    # Another process rotated the slot: only an explicit reload sees it.
    replacement = tokens.model_copy(update={"access_token": SecretStr("new-access")})
    fake_keyring.values[_SERVICE, _ENTRY] = replacement.model_dump_json()
    assert await store.load() == tokens
    assert await store.reload() == replacement
    assert await store.load() == replacement

    await store.clear()
    assert await OidcCredentialStore().load() is None


@pytest.mark.asyncio
async def test_store_only_touches_oidc_slot_and_never_migrates_api_keys(
    tokens, fake_keyring
):
    untouched = {
        (service, entry): "api-key-or-legacy-value"
        for service in ("ai.mistral.vibe", "vibe")
        for entry in ("MISTRAL_API_KEY", "CUSTOM_API_KEY", _ENTRY)
    }
    fake_keyring.values.update(untouched)
    store = OidcCredentialStore()

    assert await store.load() is None
    await store.save(tokens)
    await store.clear()

    assert fake_keyring.values == untouched
    assert fake_keyring.calls == [
        ("get", _SERVICE, _ENTRY),
        ("set", _SERVICE, _ENTRY),
        ("delete", _SERVICE, _ENTRY),
    ]


@pytest.mark.asyncio
async def test_keyring_io_runs_off_event_loop_thread(tokens, fake_keyring):
    event_loop_thread = get_ident()
    store = OidcCredentialStore()

    await store.save(tokens)
    await store.reload()
    await store.clear()

    assert len(fake_keyring.thread_ids) == 3
    assert all(thread_id != event_loop_thread for thread_id in fake_keyring.thread_ids)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["load", "save", "clear"])
@pytest.mark.parametrize(
    "error_type", [KeyringError, NoKeyringError, PasswordSetError, ImportError]
)
async def test_storage_errors_are_sanitized(
    tokens, monkeypatch, caplog, operation, error_type
):
    def fail(*args):
        raise error_type(" ".join(_SECRETS))

    method = {
        "load": "get_password",
        "save": "set_password",
        "clear": "delete_password",
    }
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    monkeypatch.setattr(keyring, method[operation], fail)
    store = OidcCredentialStore()

    with pytest.raises(OidcStorageError) as exc_info:
        if operation == "save":
            await store.save(tokens)
        else:
            await getattr(store, operation)()

    error = exc_info.value
    rendered = "".join(traceback.format_exception(error))
    assert error.__cause__ is None
    assert error.__suppress_context__
    for secret in _SECRETS:
        assert secret not in str(error)
        assert secret not in repr(error)
        assert secret not in rendered
        assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["json", "version", "extra", "missing", "secret"])
async def test_invalid_stored_bundle_raises_sanitized_error(
    tokens, fake_keyring, caplog, invalid
):
    payload = tokens.model_dump(mode="json")
    if invalid == "version":
        payload["version"] = 2
    elif invalid == "extra":
        payload["unexpected"] = _SECRETS[0]
    elif invalid == "missing":
        del payload["issuer"]
    elif invalid == "secret":
        payload["access_token"] = {"secret": _SECRETS[0]}
    raw = " ".join(_SECRETS) if invalid == "json" else json.dumps(payload)
    fake_keyring.values[_SERVICE, _ENTRY] = raw

    with pytest.raises(OidcStorageError, match="invalid") as exc_info:
        await OidcCredentialStore().load()

    rendered = "".join(traceback.format_exception(exc_info.value))
    for secret in _SECRETS:
        assert secret not in rendered
        assert secret not in caplog.text
    assert fake_keyring.values[_SERVICE, _ENTRY] == raw
    assert fake_keyring.calls == [("get", _SERVICE, _ENTRY)]


@pytest.mark.asyncio
async def test_disabled_keyring_skips_reads_and_fails_mutations(
    tokens, fake_keyring, monkeypatch
):
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()
    original = fake_keyring.values.copy()
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    store = OidcCredentialStore()

    assert await store.load() is None
    with pytest.raises(OidcStorageError, match="disabled"):
        await store.save(tokens)
    with pytest.raises(OidcStorageError, match="disabled"):
        await store.clear()

    assert fake_keyring.calls == []
    assert fake_keyring.values == original


@pytest.mark.asyncio
async def test_failed_write_never_falls_back_to_env_file(tokens, monkeypatch, tmp_path):
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv("MISTRAL_API_KEY", "existing-api-key")
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    env_file = tmp_path / ".env"
    original = "MISTRAL_API_KEY=existing-api-key\n"
    env_file.write_text(original, encoding="utf-8")

    def fail(*args):
        raise KeyringError(_SECRETS[0])

    monkeypatch.setattr(keyring, "set_password", fail)
    with pytest.raises(OidcStorageError):
        await OidcCredentialStore().save(tokens)

    assert env_file.read_text(encoding="utf-8") == original
    assert sorted(path.name for path in tmp_path.iterdir()) == [".env"]


@pytest.mark.asyncio
async def test_take_returns_the_keyring_session_and_deletes_it(tokens, fake_keyring):
    store = OidcCredentialStore()
    await store.save(tokens)
    rotated = tokens.model_copy(update={"refresh_token": SecretStr("rotated-refresh")})
    # Another process rotated the slot behind this process's cached copy.
    fake_keyring.values[_SERVICE, _ENTRY] = rotated.model_dump_json()
    assert await store.take() == rotated
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert await store.take() is None


@pytest.mark.asyncio
async def test_take_cannot_interleave_with_a_conditional_write(
    tokens, fake_keyring, monkeypatch
):
    """The session ``take`` returns is the one it deleted: a refresh that
    rotates the slot runs entirely before or after it.
    """
    store = OidcCredentialStore()
    other = OidcCredentialStore()
    await store.save(tokens)
    rotated = tokens.model_copy(update={"refresh_token": SecretStr("rotated-refresh")})
    reading = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()
    original_get = fake_keyring.get_password

    def blocked_read(service, username):
        value = original_get(service, username)
        loop.call_soon_threadsafe(reading.set)
        release.wait()
        return value

    monkeypatch.setattr(keyring, "get_password", blocked_read)
    take = asyncio.create_task(other.take())
    refresh = None
    try:
        await asyncio.wait_for(reading.wait(), 2)
        monkeypatch.setattr(keyring, "get_password", original_get)
        refresh = asyncio.create_task(store.save_if_current(rotated, expected=tokens))
        await asyncio.sleep(0.05)
        assert not refresh.done()
        release.set()
        assert await asyncio.wait_for(take, 2) == tokens
        assert not await asyncio.wait_for(refresh, 2)
        assert (_SERVICE, _ENTRY) not in fake_keyring.values
    finally:
        release.set()
        await asyncio.gather(
            take, *([refresh] if refresh else []), return_exceptions=True
        )


@pytest.mark.asyncio
async def test_generation_fence_rejects_stale_refresh_even_when_relogged_with_same_tokens(
    tokens, fake_keyring
):
    """If a logout + re-login happens in this process while a refresh was in
    flight, even identical token material is fenced by the slot generation.
    """
    store = OidcCredentialStore()
    await store.save(tokens)
    loaded, generation = await store.load_with_generation()
    assert loaded == tokens

    await store.clear()
    await store.save(tokens)

    rotated = tokens.model_copy(update={"access_token": SecretStr("stale-refresh")})
    assert not await store.save_if_current(
        rotated, expected=tokens, expected_generation=generation
    )
    assert await store.load() == tokens


@pytest.mark.asyncio
async def test_session_id_fences_same_account_relogin_from_delayed_refresh_and_tenant(
    tokens, fake_keyring
):
    """A newer sign-in of the same account carries a different ``session_id``;
    a delayed refresh or tenant write from the older session is rejected and
    restarting preserves the newer sign-in.
    """
    store = OidcCredentialStore()
    old_session = tokens.model_copy(update={"session_id": "session-1"})
    new_session = tokens.model_copy(
        update={
            "session_id": "session-2",
            "access_token": SecretStr("new-access"),
            "refresh_token": SecretStr("new-refresh"),
        }
    )
    await store.save(old_session)
    # Another process signs in again as the same user (different session_id).
    fake_keyring.values[_SERVICE, _ENTRY] = new_session.model_dump_json()

    delayed_refresh = old_session.model_copy(
        update={"access_token": SecretStr("delayed-old-refresh")}
    )
    assert not await store.save_if_current(delayed_refresh, expected=old_session)
    store.save_tenant(
        old_session,
        OidcTenant(selection="", organization_id="stale-org", workspace_id="stale-ws"),
    )

    # Simulate restart: clear in-memory cache and reload from storage.
    clear_oidc_token_cache()
    restarted = await OidcCredentialStore().load()
    assert restarted == new_session
    assert restarted is not None
    assert restarted.tenant is None


@pytest.mark.asyncio
async def test_generation_fence_rejects_delayed_tenant_write_after_logout(
    tokens, fake_keyring
):
    store = OidcCredentialStore()
    await store.save(tokens)
    generation = oidc_session_generation()
    bump_oidc_slot_generation()

    store.save_tenant(
        tokens,
        OidcTenant(selection="", organization_id="stale-org", workspace_id="stale-ws"),
        expected_generation=generation,
    )

    clear_oidc_token_cache()
    reloaded = await OidcCredentialStore().load()
    assert reloaded is not None
    assert reloaded.tenant is None
    assert oidc_slot_generation() > 0


@pytest.mark.parametrize("intervening", ["logout", "relogin"])
def test_concurrent_processes_sharing_storage_fence_delayed_refresh(
    tokens: OidcTokens, tmp_path: Path, intervening: str
) -> None:
    """Two real OS processes share one backing credential file and the
    cross-process slot lock. Process A begins a conditional refresh write and
    blocks only after acquiring the lock, or starts its write after Process B
    holds the lock for logout/re-login: in both cases Process B's logout or
    newer sign-in survives, including on a fresh restart read afterward.
    """
    slot_file = tmp_path / "shared-keyring.json"
    lock_base = tmp_path / "slot-lock"
    ready_file = tmp_path / "proc-b-holding-lock"
    release_file = tmp_path / "release-proc-b"

    old_session = tokens.model_copy(update={"session_id": "session-old"})
    new_session = tokens.model_copy(
        update={
            "session_id": "session-new",
            "subject": "user-new",
            "access_token": SecretStr("new-access"),
            "refresh_token": SecretStr("new-refresh"),
            "id_token": SecretStr("new-id"),
        }
    )
    stale_refresh = old_session.model_copy(
        update={
            "access_token": SecretStr("stale-refreshed-access"),
            "refresh_token": SecretStr("stale-refreshed-refresh"),
        }
    )
    slot_file.write_text(old_session.model_dump_json(), encoding="utf-8")

    # Shared helper snippet that wires keyring to ``slot_file`` and pins the
    # cross-process lock path to ``lock_base`` so both child processes contend
    # on the same OS lock without touching the host keyring.
    setup_snippet = """
import json, os, sys, time
from pathlib import Path
import keyring
from keyring.errors import PasswordDeleteError
from vibe.setup.auth import _oidc_credentials
from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
from vibe.utils import keyring as keyring_utils

slot_file = Path(sys.argv[1])
lock_base = Path(sys.argv[2])
_oidc_credentials._cross_process_lock_path = lambda: lock_base
keyring_utils._should_use_macos_security = lambda: False
os.environ["VIBE_TOKEN_STORE"] = "keyring"
os.environ.pop("VIBE_TEST_DISABLE_KEYRING", None)

def get_pw(service, username):
    return slot_file.read_text("utf-8") if slot_file.exists() else None

def set_pw(service, username, value):
    slot_file.write_text(value, "utf-8")

def del_pw(service, username):
    if not slot_file.exists():
        raise PasswordDeleteError()
    slot_file.unlink()

keyring.get_password = get_pw
keyring.set_password = set_pw
keyring.delete_password = del_pw
"""

    # Process B acquires the cross-process slot lock, performs logout or
    # newer sign-in, signals readiness, and holds the lock until released so
    # Process A's delayed conditional write genuinely contends on the OS lock.
    proc_b_script = (
        setup_snippet
        + """
ready_file = Path(sys.argv[3])
release_file = Path(sys.argv[4])
mode = sys.argv[5]
new_json = sys.argv[6]

orig_del = keyring.delete_password
orig_set = keyring.set_password

def slow_del(s, u):
    orig_del(s, u)
    ready_file.write_text("ready", "utf-8")
    while not release_file.exists():
        time.sleep(0.01)

def slow_set(s, u, v):
    orig_set(s, u, v)
    ready_file.write_text("ready", "utf-8")
    while not release_file.exists():
        time.sleep(0.01)

store = OidcCredentialStore()
if mode == "logout":
    keyring.delete_password = slow_del
    store._clear_locked()
else:
    keyring.set_password = slow_set
    store._save_locked(OidcTokens.model_validate_json(new_json))
"""
    )

    # Process A tries to commit its stale refresh against ``old_session``.
    proc_a_script = (
        setup_snippet
        + """
old_tokens = OidcTokens.model_validate_json(sys.argv[3])
stale_tokens = OidcTokens.model_validate_json(sys.argv[4])
saved = OidcCredentialStore()._save_if_current(stale_tokens, expected=old_tokens)
print("SAVED" if saved else "REJECTED")
"""
    )

    child_env = os.environ.copy()
    child_env["VIBE_HOME"] = str(tmp_path / "child-vibe-home")
    child_env["VIBE_TOKEN_STORE"] = "keyring"
    child_env.pop("VIBE_TEST_DISABLE_KEYRING", None)

    proc_b = subprocess.Popen(
        [
            sys.executable,
            "-c",
            proc_b_script,
            str(slot_file),
            str(lock_base),
            str(ready_file),
            str(release_file),
            intervening,
            new_session.model_dump_json(),
        ],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc_a: subprocess.Popen[str] | None = None
    try:
        end = time.monotonic() + 5.0
        while not ready_file.exists():
            assert proc_b.poll() is None, proc_b.stderr.read() if proc_b.stderr else ""
            assert time.monotonic() < end, "Timed out waiting for process B lock"
            time.sleep(0.01)

        proc_a = subprocess.Popen(
            [
                sys.executable,
                "-c",
                proc_a_script,
                str(slot_file),
                str(lock_base),
                old_session.model_dump_json(),
                stale_refresh.model_dump_json(),
            ],
            env=child_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        # Process A must block on the cross-process lock until Process B exits.
        time.sleep(0.1)
        assert proc_a.poll() is None

        release_file.write_text("go", encoding="utf-8")
        out_b, err_b = proc_b.communicate(timeout=5)
        assert proc_b.returncode == 0, f"proc_b failed: {out_b} {err_b}"
        out_a, err_a = proc_a.communicate(timeout=5)
        assert proc_a.returncode == 0, f"proc_a failed: {out_a} {err_a}"
        assert out_a.strip() == "REJECTED"
    finally:
        release_file.write_text("go", encoding="utf-8")
        for proc in (proc_a, proc_b):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    # Restart check: fresh read from shared storage sees the logout or new login.
    if intervening == "logout":
        assert not slot_file.exists()
    else:
        persisted = OidcTokens.model_validate_json(slot_file.read_text("utf-8"))
        assert persisted == new_session
    # Sanity check that the cross-process lock file itself was exercised.
    assert _oidc_credentials._cross_process_lock_path() != lock_base
    assert lock_base.with_name(f".{lock_base.name}.lock").exists()


def test_generation_reads_and_bumps_do_not_block_behind_slot_lock() -> None:
    """Event-loop callers reading or bumping generations must never block while
    a worker thread holds ``_slot_lock`` (e.g. waiting on the cross-process
    file lock or a macOS keyring unlock prompt).
    """
    entered = Event()
    release = Event()

    def hold_slot_lock() -> None:
        with _oidc_credentials._slot_lock:
            entered.set()
            release.wait(timeout=5)

    holder = threading.Thread(target=hold_slot_lock)
    holder.start()
    try:
        assert entered.wait(timeout=2)
        before_slot = oidc_slot_generation()
        before_session = oidc_session_generation()
        after_slot = bump_oidc_slot_generation()
        assert after_slot == before_slot + 1
        assert oidc_slot_generation() == before_slot + 1
        assert oidc_session_generation() == before_session + 1
    finally:
        release.set()
        holder.join(timeout=5)


@pytest.mark.asyncio
async def test_generation_bump_during_keyring_load_returns_pre_bump_generation(
    tokens: OidcTokens, fake_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ``bump_oidc_slot_generation()`` runs while ``_load_with_generations``
    is blocked on a keyring read, the returned generation must be the pre-bump
    value so callers detect the logout on their post-check.
    """
    store = OidcCredentialStore()
    await store.save(tokens)
    clear_oidc_token_cache()
    original_get = fake_keyring.get_password

    def get_with_concurrent_bump(service: str, username: str) -> str | None:
        value = original_get(service, username)
        bump_oidc_slot_generation()
        return value

    monkeypatch.setattr(keyring, "get_password", get_with_concurrent_bump)
    loaded, slot_gen, session_gen = await store.load_with_generations()
    assert loaded == tokens
    assert slot_gen < oidc_slot_generation()
    assert session_gen < oidc_session_generation()


@pytest.mark.asyncio
async def test_generation_bump_during_keyring_save_fences_refresh_commit(
    tokens: OidcTokens, fake_keyring, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ``bump_oidc_slot_generation()`` runs while
    ``save_if_current_with_generation`` is inside the keyring write
    (``_save``), it must return ``None`` rather than stamping the refreshed
    tokens with the post-logout session generation.
    """
    store = OidcCredentialStore()
    await store.save(tokens)
    loaded, generation, _session_gen = await store.load_with_generations()
    assert loaded == tokens
    rotated = tokens.model_copy(update={"access_token": SecretStr("rotated-access")})
    original_set = fake_keyring.set_password

    def set_with_concurrent_bump(service: str, username: str, value: str) -> None:
        original_set(service, username, value)
        bump_oidc_slot_generation()

    monkeypatch.setattr(keyring, "set_password", set_with_concurrent_bump)
    committed = await store.save_if_current_with_generation(
        rotated, expected=tokens, expected_generation=generation
    )
    assert committed is None


@pytest.mark.asyncio
async def test_keyring_refresh_lock_stays_in_the_test_directory(
    _fixture_dirs: Path,
) -> None:
    async with OidcCredentialStore().refresh_lock():
        assert list(_fixture_dirs.glob(".vibe-oidc-slot-*.refresh.lock"))


def test_cross_process_lock_path_prefers_private_xdg_runtime_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On Linux (or anywhere ``XDG_RUNTIME_DIR`` is a user-private 0700 dir),
    the cross-process lock sits inside ``XDG_RUNTIME_DIR`` rather than a
    world-writable temp directory; insecure or missing dirs fall back to temp.
    """
    private_dir = tmp_path / "runtime-private"
    private_dir.mkdir(mode=0o700)
    private_dir.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(private_dir))
    assert _oidc_credentials._cross_process_lock_path().parent == private_dir

    if sys.platform != "win32":
        world_dir = tmp_path / "runtime-world"
        world_dir.mkdir()
        world_dir.chmod(0o755)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(world_dir))
        assert _oidc_credentials._cross_process_lock_path().parent != world_dir

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    assert _oidc_credentials._cross_process_lock_path().parent == Path(
        tempfile.gettempdir()
    )


def test_save_tenant_short_circuits_when_tenant_already_matches(
    tokens: OidcTokens,
) -> None:
    tenant = OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1")
    current = [tokens]
    saves = 0

    class FakeStore(OidcCredentialStore):
        def _reload(self) -> OidcTokens | None:
            return current[0]

        def _save(self, tokens: OidcTokens) -> None:
            nonlocal saves
            saves += 1
            current[0] = tokens

    store = FakeStore()
    store.save_tenant(tokens, tenant)
    store.save_tenant(tokens, tenant)
    assert saves == 1
    assert current[0].tenant == tenant


@pytest.mark.asyncio
async def test_headless_fallback_persists_in_0600_file_in_0700_vibe_home_and_warns_once(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vibe_home = tmp_path / "headless-home"
    vibe_home.mkdir(mode=0o755)
    if sys.platform != "win32":
        os.chmod(vibe_home, 0o755)
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    keyring.set_keyring(keyring.backends.fail.Keyring())

    store = OidcCredentialStore()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        assert await store.load() is None
        await store.save(tokens)
        assert await store.load() == tokens
        await store.reload()

    token_file = OIDC_TOKENS_FILE.path
    assert token_file == vibe_home / "oidc_tokens.json"
    assert token_file.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vibe_home).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    assert fake_keyring.calls == []
    warnings = [r for r in caplog.records if "No OS keyring backend" in r.getMessage()]
    assert len(warnings) == 1

    # Simulate a CLI restart: drop in-memory cache and reset the warn-once flag.
    clear_oidc_token_cache()
    reset_token_store_state()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        restarted = await OidcCredentialStore().load()
        assert await OidcCredentialStore().reload() == tokens

    assert restarted == tokens
    assert (
        len([r for r in caplog.records if "No OS keyring backend" in r.getMessage()])
        == 1
    )


@pytest.mark.asyncio
async def test_token_store_env_var_overrides_keyring_backend(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    vibe_home = tmp_path / "override-home"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))

    # Forced file store: writes 0600 file in 0700 dir without touching keyring or warning.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    store = OidcCredentialStore()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        await store.save(tokens)
    assert fake_keyring.calls == []
    assert OIDC_TOKENS_FILE.path.is_file()
    assert not [r for r in caplog.records if "No OS keyring backend" in r.getMessage()]
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vibe_home).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(OIDC_TOKENS_FILE.path).st_mode) == 0o600
    clear_oidc_token_cache()
    assert await store.load() == tokens

    # Forced memory store: process-only, never touches keyring or disk on save/load.
    await store.clear()
    assert not OIDC_TOKENS_FILE.path.exists()
    fake_keyring.calls.clear()
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "memory")
    await store.save(tokens)
    assert fake_keyring.calls == []
    assert not OIDC_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await OidcCredentialStore().load() == tokens
    # New process loses memory-only tokens.
    reset_token_store_state()
    clear_oidc_token_cache()
    assert await OidcCredentialStore().load() is None


@pytest.mark.asyncio
async def test_forced_keyring_on_headless_host_fails_without_file_fallback(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    keyring.set_keyring(keyring.backends.fail.Keyring())
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda *args: (_ for _ in ()).throw(NoKeyringError("no backend")),
    )

    with pytest.raises(OidcStorageError, match="keyring"):
        await OidcCredentialStore().save(tokens)
    assert not OIDC_TOKENS_FILE.path.exists()


def _cap_secrets_like_windows_credential_manager(
    monkeypatch: pytest.MonkeyPatch, backend: FakeKeyring
) -> None:
    def set_password(service: str, username: str, password: str) -> None:
        if len(password) > FakeWindowsKeyring.MAX_SECRET_LENGTH:
            raise FakeWindowsCredentialError(
                1783, "CredWrite", "The stub received bad data."
            )
        backend.set_password(service, username, password)

    monkeypatch.setattr(keyring, "set_password", set_password)
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: True)


def _with_rsa_4096_id_token(tokens: OidcTokens) -> OidcTokens:
    return tokens.model_copy(update={"id_token": SecretStr("i" * 1473)})


def _sealed_file_entries() -> dict[str, str]:
    return json.loads(OIDC_SEALED_TOKENS_FILE.path.read_text())["entries"]


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_mode", [None, "keyring"])
async def test_windows_stores_bundle_encrypted_in_file_with_only_its_key_in_keyring(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forced_mode: str | None,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    if forced_mode is not None:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    large = _with_rsa_4096_id_token(tokens)
    store = OidcCredentialStore()

    await store.save(large)

    assert list(fake_keyring.values) == [(_SERVICE, _KEY_ENTRY)]
    assert len(fake_keyring.values[_SERVICE, _KEY_ENTRY]) == 44
    raw_file = OIDC_SEALED_TOKENS_FILE.path.read_text()
    assert list(_sealed_file_entries()) == [_SEALED_ENTRY]
    assert not any(secret in raw_file for secret in (*_SECRETS, "i" * 1473))
    clear_oidc_token_cache()
    assert await store.load() == large

    fake_keyring.calls.clear()
    rotated = large.model_copy(update={"refresh_token": SecretStr("rotated")})
    assert await store.save_if_current(rotated, expected=large)
    assert not [call for call in fake_keyring.calls if call[0] == "set"]
    clear_oidc_token_cache()
    assert await store.load() == rotated

    assert await store.take_all() == [rotated]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert list(fake_keyring.values) == [(_SERVICE, _KEY_ENTRY)]
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_moves_a_keyring_bundle_into_the_encrypted_file(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()

    assert await OidcCredentialStore().load() == tokens

    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert list(_sealed_file_entries()) == [_SEALED_ENTRY]
    clear_oidc_token_cache()
    assert await OidcCredentialStore().load() == tokens


@pytest.mark.asyncio
async def test_windows_asks_for_sign_in_again_when_the_keyring_key_is_lost(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    store = OidcCredentialStore()
    await store.save(tokens)
    lost_key = fake_keyring.values.pop((_SERVICE, _KEY_ENTRY))
    clear_oidc_token_cache()

    assert await store.load() is None
    assert store.has_any_stored_session()

    await store.save(tokens)
    assert fake_keyring.values[_SERVICE, _KEY_ENTRY] != lost_key
    clear_oidc_token_cache()
    assert await store.load() == tokens


@pytest.mark.asyncio
async def test_windows_opens_a_bundle_sealed_with_a_key_another_process_replaced(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    store = OidcCredentialStore()
    await store.save(tokens)
    stale_key = _oidc_key._cached_encryption_key
    del fake_keyring.values[_SERVICE, _KEY_ENTRY]
    rotated = tokens.model_copy(update={"refresh_token": SecretStr("rotated")})
    _oidc_key.forget_cached_encryption_key()
    await store.save(rotated)
    _oidc_key._remember(stale_key)

    assert await store.reload() == rotated


@pytest.mark.asyncio
async def test_windows_moves_the_shared_keyring_bundle_into_one_vibe_home_only(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()
    store = OidcCredentialStore()

    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "first"))
    assert await store.reload() == tokens
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "second"))
    assert await store.reload() is None

    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "first"))
    assert await store.reload() == tokens


@pytest.mark.asyncio
async def test_windows_keeps_the_keyring_bundle_when_moving_it_fails(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()

    def failing_set(key: str, value: str, *, warn_fallback: bool = False) -> None:
        raise TokenStoreError("Could not save token store file")

    monkeypatch.setattr(_oidc_credentials._SEALED_STORE, "set", failing_set)

    assert await OidcCredentialStore().load() == tokens
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_windows_removes_a_keyring_bundle_left_by_a_failed_move_after_a_restart(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()

    def failing_delete(service: str, username: str) -> None:
        raise KeyringError("Credential Manager is busy")

    monkeypatch.setattr(keyring, "delete_password", failing_delete)
    store = OidcCredentialStore()
    assert await store.load() == tokens
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    clear_oidc_token_cache()
    assert await store.load() == tokens

    assert (_SERVICE, _ENTRY) not in fake_keyring.values


@pytest.mark.asyncio
async def test_windows_keeps_a_keyring_copy_a_released_version_refreshed(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    sealed = tokens.model_copy(update={"session_id": "this-session"})
    refreshed = sealed.model_copy(
        update={
            "refresh_token": SecretStr("refreshed-rt"),
            "expires_at": sealed.expires_at + 3600,
        }
    )
    store = OidcCredentialStore()
    await store.save(sealed)
    fake_keyring.values[_SERVICE, _ENTRY] = refreshed.model_dump_json()

    assert await store.reload() == refreshed

    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    clear_oidc_token_cache()
    assert await store.load() == refreshed


@pytest.mark.asyncio
async def test_windows_keeps_another_keyring_session_for_sign_out_to_revoke(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    sealed = tokens.model_copy(update={"session_id": "this-home"})
    other = tokens.model_copy(
        update={"session_id": "released-vibe", "refresh_token": SecretStr("other-rt")}
    )
    store = OidcCredentialStore()
    await store.save(sealed)
    fake_keyring.values[_SERVICE, _ENTRY] = other.model_dump_json()

    assert await store.reload() == sealed
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    assert await store.take_all() == [sealed, other]


@pytest.mark.asyncio
async def test_windows_rejected_session_clear_keeps_another_keyring_session(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    sealed = tokens.model_copy(update={"session_id": "this-home"})
    other = tokens.model_copy(
        update={"session_id": "released-vibe", "refresh_token": SecretStr("other-rt")}
    )
    store = OidcCredentialStore()
    await store.save(sealed)
    fake_keyring.values[_SERVICE, _ENTRY] = other.model_dump_json()
    assert await store.reload() == sealed

    assert await store.clear_if_current(expected=sealed)

    assert await store.take_all() == [other]


@pytest.mark.asyncio
async def test_windows_sign_out_keeps_a_bundle_whose_key_it_cannot_read(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    store = OidcCredentialStore()
    await store.save(tokens)
    clear_oidc_token_cache()

    def unavailable(*_args: str) -> None:
        raise KeyringError("Credential Manager is unavailable")

    with monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", unavailable)
        broken.setattr(keyring, "delete_password", unavailable)
        with pytest.raises(OidcStorageError):
            await store.take_all()

    assert OIDC_SEALED_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await store.take_all() == [tokens]


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_mode", ["file", "memory"])
async def test_windows_sign_out_clears_the_active_session_when_a_sealed_leftover_key_is_unread(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forced_mode: str,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    sealed = tokens.model_copy(update={"session_id": "sealed"})
    active = tokens.model_copy(
        update={"session_id": "active", "refresh_token": SecretStr("rt-active")}
    )
    store = OidcCredentialStore()
    await store.save(sealed)
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
    await store.save(active)
    clear_oidc_token_cache()

    with monkeypatch.context() as broken:
        _break_credential_manager(broken)
        with pytest.raises(OidcSignOutIncompleteError) as raised:
            await store.take_all()

    assert raised.value.taken == [active]
    assert await store.reload() is None
    assert OIDC_SEALED_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await store.take_all() == [sealed]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_windows_sign_out_revokes_a_keyring_bundle_without_creating_a_key(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()

    assert await OidcCredentialStore().take_all() == [tokens]

    assert fake_keyring.values == {}
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_windows_sign_in_keeps_an_older_session_in_the_keyring_for_sign_out(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    older = tokens.model_copy(update={"session_id": "released-vibe"})
    store = OidcCredentialStore()
    await store.save(tokens.model_copy(update={"session_id": "first"}))
    fake_keyring.values[_SERVICE, _ENTRY] = older.model_dump_json()

    relogin = tokens.model_copy(
        update={"session_id": "relogin", "refresh_token": SecretStr("relogin")}
    )
    await store.save(relogin)

    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert await store.take_all() == [relogin, older]


def _write_released_overflow_file(tokens: OidcTokens) -> None:
    OIDC_TOKENS_FILE.path.write_text(
        json.dumps({
            "version": 1,
            "entries": {f"{_ENTRY}:overflow": tokens.model_dump_json()},
        })
    )


@pytest.mark.asyncio
async def test_windows_moves_a_3_2_3_plaintext_overflow_bundle_into_the_sealed_file(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    _write_released_overflow_file(tokens)

    assert await OidcCredentialStore().load() == tokens

    assert not OIDC_TOKENS_FILE.path.exists()
    assert list(_sealed_file_entries()) == [_SEALED_ENTRY]
    clear_oidc_token_cache()
    assert await OidcCredentialStore().load() == tokens


@pytest.mark.asyncio
async def test_windows_moves_a_3_2_3_overflow_copy_newer_than_the_keyring_one(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    stale, refreshed = _refreshed_copies(tokens)
    fake_keyring.values[_SERVICE, _ENTRY] = stale.model_dump_json()
    _write_released_overflow_file(refreshed)

    assert await OidcCredentialStore().load() == refreshed

    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not OIDC_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await OidcCredentialStore().load() == refreshed


@pytest.mark.asyncio
async def test_windows_keeps_a_3_2_3_overflow_copy_a_released_version_refreshed(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    sealed, refreshed = _refreshed_copies(tokens)
    store = OidcCredentialStore()
    await store.save(sealed)
    _write_released_overflow_file(refreshed)

    assert await store.reload() == refreshed

    assert not OIDC_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await store.load() == refreshed


@pytest.mark.asyncio
async def test_windows_retries_removing_the_3_2_3_overflow_bundle_after_a_failed_move(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    _write_released_overflow_file(tokens)
    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    real_delete = overflow_store.delete
    failures = [TokenStoreError("The file is in use by another process")]

    def flaky_delete(key: str) -> None:
        if failures:
            raise failures.pop()
        real_delete(key)

    monkeypatch.setattr(overflow_store, "delete", flaky_delete)
    store = OidcCredentialStore()
    assert await store.load() == tokens
    assert OIDC_TOKENS_FILE.path.exists()

    clear_oidc_token_cache()
    assert await store.load() == tokens

    assert not OIDC_TOKENS_FILE.path.exists()


def _refreshed_copies(tokens: OidcTokens) -> tuple[OidcTokens, OidcTokens]:
    stale = tokens.model_copy(update={"session_id": "this-session"})
    refreshed = stale.model_copy(
        update={
            "refresh_token": SecretStr("refreshed-rt"),
            "expires_at": stale.expires_at + 3600,
        }
    )
    return stale, refreshed


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [True, False])
async def test_sign_out_revokes_a_3_2_3_plaintext_overflow_bundle_without_moving_it(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    windows: bool,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: windows)
    _write_released_overflow_file(tokens)
    store = OidcCredentialStore()

    assert store.has_any_stored_session()
    assert await store.take_all() == [tokens]

    assert not OIDC_TOKENS_FILE.path.exists()
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert fake_keyring.values == {}


@pytest.mark.asyncio
async def test_windows_stored_session_check_never_moves_a_keyring_bundle(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()

    assert OidcCredentialStore().has_any_stored_session()

    assert list(fake_keyring.values) == [(_SERVICE, _ENTRY)]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_windows_sign_out_returns_the_session_to_revoke_but_fails_when_credential_manager_fails(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    store = OidcCredentialStore()
    await store.save(tokens)
    _break_credential_manager(monkeypatch)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()

    assert raised.value.taken == [tokens]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


def _break_credential_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    def failing(*_args: str) -> None:
        raise KeyringError("Credential Manager is unavailable")

    monkeypatch.setattr(keyring, "delete_password", failing)
    monkeypatch.setattr(keyring, "get_password", failing)


@pytest.mark.asyncio
async def test_windows_sign_out_fails_until_another_keyring_session_is_revoked(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(update={"session_id": "s1"})
    other = tokens.model_copy(
        update={
            "subject": "other",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    fake_keyring.values[_SERVICE, _ENTRY] = other.model_dump_json()
    _break_credential_manager(monkeypatch)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()
    assert raised.value.taken == [signed_in]

    monkeypatch.setattr(keyring, "get_password", fake_keyring.get_password)
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    clear_oidc_token_cache()
    assert await store.take_all() == [other]
    assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_incomplete_sign_out_does_not_resurrect_unrevoked_legacy_session(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(update={"session_id": "s1"})
    legacy = tokens.model_copy(
        update={
            "subject": "other",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    fake_keyring.values[_SERVICE, _ENTRY] = legacy.model_dump_json()

    with monkeypatch.context() as broken:
        _break_credential_manager(broken)
        with pytest.raises(OidcSignOutIncompleteError) as raised:
            await store.take_all()
    assert raised.value.taken == [signed_in]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    marker = _oidc_credentials._sign_out_pending_path()
    assert marker.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(marker).st_mode) == 0o600

    # Credential Manager recovers before sign-out is retried: load() must stay
    # signed out instead of auto-migrating the unrevoked legacy session.
    clear_oidc_token_cache()
    assert await store.load() is None
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert store.has_any_stored_session() is True

    # Retrying sign-out revokes and deletes the legacy session and clears the marker.
    assert await store.take_all() == [legacy]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not marker.exists()
    clear_oidc_token_cache()
    assert await store.load() is None
    assert store.has_any_stored_session() is False

    # Normal 3.2.2 upgrade migration still works when sign-out is not incomplete.
    upgraded = tokens.model_copy(
        update={"session_id": "upgraded", "refresh_token": SecretStr("rt-upgraded")}
    )
    fake_keyring.values[_SERVICE, _ENTRY] = upgraded.model_dump_json()
    clear_oidc_token_cache()
    assert await store.load() == upgraded
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert list(_sealed_file_entries()) == [_SEALED_ENTRY]


@pytest.mark.asyncio
async def test_windows_transient_keyring_read_failure_during_sign_out_does_not_silently_delete_legacy_session(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(update={"session_id": "s1"})
    legacy = tokens.model_copy(
        update={
            "subject": "other",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    fake_keyring.values[_SERVICE, _ENTRY] = legacy.model_dump_json()

    failed_once = False

    def flaky_get_password(service: str, username: str) -> str | None:
        nonlocal failed_once
        if (service, username) == (_SERVICE, _ENTRY) and not failed_once:
            failed_once = True
            raise KeyringError("transient Credential Manager read error")
        return fake_keyring.get_password(service, username)

    monkeypatch.setattr(keyring, "get_password", flaky_get_password)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()

    assert raised.value.taken == [signed_in]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Subsequent reads do not resurrect the unrevoked legacy session.
    clear_oidc_token_cache()
    assert await store.load() is None
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Retry sign-out reads, returns for revocation, and deletes the legacy session.
    assert await store.take_all() == [legacy]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not _oidc_credentials._sign_out_pending_path().exists()
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_fresh_sign_in_preserves_marker_until_legacy_is_gone_and_blocks_clear_if_current_resurrection(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(update={"session_id": "s1"})
    legacy = tokens.model_copy(
        update={
            "subject": "other",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    fresh = tokens.model_copy(
        update={
            "subject": "fresh-user",
            "session_id": "s3",
            "refresh_token": SecretStr("rt3"),
        }
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    fake_keyring.values[_SERVICE, _ENTRY] = legacy.model_dump_json()

    with monkeypatch.context() as broken:
        _break_credential_manager(broken)
        with pytest.raises(OidcSignOutIncompleteError):
            await store.take_all()

    marker = _oidc_credentials._sign_out_pending_path()
    assert marker.is_file()
    clear_oidc_token_cache()
    assert await store.load() is None

    # A fresh explicit sign-in writes the new sealed session, takes precedence
    # over the pending marker, and keeps the marker while legacy s2 remains so a
    # subsequent clear_if_current() cannot resurrect s2.
    await store.save(fresh)
    assert marker.is_file()
    clear_oidc_token_cache()
    assert await store.load() == fresh
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # If the fresh session is later removed by clear_if_current() (e.g.
    # invalid_grant on refresh), load() must stay signed out rather than
    # auto-migrating the unrevoked legacy session.
    assert await store.clear_if_current(expected=fresh) is True
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await store.load() is None
    assert store.has_any_stored_session() is True

    # Retrying sign-out revokes/deletes the remaining legacy session and clears the marker.
    assert await store.take_all() == [legacy]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not marker.exists()

    # When Credential Manager is already empty after an incomplete sign-out, a
    # fresh explicit sign-in clears the stale marker cleanly.
    await store.save(signed_in)
    with monkeypatch.context() as broken:
        _break_credential_manager(broken)
        with pytest.raises(OidcSignOutIncompleteError):
            await store.take_all()
    assert marker.is_file()
    await store.save(fresh)
    assert not marker.exists()
    clear_oidc_token_cache()
    assert await store.load() == fresh


@pytest.mark.asyncio
async def test_windows_sign_out_writes_marker_before_deleting_sealed_and_aborts_on_marker_error(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(update={"session_id": "s1"})
    legacy = tokens.model_copy(
        update={
            "subject": "other",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    fake_keyring.values[_SERVICE, _ENTRY] = legacy.model_dump_json()
    marker = _oidc_credentials._sign_out_pending_path()

    # If the marker cannot be persisted before clearing, sign-out fails before
    # deleting the sealed file so legacy auto-migration cannot reopen.
    with monkeypatch.context() as failing_disk:
        failing_disk.setattr(
            _oidc_credentials,
            "atomic_write_bytes",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
        )
        with pytest.raises(OidcStorageError, match="incomplete OIDC sign-out"):
            await store.take_all()
    assert OIDC_SEALED_TOKENS_FILE.path.is_file()
    assert not marker.exists()

    # On a real sign-out, the marker must already exist on disk before the
    # sealed file is deleted (eliminating the crash window between delete and mark).
    marker_existed_before_sealed_delete = False
    sealed_store = _oidc_credentials._SEALED_STORE
    real_delete = sealed_store.delete

    def recording_delete(key: str) -> None:
        nonlocal marker_existed_before_sealed_delete
        marker_existed_before_sealed_delete = marker.is_file()
        real_delete(key)

    monkeypatch.setattr(sealed_store, "delete", recording_delete)
    assert await store.take_all() == [signed_in, legacy]
    assert marker_existed_before_sealed_delete is True
    assert not marker.exists()
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) not in fake_keyring.values


@pytest.mark.asyncio
async def test_windows_transient_keyring_read_failure_with_no_sealed_session_raises_empty_incomplete_error(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    legacy = tokens.model_copy(
        update={
            "subject": "other",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = legacy.model_dump_json()

    failed_once = False

    def flaky_get_password(service: str, username: str) -> str | None:
        nonlocal failed_once
        if (service, username) == (_SERVICE, _ENTRY) and not failed_once:
            failed_once = True
            raise KeyringError("transient Credential Manager read error")
        return fake_keyring.get_password(service, username)

    monkeypatch.setattr(keyring, "get_password", flaky_get_password)
    store = OidcCredentialStore()

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()

    assert raised.value.taken == []
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert _oidc_credentials._sign_out_pending_path().is_file()
    clear_oidc_token_cache()
    assert await store.load() is None

    assert await store.take_all() == [legacy]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not _oidc_credentials._sign_out_pending_path().exists()


@pytest.mark.asyncio
async def test_windows_clear_clears_incomplete_sign_out_marker_when_keyring_recovers(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(update={"session_id": "s1"})
    legacy = tokens.model_copy(
        update={"session_id": "s2", "refresh_token": SecretStr("rt2")}
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    fake_keyring.values[_SERVICE, _ENTRY] = legacy.model_dump_json()

    with monkeypatch.context() as broken:
        _break_credential_manager(broken)
        with pytest.raises(OidcSignOutIncompleteError):
            await store.take_all()

    marker = _oidc_credentials._sign_out_pending_path()
    assert marker.is_file()

    await store.clear()
    assert not marker.exists()
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert await store.load() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("windows", [False, True])
async def test_forced_file_sign_out_does_not_silently_delete_unread_keyring_leftover(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    windows: bool,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: windows)
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    store = OidcCredentialStore()
    file_tokens = tokens.model_copy(
        update={"session_id": "file-s1", "refresh_token": SecretStr("rt-file")}
    )
    keyring_tokens = tokens.model_copy(
        update={"session_id": "kr-s2", "refresh_token": SecretStr("rt-keyring")}
    )
    await store.save(file_tokens)
    fake_keyring.values[_SERVICE, _ENTRY] = keyring_tokens.model_dump_json()

    failed_once = False

    def flaky_get_password(service: str, username: str) -> str | None:
        nonlocal failed_once
        if (service, username) == (_SERVICE, _ENTRY) and not failed_once:
            failed_once = True
            raise KeyringError("transient keyring read error")
        return fake_keyring.get_password(service, username)

    monkeypatch.setattr(keyring, "get_password", flaky_get_password)

    if windows:
        with pytest.raises(OidcSignOutIncompleteError) as raised:
            await store.take_all()
        assert raised.value.taken == [file_tokens]
        assert _oidc_credentials._sign_out_pending_path().is_file()
        # Switching back to default Windows mode must not resurrect the unread
        # legacy keyring session.
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR)
        clear_oidc_token_cache()
        assert await store.load() is None
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    else:
        with pytest.raises(
            OidcSignOutIncompleteError,
            match="leftover OIDC credentials in the OS keyring could not be verified",
        ) as raised:
            await store.take_all()
        assert raised.value.taken == [file_tokens]
        assert not _oidc_credentials._sign_out_pending_path().exists()

    assert not OIDC_TOKENS_FILE.path.exists()
    # Unread keyring leftover was kept untouched so a retry can read and revoke it.
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert await store.take_all() == [keyring_tokens]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not _oidc_credentials._sign_out_pending_path().exists()


@pytest.mark.asyncio
async def test_windows_sign_out_pending_marker_path_uses_localappdata_with_vibe_home_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    vibe_home = tmp_path / "vibe-home"
    local_app_data = tmp_path / "local-app-data"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    assert _oidc_credentials._sign_out_pending_path() == (
        local_app_data / "MistralVibe" / "oidc_tokens.sign_out_pending"
    )

    monkeypatch.setenv("LOCALAPPDATA", "   ")
    assert _oidc_credentials._sign_out_pending_path() == (
        vibe_home / "oidc_tokens.sign_out_pending"
    )

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    assert _oidc_credentials._sign_out_pending_path() == (
        vibe_home / "oidc_tokens.sign_out_pending"
    )


@pytest.mark.asyncio
async def test_windows_incomplete_sign_out_in_one_vibe_home_blocks_resurrection_in_another(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home_a = tmp_path / "home_a"
    home_b = tmp_path / "home_b"
    local_app_data = tmp_path / "local_app_data"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    s1 = tokens.model_copy(
        update={"session_id": "s1", "refresh_token": SecretStr("rt1")}
    )
    s2 = tokens.model_copy(
        update={
            "subject": "other",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    store = OidcCredentialStore()

    monkeypatch.setenv("VIBE_HOME", str(home_a))
    await store.save(s1)
    fake_keyring.values[_SERVICE, _ENTRY] = s2.model_dump_json()

    with monkeypatch.context() as broken:
        _break_credential_manager(broken)
        with pytest.raises(OidcSignOutIncompleteError) as raised:
            await store.take_all()
    assert raised.value.taken == [s1]
    marker = local_app_data / "MistralVibe" / "oidc_tokens.sign_out_pending"
    assert marker.is_file()
    assert not (home_a / "oidc_tokens.sealed.json").exists()

    # Credential Manager recovers and a second VIBE_HOME with an empty sealed
    # file loads credentials: it must see the per-user marker and NOT migrate
    # or delete s2.
    monkeypatch.setenv("VIBE_HOME", str(home_b))
    clear_oidc_token_cache()
    assert await store.load() is None
    assert not (home_b / "oidc_tokens.sealed.json").exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Retrying sign-out in home_a can still reach, return for revocation, and
    # delete s2, then clear the per-user marker.
    monkeypatch.setenv("VIBE_HOME", str(home_a))
    clear_oidc_token_cache()
    assert await store.take_all() == [s2]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not marker.exists()

    for home in (home_a, home_b):
        monkeypatch.setenv("VIBE_HOME", str(home))
        clear_oidc_token_cache()
        assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_transient_overflow_read_failure_during_sign_out_does_not_silently_delete(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(
        update={"session_id": "s1", "refresh_token": SecretStr("rt1")}
    )
    overflow = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    _write_released_overflow_file(overflow)

    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    real_get = overflow_store.get
    failed_once = False

    def flaky_get(key: str, *, warn_fallback: bool = False) -> str | None:
        nonlocal failed_once
        if key == f"{_ENTRY}:overflow" and not failed_once:
            failed_once = True
            raise TokenStoreError("transient sharing violation")
        return real_get(key, warn_fallback=warn_fallback)

    monkeypatch.setattr(overflow_store, "get", flaky_get)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()
    assert raised.value.taken == [signed_in]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert OIDC_TOKENS_FILE.path.is_file()
    marker = _oidc_credentials._sign_out_pending_path()
    assert marker.is_file()

    # Subsequent load() must not resurrect the unread overflow bundle.
    clear_oidc_token_cache()
    assert await store.load() is None
    assert OIDC_TOKENS_FILE.path.is_file()

    # Retry sign-out reads, returns for revocation, deletes the overflow file,
    # and clears the marker.
    assert await store.take_all() == [overflow]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not marker.exists()
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_failed_overflow_delete_keeps_marker_and_blocks_resurrection(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    signed_in = tokens.model_copy(
        update={"session_id": "s1", "refresh_token": SecretStr("rt1")}
    )
    overflow = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "s2",
            "refresh_token": SecretStr("rt2"),
        }
    )
    fresh = tokens.model_copy(
        update={
            "subject": "fresh-user",
            "session_id": "s3",
            "refresh_token": SecretStr("rt3"),
        }
    )
    store = OidcCredentialStore()
    await store.save(signed_in)
    _write_released_overflow_file(overflow)

    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    real_delete = overflow_store.delete
    failed_once = False

    def flaky_delete(key: str) -> None:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise TokenStoreError("transient sharing violation on delete")
        real_delete(key)

    monkeypatch.setattr(overflow_store, "delete", flaky_delete)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()
    assert raised.value.taken == [signed_in, overflow]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert OIDC_TOKENS_FILE.path.is_file()
    marker = _oidc_credentials._sign_out_pending_path()
    assert marker.is_file()

    # Next load() must not resurrect the remaining overflow bundle.
    clear_oidc_token_cache()
    assert await store.load() is None

    # A fresh explicit save() must keep the marker while overflow still exists
    # so a later clear_if_current() cannot resurrect the overflow bundle.
    await store.save(fresh)
    assert marker.is_file()
    assert await store.clear_if_current(expected=fresh) is True
    clear_oidc_token_cache()
    assert await store.load() is None

    # Retry sign-out removes the overflow file and clears the marker.
    assert await store.take_all() == [overflow]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not marker.exists()
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_file_mode_sign_out_revokes_and_deletes_coexisting_overflow_entry(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    overflow = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "s-overflow",
            "refresh_token": SecretStr("rt-overflow"),
        }
    )
    primary = tokens.model_copy(
        update={
            "subject": "file-user",
            "session_id": "s-file",
            "refresh_token": SecretStr("rt-file"),
        }
    )
    _write_released_overflow_file(overflow)
    store = OidcCredentialStore()
    await store.save(primary)
    assert OIDC_TOKENS_FILE.path.is_file()

    taken = await store.take_all()
    assert taken == [primary, overflow]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not _oidc_credentials._sign_out_pending_path().exists()
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_windows_file_mode_sign_out_deletes_primary_while_preserving_unread_overflow(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    overflow = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "s-overflow",
            "refresh_token": SecretStr("rt-overflow"),
        }
    )
    primary = tokens.model_copy(
        update={
            "subject": "file-user",
            "session_id": "s-file",
            "refresh_token": SecretStr("rt-file"),
        }
    )
    _write_released_overflow_file(overflow)
    store = OidcCredentialStore()
    await store.save(primary)

    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    real_get = overflow_store.get
    failed_once = False

    def flaky_overflow_get(key: str, *, warn_fallback: bool = False) -> str | None:
        nonlocal failed_once
        if key == f"{_ENTRY}:overflow" and not failed_once:
            failed_once = True
            raise TokenStoreError("transient sharing violation on overflow probe")
        return real_get(key, warn_fallback=warn_fallback)

    monkeypatch.setattr(overflow_store, "get", flaky_overflow_get)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()
    assert raised.value.taken == [primary]
    assert OIDC_TOKENS_FILE.path.is_file()
    assert overflow_store.get(_ENTRY) is None
    assert overflow_store.get(f"{_ENTRY}:overflow") is not None
    assert _oidc_credentials._sign_out_pending_path().is_file()

    # Primary was removed; retry revokes and deletes the remaining overflow entry.
    clear_oidc_token_cache()
    assert await store.load() is None
    assert await store.take_all() == [overflow]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not _oidc_credentials._sign_out_pending_path().exists()


@pytest.mark.asyncio
async def test_windows_file_mode_sign_out_preserves_unread_primary_and_overflow_on_transient_read_error(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    overflow = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "s-overflow",
            "refresh_token": SecretStr("rt-overflow"),
        }
    )
    primary = tokens.model_copy(
        update={
            "subject": "file-user",
            "session_id": "s-file",
            "refresh_token": SecretStr("rt-file"),
        }
    )
    _write_released_overflow_file(overflow)
    store = OidcCredentialStore()
    await store.save(primary)

    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    real_get = overflow_store.get
    remaining_failures = 2

    def flaky_get(key: str, *, warn_fallback: bool = False) -> str | None:
        nonlocal remaining_failures
        if remaining_failures > 0:
            remaining_failures -= 1
            raise TokenStoreError("transient sharing violation")
        return real_get(key, warn_fallback=warn_fallback)

    monkeypatch.setattr(overflow_store, "get", flaky_get)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()
    assert raised.value.taken == []
    assert overflow_store.get(_ENTRY) is not None
    assert overflow_store.get(f"{_ENTRY}:overflow") is not None
    assert _oidc_credentials._sign_out_pending_path().is_file()

    assert await store.take_all() == [primary, overflow]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not _oidc_credentials._sign_out_pending_path().exists()


@pytest.mark.asyncio
async def test_windows_sealed_sign_out_deletes_leftover_file_and_keyring_while_preserving_unread_overflow(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    sealed_session = tokens.model_copy(
        update={
            "subject": "sealed-user",
            "session_id": "s-sealed",
            "refresh_token": SecretStr("rt-sealed"),
        }
    )
    file_leftover = tokens.model_copy(
        update={
            "subject": "file-user",
            "session_id": "s-file",
            "refresh_token": SecretStr("rt-file"),
        }
    )
    keyring_leftover = tokens.model_copy(
        update={
            "subject": "keyring-user",
            "session_id": "s-keyring",
            "refresh_token": SecretStr("rt-keyring"),
        }
    )
    overflow = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "s-overflow",
            "refresh_token": SecretStr("rt-overflow"),
        }
    )
    store = OidcCredentialStore()
    await store.save(sealed_session)
    _write_released_overflow_file(overflow)
    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    overflow_store.set(_ENTRY, file_leftover.model_dump_json())
    overflow_store.set(_FALLBACK_ENTRY, file_leftover.model_dump_json())
    fake_keyring.values[_SERVICE, _ENTRY] = keyring_leftover.model_dump_json()
    assert overflow_store.get(_ENTRY) is not None
    assert overflow_store.get(_FALLBACK_ENTRY) is not None
    assert overflow_store.get(f"{_ENTRY}:overflow") is not None

    real_get = overflow_store.get
    failed_once = False

    def flaky_overflow_get(key: str, *, warn_fallback: bool = False) -> str | None:
        nonlocal failed_once
        if key == f"{_ENTRY}:overflow" and not failed_once:
            failed_once = True
            raise TokenStoreError("transient sharing violation on overflow probe")
        return real_get(key, warn_fallback=warn_fallback)

    monkeypatch.setattr(overflow_store, "get", flaky_overflow_get)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()
    assert raised.value.taken == [sealed_session, file_leftover, keyring_leftover]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert overflow_store.get(_ENTRY) is None
    assert overflow_store.get(_FALLBACK_ENTRY) is None
    assert overflow_store.get(f"{_ENTRY}:overflow") is not None
    assert _oidc_credentials._sign_out_pending_path().is_file()

    # Switching to file mode must NOT resurface the revoked plain-file session.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    clear_oidc_token_cache()
    assert await store.load() is None

    # Retry revokes and removes the remaining overflow entry.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    clear_oidc_token_cache()
    assert await store.take_all() == [overflow]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not _oidc_credentials._sign_out_pending_path().exists()


@pytest.mark.asyncio
async def test_windows_memory_sign_out_deletes_leftover_file_and_keyring_while_preserving_unread_overflow(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "memory")
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    memory_session = tokens.model_copy(
        update={
            "subject": "memory-user",
            "session_id": "s-memory",
            "refresh_token": SecretStr("rt-memory"),
        }
    )
    file_leftover = tokens.model_copy(
        update={
            "subject": "file-user",
            "session_id": "s-file",
            "refresh_token": SecretStr("rt-file"),
        }
    )
    keyring_leftover = tokens.model_copy(
        update={
            "subject": "keyring-user",
            "session_id": "s-keyring",
            "refresh_token": SecretStr("rt-keyring"),
        }
    )
    overflow = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "s-overflow",
            "refresh_token": SecretStr("rt-overflow"),
        }
    )
    store = OidcCredentialStore()
    await store.save(memory_session)
    _write_released_overflow_file(overflow)
    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    overflow_store.set(_ENTRY, file_leftover.model_dump_json())
    overflow_store.set(_FALLBACK_ENTRY, file_leftover.model_dump_json())
    fake_keyring.values[_SERVICE, _ENTRY] = keyring_leftover.model_dump_json()
    assert overflow_store.get(_ENTRY) is not None
    assert overflow_store.get(_FALLBACK_ENTRY) is not None
    assert overflow_store.get(f"{_ENTRY}:overflow") is not None

    real_get = overflow_store.get
    failed_once = False

    def flaky_overflow_get(key: str, *, warn_fallback: bool = False) -> str | None:
        nonlocal failed_once
        if key == f"{_ENTRY}:overflow" and not failed_once:
            failed_once = True
            raise TokenStoreError("transient sharing violation on overflow probe")
        return real_get(key, warn_fallback=warn_fallback)

    monkeypatch.setattr(overflow_store, "get", flaky_overflow_get)

    with pytest.raises(OidcSignOutIncompleteError) as raised:
        await store.take_all()
    assert raised.value.taken == [memory_session, file_leftover, keyring_leftover]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert overflow_store.get(_ENTRY) is None
    assert overflow_store.get(_FALLBACK_ENTRY) is None
    assert overflow_store.get(f"{_ENTRY}:overflow") is not None
    assert _oidc_credentials._sign_out_pending_path().is_file()
    clear_oidc_token_cache()
    assert await store.load() is None

    assert await store.take_all() == [overflow]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not _oidc_credentials._sign_out_pending_path().exists()


@pytest.mark.asyncio
async def test_windows_vibe_homes_share_one_key(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    store = OidcCredentialStore()
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "first"))
    await store.save(tokens)
    key = fake_keyring.values[_SERVICE, _KEY_ENTRY]

    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "second"))
    _oidc_key.forget_cached_encryption_key()
    await store.save(tokens)

    assert fake_keyring.values[_SERVICE, _KEY_ENTRY] == key
    for home in ("first", "second"):
        monkeypatch.setenv("VIBE_HOME", str(tmp_path / home))
        clear_oidc_token_cache()
        assert await store.load() == tokens


@pytest.mark.asyncio
async def test_windows_replaces_a_wrong_length_key(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    short_key = base64.urlsafe_b64encode(bytes(16)).decode("ascii")
    fake_keyring.values[_SERVICE, _KEY_ENTRY] = short_key
    store = OidcCredentialStore()

    await store.save(tokens)

    key = fake_keyring.values[_SERVICE, _KEY_ENTRY]
    assert len(base64.urlsafe_b64decode(key)) == 32
    clear_oidc_token_cache()
    assert await store.load() == tokens


def test_sealing_reuses_a_key_another_process_stored_while_this_one_waited(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    other_key = base64.urlsafe_b64encode(bytes(range(32))).decode("ascii")
    real_lock = _oidc_key._key_creation_lock

    @contextmanager
    def lock_released_by_another_process(path: Path):
        fake_keyring.values[_SERVICE, _KEY_ENTRY] = other_key
        with real_lock(path):
            yield

    monkeypatch.setattr(
        _oidc_key, "_key_creation_lock", lock_released_by_another_process
    )

    sealed = _oidc_key.seal("bundle", key_lock_path=tmp_path / "key")

    assert fake_keyring.values[_SERVICE, _KEY_ENTRY] == other_key
    assert not [call for call in fake_keyring.calls if call[0] == "set"]
    _oidc_key.forget_cached_encryption_key()
    assert _oidc_key.unseal(sealed) == "bundle"


def test_sealing_creates_the_key_when_its_lock_file_cannot_be_created(
    fake_keyring: FakeKeyring, tmp_path: Path
) -> None:
    not_a_directory = tmp_path / "file"
    not_a_directory.write_text("")

    sealed = _oidc_key.seal("bundle", key_lock_path=not_a_directory / "key")

    assert _oidc_key.unseal(sealed) == "bundle"


def test_sealing_twice_uses_a_fresh_nonce(
    fake_keyring: FakeKeyring, tmp_path: Path
) -> None:
    first = _oidc_key.seal("bundle", key_lock_path=tmp_path / "key")
    second = _oidc_key.seal("bundle", key_lock_path=tmp_path / "key")

    assert first != second
    assert _oidc_key.unseal(first) == _oidc_key.unseal(second) == "bundle"


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed", ["not base64!", "AAAA", "A" * 36])
async def test_windows_reports_a_corrupt_sealed_bundle_as_invalid_and_signs_out(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sealed: str,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    OIDC_SEALED_TOKENS_FILE.path.write_text(
        json.dumps({"version": 1, "entries": {_SEALED_ENTRY: sealed}})
    )
    store = OidcCredentialStore()

    with pytest.raises(OidcStorageError, match="invalid"):
        await store.load()
    with pytest.raises(OidcStorageError, match="invalid"):
        store.has_any_stored_session()
    assert await store.take_all() == []
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_mode", ["file", "memory"])
async def test_sign_out_in_forced_mode_revokes_and_clears_encrypted_bundle(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forced_mode: str,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    large = _with_rsa_4096_id_token(tokens)
    store = OidcCredentialStore()
    await store.save(large)

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
    clear_oidc_token_cache()
    assert store.has_any_stored_session()
    assert await store.take_all() == [large]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_windows_sign_in_keeps_a_file_mode_session_for_sign_out_to_revoke(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    file_session = tokens.model_copy(update={"refresh_token": SecretStr("file-rt")})
    store = OidcCredentialStore()
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    await store.save(file_session)

    monkeypatch.delenv(TOKEN_STORE_ENV_VAR)
    clear_oidc_token_cache()
    await store.save(tokens)

    assert await store.take_all() == [tokens, file_session]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_invalid_token_store_env_var_raises_sanitized_storage_error(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "invalid-backend")
    with pytest.raises(OidcStorageError, match=TOKEN_STORE_ENV_VAR):
        await OidcCredentialStore().load()
    with pytest.raises(OidcStorageError, match=TOKEN_STORE_ENV_VAR):
        await OidcCredentialStore().save(tokens)


@pytest.mark.asyncio
async def test_file_store_sign_out_deletes_file_and_revokes_refresh_token(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    keyring.set_keyring(keyring.backends.fail.Keyring())

    store = OidcCredentialStore()
    await store.save(tokens)
    token_file = OIDC_TOKENS_FILE.path
    assert token_file.is_file()

    revocations: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json={
                    "issuer": tokens.issuer,
                    "authorization_endpoint": f"{tokens.issuer}/authorize",
                    "token_endpoint": f"{tokens.issuer}/token",
                    "jwks_uri": f"{tokens.issuer}/jwks",
                    "revocation_endpoint": f"{tokens.issuer}/revoke",
                    "id_token_signing_alg_values_supported": ["RS256"],
                },
            )
        if request.url.path == "/revoke":
            revocations.append(request.content)
            return httpx2.Response(200)
        raise AssertionError(f"Unexpected request: {request.url}")

    class _MockOidcClient(OidcClient):
        def session(self) -> AsyncOAuth2Client:
            return AsyncOAuth2Client(
                client_id=self.config.client_id,
                token_endpoint_auth_method="none",
                revocation_endpoint_auth_method="none",
                redirect_uri=self.config.redirect_uri,
                scope=self.config.scope,
                code_challenge_method="S256",
                transport=httpx2.MockTransport(handler),
            )

    client = _MockOidcClient(
        OidcConfig(
            tokens.issuer,
            tokens.client_id,
            tokens.audience,
            "http://127.0.0.1:8766/callback",
        )
    )
    service = OidcService(client, store)

    await service.clear()

    assert not token_file.exists()
    assert len(revocations) == 1
    body = revocations[0].decode("utf-8")
    assert f"token={_SECRETS[1]}" in body
    assert "token_type_hint=refresh_token" in body
    clear_oidc_token_cache()
    assert await store.load() is None


def test_concurrent_file_store_refreshes_from_two_processes_keep_latest_refresh_token(
    tokens: OidcTokens, tmp_path: Path
) -> None:
    """Two real OS processes concurrently refresh tokens in the file store:
    the cross-process file lock and atomic temp+fsync+rename serialize writes
    so a stale refresh cannot clobber a newer rotation and the file ends valid
    JSON (mode 0600) with the latest refresh token.
    """
    vibe_home = tmp_path / "shared-vibe-home"
    vibe_home.mkdir(mode=0o755)
    if sys.platform != "win32":
        os.chmod(vibe_home, 0o755)
    token_file = vibe_home / "oidc_tokens.json"

    initial = tokens.model_copy(
        update={
            "session_id": "session-1",
            "access_token": SecretStr("access-0"),
            "refresh_token": SecretStr("refresh-0"),
        }
    )
    # Seed through FileTokenStore in-process.
    child_env = os.environ.copy()
    child_env["VIBE_HOME"] = str(vibe_home)
    child_env[TOKEN_STORE_ENV_VAR] = "file"
    child_env.pop("VIBE_TEST_DISABLE_KEYRING", None)

    seed_script = """
import sys
from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcTokens
OidcCredentialStore()._save_locked(OidcTokens.model_validate_json(sys.argv[1]))
"""
    seed = subprocess.run(
        [sys.executable, "-c", seed_script, initial.model_dump_json()],
        env=child_env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert seed.returncode == 0
    assert token_file.is_file()

    # Each process performs 6 rotations, reading the current token, retrying on
    # CAS conflict, and bumping the refresh token version monotonically.
    worker_script = """
import sys
from pydantic import SecretStr
from vibe.setup.auth._oidc_credentials import OidcCredentialStore

worker_id = sys.argv[1]
target_rotations = int(sys.argv[2])
store = OidcCredentialStore()
committed = 0
while committed < target_rotations:
    current = store._reload()
    assert current is not None
    assert current.refresh_token is not None
    seq = int(current.refresh_token.get_secret_value().split("-")[1])
    next_seq = seq + 1
    updated = current.model_copy(
        update={
            "access_token": SecretStr(f"access-{next_seq}-{worker_id}"),
            "refresh_token": SecretStr(f"refresh-{next_seq}"),
        }
    )
    if store._save_if_current(updated, expected=current):
        committed += 1
print(committed)
"""

    proc_a = subprocess.Popen(
        [sys.executable, "-c", worker_script, "A", "6"],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    proc_b = subprocess.Popen(
        [sys.executable, "-c", worker_script, "B", "6"],
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out_a, err_a = proc_a.communicate(timeout=15)
        out_b, err_b = proc_b.communicate(timeout=15)
    finally:
        for proc in (proc_a, proc_b):
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    assert proc_a.returncode == 0, f"proc_a failed: {out_a} {err_a}"
    assert proc_b.returncode == 0, f"proc_b failed: {out_b} {err_b}"
    assert out_a.strip() == "6"
    assert out_b.strip() == "6"

    # File is valid JSON, mode 0600, inside 0700 VIBE_HOME, no leftover .tmp files,
    # and holds exact sequence 12 (6 + 6 committed rotations with zero lost updates).
    assert token_file.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vibe_home).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    assert not [p for p in vibe_home.iterdir() if p.name.endswith(".tmp")]

    raw_payload = json.loads(token_file.read_text(encoding="utf-8"))
    final_tokens = OidcTokens.model_validate_json(raw_payload["entries"][_ENTRY])
    assert final_tokens.refresh_token is not None
    assert final_tokens.refresh_token.get_secret_value() == "refresh-12"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "error_cls"),
    [
        ("darwin", KeyringError),
        ("darwin", KeyringLocked),
        ("win32", KeyringError),
        ("win32", KeyringLocked),
        ("linux", KeyringLocked),
    ],
)
async def test_locked_keyring_in_auto_mode_raises_without_file_fallback(
    tokens: OidcTokens,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    platform: str,
    error_cls: type[KeyringError],
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", platform)
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    for ssh_var in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(ssh_var, raising=False)
    if platform == "linux":
        monkeypatch.setenv("DISPLAY", ":0")

    def locked(*_args: object) -> None:
        raise error_cls("keyring is locked")

    monkeypatch.setattr(keyring, "get_password", locked)
    monkeypatch.setattr(keyring, "set_password", locked)

    with caplog.at_level(logging.WARNING, logger="vibe"):
        with pytest.raises(OidcStorageError, match="read"):
            await OidcCredentialStore().load()
        with pytest.raises(OidcStorageError, match="save"):
            await OidcCredentialStore().save(tokens)

    assert not OIDC_TOKENS_FILE.path.exists()
    assert not [r for r in caplog.records if "No OS keyring backend" in r.getMessage()]


@pytest.mark.asyncio
@pytest.mark.parametrize("store_mode", [None, "keyring", "file", "memory"])
async def test_disable_keyring_env_var_interaction_with_token_store_override(
    tokens: OidcTokens,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    store_mode: str | None,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    keyring.set_keyring(keyring.backends.fail.Keyring())
    if store_mode is None:
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, store_mode)

    store = OidcCredentialStore()
    if store_mode in {None, "keyring"}:
        assert await store.load() is None
        with pytest.raises(OidcStorageError, match="disabled"):
            await store.save(tokens)
        assert not OIDC_TOKENS_FILE.path.exists()
    else:
        await store.save(tokens)
        clear_oidc_token_cache()
        assert await store.load() == tokens
        assert OIDC_TOKENS_FILE.path.is_file() is (store_mode == "file")


@pytest.mark.asyncio
async def test_headless_file_store_preserves_oidc_auth_mechanism_across_flag_changes(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", tokens.issuer)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", tokens.client_id)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", tokens.audience)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    keyring.set_keyring(keyring.backends.fail.Keyring())

    await OidcCredentialStore().save(tokens)
    clear_oidc_token_cache()

    # No persisted auth_mechanism.json: probe finds the file-stored session.
    assert _probe_stored_oidc_session() is True
    assert (
        effective_cli_auth_mechanism(path=tmp_path / "mech1.json") is AuthMechanism.OIDC
    )

    # Alongside a legacy .env key: still preserves OIDC from the file store.
    GLOBAL_ENV_FILE.path.write_text("MISTRAL_API_KEY=legacy-key\n", encoding="utf-8")
    assert (
        effective_cli_auth_mechanism(path=tmp_path / "mech2.json") is AuthMechanism.OIDC
    )


@pytest.mark.asyncio
async def test_macos_store_routes_through_security_cli_without_unrestricted_acl(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On macOS, ``OidcCredentialStore`` routes reads/writes/deletes through
    ``/usr/bin/security`` without ``-A`` so items trust ``/usr/bin/security``
    across Python/binary upgrades without granting every macOS app silent access.
    """
    from vibe.utils import keyring as keyring_utils

    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    stored: dict[tuple[str, str], str] = {}
    calls: list[list[str]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        cmd = args[1]
        service = args[args.index("-s") + 1]
        account = args[args.index("-a") + 1]
        if cmd == "delete-generic-password":
            if (service, account) not in stored:
                raise subprocess.CalledProcessError(
                    44,
                    args,
                    stderr="The specified item could not be found in the keychain.",
                )
            del stored[service, account]
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if cmd == "add-generic-password":
            assert "-A" not in args
            assert "-U" not in args
            stored[service, account] = args[args.index("-w") + 1]
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if cmd == "find-generic-password":
            if (service, account) not in stored:
                raise subprocess.CalledProcessError(
                    44,
                    args,
                    stderr="The specified item could not be found in the keychain.",
                )
            return subprocess.CompletedProcess(
                args, 0, stdout=stored[service, account] + "\n", stderr=""
            )
        raise AssertionError(f"Unexpected security command: {args}")

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)
    clear_oidc_token_cache()

    store = OidcCredentialStore()
    assert await store.load() is None

    await store.save(tokens)
    assert stored[_SERVICE, _ENTRY] == tokens.model_dump_json()

    clear_oidc_token_cache()
    assert await store.load() == tokens

    await store.clear()
    assert stored == {}
    # Clearing an already-absent entry confirms miss cleanly.
    await store.clear()

    assert [call[1] for call in calls] == [
        "find-generic-password",
        "delete-generic-password",
        "add-generic-password",
        "find-generic-password",
        "delete-generic-password",
        "delete-generic-password",
        "find-generic-password",
    ]


@pytest.mark.asyncio
async def test_macos_store_wraps_security_timeout_without_leaking_secrets(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.utils import keyring as keyring_utils
    from vibe.utils.keyring import write_keyring_secret

    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _timeout(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[1] == "delete-generic-password":
            raise subprocess.CalledProcessError(44, args, stderr="not found")
        raise subprocess.TimeoutExpired(args, timeout=60)

    monkeypatch.setattr(keyring_utils, "_exec_security", _timeout)
    clear_oidc_token_cache()

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError) as read_exc:
        await store.load()
    assert "Could not read OIDC credentials" in str(read_exc.value)

    with pytest.raises(OidcStorageError) as save_exc:
        await store.save(tokens)
    assert save_exc.value.__cause__ is None
    for secret in _SECRETS:
        assert secret not in str(save_exc.value)

    # Low-level write helper must also scrub __cause__ so .cmd (-w <secret>) is
    # never attached on either TimeoutExpired or CalledProcessError.
    with pytest.raises(KeyringError) as timeout_write_exc:
        write_keyring_secret(_SERVICE, _ENTRY, "super-secret-value")
    assert timeout_write_exc.value.__cause__ is None
    assert "super-secret-value" not in repr(timeout_write_exc.value)

    def _failed_add(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if args[1] == "delete-generic-password":
            raise subprocess.CalledProcessError(44, args, stderr="not found")
        raise subprocess.CalledProcessError(1, args, stderr="keychain locked")

    monkeypatch.setattr(keyring_utils, "_exec_security", _failed_add)
    with pytest.raises(KeyringError) as add_exc:
        write_keyring_secret(_SERVICE, _ENTRY, "super-secret-value")
    assert add_exc.value.__cause__ is None
    assert "super-secret-value" not in repr(add_exc.value)


@pytest.mark.asyncio
async def test_non_ascii_tokens_serialize_as_ascii_and_decode_macos_hex(
    tokens: OidcTokens, fake_keyring: FakeKeyring
) -> None:
    """Non-ASCII fields serialize as printable ASCII JSON so macOS
    ``security find-generic-password -w`` does not emit hex, and legacy hex
    output from macOS ``security -w`` still decodes cleanly on read.
    """
    non_ascii = tokens.model_copy(
        update={
            "subject": "usér-é",
            "tenant": OidcTenant(
                selection="équipe", organization_id="org-1", workspace_id="ws-1"
            ),
        }
    )
    store = OidcCredentialStore()
    await store.save(non_ascii)

    raw_written = fake_keyring.values[_SERVICE, _ENTRY]
    assert raw_written.isascii()
    clear_oidc_token_cache()
    assert await store.load() == non_ascii

    # Simulate macOS `security find-generic-password -w` returning hex bytes
    # for a pre-existing entry that stored raw UTF-8.
    fake_keyring.values[_SERVICE, _ENTRY] = (
        non_ascii.model_dump_json().encode("utf-8").hex()
    )
    clear_oidc_token_cache()
    assert await store.load() == non_ascii


def test_keyring_secret_helpers_honor_disable_env_and_macos_exit_44(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.utils import keyring as keyring_utils
    from vibe.utils.keyring import (
        delete_keyring_secret,
        read_keyring_secret,
        write_keyring_secret,
    )

    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    assert read_keyring_secret(_SERVICE, _ENTRY) is None
    with pytest.raises(KeyringError):
        write_keyring_secret(_SERVICE, _ENTRY, "secret")
    delete_keyring_secret(_SERVICE, _ENTRY)

    # Non-English macOS locale error message with exit code 44 (errSecItemNotFound).
    monkeypatch.delenv("VIBE_TEST_DISABLE_KEYRING", raising=False)
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _not_found_localized(
        args: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(
            44, args, stderr="L'élément spécifié est introuvable dans le trousseau."
        )

    monkeypatch.setattr(keyring_utils, "_exec_security", _not_found_localized)
    assert read_keyring_secret(_SERVICE, _ENTRY) is None
    with pytest.raises(PasswordDeleteError):
        delete_keyring_secret(_SERVICE, _ENTRY)


@pytest.mark.asyncio
async def test_macos_conditional_save_restores_previous_tokens_if_add_fails(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ``add-generic-password`` fails transiently after deleting the prior
    item during a refresh commit, ``save_if_current`` restores the previous
    tokens best-effort so the refresh token is not lost.
    """
    from vibe.utils import keyring as keyring_utils

    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)
    stored: dict[tuple[str, str], str] = {(_SERVICE, _ENTRY): tokens.model_dump_json()}
    fail_next_add = [True]

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        cmd = args[1]
        service = args[args.index("-s") + 1]
        account = args[args.index("-a") + 1]
        if cmd == "find-generic-password":
            if (service, account) not in stored:
                raise subprocess.CalledProcessError(
                    44,
                    args,
                    stderr="The specified item could not be found in the keychain.",
                )
            return subprocess.CompletedProcess(
                args, 0, stdout=stored[service, account] + "\n", stderr=""
            )
        if cmd == "delete-generic-password":
            if (service, account) not in stored:
                raise subprocess.CalledProcessError(
                    44,
                    args,
                    stderr="The specified item could not be found in the keychain.",
                )
            del stored[service, account]
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        if cmd == "add-generic-password":
            if fail_next_add[0]:
                fail_next_add[0] = False
                raise subprocess.CalledProcessError(1, args, stderr="transient error")
            stored[service, account] = args[args.index("-w") + 1]
            return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected security command: {args}")

    monkeypatch.setattr(keyring_utils, "_exec_security", _run)
    clear_oidc_token_cache()

    store = OidcCredentialStore()
    rotated = tokens.model_copy(update={"access_token": SecretStr("rotated-access")})
    with pytest.raises(OidcStorageError):
        await store.save_if_current(rotated, expected=tokens)

    assert stored[_SERVICE, _ENTRY] == tokens.model_dump_json()

    fail_next_add[0] = True
    with pytest.raises(OidcStorageError):
        store.save_tenant(
            tokens,
            OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1"),
        )

    assert stored[_SERVICE, _ENTRY] == tokens.model_dump_json()


def test_cross_process_refresh_lock_path_is_separate_from_slot_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The refresh lock sits beside the slot lock in the same private directory
    but uses a distinct file so holding it across HTTP calls never blocks
    ``_slot_mutex``.
    """
    private_dir = tmp_path / "runtime-private"
    private_dir.mkdir(mode=0o700)
    private_dir.chmod(0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(private_dir))
    slot_path = _oidc_credentials._cross_process_lock_path()
    slot_lock_file = slot_path.with_name(f".{slot_path.name}.lock")
    refresh_lock_file = _oidc_credentials._cross_process_refresh_lock_path()
    assert refresh_lock_file.parent == private_dir
    assert refresh_lock_file != slot_path
    assert refresh_lock_file != slot_lock_file


@pytest.mark.asyncio
async def test_refresh_lock_does_not_block_slot_mutations_and_falls_back_on_error(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Holding ``refresh_lock()`` must not hold ``_slot_lock`` or the slot file
    lock (so logout/save stay immediate), and ``OSError`` / ``TimeoutError``
    opening or acquiring the refresh lock must fall back gracefully.
    """
    lock_base = tmp_path / "slot-lock"
    monkeypatch.setattr(
        _oidc_credentials, "_cross_process_lock_path", lambda: lock_base
    )
    store = OidcCredentialStore()
    await store.save(tokens)

    async with store.refresh_lock():
        # Slot operations (save_tenant, take) must complete immediately while
        # refresh_lock() is held.
        tenant = OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1")
        store.save_tenant(tokens, tenant)
        taken = await asyncio.wait_for(store.take(), timeout=1.0)
        assert taken is not None
        assert taken.tenant == tenant

    # Simulate timeout while another handle holds the refresh lock.
    monkeypatch.setattr(
        _oidc_credentials, "_CROSS_PROCESS_REFRESH_LOCK_TIMEOUT_SECONDS", 0.05
    )
    entered_fallback = False
    refresh_lock_file = _oidc_credentials._cross_process_refresh_lock_path()
    async with store.refresh_lock():
        assert refresh_lock_file.exists()
        started = time.monotonic()
        async with store.refresh_lock():
            elapsed = time.monotonic() - started
            entered_fallback = True
    assert entered_fallback
    assert elapsed >= 0.04

    # Simulate unwritable lock path (OSError): falls back instead of failing.
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setattr(
        _oidc_credentials, "_cross_process_lock_path", lambda: blocker / "slot-lock"
    )
    entered_oserror = False
    async with store.refresh_lock():
        entered_oserror = True
    assert entered_oserror


@pytest.mark.asyncio
async def test_refresh_lock_uses_file_store_sibling_and_skips_memory_store(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``TokenStoreKind.FILE`` scopes ``refresh_lock()`` beside ``OIDC_TOKENS_FILE``
    without blocking file-store mutations, while ``TokenStoreKind.MEMORY`` is a
    no-op that never touches the filesystem.
    """
    vibe_home = tmp_path / "file-refresh-home"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    monkeypatch.setattr(
        _oidc_credentials, "_CROSS_PROCESS_REFRESH_LOCK_TIMEOUT_SECONDS", 0.05
    )

    file_refresh_lock = _oidc_credentials._cross_process_refresh_lock_path()
    assert file_refresh_lock == vibe_home / ".oidc_tokens.json.refresh.lock"
    assert file_refresh_lock != vibe_home / ".oidc_tokens.json.lock"

    store = OidcCredentialStore()
    await store.save(tokens)

    async with store.refresh_lock():
        assert file_refresh_lock.exists()
        if sys.platform != "win32":
            assert stat.S_IMODE(os.stat(vibe_home).st_mode) == 0o700
        # Holding refresh_lock() must not block file-store slot operations.
        tenant = OidcTenant(selection="", organization_id="org-f", workspace_id="ws-f")
        store.save_tenant(tokens, tenant)
        taken = await asyncio.wait_for(store.take(), timeout=1.0)
        assert taken is not None
        assert taken.tenant == tenant

        # A second acquisition contends on the sibling file lock until timeout.
        started = time.monotonic()
        async with store.refresh_lock():
            elapsed = time.monotonic() - started
        assert elapsed >= 0.04

    # Memory store skips filesystem locking completely.
    memory_home = tmp_path / "memory-refresh-home"
    monkeypatch.setenv("VIBE_HOME", str(memory_home))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "memory")
    monkeypatch.setattr(
        _oidc_credentials, "_CROSS_PROCESS_REFRESH_LOCK_TIMEOUT_SECONDS", 2.0
    )
    async with store.refresh_lock():
        started = time.monotonic()
        async with store.refresh_lock():
            mem_elapsed = time.monotonic() - started
    assert mem_elapsed < 0.5
    assert not memory_home.exists()


@pytest.mark.asyncio
async def test_clear_in_auto_keyring_mode_also_removes_leftover_fallback_file(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Signing out in an auto-mode desktop session with a keyring must also
    unlink any leftover ``oidc_tokens.json`` written by a previous headless or
    SSH session so stale refresh tokens cannot resurface later.
    """
    vibe_home = tmp_path / "mixed-home"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    # First persist in headless fallback mode.
    previous_backend = keyring.get_keyring()
    keyring.set_keyring(keyring.backends.fail.Keyring())
    store = OidcCredentialStore()
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.is_file()

    # Later sign out in a desktop session where an OS keyring is available:
    # take_all() returns both the desktop keyring bundle and the leftover
    # headless file bundle so IdP revocation covers both refresh tokens.
    keyring.set_keyring(previous_backend)
    clear_oidc_token_cache()
    desktop_tokens = tokens.model_copy(
        update={"refresh_token": SecretStr("desktop-refresh")}
    )
    await store.save(desktop_tokens)
    taken = await store.take_all()
    assert taken == [desktop_tokens, tokens]
    assert not OIDC_TOKENS_FILE.path.exists()

    # Next headless session sees a clean signed-out state.
    keyring.set_keyring(keyring.backends.fail.Keyring())
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_mode", ["file", "memory"])
async def test_sign_out_in_forced_non_keyring_mode_also_revokes_and_clears_keyring(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forced_mode: str,
) -> None:
    """Signing out under forced ``VIBE_TOKEN_STORE=file`` or ``memory`` on a
    host with a keyring must also read, return (for revocation), and delete any
    leftover OS keyring session from an earlier auto-mode sign-in.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"forced-{forced_mode}-home"))
    store = OidcCredentialStore()

    # Earlier auto-mode sign-in persisted tokens in the OS keyring.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    await store.save(tokens)
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Later sign-out with forced file/memory also returns and clears keyring tokens.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
    clear_oidc_token_cache()
    if forced_mode == "file":
        file_tokens = tokens.model_copy(
            update={"refresh_token": SecretStr("file-refresh")}
        )
        await store.save(file_tokens)
        expected = [file_tokens, tokens]
    else:
        expected = [tokens]

    taken = await store.take_all()
    assert taken == expected
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not OIDC_TOKENS_FILE.path.exists()

    # Unsetting VIBE_TOKEN_STORE afterward sees a clean signed-out state.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_sign_out_in_forced_keyring_mode_also_clears_leftover_file(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Signing out under forced ``VIBE_TOKEN_STORE=keyring`` also revokes and
    clears any leftover ``oidc_tokens.json`` written by a prior file/headless
    session.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "forced-keyring-home"))
    store = OidcCredentialStore()

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.is_file()

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    clear_oidc_token_cache()
    taken = await store.take_all()
    assert taken == [tokens]
    assert not OIDC_TOKENS_FILE.path.exists()

    # An unreadable/symlink leftover file must not abort keyring-mode sign-out.
    if sys.platform != "win32":
        await store.save(tokens)
        target = tmp_path / "external.json"
        target.write_text("{}", encoding="utf-8")
        OIDC_TOKENS_FILE.path.symlink_to(target)
        taken = await store.take_all()
        assert taken == [tokens]
        assert (_SERVICE, _ENTRY) not in fake_keyring.values


@pytest.mark.asyncio
async def test_clear_if_current_clears_matching_bundle_even_after_tenant_update(
    tokens: OidcTokens, fake_keyring: FakeKeyring
) -> None:
    store = OidcCredentialStore()
    await store.save(tokens)
    loaded, slot_gen = await store.load_with_generation()
    assert loaded == tokens

    # A tenant saved during refresh must not prevent clearing the dead bundle.
    store.save_tenant(
        tokens, OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1")
    )

    assert await store.clear_if_current(
        expected=tokens,
        expected_generation=slot_gen,  # gitleaks:allow
    )
    assert await store.load() is None
    assert (_SERVICE, _ENTRY) not in fake_keyring.values


@pytest.mark.asyncio
async def test_clear_if_current_preserves_newer_signin_or_bumped_generation(
    tokens: OidcTokens, fake_keyring: FakeKeyring
) -> None:
    store = OidcCredentialStore()
    await store.save(tokens)
    _loaded, slot_gen = await store.load_with_generation()

    # Concurrent newer sign-in bumps slot generation and replaces the bundle.
    newer = tokens.model_copy(
        update={
            "session_id": "newer-session",
            "access_token": SecretStr("newer-access"),
            "refresh_token": SecretStr("newer-refresh"),
        }
    )
    await store.save(newer)

    assert not await store.clear_if_current(
        expected=tokens,
        expected_generation=slot_gen,  # gitleaks:allow
    )
    assert await store.load() == newer

    # Same-slot generation mismatch alone also prevents clearing.
    _loaded2, newer_gen = await store.load_with_generation()
    bump_oidc_slot_generation()
    assert not await store.clear_if_current(
        expected=newer, expected_generation=newer_gen
    )
    assert await store.load() == newer


@pytest.mark.asyncio
async def test_has_any_stored_session_distinguishes_empty_any_bundle_and_read_error(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    store = OidcCredentialStore()

    # Cleanly empty keyring and no leftover file store -> False.
    assert store.has_any_stored_session() is False

    # Matching bundle -> True.
    await store.save(tokens)
    assert store.has_any_stored_session() is True

    # Non-matching issuer/client/audience bundle -> still True.
    other = tokens.model_copy(
        update={
            "issuer": "https://other-issuer.example",
            "client_id": "other-client",
            "audience": "https://other-audience.example",
        }
    )
    await store.save(other)
    assert store.has_any_stored_session() is True

    # Cleared -> False again.
    await store.clear()
    assert store.has_any_stored_session() is False

    # Corrupt leftover file store when keyring is empty -> raises OidcStorageError.
    OIDC_TOKENS_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    OIDC_TOKENS_FILE.path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(OidcStorageError, match="file store"):
        store.has_any_stored_session()
    OIDC_TOKENS_FILE.path.unlink()

    # Keyring read error -> raises OidcStorageError (never silently False).
    def _locked_get_password(service: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked_get_password)
    with pytest.raises(OidcStorageError, match="Could not read OIDC credentials"):
        store.has_any_stored_session()

    # Empty file store with locked leftover keyring -> raises OidcStorageError.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    reset_token_store_state()
    with pytest.raises(
        OidcStorageError, match="Could not read leftover OIDC credentials"
    ):
        store.has_any_stored_session()

    # Unreadable/corrupt active file store -> raises OidcStorageError.
    OIDC_TOKENS_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    OIDC_TOKENS_FILE.path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(OidcStorageError, match="Stored OIDC credentials are invalid"):
        store.has_any_stored_session()


@pytest.mark.asyncio
@pytest.mark.parametrize("error_kind", ["keyring_error", "item_not_found"])
async def test_linux_auto_mode_falls_back_to_0600_file_cleans_keyring_and_refreshes(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    error_kind: str,
) -> None:
    import types

    vibe_home = tmp_path / "linux-fallback-home"
    vibe_home.mkdir(mode=0o755)
    if sys.platform != "win32":
        os.chmod(vibe_home, 0o755)
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    if error_kind == "item_not_found":
        fake_ss = types.ModuleType("secretstorage")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage", fake_ss)

    def _raise_write_error(*_args: object) -> None:
        if error_kind == "item_not_found":
            raise _FakeItemNotFoundError("Item does not exist!")
        raise KeyringError("Secret Service collection vanished")

    # Seed a stale keyring entry to verify fallback deletes it best-effort.
    stale = tokens.model_copy(
        update={
            "access_token": SecretStr("stale-access"),
            "refresh_token": SecretStr("stale-refresh"),
            "expires_at": tokens.expires_at - 3600,
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = stale.model_dump_json()
    monkeypatch.setattr(keyring, "set_password", _raise_write_error)

    store = OidcCredentialStore()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        await store.save(tokens)

    # Stored in $VIBE_HOME/oidc_tokens.json (0600 inside 0700) under the Linux
    # fallback entry key matching cli-rust's has_stored_oidc_session().
    fallback_entry = f"{_ENTRY}:fallback"
    token_file = OIDC_TOKENS_FILE.path
    assert token_file == vibe_home / "oidc_tokens.json"
    assert token_file.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vibe_home).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    payload = json.loads(token_file.read_text(encoding="utf-8"))
    assert payload["version"] == 1
    assert set(payload["entries"].keys()) == {fallback_entry}
    assert OidcTokens.model_validate_json(payload["entries"][fallback_entry]) == tokens

    # Stale keyring entry was removed so it cannot shadow the newer file session.
    assert (_SERVICE, _ENTRY) not in fake_keyring.values

    # Warning logged without exposing secrets.
    assert any("falling back to" in r.getMessage() for r in caplog.records)
    for secret in _SECRETS:
        assert secret not in caplog.text

    # Read back works when keyring returns None OR raises KeyringError.
    clear_oidc_token_cache()
    assert await store.load() == tokens
    monkeypatch.setattr(keyring, "get_password", _raise_write_error)
    clear_oidc_token_cache()
    assert await store.reload() == tokens
    assert store.has_any_stored_session() is True

    # Refresh (save_if_current) updates the fallback file cleanly while keyring stays broken.
    refreshed = tokens.model_copy(
        update={
            "access_token": SecretStr("refreshed-access"),
            "refresh_token": SecretStr("refreshed-refresh"),
            "expires_at": tokens.expires_at + 3600,
        }
    )
    assert await store.save_if_current(refreshed, expected=tokens) is True
    clear_oidc_token_cache()
    assert await store.reload() == refreshed

    # Sign-out (take_all / clear) while keyring delete fails (cannot verify
    # keyring is empty) still wipes oidc_tokens.json AND fails closed so a
    # locked keyring entry can never be silently resurrected later.
    monkeypatch.setattr(keyring, "delete_password", _raise_write_error)
    with pytest.raises(OidcStorageError, match="remove"):
        await store.take_all()
    assert not token_file.exists()

    # Re-save to fallback file and verify sign-out succeeds when keyring is
    # confirmed empty (PasswordDeleteError + confirmed None read).
    await store.save(refreshed)
    assert token_file.is_file()
    monkeypatch.setattr(keyring, "get_password", fake_keyring.get_password)
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    taken = await store.take_all()
    assert taken == [refreshed]
    assert not token_file.exists()


@pytest.mark.asyncio
async def test_linux_auto_mode_newer_file_fallback_wins_over_stale_keyring_and_recovers(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-shadow-home"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    old_tokens = tokens.model_copy(
        update={
            "access_token": SecretStr("old-access"),
            "refresh_token": SecretStr("old-refresh"),
            "expires_at": 1_900_000_000.0,
        }
    )
    new_tokens = tokens.model_copy(
        update={
            "access_token": SecretStr("new-access"),
            "refresh_token": SecretStr("new-refresh"),
            "expires_at": 1_900_003_600.0,
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = old_tokens.model_dump_json()

    def _keyring_unavailable(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    # Both write and best-effort delete fail while Secret Service is broken.
    monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
    monkeypatch.setattr(keyring, "delete_password", _keyring_unavailable)

    store = OidcCredentialStore()
    await store.save(new_tokens)
    assert OIDC_TOKENS_FILE.path.is_file()
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Later the keyring unlocks and serves the stale entry: newer file wins.
    monkeypatch.setattr(keyring, "set_password", fake_keyring.set_password)
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    clear_oidc_token_cache()
    assert await store.reload() == new_tokens

    # Refresh migrates back to the now-working keyring and removes the superseded file.
    refreshed = new_tokens.model_copy(
        update={
            "access_token": SecretStr("recovered-access"),
            "refresh_token": SecretStr("recovered-refresh"),
            "expires_at": 1_900_007_200.0,
        }
    )
    assert await store.save_if_current(refreshed, expected=new_tokens) is True
    assert not OIDC_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await store.reload() == refreshed

    # Fresh sign-in to a recovered keyring removes any earlier fallback file,
    # even when the old fallback file had a later expires_at.
    monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
    monkeypatch.setattr(keyring, "delete_password", _keyring_unavailable)
    await store.save(refreshed)
    assert OIDC_TOKENS_FILE.path.is_file()

    monkeypatch.setattr(keyring, "set_password", fake_keyring.set_password)
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    fresh_login = tokens.model_copy(
        update={
            "subject": "user-2",
            "session_id": "fresh-session-2",
            "access_token": SecretStr("fresh-access"),
            "refresh_token": SecretStr("fresh-refresh"),
            "expires_at": 1_900_001_000.0,
        }
    )
    await store.save(fresh_login)
    assert not OIDC_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await store.reload() == fresh_login

    # Sign-out clears both when a stale keyring entry and newer fallback file coexist.
    fake_keyring.values[_SERVICE, _ENTRY] = old_tokens.model_dump_json()
    monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
    monkeypatch.setattr(keyring, "delete_password", _keyring_unavailable)
    await store.save(new_tokens)
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    taken = await store.take_all()
    assert taken == [new_tokens, old_tokens]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) not in fake_keyring.values


@pytest.mark.asyncio
async def test_linux_auto_mode_fallback_beats_stale_keyring_on_shorter_ttl_jwt_and_tenant_tie(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import base64

    def _make_jwt(iat: int) -> str:
        header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
        raw_payload = json.dumps({"iat": iat}).encode()
        payload = base64.urlsafe_b64encode(raw_payload).rstrip(b"=").decode()
        return f"{header}.{payload}.sig"

    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-jwt-home"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    def _keyring_unavailable(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    # Account A in keyring has a 24h TTL (issued earlier); Account B signed in
    # while Secret Service is unavailable has a 1h TTL (issued later). Newer JWT iat wins.
    account_a = tokens.model_copy(
        update={
            "subject": "user-a",
            "session_id": "sess-a",
            "id_token": SecretStr(_make_jwt(1_900_000_000)),
            "expires_at": 1_900_086_400.0,
        }
    )
    account_b = tokens.model_copy(
        update={
            "subject": "user-b",
            "session_id": "sess-b",
            "id_token": SecretStr(_make_jwt(1_900_000_300)),
            "expires_at": 1_900_003_900.0,
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = account_a.model_dump_json()
    monkeypatch.setattr(keyring, "set_password", _keyring_unavailable)
    monkeypatch.setattr(keyring, "delete_password", _keyring_unavailable)

    store = OidcCredentialStore()
    await store.save(account_b)
    clear_oidc_token_cache()
    assert await store.reload() == account_b

    # save_tenant while keyring is locked produces equal iat and equal expires_at:
    # the tenant-enriched fallback file still wins when keyring unlocks.
    fake_keyring.values[_SERVICE, _ENTRY] = account_a.model_dump_json()
    await store.save(account_a)
    tenant = OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1")
    store.save_tenant(account_a, tenant)
    clear_oidc_token_cache()
    loaded = await store.reload()
    assert loaded is not None
    assert loaded.tenant == tenant


@pytest.mark.asyncio
async def test_linux_token_store_mode_switching_file_auto_keyring_stays_fail_closed(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-switch-home"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    store = OidcCredentialStore()
    # Save under VIBE_TOKEN_STORE=file (writes cli-oidc:v1:tokens).
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.is_file()
    assert (_SERVICE, _ENTRY) not in fake_keyring.values

    # Auto mode with a working keyring does not read the explicit file-mode
    # session, and keeps it intact for sign-out revocation.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    assert await store.load() is None
    assert store.has_any_stored_session() is True

    # Auto mode fallback writes cli-oidc:v1:tokens:fallback when keyring fails,
    # preserving the earlier explicit file-mode entry alongside it.
    fallback_tokens = tokens.model_copy(
        update={
            "session_id": "linux-switch-fallback",
            "refresh_token": SecretStr("fallback-refresh"),
        }
    )

    def _broken(*_args: object) -> None:
        raise KeyringError("Secret Service broken")

    monkeypatch.setattr(keyring, "get_password", _broken)
    monkeypatch.setattr(keyring, "set_password", _broken)
    await store.save(fallback_tokens)
    assert await store.load() == fallback_tokens

    # Strict VIBE_TOKEN_STORE=keyring NEVER serves the cached auto/fallback
    # entry or reads/writes oidc_tokens.json.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    with pytest.raises(OidcStorageError, match="VIBE_TOKEN_STORE=file"):
        await store.load()
    with pytest.raises(OidcStorageError, match="VIBE_TOKEN_STORE=memory"):
        await store.save(tokens)

    # Switching back to file mode still sees the preserved file-mode session,
    # and take_all() returns and clears both entries so neither refresh token
    # is lost without revocation.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    monkeypatch.setattr(keyring, "get_password", fake_keyring.get_password)
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    assert await store.load() == tokens
    assert store.has_any_stored_session() is True
    assert await store.take_all() == [tokens, fallback_tokens]
    assert not OIDC_TOKENS_FILE.path.exists()

    # With only a standalone Linux fallback entry on disk, explicit file mode
    # sees no active session, while has_any_stored_session() and take_all()
    # still detect, return, and clear the leftover fallback entry.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(keyring, "get_password", _broken)
    monkeypatch.setattr(keyring, "set_password", _broken)
    await store.save(fallback_tokens)
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    monkeypatch.setattr(keyring, "get_password", fake_keyring.get_password)
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    assert await store.load() is None
    assert store.has_any_stored_session() is True
    assert await store.take_all() == [fallback_tokens]
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_linux_explicit_keyring_mode_fails_closed_with_actionable_error(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-strict-home"))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    def _broken(*_args: object) -> None:
        raise KeyringError("Secret Service broken")

    monkeypatch.setattr(keyring, "set_password", _broken)
    monkeypatch.setattr(keyring, "get_password", _broken)

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError) as save_exc:
        await store.save(tokens)
    assert "VIBE_TOKEN_STORE=file" in str(save_exc.value)
    assert "VIBE_TOKEN_STORE=memory" in str(save_exc.value)
    assert not OIDC_TOKENS_FILE.path.exists()

    with pytest.raises(OidcStorageError) as read_exc:
        await store.load()
    assert "VIBE_TOKEN_STORE=file" in str(read_exc.value)
    assert "VIBE_TOKEN_STORE=memory" in str(read_exc.value)
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("store_mode", [None, "keyring"])
@pytest.mark.parametrize("locked_source", ["keyring_locked", "secretstorage_locked"])
async def test_linux_locked_keyring_fails_closed_with_actionable_remedy(
    tokens: OidcTokens,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    store_mode: str | None,
    locked_source: str,
) -> None:
    """On local desktop Linux (graphical display present, non-SSH), a locked
    keyring (dismissed unlock prompt or LockedException) must never silently
    downgrade OIDC tokens to plaintext ``oidc_tokens.json`` in auto or forced
    keyring mode (VIBE-5767 invariant), and must surface an actionable unlock /
    ``VIBE_TOKEN_STORE`` remedy.
    """
    import types

    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-locked-home"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    for ssh_var in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(ssh_var, raising=False)
    monkeypatch.setenv("DISPLAY", ":0")
    if store_mode is None:
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, store_mode)

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeLockedError(_FakeSecretStorageError):
        pass

    if locked_source == "secretstorage_locked":
        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.LockedException = _FakeLockedError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)

    def _raise_locked(*_args: object) -> None:
        if locked_source == "secretstorage_locked":
            raise _FakeLockedError("Collection is locked")
        raise KeyringLocked("Failed to unlock the collection!")

    monkeypatch.setattr(keyring, "get_password", _raise_locked)
    monkeypatch.setattr(keyring, "set_password", _raise_locked)

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError) as save_exc:
        await store.save(tokens)
    save_msg = str(save_exc.value)
    assert "locked" in save_msg.lower()
    assert "unlock" in save_msg.lower()
    assert "VIBE_TOKEN_STORE=file" in save_msg
    assert "VIBE_TOKEN_STORE=memory" in save_msg
    assert not OIDC_TOKENS_FILE.path.exists()

    with pytest.raises(OidcStorageError) as read_exc:
        await store.load()
    read_msg = str(read_exc.value)
    assert "locked" in read_msg.lower()
    assert "unlock" in read_msg.lower()
    assert "VIBE_TOKEN_STORE=file" in read_msg
    assert "VIBE_TOKEN_STORE=memory" in read_msg
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_kind", ["item_not_found", "dbus_error", "init_error", "os_error"]
)
async def test_linux_auto_mode_broken_secret_service_errors_fall_back_to_0600_file(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    error_kind: str,
) -> None:
    """Broken Secret Service errors (non-``KeyringLocked``) fall back to the
    private ``0600`` ``oidc_tokens.json`` file in Linux auto mode.
    """
    import types

    vibe_home = tmp_path / f"linux-broken-{error_kind}"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    class _FakeDBusError(Exception):
        pass

    if error_kind == "item_not_found":
        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)
    elif error_kind == "dbus_error":
        fake_jeepney = types.ModuleType("jeepney.wrappers")
        fake_jeepney.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney)

    def _raise_broken(*_args: object) -> None:
        if error_kind == "item_not_found":
            raise _FakeItemNotFoundError("Item does not exist!")
        if error_kind == "dbus_error":
            raise _FakeDBusError("org.freedesktop.DBus.Error.ServiceUnknown")
        if error_kind == "init_error":
            raise InitError("Failed to create the collection")
        raise OSError("D-Bus socket unreachable")

    monkeypatch.setattr(keyring, "set_password", _raise_broken)

    store = OidcCredentialStore()
    outcome = await store.save(tokens)
    expected_reasons: dict[str, OidcFallbackReason] = {
        "item_not_found": "secret_service",
        "dbus_error": "dbus",
        "init_error": "keyring_error",
        "os_error": "os_error",
    }
    assert outcome == OidcSaveOutcome(
        token_store="linux_file_fallback", fallback_reason=expected_reasons[error_kind]
    )

    token_file = OIDC_TOKENS_FILE.path
    assert token_file.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(vibe_home).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
    clear_oidc_token_cache()
    assert await store.load() == tokens


@pytest.mark.asyncio
async def test_linux_fallback_sign_out_succeeds_when_default_collection_missing(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When Secret Service has no default collection on Linux, ``_may_hold_secret_service_item``
    confirms the keyring holds no item so fallback sign-out succeeds cleanly.
    """
    import types

    from keyring.backends.SecretService import Keyring as SecretServiceKeyring

    from vibe.utils import keyring as keyring_utils

    vibe_home = tmp_path / "linux-missing-collection-signout"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(keyring_utils.sys, "platform", "linux")
    _clear_linux_display_and_ssh_env(monkeypatch)

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    class _FakeDBusError(Exception):
        pass

    class _FakeConn:
        def close(self) -> None:
            pass

    fake_ss = types.ModuleType("secretstorage")
    fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
    fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
    fake_ss.dbus_init = lambda: _FakeConn()  # type: ignore[attr-defined]

    def _missing_collection(*_args: object) -> object:
        raise _FakeItemNotFoundError("no default collection")

    fake_ss.Collection = _missing_collection  # type: ignore[attr-defined]
    fake_jeepney = types.ModuleType("jeepney")
    fake_jeepney_wrappers = types.ModuleType("jeepney.wrappers")
    fake_jeepney_wrappers.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "secretstorage", fake_ss)
    monkeypatch.setitem(sys.modules, "jeepney", fake_jeepney)
    monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney_wrappers)

    class _BrokenWriteSecretService(SecretServiceKeyring):
        def get_password(self, service: str, username: str) -> str | None:
            raise AssertionError("should short-circuit on missing collection")

        def set_password(self, service: str, username: str, password: str) -> None:
            raise AssertionError("should short-circuit on missing collection")

        def delete_password(self, service: str, username: str) -> None:
            raise AssertionError("should short-circuit on missing collection")

    backend = _BrokenWriteSecretService()
    keyring.set_keyring(backend)
    monkeypatch.setattr(keyring, "get_password", backend.get_password)
    monkeypatch.setattr(keyring, "set_password", backend.set_password)
    monkeypatch.setattr(keyring, "delete_password", backend.delete_password)

    store = OidcCredentialStore()
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.is_file()

    taken = await store.take_all()
    assert taken == [tokens]
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["locked", "item_not_found", "dbus_error"])
async def test_linux_fallback_sign_out_reports_actionable_remedy_when_keyring_delete_fails(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_kind: str,
) -> None:
    """When deleting from the Linux keyring fails on a locked or broken Secret
    Service during sign-out, ``_clear`` still removes ``oidc_tokens.json`` and
    raises an actionable ``OidcStorageError`` naming how to unlock or override
    the token store.
    """
    import types

    vibe_home = tmp_path / f"linux-signout-error-{failure_kind}"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    class _FakeDBusError(Exception):
        pass

    if failure_kind == "item_not_found":
        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)
    elif failure_kind == "dbus_error":
        fake_jeepney = types.ModuleType("jeepney.wrappers")
        fake_jeepney.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney)

    def _broken_write(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(keyring, "set_password", _broken_write)
    store = OidcCredentialStore()
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.is_file()

    def _failing_delete(*_args: object) -> None:
        if failure_kind == "locked":
            raise KeyringLocked("The system keyring is locked")
        if failure_kind == "item_not_found":
            raise _FakeItemNotFoundError("Item does not exist!")
        raise _FakeDBusError("org.freedesktop.DBus.Error.ServiceUnknown")

    monkeypatch.setattr(keyring, "delete_password", _failing_delete)
    with pytest.raises(OidcSignOutIncompleteError) as exc_info:
        await store.take_all()

    assert exc_info.value.taken == [tokens]
    msg = str(exc_info.value)
    assert "Could not remove OIDC credentials from keyring" in msg
    assert TOKEN_STORE_ENV_VAR not in msg
    if failure_kind == "locked":
        assert "locked" in msg.lower()
        assert "unlock your system keyring, then sign out again" in msg.lower()
    else:
        assert "unavailable" in msg.lower()
        assert "unlock" not in msg.lower()
        assert (
            "fix or restart your secret service (or log out and back in), "
            "then sign out again"
        ) in msg.lower()
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["locked", "dbus_error"])
async def test_linux_fallback_sign_out_revokes_refresh_token_when_keyring_delete_fails(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_kind: str,
) -> None:
    """When Linux auto-mode sign-out deletes the fallback file and keyring
    deletion fails (locked or D-Bus error), ``take_all()`` raises
    ``OidcSignOutIncompleteError(taken)`` so ``OidcService.clear_session()``
    still revokes the fallback refresh token at the IdP before surfacing the
    error.
    """
    import types

    from authlib.integrations.httpx_client import AsyncOAuth2Client
    import httpx2

    from vibe.setup.auth._oidc_client import OidcClient
    from vibe.setup.auth._oidc_config import OidcConfig

    vibe_home = tmp_path / f"linux-signout-revoke-{failure_kind}"
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    class _FakeDBusError(Exception):
        pass

    if failure_kind == "dbus_error":
        fake_jeepney = types.ModuleType("jeepney.wrappers")
        fake_jeepney.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney)

    def _broken_write(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(keyring, "set_password", _broken_write)
    store = OidcCredentialStore()
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.is_file()

    def _failing_delete(*_args: object) -> None:
        if failure_kind == "locked":
            raise KeyringLocked("The system keyring is locked")
        raise _FakeDBusError("org.freedesktop.DBus.Error.ServiceUnknown")

    monkeypatch.setattr(keyring, "delete_password", _failing_delete)

    revocations: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx2.Response(
                200,
                json={
                    "issuer": tokens.issuer,
                    "authorization_endpoint": f"{tokens.issuer}/authorize",
                    "token_endpoint": f"{tokens.issuer}/token",
                    "jwks_uri": f"{tokens.issuer}/jwks",
                    "revocation_endpoint": f"{tokens.issuer}/revoke",
                },
            )
        if request.url.path == "/revoke":
            revocations.append(request.content)
            return httpx2.Response(200)
        raise AssertionError(f"Unexpected request: {request.url}")

    class _MockOidcClient(OidcClient):
        def session(self) -> AsyncOAuth2Client:
            return AsyncOAuth2Client(
                client_id=self.config.client_id,
                token_endpoint_auth_method="none",
                revocation_endpoint_auth_method="none",
                redirect_uri=self.config.redirect_uri,
                scope=self.config.scope,
                code_challenge_method="S256",
                transport=httpx2.MockTransport(handler),
            )

    client = _MockOidcClient(
        OidcConfig(
            tokens.issuer,
            tokens.client_id,
            tokens.audience,
            "http://127.0.0.1:8766/callback",
        )
    )
    service = OidcService(client, store)

    with pytest.raises(OidcSignOutIncompleteError) as exc_info:
        await service.clear_session()

    assert exc_info.value.taken == [tokens]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert len(revocations) == 1
    body = revocations[0].decode("utf-8")
    assert tokens.refresh_token is not None
    assert f"token={tokens.refresh_token.get_secret_value()}" in body
    assert "token_type_hint=refresh_token" in body
    msg = str(exc_info.value)
    assert TOKEN_STORE_ENV_VAR not in msg
    if failure_kind == "locked":
        assert "unlock your system keyring, then sign out again" in msg.lower()
    else:
        assert "unavailable" in msg.lower()
        assert "unlock" not in msg.lower()
        assert (
            "fix or restart your secret service (or log out and back in), "
            "then sign out again"
        ) in msg.lower()


@pytest.mark.asyncio
async def test_linux_non_locked_read_error_remedy_does_not_say_unlock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When Secret Service is unavailable (not locked) during a Linux auto-mode
    read with no fallback file, the error must say the keyring is unavailable
    and point only to ``VIBE_TOKEN_STORE=file`` / ``memory``, not tell the user
    to unlock their keyring.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-read-unavailable"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    def _broken_read(*_args: object) -> None:
        raise KeyringError("org.freedesktop.DBus.Error.ServiceUnknown")

    monkeypatch.setattr(keyring, "get_password", _broken_read)
    store = OidcCredentialStore()

    with pytest.raises(OidcStorageError) as exc_info:
        await store.load()

    msg = str(exc_info.value)
    assert "unavailable" in msg.lower()
    assert "unlock" not in msg.lower()
    assert "VIBE_TOKEN_STORE=file" in msg
    assert "VIBE_TOKEN_STORE=memory" in msg


@pytest.mark.asyncio
async def test_windows_sealed_save_and_refresh_report_sealed_file_outcome(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Windows sealed-file saves and refreshes report ``token_store='sealed_file'``
    rather than ``'keyring'`` so dashboards separate sealed-on-disk bundles from
    pure OS keyring entries.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "windows-sealed-outcome"))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    store = OidcCredentialStore()

    save_outcome = await store.save(tokens)
    assert save_outcome == OidcSaveOutcome(
        token_store="sealed_file", fallback_reason=None
    )

    loaded, slot_gen, _session_gen = await store.load_with_generations()
    assert loaded == tokens
    rotated = tokens.model_copy(
        update={
            "access_token": SecretStr("rotated-windows-access"),
            "expires_at": tokens.expires_at + 3600,
        }
    )
    committed = await store.save_if_current_with_generation(
        rotated,
        expected=tokens,
        expected_generation=slot_gen,  # gitleaks:allow
    )
    assert committed is not None
    _committed_session_gen, refresh_outcome = committed
    assert refresh_outcome == OidcSaveOutcome(
        token_store="sealed_file", fallback_reason=None
    )


@pytest.mark.asyncio
async def test_linux_keyring_recovery_refresh_keeps_rotated_tokens_when_fallback_cleanup_fails(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When Linux keyring recovers during a refresh and persists the rotated
    tokens, failing to remove the stale fallback file must not roll back the
    keyring to the stale (already-rotated) previous tokens.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-recovery-cleanup-fail"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    def _broken_write(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(keyring, "set_password", _broken_write)
    store = OidcCredentialStore()
    initial_outcome = await store.save(tokens)
    assert initial_outcome is not None
    assert initial_outcome.token_store == "linux_file_fallback"
    assert OIDC_TOKENS_FILE.path.is_file()

    # Keyring recovers, but removing the stale fallback file fails.
    monkeypatch.setattr(keyring, "set_password", fake_keyring.set_password)
    monkeypatch.setattr(keyring, "get_password", fake_keyring.get_password)

    def _unremovable_fallback(_entry: str) -> None:
        raise TokenStoreError("read-only fallback file")

    monkeypatch.setattr(
        _oidc_credentials._OIDC_LOCAL_STORE.file, "delete", _unremovable_fallback
    )

    loaded, slot_gen, _session_gen = await store.load_with_generations()
    assert loaded == tokens
    rotated = tokens.model_copy(
        update={
            "access_token": SecretStr("rotated-linux-access"),
            "refresh_token": SecretStr("rotated-linux-refresh"),
            "expires_at": tokens.expires_at + 3600,
        }
    )
    committed = await store.save_if_current_with_generation(
        rotated,
        expected=tokens,
        expected_generation=slot_gen,  # gitleaks:allow
    )
    assert committed is not None
    _committed_session_gen, refresh_outcome = committed
    assert refresh_outcome == OidcSaveOutcome(
        token_store="keyring", fallback_reason=None
    )

    # Keyring holds the rotated tokens (not rolled back to ``tokens``), and a
    # fresh reload prefers the newer keyring bundle over the stale fallback file.
    clear_oidc_token_cache()
    assert await store.load() == rotated


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["locked", "dbus_error"])
async def test_linux_explicit_keyring_sign_out_never_suggests_token_store_override(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure_kind: str,
) -> None:
    """Even when ``VIBE_TOKEN_STORE=keyring`` is explicitly set on Linux, a
    sign-out failure must never suggest switching to ``VIBE_TOKEN_STORE=file``
    or ``memory`` (which would leave an unrevoked keyring entry behind).
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"explicit-kr-so-{failure_kind}"))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    store = OidcCredentialStore()
    await store.save(tokens)

    def _failing_delete(*_args: object) -> None:
        if failure_kind == "locked":
            raise KeyringLocked("The system keyring is locked")
        raise KeyringError("org.freedesktop.DBus.Error.ServiceUnknown")

    monkeypatch.setattr(keyring, "delete_password", _failing_delete)
    with pytest.raises(OidcStorageError) as exc_info:
        await store.clear()

    msg = str(exc_info.value)
    assert TOKEN_STORE_ENV_VAR not in msg
    if failure_kind == "locked":
        assert "unlock your system keyring, then sign out again" in msg.lower()
    else:
        assert (
            "fix or restart your secret service (or log out and back in), "
            "then sign out again"
        ) in msg.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_mode", ["file", "memory"])
@pytest.mark.parametrize("failure_kind", ["locked", "dbus_error"])
async def test_forced_file_or_memory_sign_out_fails_closed_on_unreadable_keyring_leftover(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forced_mode: str,
    failure_kind: str,
) -> None:
    """Signing out under forced ``VIBE_TOKEN_STORE=file`` or ``memory`` must
    fail closed when a leftover OS keyring entry cannot be read or deleted, so
    a stale keyring bundle cannot silently resurrect once Secret Service
    recovers.
    """
    monkeypatch.setenv(
        "VIBE_HOME", str(tmp_path / f"forced-so-{forced_mode}-{failure_kind}")
    )
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    # Earlier auto-mode sign-in stored bundle A in the OS keyring.
    store = OidcCredentialStore()
    await store.save(tokens)
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Secret Service breaks, and the user signs out with forced file/memory.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
    clear_oidc_token_cache()

    def _broken_keyring(*_args: object) -> None:
        if failure_kind == "locked":
            raise KeyringLocked("The system keyring is locked")
        raise KeyringError("org.freedesktop.DBus.Error.ServiceUnknown")

    with monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _broken_keyring)
        broken.setattr(keyring, "delete_password", _broken_keyring)

        # Case 1: no active file/memory session -> take_all() raises
        # OidcSignOutIncompleteError([]) so OidcService.clear_session() still
        # clears auth_mechanism.json while surfacing the keyring failure.
        before_session_gen = oidc_session_generation()
        before_slot_gen = oidc_slot_generation()
        with pytest.raises(OidcSignOutIncompleteError) as take_empty_exc:
            await store.take_all()
        assert take_empty_exc.value.taken == []
        assert oidc_session_generation() > before_session_gen
        assert oidc_slot_generation() > before_slot_gen
        empty_msg = str(take_empty_exc.value)
        assert TOKEN_STORE_ENV_VAR not in empty_msg
        assert f"{SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1" in empty_msg
        if failure_kind == "locked":
            assert (
                "unlock your system keyring, then sign out again" in empty_msg.lower()
            )
        else:
            assert (
                "fix or restart your secret service (or log out and back in), "
                "then sign out again"
            ) in empty_msg.lower()

        # store.clear() also fails closed with exact OidcStorageError and bumps generation.
        before_clear_session_gen = oidc_session_generation()
        with pytest.raises(OidcStorageError) as clear_exc:
            await store.clear()
        assert type(clear_exc.value) is OidcStorageError
        assert oidc_session_generation() > before_clear_session_gen

        # Case 2: active forced-mode session exists alongside the unreadable keyring
        # leftover -> local session is cleared and returned via OidcSignOutIncompleteError
        # so the caller still revokes it before surfacing the failure.
        active = tokens.model_copy(
            update={
                "session_id": "forced-active-session",
                "refresh_token": SecretStr("forced-active-refresh"),
            }
        )
        await store.save(active)
        before_active_session_gen = oidc_session_generation()
        with pytest.raises(OidcSignOutIncompleteError) as incomplete_exc:
            await store.take_all()
        assert incomplete_exc.value.taken == [active]
        assert oidc_session_generation() > before_active_session_gen
        assert TOKEN_STORE_ENV_VAR not in str(incomplete_exc.value)
        assert not OIDC_TOKENS_FILE.path.exists()
        assert store.peek_cached() is None

    # Once Secret Service recovers, retrying sign-out takes and deletes bundle A.
    clear_oidc_token_cache()
    assert await store.take_all() == [tokens]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values

    # Returning to auto mode sees a clean signed-out state.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    clear_oidc_token_cache()
    assert await store.load() is None


@pytest.mark.asyncio
async def test_failed_linux_sign_out_advances_session_generation_and_raises_exact_storage_error(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When Linux auto-mode sign-out deletes the fallback file but keyring
    deletion fails, ``clear()``, ``clear_if_current()``, and ``take_all()`` all
    advance ``oidc_session_generation()`` / ``oidc_slot_generation()`` (so
    in-process providers stop serving the half-signed-out session), and
    ``clear()`` / ``clear_if_current()`` raise exact ``OidcStorageError``
    rather than leaking internal marker subclasses.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-signout-gen-and-type"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    def _broken_write(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    def _broken_delete(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(keyring, "set_password", _broken_write)
    monkeypatch.setattr(keyring, "delete_password", _broken_delete)
    store = OidcCredentialStore()

    # 1. clear(): exact OidcStorageError + generation advances + fallback removed.
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.is_file()
    before_slot_gen = oidc_slot_generation()
    before_session_gen = oidc_session_generation()
    with pytest.raises(OidcStorageError) as clear_exc:
        await store.clear()
    assert type(clear_exc.value) is OidcStorageError
    assert oidc_session_generation() > before_session_gen
    assert oidc_slot_generation() > before_slot_gen
    assert not OIDC_TOKENS_FILE.path.exists()
    assert store.peek_cached() is None

    # 2. clear_if_current(): when both keyring and fallback hold the matching
    #    session and keyring deletion fails, exact OidcStorageError is raised,
    #    the fallback entry is removed, and generations advance.
    await store.save(tokens)
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()
    loaded, slot_gen, session_gen = await store.load_with_generations()
    assert loaded == tokens
    with pytest.raises(OidcStorageError) as clear_if_current_exc:
        await store.clear_if_current(
            expected=tokens,
            expected_generation=slot_gen,  # gitleaks:allow
        )
    assert type(clear_if_current_exc.value) is OidcStorageError
    assert oidc_session_generation() > session_gen
    assert oidc_slot_generation() > slot_gen
    assert not OIDC_TOKENS_FILE.path.exists()
    assert store.peek_cached() is None
    fake_keyring.values.clear()

    # 3. take_all(): OidcSignOutIncompleteError(taken) + generation advances.
    await store.save(tokens)
    before_take_slot_gen = oidc_slot_generation()
    before_take_session_gen = oidc_session_generation()
    with pytest.raises(OidcSignOutIncompleteError) as take_exc:
        await store.take_all()
    assert take_exc.value.taken == [tokens]
    assert oidc_session_generation() > before_take_session_gen
    assert oidc_slot_generation() > before_take_slot_gen
    assert not OIDC_TOKENS_FILE.path.exists()
    assert store.peek_cached() is None


@pytest.mark.asyncio
async def test_linux_sign_out_fallback_delete_failure_preserves_revocation_and_bumps_generation(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When Linux auto-mode sign-out deletes the keyring entry and then fails
    to delete the fallback file, ``take_all()`` must still raise
    ``OidcSignOutIncompleteError(taken)`` (so refresh tokens are revoked) and
    advance session generation, and ``clear()`` must raise exact
    ``OidcStorageError`` and advance session generation.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-fallback-del-fail"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    store = OidcCredentialStore()
    await store.save(tokens)
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    def _failing_delete(_key: str) -> None:
        raise TokenStoreError("read-only fallback file")

    # Simulate a leftover fallback file whose deletion fails after keyring delete succeeds.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _oidc_credentials._LINUX_FALLBACK_ENTRY, tokens.model_dump_json()
    )
    monkeypatch.setattr(
        _oidc_credentials._OIDC_LOCAL_STORE.file, "delete", _failing_delete
    )

    before_session_gen = oidc_session_generation()
    before_slot_gen = oidc_slot_generation()
    with pytest.raises(OidcSignOutIncompleteError) as take_exc:
        await store.take_all()
    assert take_exc.value.taken == [tokens]
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert oidc_session_generation() > before_session_gen
    assert oidc_slot_generation() > before_slot_gen

    # clear() also bumps session generation and raises exact OidcStorageError.
    before_clear_session_gen = oidc_session_generation()
    with pytest.raises(OidcStorageError) as clear_exc:
        await store.clear()
    assert type(clear_exc.value) is OidcStorageError
    assert oidc_session_generation() > before_clear_session_gen


@pytest.mark.asyncio
async def test_linux_auto_file_mode_reads_fallback_entry_while_explicit_file_stays_isolated(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A session saved under ``cli-oidc:v1:tokens:fallback`` during a Linux
    auto-mode Secret Service failure must still load when auto mode later
    resolves to the file store (``has_keyring_backend() == False``), while
    explicit ``VIBE_TOKEN_STORE=file`` stays isolated and does not read cached
    or on-disk fallback entries.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-auto-file-fallback"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    def _broken_set(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(keyring, "set_password", _broken_set)
    store = OidcCredentialStore()
    await store.save(tokens)
    assert (
        _oidc_credentials._OIDC_LOCAL_STORE.file.get(
            _oidc_credentials._LINUX_FALLBACK_ENTRY
        )
        is not None
    )

    # Later restart / headless session: still auto mode, but no keyring backend.
    clear_oidc_token_cache()
    monkeypatch.setattr(_oidc_credentials, "has_keyring_backend", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)
    assert await store.load() == tokens

    # Switching to explicit VIBE_TOKEN_STORE=file in the same process must not
    # serve the cached auto-mode fallback entry or read cli-oidc:v1:tokens:fallback.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    assert store.peek_cached() is None
    assert await store.load() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_mode", ["file", "memory"])
async def test_forced_mode_sign_out_with_empty_taken_still_clears_auth_mechanism(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forced_mode: str,
) -> None:
    """When ``take_all()`` in forced ``file``/``memory`` mode has ``taken == []``
    and the OS keyring stays broken, ``take_all()`` raises
    ``OidcSignOutIncompleteError([])`` so ``OidcService.clear_session()`` still
    clears ``auth_mechanism.json`` instead of leaving it stuck on ``oidc``.
    """
    from vibe.core.paths import AUTH_MECHANISM_FILE
    from vibe.setup.auth._auth_mechanism import (
        clear_auth_mechanism_cache,
        read_persisted_auth_mechanism,
        write_persisted_auth_mechanism,
    )

    monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"empty-taken-mech-{forced_mode}"))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    clear_auth_mechanism_cache()
    write_persisted_auth_mechanism(AuthMechanism.OIDC)
    assert read_persisted_auth_mechanism() is AuthMechanism.OIDC

    def _broken_keyring(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setattr(keyring, "get_password", _broken_keyring)
    monkeypatch.setattr(keyring, "delete_password", _broken_keyring)

    client = OidcClient(
        OidcConfig(
            tokens.issuer,
            tokens.client_id,
            tokens.audience,
            "http://127.0.0.1:8766/callback",
        )
    )
    service = OidcService(client, OidcCredentialStore())

    with pytest.raises(OidcSignOutIncompleteError) as exc_info:
        await service.clear_session()

    assert exc_info.value.taken == []
    assert f"{SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1" in str(exc_info.value)
    assert not AUTH_MECHANISM_FILE.path.exists()
    assert read_persisted_auth_mechanism() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("store_mode", ["file", "memory", "linux_auto"])
async def test_skip_keyring_sign_out_override_escapes_permanently_broken_keyring(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    store_mode: str,
) -> None:
    """``VIBE_SKIP_KEYRING_SIGN_OUT=1`` downgrades failed keyring steps to
    warnings when the OS keyring stays broken, while still clearing and
    returning local tokens for revocation and leaving normal read/save behavior
    unchanged.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"skip-kr-so-{store_mode}"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")

    def _broken_keyring(*_args: object) -> None:
        raise KeyringError("Secret Service permanently broken")

    store = OidcCredentialStore()
    if store_mode == "linux_auto":
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        monkeypatch.setattr(keyring, "set_password", _broken_keyring)
        await store.save(tokens)
    else:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, store_mode)
        await store.save(tokens)

    monkeypatch.setattr(keyring, "get_password", _broken_keyring)
    monkeypatch.setattr(keyring, "set_password", _broken_keyring)
    monkeypatch.setattr(keyring, "delete_password", _broken_keyring)

    # With VIBE_SKIP_KEYRING_SIGN_OUT=1, sign-out still tries the keyring,
    # downgrades the failure to a warning, and clears/returns the local session.
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    with caplog.at_level(logging.WARNING):
        taken = await store.take_all()
    assert taken == [tokens]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert store.peek_cached() is None
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        for record in caplog.records
    )

    # A second sign-out attempt also succeeds cleanly with [].
    assert await store.take_all() == []

    # Normal strict-keyring read/save is NOT disabled by VIBE_SKIP_KEYRING_SIGN_OUT.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError):
        await store.load()
    with pytest.raises(OidcStorageError):
        await store.save(tokens)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform_kind", "token_store_mode"),
    [("linux", None), ("linux", "keyring"), ("darwin", None), ("linux", "file")],
)
async def test_skip_keyring_sign_out_still_clears_working_keyring(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform_kind: str,
    token_store_mode: str | None,
) -> None:
    """``VIBE_SKIP_KEYRING_SIGN_OUT=1`` is skip-on-failure only: when the OS
    keyring works, sign-out must still read, return (for revocation), and delete
    the keyring session so ``reload()`` returns ``None``.
    """
    monkeypatch.setenv(
        "VIBE_HOME",
        str(tmp_path / f"skip-kr-working-{platform_kind}-{token_store_mode}"),
    )
    monkeypatch.setattr(_oidc_credentials.sys, "platform", platform_kind)
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    if platform_kind == "darwin":
        monkeypatch.setattr(
            "vibe.utils.keyring._should_use_macos_security", lambda: False
        )

    store = OidcCredentialStore()
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    await store.save(tokens)
    assert fake_keyring.values

    if token_store_mode is not None:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, token_store_mode)
    clear_oidc_token_cache()

    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    taken = await store.take_all()
    assert taken == [tokens]
    assert fake_keyring.values == {}
    assert await store.reload() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform_kind", "expected_remedy", "expected_manual_delete"),
    [
        (
            "darwin",
            "unlock it in keychain access or run 'security unlock-keychain' and retry",
            "Keychain Access (ai.mistral.vibe.oidc)",
        ),
        (
            "windows",
            "unlock or check windows credential manager, then sign out again",
            "Credential Manager (ai.mistral.vibe.oidc)",
        ),
        (
            "linux",
            "fix or restart your secret service (or log out and back in), then sign out again",
            "Seahorse or `secret-tool clear service ai.mistral.vibe.oidc`",
        ),
    ],
)
async def test_non_linux_sign_out_errors_include_platform_remedy_and_override(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    platform_kind: str,
    expected_remedy: str,
    expected_manual_delete: str,
) -> None:
    """macOS, Windows, and Linux sign-out keyring errors must include an
    actionable platform remedy, document ``VIBE_SKIP_KEYRING_SIGN_OUT=1``,
    warn that the keyring copy is not removed or revoked and will sign the
    user back in once the keyring works again, and name the OS manual deletion
    path.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"non-linux-so-{platform_kind}"))
    if platform_kind == "darwin":
        monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
        monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
        monkeypatch.setattr(
            "vibe.utils.keyring._should_use_macos_security", lambda: False
        )
    elif platform_kind == "linux":
        monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
        monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    else:
        _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)

    def _broken_keyring(*_args: object) -> None:
        raise KeyringError("OS keyring unavailable")

    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    store = OidcCredentialStore()
    await store.save(tokens)

    monkeypatch.setattr(keyring, "get_password", _broken_keyring)
    monkeypatch.setattr(keyring, "delete_password", _broken_keyring)

    with pytest.raises(OidcSignOutIncompleteError) as exc_info:
        await store.take_all()

    msg = str(exc_info.value)
    assert exc_info.value.taken == [tokens]
    assert expected_remedy in msg.lower()
    assert f"run once with {SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1" in msg
    assert "will not be removed or revoked" in msg
    assert "will sign you back in once the keyring works again" in msg
    assert expected_manual_delete in msg
    assert TOKEN_STORE_ENV_VAR not in msg

    # And VIBE_SKIP_KEYRING_SIGN_OUT=1 logs the same survival + OS removal
    # warning while letting local sign-out succeed cleanly.
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        assert await store.take_all() == []
    warnings = [record.getMessage() for record in caplog.records]
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in warning
        and "was not removed or revoked" in warning
        and "will sign you back in once the keyring works again" in warning
        and expected_manual_delete in warning
        for warning in warnings
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("forced_mode", ["file", "memory"])
@pytest.mark.parametrize("legacy_slot_broken", [True, False])
async def test_windows_sign_out_with_sealed_unread_and_no_taken_tokens_raises_incomplete_error(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    forced_mode: str,
    legacy_slot_broken: bool,
) -> None:
    """When Windows sign-out in forced ``file``/``memory`` mode finds an unread
    sealed leftover (``sealed_unread=True``) and no active tokens
    (``taken == []``), ``take_all()`` must raise
    ``OidcSignOutIncompleteError([])`` and preserve the sealed file for retry
    whether or not the legacy keyring slot also raises.
    """
    monkeypatch.setenv(
        "VIBE_HOME",
        str(tmp_path / f"win-sealed-unread-empty-{forced_mode}-{legacy_slot_broken}"),
    )
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    sealed = tokens.model_copy(update={"session_id": "sealed-only"})
    store = OidcCredentialStore()
    await store.save(sealed)
    assert OIDC_SEALED_TOKENS_FILE.path.is_file()

    # Switch to forced file/memory mode with NO active local session (taken == []).
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
    clear_oidc_token_cache()

    def _selective_get(service: str, username: str) -> str | None:
        if legacy_slot_broken or username == _KEY_ENTRY:
            raise KeyringError("Credential Manager is unavailable")
        return fake_keyring.get_password(service, username)

    def _selective_delete(service: str, username: str) -> None:
        if legacy_slot_broken or username == _KEY_ENTRY:
            raise KeyringError("Credential Manager is unavailable")
        fake_keyring.delete_password(service, username)

    with monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _selective_get)
        broken.setattr(keyring, "delete_password", _selective_delete)
        with pytest.raises(OidcSignOutIncompleteError) as raised:
            await store.take_all()

    assert raised.value.taken == []
    assert f"{SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1" in str(raised.value)
    assert OIDC_SEALED_TOKENS_FILE.path.exists()

    # Once Credential Manager recovers, retrying sign-out takes and deletes the sealed bundle.
    clear_oidc_token_cache()
    assert await store.take_all() == [sealed]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_windows_skip_keyring_sign_out_uses_working_keyring_and_downgrades_failures(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """On Windows with ``VIBE_SKIP_KEYRING_SIGN_OUT=1``:
    - When Credential Manager works (even uncached), sign-out still unseals and
      returns the sealed bundle and clears any legacy keyring bundle.
    - When Credential Manager fails and the key is cached, sign-out still
      decrypts and returns the sealed bundle and removes the local file.
    - When Credential Manager fails and no key is cached, sign-out logs a
      warning, removes the local sealed file, and returns ``[]``.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "win-skip-sealed"))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    store = OidcCredentialStore()
    await store.save(tokens)
    assert OIDC_SEALED_TOKENS_FILE.path.is_file()

    # 1. Working Credential Manager, fresh uncached process: still unseals & revokes!
    clear_oidc_token_cache()
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    taken_working = await store.take_all()
    assert taken_working == [tokens]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert await store.reload() is None

    def _broken_keyring(*_args: object) -> None:
        raise KeyringError("Credential Manager unavailable")

    # 2. Broken Credential Manager + cached key: still unseals & revokes!
    await store.save(tokens)
    assert OIDC_SEALED_TOKENS_FILE.path.is_file()
    with monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _broken_keyring)
        broken.setattr(keyring, "delete_password", _broken_keyring)
        taken_cached = await store.take_all()

    assert taken_cached == [tokens]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()

    # 3. Broken Credential Manager + uncached key: downgrades failure to warning.
    await store.save(tokens)
    assert OIDC_SEALED_TOKENS_FILE.path.is_file()
    clear_oidc_token_cache()
    caplog.clear()
    with caplog.at_level(logging.WARNING), monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _broken_keyring)
        broken.setattr(keyring, "delete_password", _broken_keyring)
        taken_uncached = await store.take_all()

    assert taken_uncached == []
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_clear_if_current_is_not_bypassed_by_skip_keyring_sign_out(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """``VIBE_SKIP_KEYRING_SIGN_OUT=1`` scopes only to sign-out (``take_all``),
    never to ``clear_if_current()`` used to drop rejected tokens during refresh.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "clear-if-current-no-skip"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    store = OidcCredentialStore()
    await store.save(tokens)
    assert fake_keyring.values

    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    cleared = await store.clear_if_current(expected=tokens)
    assert cleared is True
    assert fake_keyring.values == {}


def test_has_any_stored_session_skip_keyring_sign_out_is_skip_on_failure(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """``has_any_stored_session()`` (used by sign-out paths such as ACP logout
    and ``setup/oidc-clear``) obeys skip-on-failure for
    ``VIBE_SKIP_KEYRING_SIGN_OUT=1``:
    - With a working keyring, it still detects stored keyring sessions.
    - With a broken keyring and no local files (keyring or file mode), it logs
      a warning and returns ``False``.
    - With a broken keyring and an unread Windows sealed file, it logs a
      warning and returns ``True`` so sign-out still removes the sealed file.
    - With a broken keyring and a corrupt local fallback file, it still raises
      ``OidcStorageError`` (file-store errors remain fail-closed).
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "has-any-skip-kr"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

    store = OidcCredentialStore()

    # 1. Working keyring still detects stored session.
    store._save_locked(tokens)
    clear_oidc_token_cache()
    assert store.has_any_stored_session() is True

    def _broken_keyring(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    # 2. Broken keyring + no local files in keyring mode -> warns & False.
    clear_oidc_token_cache()
    caplog.clear()
    with caplog.at_level(logging.WARNING), monkeypatch.context() as broken:
        broken.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        broken.setattr(keyring, "get_password", _broken_keyring)
        assert store.has_any_stored_session() is False
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        for record in caplog.records
    )

    # 3. Broken keyring + no local files in forced file mode -> warns & False.
    clear_oidc_token_cache()
    caplog.clear()
    with caplog.at_level(logging.WARNING), monkeypatch.context() as broken:
        broken.setenv(TOKEN_STORE_ENV_VAR, "file")
        broken.setattr(keyring, "get_password", _broken_keyring)
        assert store.has_any_stored_session() is False
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        for record in caplog.records
    )

    # 4. Broken keyring + corrupt Linux fallback file -> still fails closed!
    clear_oidc_token_cache()
    OIDC_TOKENS_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    OIDC_TOKENS_FILE.path.write_text("{corrupt", encoding="utf-8")
    with monkeypatch.context() as broken:
        broken.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        broken.setattr(keyring, "get_password", _broken_keyring)
        with pytest.raises(OidcStorageError, match="invalid"):
            store.has_any_stored_session()
    OIDC_TOKENS_FILE.path.unlink()

    # 5. Windows sealed file unread because Credential Manager broke -> warns & True.
    with monkeypatch.context() as win:
        win.setenv("VIBE_HOME", str(tmp_path / "has-any-win-sealed"))
        _cap_secrets_like_windows_credential_manager(win, fake_keyring)
        store._save_locked(tokens)
        assert OIDC_SEALED_TOKENS_FILE.path.is_file()
        clear_oidc_token_cache()
        caplog.clear()
        win.setattr(keyring, "get_password", _broken_keyring)
        with caplog.at_level(logging.WARNING):
            assert store.has_any_stored_session() is True
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        and "was not removed or revoked" in record.getMessage()
        and "will sign you back in once the keyring works again" in record.getMessage()
        and "Credential Manager (ai.mistral.vibe.oidc)" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_skip_keyring_sign_out_in_keyring_mode_warns_copy_survives_recovery(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """With ``VIBE_TOKEN_STORE=keyring``, a broken keyring, and
    ``VIBE_SKIP_KEYRING_SIGN_OUT=1``:
    - ``has_any_stored_session()`` returns ``False`` and ``take_all()`` returns
      ``[]`` while logging that the keyring copy was not removed or revoked and
      will sign the user back in once the keyring works again (plus the Linux
      Seahorse / ``secret-tool`` removal instruction).
    - Once the keyring recovers, ``reload()`` returns the surviving session.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "keyring-mode-survives"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")

    store = OidcCredentialStore()
    await store.save(tokens)
    clear_oidc_token_cache()

    def _broken_keyring(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    with monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _broken_keyring)
        broken.setattr(keyring, "delete_password", _broken_keyring)

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert store.has_any_stored_session() is False
        assert any(
            "was not removed or revoked" in record.getMessage()
            and "will sign you back in once the keyring works again"
            in record.getMessage()
            and "Seahorse or `secret-tool clear service ai.mistral.vibe.oidc`"
            in record.getMessage()
            for record in caplog.records
        )

        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert await store.take_all() == []
        assert any(
            "was not removed or revoked" in record.getMessage()
            and "will sign you back in once the keyring works again"
            in record.getMessage()
            and "Seahorse or `secret-tool clear service ai.mistral.vibe.oidc`"
            in record.getMessage()
            for record in caplog.records
        )

    # Once the keyring works again, the untouched keyring copy is still there.
    clear_oidc_token_cache()
    assert await store.reload() == tokens


@pytest.mark.asyncio
async def test_skip_keyring_sign_out_preserves_windows_pending_marker_and_overflow_fail_closed(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """With ``VIBE_SKIP_KEYRING_SIGN_OUT=1`` on Windows:
    - A failed legacy Credential Manager read still writes the
      ``%LOCALAPPDATA%/MistralVibe/oidc_tokens.sign_out_pending`` marker so
      recovering Credential Manager does not resurrect the unrevoked legacy
      session via auto-migration, while allowing local sign-out to complete
      without raising ``OidcSignOutIncompleteError``.
    - A local 3.2.3 overflow file read error still fails closed with
      ``OidcSignOutIncompleteError`` because ``VIBE_SKIP_KEYRING_SIGN_OUT=1``
      only downgrades keyring errors, never local file-store errors.
    """
    local_app_data = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "win-skip-marker"))
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

    sealed_tokens = tokens.model_copy(update={"session_id": "sealed-current"})
    legacy_tokens = tokens.model_copy(
        update={
            "session_id": "legacy-cm",
            "refresh_token": SecretStr("legacy-cm-refresh"),
        }
    )

    store = OidcCredentialStore()
    await store.save(sealed_tokens)
    fake_keyring.set_password(_SERVICE, _ENTRY, legacy_tokens.model_dump_json())

    def _broken_legacy_slot(service: str, username: str) -> str | None:
        if (service, username) == (_SERVICE, _ENTRY):
            raise KeyringError("Credential Manager legacy slot unavailable")
        return fake_keyring.get_password(service, username)

    caplog.clear()
    with caplog.at_level(logging.WARNING), monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _broken_legacy_slot)
        taken = await store.take_all()

    assert taken == [sealed_tokens]
    assert not OIDC_SEALED_TOKENS_FILE.path.exists()
    marker = local_app_data / "MistralVibe" / "oidc_tokens.sign_out_pending"
    assert marker.is_file()
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        and "was not removed or revoked" in record.getMessage()
        and "Credential Manager (ai.mistral.vibe.oidc)" in record.getMessage()
        for record in caplog.records
    )

    # Once Credential Manager works again, the pending marker blocks
    # auto-migration of the unrevoked legacy session.
    clear_oidc_token_cache()
    assert await store.load() is None

    # Local 3.2.3 overflow file errors remain fail-closed even with the flag set.
    await store.save(sealed_tokens)
    fake_keyring.delete_password(_SERVICE, _ENTRY)
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _oidc_credentials._OVERFLOW_ENTRY, legacy_tokens.model_dump_json()
    )

    def _failing_overflow_read() -> str | None:
        raise OidcStorageError("transient overflow read error")

    with monkeypatch.context() as broken_file:
        broken_file.setattr(store, "_read_overflow_entry", _failing_overflow_read)
        with pytest.raises(OidcSignOutIncompleteError) as raised:
            await store.take_all()
    assert raised.value.taken == [sealed_tokens]
    assert OIDC_TOKENS_FILE.path.is_file()
    assert marker.is_file()


@pytest.mark.asyncio
async def test_skip_keyring_sign_out_downgrades_non_windows_keyring_unread_without_deleting_it(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    """In forced ``file`` mode on Linux with ``VIBE_SKIP_KEYRING_SIGN_OUT=1``,
    a transiently unreadable leftover keyring entry logs the survival/manual
    deletion warning, leaves the unread keyring entry untouched (never deleting
    it without revocation), clears the local file, and completes without raising
    ``OidcSignOutIncompleteError``.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-skip-unread"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")

    file_tokens = tokens.model_copy(update={"session_id": "file-session"})
    keyring_tokens = tokens.model_copy(
        update={
            "session_id": "keyring-leftover",
            "refresh_token": SecretStr("keyring-leftover-refresh"),
        }
    )

    store = OidcCredentialStore()
    await store.save(file_tokens)
    fake_keyring.set_password(_SERVICE, _ENTRY, keyring_tokens.model_dump_json())

    failed_once = False

    def _flaky_get(service: str, username: str) -> str | None:
        nonlocal failed_once
        if (service, username) == (_SERVICE, _ENTRY) and not failed_once:
            failed_once = True
            raise KeyringError("transient Secret Service read error")
        return fake_keyring.get_password(service, username)

    caplog.clear()
    with caplog.at_level(logging.WARNING), monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _flaky_get)
        taken = await store.take_all()

    assert taken == [file_tokens]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert any(
        SKIP_KEYRING_SIGN_OUT_ENV_VAR in record.getMessage()
        and "was not removed or revoked" in record.getMessage()
        and "Seahorse or `secret-tool clear service ai.mistral.vibe.oidc`"
        in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_linux_fallback_save_preserves_existing_file_mode_session_for_revocation(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Reproduces the Linux multi-entry file-store regression:
    1. Sign in with ``VIBE_TOKEN_STORE=file`` (writes ``cli-oidc:v1:tokens``).
    2. Unset ``VIBE_TOKEN_STORE`` and break Secret Service.
    3. Sign in again (writes ``cli-oidc:v1:tokens:fallback``).
    Both entries must coexist in ``oidc_tokens.json`` so the earlier file-mode
    refresh token is not silently lost without revocation, and ``take_all()``
    must return and delete both entries.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-multi-entry-fallback"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)

    file_session = tokens.model_copy(
        update={
            "session_id": "file-session-1",
            "refresh_token": SecretStr("file-session-refresh"),
        }
    )
    fallback_session = tokens.model_copy(
        update={
            "session_id": "fallback-session-2",
            "refresh_token": SecretStr("fallback-session-refresh"),
        }
    )

    store = OidcCredentialStore()

    # 1. Sign in with explicit VIBE_TOKEN_STORE=file.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    await store.save(file_session)

    # 2-3. Unset VIBE_TOKEN_STORE, break Secret Service, and sign in again.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    clear_oidc_token_cache()

    def _broken_secret_service(*_args: object) -> None:
        raise KeyringError("Secret Service unavailable")

    with monkeypatch.context() as broken:
        broken.setattr(keyring, "get_password", _broken_secret_service)
        broken.setattr(keyring, "set_password", _broken_secret_service)
        outcome = await store.save(fallback_session)
        assert outcome is not None
        assert outcome.token_store == "linux_file_fallback"

        payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
        assert set(payload["entries"].keys()) == {
            _ENTRY,
            _oidc_credentials._LINUX_FALLBACK_ENTRY,
        }
        assert (
            OidcTokens.model_validate_json(payload["entries"][_ENTRY]) == file_session
        )
        assert (
            OidcTokens.model_validate_json(
                payload["entries"][_oidc_credentials._LINUX_FALLBACK_ENTRY]
            )
            == fallback_session
        )

        # Auto mode loads the fallback session; explicit file mode loads the file session.
        clear_oidc_token_cache()
        assert await store.load() == fallback_session
        broken.setenv(TOKEN_STORE_ENV_VAR, "file")
        clear_oidc_token_cache()
        assert await store.load() == file_session
        broken.delenv(TOKEN_STORE_ENV_VAR, raising=False)

    # Keyring recovers: sign-out returns BOTH sessions for revocation and deletes the file.
    clear_oidc_token_cache()
    taken = await store.take_all()
    assert taken == [fallback_session, file_session]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert store.has_any_stored_session() is False


@pytest.mark.asyncio
async def test_windows_file_mode_sign_out_revokes_coexisting_overflow_and_keeps_unread_overflow(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """With multi-entry ``oidc_tokens.json`` on Windows, a ``VIBE_TOKEN_STORE=file``
    session and a 3.2.3 ``cli-oidc:v1:tokens:overflow`` bundle can coexist:
    - If reading overflow transiently fails, ``take_all()`` selectively deletes
      ``cli-oidc:v1:tokens`` while keeping ``cli-oidc:v1:tokens:overflow`` and
      raising ``OidcSignOutIncompleteError``; retry revokes and deletes overflow.
    - When both are readable, ``take_all()`` returns and deletes both.
    """
    vibe_home = tmp_path / "win-file-overflow-coexist"
    vibe_home.mkdir()
    monkeypatch.setenv("VIBE_HOME", str(vibe_home))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    _cap_secrets_like_windows_credential_manager(monkeypatch, fake_keyring)

    file_session = tokens.model_copy(
        update={"session_id": "file-s1", "refresh_token": SecretStr("rt-file-s1")}
    )
    overflow_session = tokens.model_copy(
        update={
            "subject": "overflow-user",
            "session_id": "overflow-s2",
            "refresh_token": SecretStr("rt-overflow-s2"),
        }
    )

    store = OidcCredentialStore()
    _write_released_overflow_file(overflow_session)
    await store.save(file_session)

    payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload["entries"].keys()) == {_ENTRY, f"{_ENTRY}:overflow"}

    overflow_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    real_get = overflow_store.get
    failed_once = False

    def _flaky_overflow_get(key: str, *, warn_fallback: bool = False) -> str | None:
        nonlocal failed_once
        if key == f"{_ENTRY}:overflow" and not failed_once:
            failed_once = True
            raise TokenStoreError("transient sharing violation")
        return real_get(key, warn_fallback=warn_fallback)

    with monkeypatch.context() as flaky:
        flaky.setattr(overflow_store, "get", _flaky_overflow_get)
        with pytest.raises(OidcSignOutIncompleteError) as raised:
            await store.take_all()

    assert raised.value.taken == [file_session]
    assert OIDC_TOKENS_FILE.path.is_file()
    remaining_payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(remaining_payload["entries"].keys()) == {f"{_ENTRY}:overflow"}
    marker = _oidc_credentials._sign_out_pending_path()
    assert marker.is_file()

    # Retry revokes overflow, unlinks oidc_tokens.json, and clears the marker.
    assert await store.take_all() == [overflow_session]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not marker.exists()

    # When both entries are readable, a single take_all() revokes and deletes both.
    _write_released_overflow_file(overflow_session)
    await store.save(file_session)
    assert await store.take_all() == [file_session, overflow_session]
    assert not OIDC_TOKENS_FILE.path.exists()
    assert not marker.exists()


@pytest.mark.asyncio
async def test_linux_auto_file_refresh_preserves_fallback_entry_marker(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Reproduces the Linux auto-mode fallback refresh regression:
    1. Broken Secret Service in Linux auto mode writes ``cli-oidc:v1:tokens:fallback``.
    2. Restart without a keyring backend so auto mode resolves to ``FILE``.
    3. ``load()`` returns the session, then ``save_if_current()`` (and
       ``save_tenant()``) updates it with rotated tokens.
    The file must stay under ``cli-oidc:v1:tokens:fallback`` (never migrating
    to plain ``cli-oidc:v1:tokens``), so explicit ``VIBE_TOKEN_STORE=file``
    still returns ``None`` and keyring-recovery cleanup still deletes it.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-auto-refresh-fallback"))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)

    initial = tokens.model_copy(
        update={
            "session_id": "fallback-refresh-s1",
            "access_token": SecretStr("initial-access"),
            "refresh_token": SecretStr("initial-refresh"),
        }
    )
    rotated = initial.model_copy(
        update={
            "access_token": SecretStr("rotated-access"),
            "refresh_token": SecretStr("rotated-refresh"),
            "expires_at": initial.expires_at + 3600,
        }
    )
    tenant = OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1")

    store = OidcCredentialStore()

    # 1. Broken Secret Service writes cli-oidc:v1:tokens:fallback.
    with monkeypatch.context() as broken:
        broken.setattr(
            keyring,
            "set_password",
            lambda *_args: (_ for _ in ()).throw(KeyringError("Secret Service broken")),
        )
        outcome = await store.save(initial)
        assert outcome is not None
        assert outcome.token_store == "linux_file_fallback"

    # 2. Restart without a keyring backend so auto mode resolves to FILE.
    clear_oidc_token_cache()
    with monkeypatch.context() as headless:
        headless.setattr(_oidc_credentials, "has_keyring_backend", lambda: False)
        headless.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)

        loaded, slot_gen = await store.load_with_generation()
        assert loaded == initial

        # 3. Rotate tokens via save_if_current().
        assert (
            await store.save_if_current(
                rotated, expected=initial, expected_generation=slot_gen
            )
            is True
        )
        payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
        assert set(payload["entries"].keys()) == {
            _oidc_credentials._LINUX_FALLBACK_ENTRY
        }
        assert (
            OidcTokens.model_validate_json(
                payload["entries"][_oidc_credentials._LINUX_FALLBACK_ENTRY]
            )
            == rotated
        )

        # save_tenant() also preserves the :fallback marker.
        assert store.save_tenant(rotated, tenant) is True
        rotated_with_tenant = rotated.model_copy(update={"tenant": tenant})
        payload_after_tenant = json.loads(
            OIDC_TOKENS_FILE.path.read_text(encoding="utf-8")
        )
        assert set(payload_after_tenant["entries"].keys()) == {
            _oidc_credentials._LINUX_FALLBACK_ENTRY
        }
        assert (
            OidcTokens.model_validate_json(
                payload_after_tenant["entries"][_oidc_credentials._LINUX_FALLBACK_ENTRY]
            )
            == rotated_with_tenant
        )

        # Explicit VIBE_TOKEN_STORE=file must still ignore :fallback.
        headless.setenv(TOKEN_STORE_ENV_VAR, "file")
        assert store.peek_cached() is None
        assert await store.load() is None
        headless.delenv(TOKEN_STORE_ENV_VAR, raising=False)

    # Keyring backend recovers: auto mode loads rotated_with_tenant from :fallback
    # and a subsequent keyring refresh deletes :fallback cleanly.
    clear_oidc_token_cache()
    recovered_loaded, recovered_gen = await store.load_with_generation()
    assert recovered_loaded == rotated_with_tenant
    recovered_rotated = rotated_with_tenant.model_copy(
        update={
            "access_token": SecretStr("recovered-access"),
            "refresh_token": SecretStr("recovered-refresh"),
            "expires_at": rotated_with_tenant.expires_at + 3600,
        }
    )
    assert (
        await store.save_if_current(
            recovered_rotated,
            expected=rotated_with_tenant,
            expected_generation=recovered_gen,
        )
        is True
    )
    assert not OIDC_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Also verify clear_if_current() in headless auto-mode FILE clears :fallback
    # without deleting a coexisting explicit file-mode entry.
    file_only = tokens.model_copy(
        update={
            "session_id": "explicit-file-other",
            "refresh_token": SecretStr("explicit-file-refresh"),
        }
    )
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _oidc_credentials._LINUX_FALLBACK_ENTRY, initial.model_dump_json()
    )
    clear_oidc_token_cache()
    with monkeypatch.context() as headless:
        headless.setattr(_oidc_credentials, "has_keyring_backend", lambda: False)
        headless.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)
        assert await store.clear_if_current(expected=initial) is True
        assert not OIDC_TOKENS_FILE.path.exists()

        # When both entries coexist and :fallback wins (equal or newer),
        # clear_if_current removes only :fallback and preserves _ENTRY.
        _oidc_credentials._OIDC_LOCAL_STORE.file.set(
            _ENTRY, file_only.model_dump_json()
        )
        _oidc_credentials._OIDC_LOCAL_STORE.file.set(
            _oidc_credentials._LINUX_FALLBACK_ENTRY, initial.model_dump_json()
        )
        clear_oidc_token_cache()
        assert await store.clear_if_current(expected=initial) is True
        remaining = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
        assert set(remaining["entries"].keys()) == {_ENTRY}

        # When a newer plain _ENTRY supersedes :fallback, clear_if_current
        # removes only _ENTRY and preserves :fallback.
        newer_plain = file_only.model_copy(
            update={"expires_at": initial.expires_at + 100.0}
        )
        _oidc_credentials._OIDC_LOCAL_STORE.file.set(
            _ENTRY, newer_plain.model_dump_json()
        )
        _oidc_credentials._OIDC_LOCAL_STORE.file.set(
            _oidc_credentials._LINUX_FALLBACK_ENTRY, initial.model_dump_json()
        )
        clear_oidc_token_cache()
        assert await store.clear_if_current(expected=newer_plain) is True
        remaining = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
        assert set(remaining["entries"].keys()) == {
            _oidc_credentials._LINUX_FALLBACK_ENTRY
        }


@pytest.mark.asyncio
async def test_linux_auto_file_mode_prefers_fallback_over_older_explicit_file_and_revokes_both(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """When explicit ``VIBE_TOKEN_STORE=file`` (session A) and Linux auto-mode
    Secret Service fallback (session B in ``:fallback``) coexist in
    ``oidc_tokens.json`` and the process restarts in headless auto mode
    (resolved to ``TokenStoreKind.FILE``):
    1. ``load()`` returns B (preferring ``:fallback`` over older/tied plain
       ``cli-oidc:v1:tokens``), never the stale session A.
    2. Explicit ``VIBE_TOKEN_STORE=file`` still reads A untouched.
    3. A refresh of B updates ``:fallback`` in place and keeps A as a leftover.
    4. A newer plain session C written later in headless auto mode wins over B.
    5. ``take_all()`` revokes BOTH sessions and deletes ``oidc_tokens.json``.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-coexist-home"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)

    session_a = tokens.model_copy(
        update={
            "subject": "user-a",
            "session_id": "file-session-a",
            "refresh_token": SecretStr("rt-session-a"),
            "expires_at": 1_900_000_000.0,
        }
    )
    session_b = tokens.model_copy(
        update={
            "subject": "user-b",
            "session_id": "fallback-session-b",
            "refresh_token": SecretStr("rt-session-b"),
            "expires_at": 1_900_003_600.0,
        }
    )

    store = OidcCredentialStore()

    # Step 1: Sign in with explicit VIBE_TOKEN_STORE=file (writes A to cli-oidc:v1:tokens).
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    await store.save(session_a)

    # Step 2-3: Unset VIBE_TOKEN_STORE, break Secret Service, sign in again -> B goes to :fallback.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    clear_oidc_token_cache()
    with monkeypatch.context() as broken:
        broken.setattr(
            keyring,
            "set_password",
            lambda *_args: (_ for _ in ()).throw(KeyringError("Secret Service broken")),
        )
        broken.setattr(
            keyring,
            "get_password",
            lambda *_args: (_ for _ in ()).throw(KeyringError("Secret Service broken")),
        )
        outcome = await store.save(session_b)
        assert outcome is not None
        assert outcome.token_store == "linux_file_fallback"

    payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload["entries"].keys()) == {_ENTRY, _FALLBACK_ENTRY}

    # Step 4: Restart with no keyring backend (SSH / headless) in auto mode.
    clear_oidc_token_cache()
    with monkeypatch.context() as headless:
        headless.setattr(_oidc_credentials, "has_keyring_backend", lambda: False)
        headless.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)
        assert await store.load() == session_b

        # Refreshing B keeps it in :fallback while leaving A untouched for sign-out.
        b_loaded, slot_gen = await store.load_with_generation()
        assert b_loaded == session_b
        session_b_refreshed = session_b.model_copy(
            update={
                "access_token": SecretStr("access-b-refreshed"),
                "refresh_token": SecretStr("rt-session-b-refreshed"),
                "expires_at": session_b.expires_at + 3600.0,
            }
        )
        assert await store.save_if_current(
            session_b_refreshed, expected=session_b, expected_generation=slot_gen
        )
        payload_after = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
        assert set(payload_after["entries"].keys()) == {_ENTRY, _FALLBACK_ENTRY}

        # Explicit VIBE_TOKEN_STORE=file still sees A untouched.
        headless.setenv(TOKEN_STORE_ENV_VAR, "file")
        clear_oidc_token_cache()
        assert await store.load() == session_a
        headless.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        clear_oidc_token_cache()
        assert await store.load() == session_b_refreshed

        # Sign-out revokes BOTH B (refreshed) and leftover A, removing the file.
        taken = await store.take_all()
        assert {
            t.refresh_token.get_secret_value() for t in taken if t.refresh_token
        } == {"rt-session-b-refreshed", "rt-session-a"}
        assert not OIDC_TOKENS_FILE.path.exists()

        # Equal-timestamp tie also prefers :fallback in headless auto mode.
        tied_b = session_b.model_copy(update={"expires_at": session_a.expires_at})
        _oidc_credentials._OIDC_LOCAL_STORE.file.set(
            _ENTRY, session_a.model_dump_json()
        )
        _oidc_credentials._OIDC_LOCAL_STORE.file.set(
            _FALLBACK_ENTRY, tied_b.model_dump_json()
        )
        clear_oidc_token_cache()
        assert await store.load() == tied_b

        # A strictly newer plain session C written later in headless auto mode wins over B.
        session_c = tokens.model_copy(
            update={
                "subject": "user-c",
                "session_id": "headless-session-c",
                "refresh_token": SecretStr("rt-session-c"),
                "expires_at": tied_b.expires_at + 7200.0,
            }
        )
        await store.save(session_c)
        clear_oidc_token_cache()
        assert await store.load() == session_c
        taken_c = await store.take_all()
        assert {
            t.refresh_token.get_secret_value() for t in taken_c if t.refresh_token
        } == {"rt-session-c", "rt-session-b"}
        assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_linux_auto_file_mode_tolerates_single_corrupt_coexisting_entry_and_revokes_valid(
    tokens: OidcTokens, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When both ``cli-oidc:v1:tokens`` and ``cli-oidc:v1:tokens:fallback``
    exist in Linux headless auto mode and one entry has invalid inner JSON:
    - ``load()`` ignores the corrupt entry and returns the valid session.
    - ``take_all()`` returns the valid session for revocation and clears the file.
    - When both entries are invalid, ``load()`` still fails closed.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "linux-corrupt-coexist"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials, "has_keyring_backend", lambda: False)
    monkeypatch.setattr("vibe.utils.token_store.has_keyring_backend", lambda: False)

    session_a = tokens.model_copy(
        update={
            "subject": "user-a",
            "session_id": "plain-session-a",
            "refresh_token": SecretStr("rt-plain-a"),
        }
    )
    session_b = tokens.model_copy(
        update={
            "subject": "user-b",
            "session_id": "fallback-session-b",
            "refresh_token": SecretStr("rt-fallback-b"),
        }
    )
    store = OidcCredentialStore()

    # Case 1: :fallback is corrupt inner JSON, plain _ENTRY is valid.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(_ENTRY, session_a.model_dump_json())
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(_FALLBACK_ENTRY, "{not-valid-tokens")
    clear_oidc_token_cache()
    assert await store.load() == session_a
    taken_a = await store.take_all()
    assert [t.refresh_token.get_secret_value() for t in taken_a if t.refresh_token] == [
        "rt-plain-a"
    ]
    assert not OIDC_TOKENS_FILE.path.exists()

    # Case 2: plain _ENTRY is corrupt inner JSON, :fallback is valid.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(_ENTRY, "{not-valid-tokens")
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, session_b.model_dump_json()
    )
    clear_oidc_token_cache()
    assert await store.load() == session_b
    taken_b = await store.take_all()
    assert [t.refresh_token.get_secret_value() for t in taken_b if t.refresh_token] == [
        "rt-fallback-b"
    ]
    assert not OIDC_TOKENS_FILE.path.exists()

    # Case 3: Both entries are corrupt -> load() fails closed.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(_ENTRY, "{bad-plain")
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(_FALLBACK_ENTRY, "{bad-fallback")
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError, match="invalid"):
        await store.load()


def test_windows_finish_sign_out_pending_honors_overflow_unread(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """On Windows, ``overflow_unread=True`` must keep the pending marker and
    report sign-out incomplete even if a post-clear overflow probe returns False.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "win-overflow-unread"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: True)

    store = OidcCredentialStore()
    monkeypatch.setattr(store, "_keyring_slot_may_hold_bundle", lambda _kind: False)
    monkeypatch.setattr(store, "_overflow_slot_may_hold_bundle", lambda: False)

    assert (
        store._finish_sign_out_pending(
            _oidc_credentials.TokenStoreKind.KEYRING, overflow_unread=True
        )
        is True
    )
    assert _oidc_credentials._sign_out_pending_path().is_file()


@pytest.mark.asyncio
async def test_multi_entry_oidc_file_store_recovers_corrupt_file_on_save_and_preserves_newer_version(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Dropping ``single_entry=True`` on ``_OIDC_LOCAL_STORE`` must not strand
    users with a corrupt ``oidc_tokens.json``:
    - ``load()`` still fails closed on corrupt JSON.
    - ``save()`` in file mode and in Linux Secret Service fallback resets a
      corrupt file atomically and stores the new session.
    - ``save()`` refuses to overwrite a newer-format (unsupported version) file.
    """
    monkeypatch.setenv("VIBE_HOME", str(tmp_path / "corrupt-save-recovery"))
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)

    store = OidcCredentialStore()

    # 1. File mode: load() fails closed on corrupt JSON, save() resets and recovers.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    OIDC_TOKENS_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    OIDC_TOKENS_FILE.path.write_text("{corrupt", encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(OIDC_TOKENS_FILE.path, 0o600)
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError, match="invalid"):
        await store.load()

    await store.save(tokens)
    clear_oidc_token_cache()
    assert await store.load() == tokens

    # 2. Linux auto-mode Secret Service fallback: save() resets corrupt file too.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    OIDC_TOKENS_FILE.path.write_text("{corrupt", encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(OIDC_TOKENS_FILE.path, 0o600)
    clear_oidc_token_cache()
    with monkeypatch.context() as broken:
        broken.setattr(
            keyring,
            "set_password",
            lambda *_args: (_ for _ in ()).throw(KeyringError("Secret Service broken")),
        )
        broken.setattr(
            keyring,
            "get_password",
            lambda *_args: (_ for _ in ()).throw(KeyringError("Secret Service broken")),
        )
        outcome = await store.save(tokens)
        assert outcome is not None
        assert outcome.token_store == "linux_file_fallback"
        clear_oidc_token_cache()
        assert await store.load() == tokens

    # 3. Newer format version must never be overwritten by save().
    future_payload = json.dumps({"version": 99, "entries": {_ENTRY: "future"}})
    OIDC_TOKENS_FILE.path.write_text(future_payload, encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(OIDC_TOKENS_FILE.path, 0o600)
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError, match="file store"):
        await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.read_text(encoding="utf-8") == future_payload


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ssh_var", "ssh_value"),
    [
        ("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22"),
        ("SSH_TTY", "/dev/ttys001"),
        ("SSH_CLIENT", "10.0.0.1 54321 22"),
    ],
)
async def test_macos_ssh_auto_falls_back_to_0600_file_store_for_full_lifecycle(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    ssh_var: str,
    ssh_value: str,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv(ssh_var, ssh_value)

    def _locked_set_password(service: str, username: str, password: str) -> None:
        raise KeyringError("User interaction is not allowed")

    monkeypatch.setattr(keyring, "set_password", _locked_set_password)

    store = OidcCredentialStore()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        outcome = await store.save(tokens)

    # Stored in 0600 oidc_tokens.json under the dedicated fallback key with warning & notice.
    assert outcome is not None
    assert outcome.token_store == "macos_ssh_file_fallback"
    assert outcome.fallback_reason == "keyring_error"
    notice = outcome.storage_notice
    assert notice is not None
    assert "macOS Keychain is not available over SSH" in notice
    assert "(0600)" in notice
    assert "VIBE_TOKEN_STORE=keyring" in notice
    assert OIDC_TOKENS_FILE.path.exists()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(OIDC_TOKENS_FILE.path).st_mode) == 0o600
    payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload["entries"]) == {_FALLBACK_ENTRY}
    warning_messages = [
        rec.getMessage()
        for rec in caplog.records
        if "macOS Keychain is unavailable over SSH" in rec.getMessage()
        and "mode 0600" in rec.getMessage()
    ]
    assert len(warning_messages) == 1

    # Subsequent fallback writes in the same process keep returning the notice
    # while emitting the process warning log only once.
    with caplog.at_level(logging.WARNING, logger="vibe"):
        caplog.clear()
        second_outcome = await store.save(tokens)
    assert second_outcome is not None
    assert second_outcome.storage_notice == notice
    assert not any(
        "macOS Keychain is unavailable over SSH" in rec.getMessage()
        for rec in caplog.records
    )

    # Subsequent cold load, reload, and has_any_stored_session succeed.
    clear_oidc_token_cache()
    assert await store.load() == tokens
    assert await store.reload() == tokens
    assert store.has_any_stored_session() is True

    # Tenant update persists cleanly in fallback store.
    tenant = OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1")
    assert store.save_tenant(tokens, tenant) is True
    clear_oidc_token_cache()
    loaded_with_tenant = await store.load()
    assert loaded_with_tenant is not None
    assert loaded_with_tenant.tenant == tenant

    # Conditional refresh (save_if_current) rotates tokens in fallback store.
    current, slot_gen = await store.load_with_generation()
    assert current is not None
    refreshed = current.model_copy(
        update={
            "access_token": SecretStr("refreshed-access"),
            "refresh_token": SecretStr("refreshed-rt"),
            "expires_at": current.expires_at + 3600,
        }
    )
    assert await store.save_if_current(
        refreshed, expected=current, expected_generation=slot_gen
    )
    clear_oidc_token_cache()
    assert await store.load() == refreshed

    # Sign-out (take_all) returns the refreshed bundle for revocation and deletes the file.
    taken = await store.take_all()
    assert taken == [refreshed]
    assert not OIDC_TOKENS_FILE.path.exists()
    clear_oidc_token_cache()
    assert await store.load() is None
    assert store.has_any_stored_session() is False


@pytest.mark.asyncio
async def test_macos_ssh_fallback_beats_stale_keychain_and_revokes_both_on_sign_out(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")

    # Seed an older bundle in Keychain (simulating a prior local GUI login).
    stale = tokens.model_copy(
        update={
            "refresh_token": SecretStr("stale-keychain-rt"),
            "expires_at": tokens.expires_at - 1000,
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = stale.model_dump_json()

    # Keychain write fails while locked over SSH; fallback write does NOT
    # attempt a redundant Keychain delete and relies on freshness checks.
    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "set_password", _locked_set)

    newer = tokens.model_copy(
        update={
            "refresh_token": SecretStr("fresh-ssh-rt"),
            "expires_at": tokens.expires_at + 1000,
        }
    )
    store = OidcCredentialStore()
    await store.save(newer)
    assert not any(op == "delete" for op, _, _ in fake_keyring.calls)
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Even when Keychain is readable while still holding the stale bundle,
    # load() returns the fresher SSH fallback bundle.
    clear_oidc_token_cache()
    assert await store.load() == newer

    # Sign-out revokes BOTH bundles and removes both stores.
    taken = await store.take_all()
    assert {t.refresh_token.get_secret_value() for t in taken if t.refresh_token} == {
        "fresh-ssh-rt",
        "stale-keychain-rt",
    }
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_macos_ssh_sign_out_deletes_and_returns_fallback_when_keychain_still_locked(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_TTY", "/dev/ttys002")

    def _locked_get(service: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keychain locked")

    def _locked_delete(service: str, username: str) -> None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked_get)
    monkeypatch.setattr(keyring, "set_password", _locked_set)
    monkeypatch.setattr(keyring, "delete_password", _locked_delete)

    store = OidcCredentialStore()
    await store.save(tokens)
    clear_oidc_token_cache()
    assert await store.load() == tokens

    # Sign-out removes the fallback file and hands back the token for revocation,
    # while still signaling that the locked Keychain could not be verified clear.
    with pytest.raises(OidcSignOutIncompleteError) as exc_info:
        await store.take_all()
    assert exc_info.value.taken == [tokens]
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_macos_local_gui_stays_strictly_fail_closed_on_keychain_errors(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    # Whitespace-only SSH variable must NOT trigger SSH fallback.
    monkeypatch.setenv("SSH_CONNECTION", "   ")

    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keychain locked")

    def _locked_get(service: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "set_password", _locked_set)

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError, match="Could not save OIDC credentials"):
        await store.save(tokens)
    assert not OIDC_TOKENS_FILE.path.exists()

    # Even if a fallback file already exists from an earlier SSH session, a local
    # GUI session must stay fail-closed on Keychain read errors and never read it,
    # yet local GUI sign-out must still detect and revoke that leftover fallback.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, tokens.model_dump_json()
    )
    monkeypatch.setattr(keyring, "get_password", _locked_get)
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError, match="Could not read OIDC credentials"):
        await store.load()

    # When Keychain is empty and readable locally, local sign-out revokes and
    # cleans up the leftover SSH fallback file.
    monkeypatch.setattr(keyring, "get_password", fake_keyring.get_password)
    clear_oidc_token_cache()
    assert await store.load() is None
    assert store.has_any_stored_session() is True
    taken = await store.take_all()
    assert taken == [tokens]
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_macos_ssh_explicit_keyring_store_stays_strictly_fail_closed(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")

    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keychain locked")

    def _locked_get(service: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "set_password", _locked_set)

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError, match="Could not save OIDC credentials"):
        await store.save(tokens)
    assert not OIDC_TOKENS_FILE.path.exists()

    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, tokens.model_dump_json()
    )
    monkeypatch.setattr(keyring, "get_password", _locked_get)
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError, match="Could not read OIDC credentials"):
        await store.load()


@pytest.mark.asyncio
async def test_macos_keyring_recovery_deletes_fallback_without_touching_explicit_file_entry(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")

    # Save via SSH fallback first.
    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "set_password", _locked_set)
    store = OidcCredentialStore()
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.exists()

    # Once Keychain works again, saving to Keychain removes the fallback file.
    monkeypatch.setattr(keyring, "set_password", fake_keyring.set_password)
    await store.save(tokens)
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert not OIDC_TOKENS_FILE.path.exists()

    # An explicit VIBE_TOKEN_STORE=file entry (_ENTRY) is never overwritten by
    # SSH fallback writes and never removed by Keychain recovery saves.
    explicit_file_tokens = tokens.model_copy(
        update={"refresh_token": SecretStr("explicit-file-rt")}
    )
    ssh_fallback_tokens = tokens.model_copy(
        update={"refresh_token": SecretStr("ssh-fallback-rt")}
    )
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _ENTRY, explicit_file_tokens.model_dump_json()
    )
    monkeypatch.setattr(keyring, "set_password", _locked_set)
    await store.save(ssh_fallback_tokens)
    payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload["entries"]) == {_ENTRY, _FALLBACK_ENTRY}

    # Explicit file-mode reads still see the explicit file session untouched.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    clear_oidc_token_cache()
    assert await store.load() == explicit_file_tokens

    # Keychain recovery over SSH removes ONLY _FALLBACK_ENTRY, keeping _ENTRY intact.
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(keyring, "set_password", fake_keyring.set_password)
    clear_oidc_token_cache()
    await store.save(tokens)
    assert OIDC_TOKENS_FILE.path.exists()
    payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload["entries"]) == {_ENTRY}

    # Sign-out revokes both Keychain and explicit file entries and removes the file.
    assert tokens.refresh_token is not None
    taken = await store.take_all()
    assert {t.refresh_token.get_secret_value() for t in taken if t.refresh_token} == {
        tokens.refresh_token.get_secret_value(),
        "explicit-file-rt",
    }
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_macos_local_gui_keychain_save_preserves_ssh_fallback_and_beats_equal_timestamps(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)

    tenant_a = OidcTenant(selection="", organization_id="org-a", workspace_id="ws-a")
    tenant_b = OidcTenant(selection="", organization_id="org-b", workspace_id="ws-b")
    ssh_fallback = tokens.model_copy(
        update={"refresh_token": SecretStr("ssh-fallback-rt"), "tenant": tenant_a}
    )
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, ssh_fallback.model_dump_json()
    )

    # Local GUI Keychain save (no SSH vars) must NOT erase the SSH fallback file.
    local_gui_tokens = tokens.model_copy(
        update={"refresh_token": SecretStr("local-gui-rt"), "tenant": tenant_b}
    )
    store = OidcCredentialStore()
    await store.save(local_gui_tokens)
    assert OIDC_TOKENS_FILE.path.exists()
    payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload["entries"]) == {_FALLBACK_ENTRY}

    # On equal timestamps (same id_token/expires_at) with a different tenant in
    # Keychain, primary Keychain wins over fallback rather than letting stale
    # fallback shadow a Keychain update.
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    clear_oidc_token_cache()
    assert await store.load() == local_gui_tokens

    # If Keychain has tenant=None and fallback has the same tokens with a
    # discovered tenant, fallback still supplies the tenant.
    fake_keyring.values[_SERVICE, _ENTRY] = ssh_fallback.model_copy(
        update={"tenant": None}
    ).model_dump_json()
    clear_oidc_token_cache()
    assert await store.load() == ssh_fallback


@pytest.mark.asyncio
async def test_macos_ssh_fallback_respects_shared_app_server_session_variables(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)

    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "set_password", _locked_set)

    ssh_client = SessionEnvironment.from_client({
        "SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"
    })
    local_gui_client = SessionEnvironment.from_client({})
    ssh_explicit_keyring_client = SessionEnvironment.from_client({
        "SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22",
        TOKEN_STORE_ENV_VAR: "keyring",
    })

    store = OidcCredentialStore()

    # When the shared app server itself was started over SSH (SSH_CONNECTION in
    # os.environ), a local GUI client attached to it prefers Keychain when
    # Keychain works, and falls back to the 0600 file when Keychain fails,
    # while explicit VIBE_TOKEN_STORE=keyring stays strictly fail-closed.
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    with using_session_environment(ssh_explicit_keyring_client):
        with pytest.raises(OidcStorageError, match="Could not save OIDC credentials"):
            await store.save(tokens)
        assert not OIDC_TOKENS_FILE.path.exists()

    with using_session_environment(local_gui_client):
        outcome = await store.save(tokens)
        assert outcome is not None
        assert outcome.storage_notice is not None
        assert await store.load() == tokens
    await store.take_all()
    assert not OIDC_TOKENS_FILE.path.exists()

    # When the server process has no SSH env (local-started shared server),
    # a local GUI client stays strictly fail-closed, an SSH client with
    # VIBE_TOKEN_STORE=keyring stays fail-closed, and an auto-mode SSH client
    # falls back cleanly without leaking cached fallback tokens to local GUI.
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    with using_session_environment(local_gui_client):
        with pytest.raises(OidcStorageError, match="Could not save OIDC credentials"):
            await store.save(tokens)
        assert not OIDC_TOKENS_FILE.path.exists()

    with using_session_environment(ssh_explicit_keyring_client):
        with pytest.raises(OidcStorageError, match="Could not save OIDC credentials"):
            await store.save(tokens)
        assert not OIDC_TOKENS_FILE.path.exists()

    with using_session_environment(ssh_client):
        await store.save(tokens)
        assert await store.load() == tokens

    # Local GUI client does not inherit the SSH client's cached fallback tokens.
    with using_session_environment(local_gui_client):
        assert store.peek_cached() is None
        assert await store.load() is None

    # Off-loop KeyringReads preserves the SSH client's SessionEnvironment on the worker thread.
    clear_oidc_token_cache()
    with process_keyring_reads().off_loop(on_read=lambda: None):
        with using_session_environment(ssh_client):
            with pytest.raises(OidcStorageError):
                store._load()
            assert await asyncio.to_thread(process_keyring_reads().wait_for_reads, 5.0)
            assert store._load() == tokens
        with using_session_environment(local_gui_client):
            assert store.peek_cached() is None


@pytest.mark.asyncio
async def test_non_macos_platforms_do_not_use_macos_ssh_fallback_with_ssh_env_vars(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")

    def _failing_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keyring unavailable")

    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringLocked("keyring locked")

    store = OidcCredentialStore()

    # Windows stays strictly fail-closed even with SSH_CONNECTION set.
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "win32")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "win32")
    monkeypatch.setattr(keyring, "set_password", _failing_set)
    with pytest.raises(OidcStorageError):
        await store.save(tokens)
    assert not OIDC_TOKENS_FILE.path.exists()

    # Linux uses its own file fallback (never macOS SSH fallback or Keychain
    # notice), including on KeyringLocked over SSH.
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setattr(keyring, "set_password", _locked_set)
    locked_outcome = await store.save(tokens)
    assert locked_outcome is not None
    assert locked_outcome.token_store == "linux_file_fallback"
    assert locked_outcome.fallback_reason == "keyring_error"
    assert locked_outcome.storage_notice is not None
    assert "Linux keyring is locked" in locked_outcome.storage_notice
    assert "macOS Keychain" not in locked_outcome.storage_notice

    monkeypatch.setattr(keyring, "set_password", _failing_set)
    outcome = await store.save(tokens)
    assert outcome is not None
    assert outcome.token_store == "linux_file_fallback"
    assert outcome.storage_notice is None


@pytest.mark.asyncio
async def test_macos_ssh_clear_if_current_clears_only_matching_session_and_tolerates_locked_keychain(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_TTY", "/dev/ttys003")

    gui_session = tokens.model_copy(
        update={
            "session_id": "gui-session",
            "refresh_token": SecretStr("gui-rt"),
            "expires_at": tokens.expires_at - 1000,
        }
    )
    ssh_session = tokens.model_copy(
        update={
            "session_id": "ssh-session",
            "refresh_token": SecretStr("ssh-rt"),
            "expires_at": tokens.expires_at + 1000,
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = gui_session.model_dump_json()
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, ssh_session.model_dump_json()
    )

    store = OidcCredentialStore()
    # Clearing the newer rejected SSH fallback session must NOT erase the
    # different Keychain session.
    clear_oidc_token_cache()
    assert await store.load() == ssh_session
    assert await store.clear_if_current(expected=ssh_session) is True
    assert not OIDC_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert await store.load() == gui_session

    # When Keychain is locked and only the SSH fallback session can be read,
    # clear_if_current removes the rejected fallback cleanly without raising.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, ssh_session.model_dump_json()
    )

    def _locked_get(service: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    def _locked_delete(service: str, username: str) -> None:
        raise KeyringError("keychain locked")

    monkeypatch.setattr(keyring, "get_password", _locked_get)
    monkeypatch.setattr(keyring, "delete_password", _locked_delete)
    clear_oidc_token_cache()
    assert await store.load() == ssh_session
    assert await store.clear_if_current(expected=ssh_session) is True
    assert not OIDC_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values


@pytest.mark.asyncio
async def test_macos_ssh_clear_if_current_fails_closed_when_slot_delete_or_fallback_read_fails(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_TTY", "/dev/ttys003")

    rejected = tokens.model_copy(
        update={
            "session_id": "rejected-session",
            "refresh_token": SecretStr("rejected-rt"),
        }
    )
    older_same_session = rejected.model_copy(
        update={
            "refresh_token": SecretStr("older-rejected-rt"),
            "expires_at": rejected.expires_at - 1000,
        }
    )
    store = OidcCredentialStore()

    # 1. Keychain holds `rejected`, Keychain delete fails -> must fail closed
    # rather than returning True while `rejected` survives in Keychain.
    fake_keyring.values[_SERVICE, _ENTRY] = rejected.model_dump_json()

    def _failing_delete(service: str, username: str) -> None:
        raise KeyringError("keychain locked during delete")

    monkeypatch.setattr(keyring, "delete_password", _failing_delete)
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError):
        await store.clear_if_current(expected=rejected)
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # 2. Keychain holds `rejected`, `:fallback` also holds a copy of the same
    # session, and reading `:fallback` fails transiently -> deletes Keychain
    # but still raises OidcStorageError so the unverified fallback cannot be
    # silently ignored.
    monkeypatch.setattr(keyring, "delete_password", fake_keyring.delete_password)
    fallback_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    fallback_store.set(_FALLBACK_ENTRY, older_same_session.model_dump_json())
    real_get = fallback_store.get

    def _failing_fallback_get(key: str, *, warn_fallback: bool = False) -> str | None:
        if key == _FALLBACK_ENTRY:
            raise TokenStoreError("transient fallback read error")
        return real_get(key, warn_fallback=warn_fallback)

    monkeypatch.setattr(fallback_store, "get", _failing_fallback_get)
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError):
        await store.clear_if_current(expected=rejected)
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert real_get(_FALLBACK_ENTRY) is not None

    # 3. Once both slots are readable and both hold copies of `rejected`'s
    # session, clear_if_current deletes BOTH slots and returns True.
    monkeypatch.setattr(fallback_store, "get", real_get)
    fake_keyring.values[_SERVICE, _ENTRY] = rejected.model_dump_json()
    clear_oidc_token_cache()
    assert await store.clear_if_current(expected=rejected) is True
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not OIDC_TOKENS_FILE.path.exists()

    # 4. When Keychain is locked and `:fallback` holds `rejected`, a failed
    # `:fallback` delete raises OidcStorageError instead of returning True.
    fallback_store.set(_FALLBACK_ENTRY, rejected.model_dump_json())

    def _locked_get(service: str, username: str) -> str | None:
        raise KeyringError("keychain locked")

    def _failing_fallback_delete(key: str) -> None:
        raise TokenStoreError("transient fallback delete error")

    monkeypatch.setattr(keyring, "get_password", _locked_get)
    monkeypatch.setattr(fallback_store, "delete", _failing_fallback_delete)
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError):
        await store.clear_if_current(expected=rejected)
    assert real_get(_FALLBACK_ENTRY) is not None


@pytest.mark.asyncio
async def test_clear_with_keep_overflow_deletes_other_file_entries_in_keyring_modes(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    file_store = _oidc_credentials._OIDC_LOCAL_STORE.file
    store = OidcCredentialStore()

    for platform, ssh_tty in (("linux", None), ("darwin", "/dev/ttys004")):
        monkeypatch.setattr(_oidc_credentials.sys, "platform", platform)
        if ssh_tty is None:
            monkeypatch.delenv("SSH_TTY", raising=False)
        else:
            monkeypatch.setenv("SSH_TTY", ssh_tty)
        fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()
        _write_released_overflow_file(tokens)
        file_store.set(_ENTRY, tokens.model_dump_json())
        file_store.set(_FALLBACK_ENTRY, tokens.model_dump_json())
        assert file_store.get(_ENTRY) is not None
        assert file_store.get(_FALLBACK_ENTRY) is not None
        assert file_store.get(f"{_ENTRY}:overflow") is not None

        store._clear(keep_overflow=True)

        assert (_SERVICE, _ENTRY) not in fake_keyring.values
        assert file_store.get(_ENTRY) is None
        assert file_store.get(_FALLBACK_ENTRY) is None
        assert file_store.get(f"{_ENTRY}:overflow") is not None
        file_store.delete(f"{_ENTRY}:overflow")


def _clear_ssh_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT"):
        monkeypatch.delenv(var, raising=False)


_MACOS_UNLOCK = (
    "unlock it in Keychain Access or run 'security unlock-keychain' and retry"
)


@pytest.mark.asyncio
async def test_macos_local_gui_save_and_read_errors_include_context_specific_guidance(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _clear_ssh_env(monkeypatch)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)

    def _fail_set(service: str, username: str, password: str) -> None:
        raise KeyringError(
            "raw-os-detail /Users/alice/Library/Keychains " + _SECRETS[0]
        )

    def _fail_get(service: str, username: str) -> str | None:
        raise KeyringError(
            "raw-os-detail /Users/alice/Library/Keychains " + _SECRETS[1]
        )

    monkeypatch.setattr(keyring, "set_password", _fail_set)
    monkeypatch.setattr(keyring, "get_password", _fail_get)

    store = OidcCredentialStore()

    with pytest.raises(OidcStorageError) as save_exc:
        await store.save(tokens)
    assert str(save_exc.value) == (
        "Could not save OIDC credentials to keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK} "
        "(in the CLI, you can also set VIBE_TOKEN_STORE=file to store tokens in a "
        "0600 file under $VIBE_HOME instead, or VIBE_TOKEN_STORE=memory for the "
        "current process)"
    )
    assert save_exc.value.__cause__ is None
    assert "raw-os-detail" not in str(save_exc.value)
    assert "/Users/alice" not in str(save_exc.value)
    for secret in _SECRETS:
        assert secret not in str(save_exc.value)

    with pytest.raises(OidcStorageError) as read_exc:
        await store.load()
    assert str(read_exc.value) == (
        "Could not read OIDC credentials from keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK} "
        "(or in the CLI, set VIBE_TOKEN_STORE=file to store tokens in a 0600 file "
        "under $VIBE_HOME and sign in again)"
    )
    assert "VIBE_TOKEN_STORE=memory" not in str(read_exc.value)
    assert read_exc.value.__cause__ is None
    assert "raw-os-detail" not in str(read_exc.value)
    assert "/Users/alice" not in str(read_exc.value)


@pytest.mark.asyncio
async def test_macos_ssh_read_without_fallback_file_includes_read_guidance(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _clear_ssh_env(monkeypatch)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    monkeypatch.setattr(
        keyring,
        "get_password",
        lambda _s, _u: (_ for _ in ()).throw(KeyringError("locked")),
    )

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError) as read_exc:
        await store.load()
    assert str(read_exc.value) == (
        "Could not read OIDC credentials from keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK} "
        "(or in the CLI, set VIBE_TOKEN_STORE=file to store tokens in a 0600 file "
        "under $VIBE_HOME and sign in again)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("over_ssh", [False, True], ids=["local-macos", "ssh-macos"])
async def test_macos_explicit_keyring_store_omits_file_override_suggestion(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    over_ssh: bool,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _clear_ssh_env(monkeypatch)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    if over_ssh:
        monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    monkeypatch.setattr(
        keyring,
        "set_password",
        lambda _s, _u, _p: (_ for _ in ()).throw(KeyringError("locked")),
    )
    monkeypatch.setattr(
        keyring,
        "get_password",
        lambda _s, _u: (_ for _ in ()).throw(KeyringError("locked")),
    )

    store = OidcCredentialStore()
    client_env = SessionEnvironment.from_client({TOKEN_STORE_ENV_VAR: "keyring"})
    with using_session_environment(client_env):
        with pytest.raises(OidcStorageError) as save_exc:
            await store.save(tokens)
        assert str(save_exc.value) == (
            "Could not save OIDC credentials to keyring: "
            "macOS Keychain is locked or unavailable "
            f"(common over SSH; VIBE_TOKEN_STORE=keyring); {_MACOS_UNLOCK}"
        )
        assert "VIBE_TOKEN_STORE=file" not in str(save_exc.value)
        assert "VIBE_TOKEN_STORE=memory" not in str(save_exc.value)
        assert not OIDC_TOKENS_FILE.path.exists()

        with pytest.raises(OidcStorageError) as read_exc:
            await store.load()
        assert str(read_exc.value) == (
            "Could not read OIDC credentials from keyring: "
            "macOS Keychain is locked or unavailable "
            f"(common over SSH; VIBE_TOKEN_STORE=keyring); {_MACOS_UNLOCK}"
        )
        assert "VIBE_TOKEN_STORE=file" not in str(read_exc.value)
        assert "VIBE_TOKEN_STORE=memory" not in str(read_exc.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("over_ssh", [False, True], ids=["local-macos", "ssh-macos"])
async def test_macos_sign_out_errors_never_suggest_file_token_store(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    over_ssh: bool,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _clear_ssh_env(monkeypatch)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    if over_ssh:
        monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")

    store = OidcCredentialStore()
    expected_sign_out_suffix = (
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK} "
        f"(or {_oidc_credentials._sign_out_override_hint()})"
    )

    # 1. Direct KeyringError on delete.
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda _s, _u: (_ for _ in ()).throw(KeyringError("locked")),
    )
    with pytest.raises(OidcStorageError) as del_exc:
        await store.clear()
    assert str(del_exc.value) == (
        f"Could not remove OIDC credentials from keyring: {expected_sign_out_suffix}"
    )
    assert "VIBE_TOKEN_STORE" not in str(del_exc.value)
    assert f"run once with {SKIP_KEYRING_SIGN_OUT_ENV_VAR}=1" in str(del_exc.value)

    # 2. PasswordDeleteError where verification read still sees the item.
    fake_keyring.values[_SERVICE, _ENTRY] = tokens.model_dump_json()
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda _s, _u: (_ for _ in ()).throw(PasswordDeleteError("denied")),
    )
    with pytest.raises(OidcStorageError) as remaining_exc:
        await store.clear()
    assert str(remaining_exc.value) == (
        f"Could not remove OIDC credentials from keyring: {expected_sign_out_suffix}"
    )
    assert "VIBE_TOKEN_STORE" not in str(remaining_exc.value)

    # 3. PasswordDeleteError where verification read also fails.
    monkeypatch.setattr(
        keyring,
        "get_password",
        lambda _s, _u: (_ for _ in ()).throw(KeyringError("locked")),
    )
    with pytest.raises(OidcStorageError) as verify_exc:
        await store.clear()
    assert str(verify_exc.value) == (
        "Could not verify removal of OIDC credentials from keyring: "
        f"{expected_sign_out_suffix}"
    )
    assert "VIBE_TOKEN_STORE" not in str(verify_exc.value)

    # 4. has_any_stored_session (sign-out probe) with locked active keyring.
    with pytest.raises(OidcStorageError) as probe_exc:
        store.has_any_stored_session()
    assert str(probe_exc.value) == (
        f"Could not read OIDC credentials from keyring: {expected_sign_out_suffix}"
    )
    assert "VIBE_TOKEN_STORE" not in str(probe_exc.value)

    # 5. has_any_stored_session with locked leftover keyring under file store.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    reset_token_store_state()
    with pytest.raises(OidcStorageError) as leftover_exc:
        store.has_any_stored_session()
    assert str(leftover_exc.value) == (
        "Could not read leftover OIDC credentials from keyring: "
        f"{expected_sign_out_suffix}"
    )
    assert "VIBE_TOKEN_STORE" not in str(leftover_exc.value)


@pytest.mark.asyncio
async def test_has_any_stored_session_preserves_keyring_reads_off_loop_and_failure_cache(
    fake_keyring: FakeKeyring, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    _clear_ssh_env(monkeypatch)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    clear_oidc_token_cache()

    read_threads: list[int] = []
    loop_thread = threading.get_ident()

    def _failing_get(service: str, username: str) -> str | None:
        read_threads.append(threading.get_ident())
        raise KeyringError("locked")

    monkeypatch.setattr(keyring, "get_password", _failing_get)
    store = OidcCredentialStore()

    with process_keyring_reads().off_loop(on_read=lambda: None):
        # On the app server's loop, has_any_stored_session() must never block
        # synchronously on /usr/bin/security: it raises OidcSessionUnreadError
        # and schedules the read on a worker thread.
        with pytest.raises(OidcSessionUnreadError):
            store.has_any_stored_session()
        assert await asyncio.to_thread(process_keyring_reads().wait_for_reads, 5.0)
        assert read_threads
        assert all(tid != loop_thread for tid in read_threads)

        # remember_failure populated the shared _failed_read cache so _load()
        # answers immediately with the read guidance without another read.
        prior_reads = len(read_threads)
        with pytest.raises(OidcStorageError) as cached_exc:
            store._load()
        assert len(read_threads) == prior_reads
        assert "and sign in again" in str(cached_exc.value)

    # Corrupt JSON in keyring must still raise the invalid-credentials error,
    # never rewritten as a keyring read error.
    monkeypatch.setattr(keyring, "get_password", lambda _s, _u: "{not-json")
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError, match="Stored OIDC credentials are invalid"):
        store.has_any_stored_session()


def test_macos_cached_read_failure_includes_read_guidance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_ssh_env(monkeypatch)
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "darwin")
    monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
    clear_oidc_token_cache()

    key = _oidc_credentials._cache_key(_oidc_credentials.TokenStoreKind.KEYRING)
    _oidc_credentials._remember_failed_read(key)
    answer, must_read = _oidc_credentials._cached_answer(key)

    assert must_read is False
    assert isinstance(answer, OidcStorageError)
    assert str(answer) == (
        "Could not read OIDC credentials from keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK} "
        "(or in the CLI, set VIBE_TOKEN_STORE=file to store tokens in a 0600 file "
        "under $VIBE_HOME and sign in again)"
    )

    with using_session_environment(
        SessionEnvironment.from_client({TOKEN_STORE_ENV_VAR: "keyring"})
    ):
        explicit_answer, explicit_must_read = _oidc_credentials._cached_answer(key)
    assert explicit_must_read is False
    assert isinstance(explicit_answer, OidcStorageError)
    assert str(explicit_answer) == (
        "Could not read OIDC credentials from keyring: "
        "macOS Keychain is locked or unavailable "
        f"(common over SSH; VIBE_TOKEN_STORE=keyring); {_MACOS_UNLOCK}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("platform_name", ["linux", "win32"])
async def test_non_macos_keyring_error_messages_remain_unchanged(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform_name: str,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    monkeypatch.setattr(_oidc_credentials.sys, "platform", platform_name)

    assert (
        _oidc_credentials._keyring_error_message(
            "Could not save OIDC credentials to keyring", context="save"
        )
        == "Could not save OIDC credentials to keyring"
    )
    assert (
        _oidc_credentials._keyring_error_message(
            "Could not read OIDC credentials from keyring", context="read"
        )
        == "Could not read OIDC credentials from keyring"
    )
    assert (
        _oidc_credentials._keyring_error_message(
            "Could not remove OIDC credentials from keyring", context="sign_out"
        )
        == "Could not remove OIDC credentials from keyring"
    )

    if platform_name == "linux":
        monkeypatch.setattr(_oidc_credentials, "is_windows", lambda: False)
        monkeypatch.setattr(
            keyring,
            "set_password",
            lambda _s, _u, _p: (_ for _ in ()).throw(KeyringError("locked")),
        )
        monkeypatch.setattr(
            keyring,
            "get_password",
            lambda _s, _u: (_ for _ in ()).throw(KeyringError("locked")),
        )
        monkeypatch.setattr(
            keyring,
            "delete_password",
            lambda _s, _u: (_ for _ in ()).throw(KeyringError("locked")),
        )
        store = OidcCredentialStore()

        # Linux auto mode without a fallback file raises Linux guidance on read,
        # clear, and sign-out probe (never macOS Keychain guidance), while
        # auto-mode save falls back to the 0600 file store and explicit
        # VIBE_TOKEN_STORE=keyring save fails with Linux keyring guidance.
        with pytest.raises(OidcStorageError) as read_exc:
            await store.load()
        assert "Keychain Access" not in str(read_exc.value)
        assert "security unlock-keychain" not in str(read_exc.value)
        assert "Could not read OIDC credentials from keyring" in str(read_exc.value)

        with pytest.raises(OidcStorageError) as clear_exc:
            await store.clear()
        assert "Keychain Access" not in str(clear_exc.value)
        assert "security unlock-keychain" not in str(clear_exc.value)
        assert "Could not remove OIDC credentials from keyring" in str(clear_exc.value)
        assert TOKEN_STORE_ENV_VAR not in str(clear_exc.value)

        with pytest.raises(OidcStorageError) as probe_exc:
            store.has_any_stored_session()
        assert "Keychain Access" not in str(probe_exc.value)
        assert "security unlock-keychain" not in str(probe_exc.value)
        assert "Could not read OIDC credentials from keyring" in str(probe_exc.value)
        assert TOKEN_STORE_ENV_VAR not in str(probe_exc.value)

        outcome = await store.save(tokens)
        assert outcome == OidcSaveOutcome(
            token_store="linux_file_fallback", fallback_reason="keyring_error"
        )

        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        reset_token_store_state()
        with pytest.raises(OidcStorageError) as explicit_save_exc:
            await store.save(tokens)
        assert "Keychain Access" not in str(explicit_save_exc.value)
        assert "security unlock-keychain" not in str(explicit_save_exc.value)
        assert "Could not save OIDC credentials to keyring" in str(
            explicit_save_exc.value
        )


def _clear_linux_display_and_ssh_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in (
        "DISPLAY",
        "WAYLAND_DISPLAY",
        "SSH_CONNECTION",
        "SSH_TTY",
        "SSH_CLIENT",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_vars",
    [
        {},
        {"DISPLAY": "   ", "WAYLAND_DISPLAY": "\t"},
        {"SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"},
        {"SSH_TTY": "/dev/pts/0"},
        {"SSH_CLIENT": "10.0.0.1 54321 22"},
        {"SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22", "DISPLAY": ":10"},
    ],
    ids=[
        "headless",
        "whitespace-display",
        "ssh-connection",
        "ssh-tty",
        "ssh-client",
        "ssh-with-forwarded-display",
    ],
)
@pytest.mark.parametrize("locked_source", ["keyring_locked", "secretstorage_locked"])
async def test_linux_headless_or_ssh_locked_keyring_auto_falls_back_for_full_lifecycle(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    env_vars: dict[str, str],
    locked_source: str,
) -> None:
    import types

    from vibe.setup.auth._cli_oidc_platform_credentials import (
        CliOidcPlatformCredentialProvider,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver

    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("VIBE_CLI_OIDC_ISSUER", tokens.issuer)
    monkeypatch.setenv("VIBE_CLI_OIDC_CLIENT_ID", tokens.client_id)
    monkeypatch.setenv("VIBE_CLI_OIDC_AUDIENCE", tokens.audience)
    _clear_linux_display_and_ssh_env(monkeypatch)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeLockedError(_FakeSecretStorageError):
        pass

    if locked_source == "secretstorage_locked":
        fake_ss = types.ModuleType("secretstorage.exceptions")
        fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
        fake_ss.LockedException = _FakeLockedError  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "secretstorage.exceptions", fake_ss)

    def _raise_locked(*_args: object) -> None:
        if locked_source == "secretstorage_locked":
            raise _FakeLockedError("Collection is locked")
        raise KeyringLocked("Failed to unlock the collection!")

    monkeypatch.setattr(keyring, "get_password", _raise_locked)
    monkeypatch.setattr(keyring, "set_password", _raise_locked)
    monkeypatch.setattr(keyring, "delete_password", _raise_locked)

    # Before sign-in (no fallback file yet), credential_presence reports None
    # rather than False because the locked keyring cannot be inspected.
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    assert provider.credential_presence() is None

    # Seed an explicit file-mode entry so we verify fallback writes preserve it.
    explicit_file_tokens = tokens.model_copy(
        update={"refresh_token": SecretStr("explicit-file-rt")}
    )
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _ENTRY, explicit_file_tokens.model_dump_json()
    )

    store = OidcCredentialStore()
    with caplog.at_level(logging.WARNING, logger="vibe"):
        outcome = await store.save(tokens)

    expected_reason: OidcFallbackReason = (
        "secret_service" if locked_source == "secretstorage_locked" else "keyring_error"
    )
    assert outcome is not None
    assert outcome.token_store == "linux_file_fallback"
    assert outcome.fallback_reason == expected_reason
    notice = outcome.storage_notice
    assert notice is not None
    assert "Linux keyring is locked in this headless/SSH session" in notice
    assert "(0600)" in notice
    assert f"{TOKEN_STORE_ENV_VAR}=keyring" in notice
    assert "macOS Keychain" not in notice
    assert OIDC_TOKENS_FILE.path.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(OIDC_TOKENS_FILE.path).st_mode) == 0o600
    payload = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload["entries"]) == {_ENTRY, _FALLBACK_ENTRY}
    assert not any(op == "delete" for op, _, _ in fake_keyring.calls)

    warning_messages = [
        rec.getMessage()
        for rec in caplog.records
        if "Linux keyring is locked in this headless/SSH session" in rec.getMessage()
        and "mode 0600" in rec.getMessage()
    ]
    assert len(warning_messages) == 1

    # Subsequent fallback writes keep returning the storage_notice while logging once.
    with caplog.at_level(logging.WARNING, logger="vibe"):
        caplog.clear()
        second_outcome = await store.save(tokens)
    assert second_outcome is not None
    assert second_outcome.storage_notice == notice
    assert not any(
        "Linux keyring is locked in this headless/SSH session" in rec.getMessage()
        for rec in caplog.records
    )

    # Cold load, reload, has_any_stored_session, and credential_presence succeed.
    clear_oidc_token_cache()
    assert await store.load() == tokens
    assert await store.reload() == tokens
    assert store.has_any_stored_session() is True
    assert provider.credential_presence() is True

    # Tenant update persists cleanly in fallback store while keyring remains locked.
    tenant = OidcTenant(selection="", organization_id="org-1", workspace_id="ws-1")
    assert store.save_tenant(tokens, tenant) is True
    clear_oidc_token_cache()
    loaded_with_tenant = await store.load()
    assert loaded_with_tenant is not None
    assert loaded_with_tenant.tenant == tenant

    # Conditional refresh rotates tokens cleanly in fallback store while locked.
    current, slot_gen = await store.load_with_generation()
    assert current is not None
    refreshed = current.model_copy(
        update={
            "access_token": SecretStr("refreshed-linux-access"),
            "refresh_token": SecretStr("refreshed-linux-rt"),
            "expires_at": current.expires_at + 3600,
        }
    )
    committed = await store.save_if_current_with_generation(
        refreshed, expected=current, expected_generation=slot_gen
    )
    assert committed is not None
    _session_gen, refresh_outcome = committed
    assert refresh_outcome is not None
    assert refresh_outcome.token_store == "linux_file_fallback"
    assert refresh_outcome.fallback_reason == expected_reason
    assert refresh_outcome.storage_notice == notice
    clear_oidc_token_cache()
    assert await store.load() == refreshed

    # Sign-out (take_all) deletes fallback + leftover file entries, advances
    # generation, and returns taken bundles in OidcSignOutIncompleteError so the
    # caller still revokes refresh tokens while flagging the unverified locked keyring.
    before_session_gen = oidc_session_generation()
    with pytest.raises(OidcSignOutIncompleteError) as exc_info:
        await store.take_all()
    assert {
        t.refresh_token.get_secret_value()
        for t in exc_info.value.taken
        if t.refresh_token
    } == {"refreshed-linux-rt", "explicit-file-rt"}
    assert "locked" in str(exc_info.value).lower()
    assert SKIP_KEYRING_SIGN_OUT_ENV_VAR in str(exc_info.value)
    assert oidc_session_generation() > before_session_gen
    assert not OIDC_TOKENS_FILE.path.exists()

    # clear() while locked removes fallback, advances generation, and raises exact OidcStorageError.
    await store.save(refreshed)
    assert OIDC_TOKENS_FILE.path.is_file()
    before_clear_gen = oidc_session_generation()
    with pytest.raises(OidcStorageError) as clear_exc:
        await store.clear()
    assert type(clear_exc.value) is OidcStorageError
    assert oidc_session_generation() > before_clear_gen
    assert not OIDC_TOKENS_FILE.path.exists()

    # With VIBE_SKIP_KEYRING_SIGN_OUT=1, sign-out completes cleanly and returns fallback tokens.
    await store.save(refreshed)
    monkeypatch.setenv(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "1")
    taken = await store.take_all()
    assert taken == [refreshed]
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_linux_headless_locked_fallback_beats_stale_keyring_and_cleans_up_on_recovery(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    _clear_linux_display_and_ssh_env(monkeypatch)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")

    # Seed an older bundle in keyring (e.g. from an earlier local desktop login).
    stale = tokens.model_copy(
        update={
            "refresh_token": SecretStr("stale-desktop-rt"),
            "expires_at": tokens.expires_at - 1000,
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = stale.model_dump_json()

    # Also seed an explicit file-mode entry to verify keyring recovery cleans
    # only _FALLBACK_ENTRY and leaves explicit file entries untouched.
    explicit_file_tokens = tokens.model_copy(
        update={"refresh_token": SecretStr("explicit-file-rt")}
    )
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _ENTRY, explicit_file_tokens.model_dump_json()
    )

    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringLocked("Collection is locked")

    monkeypatch.setattr(keyring, "set_password", _locked_set)

    newer = tokens.model_copy(
        update={
            "refresh_token": SecretStr("fresh-ssh-linux-rt"),
            "expires_at": tokens.expires_at + 1000,
        }
    )
    store = OidcCredentialStore()
    outcome = await store.save(newer)
    assert outcome is not None
    assert outcome.token_store == "linux_file_fallback"
    assert outcome.storage_notice is not None
    assert (_SERVICE, _ENTRY) in fake_keyring.values

    # Once keyring is unlocked/readable, load() still prefers the newer fallback.
    clear_oidc_token_cache()
    assert await store.load() == newer

    # Sign-out revokes both the fresher fallback and the stale keyring copy.
    taken = await store.take_all()
    assert {t.refresh_token.get_secret_value() for t in taken if t.refresh_token} == {
        "fresh-ssh-linux-rt",
        "stale-desktop-rt",
        "explicit-file-rt",
    }
    assert (_SERVICE, _ENTRY) not in fake_keyring.values
    assert not OIDC_TOKENS_FILE.path.exists()

    # Save while locked again, then unlock keyring and save: stale fallback entry
    # is cleaned up while any explicit file-mode entry is preserved.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _ENTRY, explicit_file_tokens.model_dump_json()
    )
    await store.save(newer)
    payload_before = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload_before["entries"]) == {_ENTRY, _FALLBACK_ENTRY}

    monkeypatch.setattr(keyring, "set_password", fake_keyring.set_password)
    recovered = tokens.model_copy(
        update={
            "refresh_token": SecretStr("recovered-keyring-rt"),
            "expires_at": tokens.expires_at + 2000,
        }
    )
    recovered_outcome = await store.save(recovered)
    assert recovered_outcome == OidcSaveOutcome(
        token_store="keyring", fallback_reason=None, storage_notice=None
    )
    payload_after = json.loads(OIDC_TOKENS_FILE.path.read_text(encoding="utf-8"))
    assert set(payload_after["entries"]) == {_ENTRY}
    clear_oidc_token_cache()
    assert await store.load() == recovered


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "display_env",
    [
        {"DISPLAY": ":0"},
        {"WAYLAND_DISPLAY": "wayland-0"},
        {"DISPLAY": ":0", "SSH_CONNECTION": "   "},
    ],
    ids=["x11", "wayland", "x11-whitespace-ssh"],
)
async def test_linux_desktop_gui_refuses_locked_keyring_fallback(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    display_env: dict[str, str],
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    _clear_linux_display_and_ssh_env(monkeypatch)
    for key, value in display_env.items():
        monkeypatch.setenv(key, value)

    def _raise_locked(*_args: object) -> None:
        raise KeyringLocked("Failed to unlock the collection!")

    monkeypatch.setattr(keyring, "get_password", _raise_locked)
    monkeypatch.setattr(keyring, "set_password", _raise_locked)

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError) as save_exc:
        await store.save(tokens)
    assert "locked" in str(save_exc.value).lower()
    assert f"{TOKEN_STORE_ENV_VAR}=file" in str(save_exc.value)
    assert not OIDC_TOKENS_FILE.path.exists()

    with pytest.raises(OidcStorageError) as load_exc:
        await store.load()
    assert "locked" in str(load_exc.value).lower()
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env_vars",
    [{}, {"SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"}],
    ids=["headless", "ssh"],
)
async def test_linux_headless_ssh_explicit_keyring_store_refuses_locked_fallback(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    env_vars: dict[str, str],
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
    _clear_linux_display_and_ssh_env(monkeypatch)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)

    def _raise_locked(*_args: object) -> None:
        raise KeyringLocked("Failed to unlock the collection!")

    monkeypatch.setattr(keyring, "get_password", _raise_locked)
    monkeypatch.setattr(keyring, "set_password", _raise_locked)

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError, match="locked"):
        await store.save(tokens)
    assert not OIDC_TOKENS_FILE.path.exists()

    # Even if a fallback entry exists from an earlier auto-mode session,
    # explicit VIBE_TOKEN_STORE=keyring must stay strictly fail-closed on read.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, tokens.model_dump_json()
    )
    clear_oidc_token_cache()
    with pytest.raises(OidcStorageError, match="locked"):
        await store.load()


@pytest.mark.asyncio
async def test_linux_headless_locked_fallback_respects_shared_app_server_session_variables(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    _clear_linux_display_and_ssh_env(monkeypatch)

    def _locked_set(service: str, username: str, password: str) -> None:
        raise KeyringLocked("Collection is locked")

    monkeypatch.setattr(keyring, "set_password", _locked_set)

    minimal_client = SessionEnvironment.from_client({})
    x11_client = SessionEnvironment.from_client({"DISPLAY": ":0"})
    wayland_client = SessionEnvironment.from_client({"WAYLAND_DISPLAY": "wayland-0"})
    ssh_client = SessionEnvironment.from_client({
        "SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"
    })
    ssh_explicit_keyring_client = SessionEnvironment.from_client({
        "SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22",
        TOKEN_STORE_ENV_VAR: "keyring",
    })

    store = OidcCredentialStore()

    # 1. Server started on a desktop (DISPLAY=:0 in os.environ):
    #    - local client with minimal or explicitly cleared DISPLAY env stays
    #      fail-closed (os.environ still belongs to the desktop GUI session)
    #    - SSH client falls back cleanly
    #    - SSH client with explicit VIBE_TOKEN_STORE=keyring stays fail-closed
    monkeypatch.setenv("DISPLAY", ":0")
    cleared_display_client = SessionEnvironment.from_client({"DISPLAY": ""})
    for non_ssh_client in (minimal_client, cleared_display_client):
        with using_session_environment(non_ssh_client):
            with pytest.raises(OidcStorageError, match="locked"):
                await store.save(tokens)
            assert not OIDC_TOKENS_FILE.path.exists()

    with using_session_environment(ssh_explicit_keyring_client):
        with pytest.raises(OidcStorageError, match="locked"):
            await store.save(tokens)
        assert not OIDC_TOKENS_FILE.path.exists()

    with using_session_environment(ssh_client):
        outcome = await store.save(tokens)
        assert outcome is not None
        assert outcome.token_store == "linux_file_fallback"
        assert outcome.storage_notice is not None
    await store.take_all()
    assert not OIDC_TOKENS_FILE.path.exists()

    # 2. Server started headless (no DISPLAY/WAYLAND_DISPLAY/SSH in os.environ):
    #    - GUI X11 or Wayland client stays fail-closed (session env has display)
    #    - headless client falls back cleanly
    _clear_linux_display_and_ssh_env(monkeypatch)
    for gui_client in (x11_client, wayland_client):
        with using_session_environment(gui_client):
            with pytest.raises(OidcStorageError, match="locked"):
                await store.save(tokens)
            assert not OIDC_TOKENS_FILE.path.exists()

    with using_session_environment(minimal_client):
        outcome = await store.save(tokens)
        assert outcome is not None
        assert outcome.token_store == "linux_file_fallback"
        assert outcome.storage_notice is not None
    await store.take_all()
    assert not OIDC_TOKENS_FILE.path.exists()

    # 3. Server started over SSH (SSH_CONNECTION in os.environ):
    #    - auto-mode client falls back even if client has DISPLAY set
    #    - explicit VIBE_TOKEN_STORE=keyring client stays fail-closed
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")
    with using_session_environment(ssh_explicit_keyring_client):
        with pytest.raises(OidcStorageError, match="locked"):
            await store.save(tokens)
        assert not OIDC_TOKENS_FILE.path.exists()

    with using_session_environment(x11_client):
        outcome = await store.save(tokens)
        assert outcome is not None
        assert outcome.token_store == "linux_file_fallback"
        assert outcome.storage_notice is not None
    await store.take_all()
    assert not OIDC_TOKENS_FILE.path.exists()


@pytest.mark.asyncio
async def test_linux_headless_locked_clear_if_current_clears_only_matching_session_and_tolerates_locked_keyring(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    _clear_linux_display_and_ssh_env(monkeypatch)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")

    desktop_session = tokens.model_copy(
        update={
            "session_id": "desktop-session",
            "refresh_token": SecretStr("desktop-rt"),
            "expires_at": tokens.expires_at - 1000,
        }
    )
    ssh_session = tokens.model_copy(
        update={
            "session_id": "ssh-session",
            "refresh_token": SecretStr("ssh-rt"),
            "expires_at": tokens.expires_at + 1000,
        }
    )
    fake_keyring.values[_SERVICE, _ENTRY] = desktop_session.model_dump_json()
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, ssh_session.model_dump_json()
    )

    store = OidcCredentialStore()
    # Clearing a newer rejected SSH fallback session (e.g. invalid_grant during
    # refresh) must delete only :fallback and preserve the different desktop
    # session in the keyring for sign-out to revoke.
    clear_oidc_token_cache()
    assert await store.load() == ssh_session
    before_gen = oidc_session_generation()
    assert await store.clear_if_current(expected=ssh_session) is True
    assert oidc_session_generation() > before_gen
    assert not OIDC_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values
    assert await store.load() == desktop_session

    # When the Linux keyring is locked and only :fallback holds the rejected
    # session, clear_if_current removes :fallback cleanly without raising so
    # OidcService._clear_rejected_tokens still completes local cleanup.
    _oidc_credentials._OIDC_LOCAL_STORE.file.set(
        _FALLBACK_ENTRY, ssh_session.model_dump_json()
    )

    def _raise_locked(*_args: object) -> None:
        raise KeyringLocked("Collection is locked")

    monkeypatch.setattr(keyring, "get_password", _raise_locked)
    monkeypatch.setattr(keyring, "delete_password", _raise_locked)
    clear_oidc_token_cache()
    assert await store.load() == ssh_session
    before_locked_gen = oidc_session_generation()
    assert await store.clear_if_current(expected=ssh_session) is True
    assert oidc_session_generation() > before_locked_gen
    assert not OIDC_TOKENS_FILE.path.exists()
    assert (_SERVICE, _ENTRY) in fake_keyring.values


@pytest.mark.asyncio
@pytest.mark.parametrize("collection_state", ["missing", "locked"])
@pytest.mark.parametrize(
    "env_vars",
    [{}, {"SSH_CONNECTION": "10.0.0.1 54321 10.0.0.2 22"}],
    ids=["headless", "ssh"],
)
async def test_linux_secret_service_write_precheck_falls_back_in_headless_and_ssh_sessions(
    tokens: OidcTokens,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    collection_state: Literal["missing", "locked"],
    env_vars: dict[str, str],
) -> None:
    """VIBE-7885: on headless/SSH Linux with a missing or locked Secret Service
    default collection, ``OidcCredentialStore.save()`` must fail fast in the
    write pre-check and fall back to ``linux_file_fallback`` (0600 + notice)
    without ever calling ``keyring.set_password()``.
    """
    import types

    from keyring.backends.SecretService import Keyring as SecretServiceKeyring

    from vibe.utils import keyring as keyring_utils

    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(keyring_utils.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    _clear_linux_display_and_ssh_env(monkeypatch)
    for key, value in env_vars.items():
        monkeypatch.setenv(key, value)

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    class _FakeDBusError(Exception):
        pass

    closed_connections: list[bool] = []

    class _FakeConn:
        def close(self) -> None:
            closed_connections.append(True)

    class _FakeCollection:
        def is_locked(self) -> bool:
            return collection_state == "locked"

    fake_ss = types.ModuleType("secretstorage")
    fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
    fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
    fake_ss.dbus_init = lambda: _FakeConn()  # type: ignore[attr-defined]

    def _open_collection(*_args: object) -> _FakeCollection:
        if collection_state == "missing":
            raise _FakeItemNotFoundError("no default collection")
        return _FakeCollection()

    fake_ss.Collection = _open_collection  # type: ignore[attr-defined]
    fake_ss.search_items = lambda *_args: iter(())  # type: ignore[attr-defined]
    fake_jeepney = types.ModuleType("jeepney")
    fake_jeepney_wrappers = types.ModuleType("jeepney.wrappers")
    fake_jeepney_wrappers.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "secretstorage", fake_ss)
    monkeypatch.setitem(sys.modules, "jeepney", fake_jeepney)
    monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney_wrappers)

    class _HangingPromptSecretService(SecretServiceKeyring):
        def get_password(self, service: str, username: str) -> str | None:
            raise AssertionError("read pre-check must prevent prompting")

        def set_password(self, service: str, username: str, password: str) -> None:
            raise AssertionError("write pre-check must prevent gcr-prompter hang")

        def delete_password(self, service: str, username: str) -> None:
            raise AssertionError("delete pre-check must prevent prompting")

    keyring.set_keyring(_HangingPromptSecretService())

    store = OidcCredentialStore()
    outcome = await store.save(tokens)

    assert outcome is not None
    assert outcome.token_store == "linux_file_fallback"
    assert outcome.fallback_reason == "secret_service"
    assert outcome.storage_notice is not None
    assert "Linux keyring is locked in this headless/SSH session" in (
        outcome.storage_notice
    )
    assert OIDC_TOKENS_FILE.path.is_file()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(OIDC_TOKENS_FILE.path).st_mode) == 0o600
    assert closed_connections == [True]

    clear_oidc_token_cache()
    assert await store.load() == tokens


@pytest.mark.asyncio
@pytest.mark.parametrize("collection_state", ["missing", "locked"])
async def test_linux_desktop_gui_secret_service_write_precheck_fails_closed_without_hanging(
    tokens: OidcTokens,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    collection_state: Literal["missing", "locked"],
) -> None:
    """On local GUI desktop Linux with a missing or locked Secret Service
    default collection, the write pre-check fails closed with an actionable
    locked-keyring error without calling ``keyring.set_password()`` or silently
    writing plaintext fallback tokens.
    """
    import types

    from keyring.backends.SecretService import Keyring as SecretServiceKeyring

    from vibe.utils import keyring as keyring_utils

    monkeypatch.setattr(_oidc_credentials.sys, "platform", "linux")
    monkeypatch.setattr(keyring_utils.sys, "platform", "linux")
    monkeypatch.setattr("vibe.utils.platform.sys.platform", "linux")
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    _clear_linux_display_and_ssh_env(monkeypatch)
    monkeypatch.setenv("DISPLAY", ":0")

    class _FakeSecretStorageError(Exception):
        pass

    class _FakeItemNotFoundError(_FakeSecretStorageError):
        pass

    class _FakeDBusError(Exception):
        pass

    class _FakeConn:
        def close(self) -> None:
            pass

    class _FakeCollection:
        def is_locked(self) -> bool:
            return collection_state == "locked"

    fake_ss = types.ModuleType("secretstorage")
    fake_ss.SecretStorageException = _FakeSecretStorageError  # type: ignore[attr-defined]
    fake_ss.ItemNotFoundException = _FakeItemNotFoundError  # type: ignore[attr-defined]
    fake_ss.dbus_init = lambda: _FakeConn()  # type: ignore[attr-defined]

    def _open_collection(*_args: object) -> _FakeCollection:
        if collection_state == "missing":
            raise _FakeItemNotFoundError("no default collection")
        return _FakeCollection()

    fake_ss.Collection = _open_collection  # type: ignore[attr-defined]
    fake_jeepney = types.ModuleType("jeepney")
    fake_jeepney_wrappers = types.ModuleType("jeepney.wrappers")
    fake_jeepney_wrappers.DBusErrorResponse = _FakeDBusError  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "secretstorage", fake_ss)
    monkeypatch.setitem(sys.modules, "jeepney", fake_jeepney)
    monkeypatch.setitem(sys.modules, "jeepney.wrappers", fake_jeepney_wrappers)

    class _HangingPromptSecretService(SecretServiceKeyring):
        def set_password(self, service: str, username: str, password: str) -> None:
            raise AssertionError("write pre-check must prevent gcr-prompter hang")

    keyring.set_keyring(_HangingPromptSecretService())

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError) as save_exc:
        await store.save(tokens)
    message = str(save_exc.value)
    if collection_state == "missing":
        assert "no default collection" in message.lower()
        assert "seahorse" in message.lower()
        assert "unlock" not in message.lower()
    else:
        assert "locked" in message.lower()
        assert "unlock" in message.lower()
    assert f"{TOKEN_STORE_ENV_VAR}=file" in message
    assert not OIDC_TOKENS_FILE.path.exists()
