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

from authlib.integrations.httpx_client import AsyncOAuth2Client
import httpx2
import keyring
import keyring.backends.fail
from keyring.errors import (
    KeyringError,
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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
async def test_locked_keyring_in_auto_mode_raises_without_file_fallback(
    tokens: OidcTokens,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))

    def locked(*_args: object) -> None:
        raise KeyringError("keyring is locked")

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

    # Flag off with no persisted auth_mechanism.json: probe finds the file-stored session.
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "0")
    assert _probe_stored_oidc_session() is True
    assert (
        effective_cli_auth_mechanism(path=tmp_path / "mech1.json") is AuthMechanism.OIDC
    )

    # Flag on alongside a legacy .env key: still preserves OIDC from the file store.
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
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

    monkeypatch.setattr(keyring_utils.subprocess, "run", _run)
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

    monkeypatch.setattr(keyring_utils, "_should_use_macos_security", lambda: True)

    def _timeout(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[1] == "delete-generic-password":
            raise subprocess.CalledProcessError(44, args, stderr="not found")
        raise subprocess.TimeoutExpired(args, timeout=60)

    monkeypatch.setattr(keyring_utils.subprocess, "run", _timeout)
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

    monkeypatch.setattr(keyring_utils.subprocess, "run", _failed_add)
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

    monkeypatch.setattr(keyring_utils.subprocess, "run", _not_found_localized)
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

    monkeypatch.setattr(keyring_utils.subprocess, "run", _run)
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
        notice = await store.save(tokens)

    # Stored in 0600 oidc_tokens.json under the dedicated fallback key with warning & notice.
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
        second_notice = await store.save(tokens)
    assert second_notice == notice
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
        notice = await store.save(tokens)
        assert notice is not None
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
@pytest.mark.parametrize("platform_name", ["linux", "win32"])
async def test_non_macos_platforms_unchanged_with_ssh_env_vars(
    tokens: OidcTokens,
    fake_keyring: FakeKeyring,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform_name: str,
) -> None:
    monkeypatch.setattr(_oidc_credentials.sys, "platform", platform_name)
    monkeypatch.setattr("vibe.utils.platform.sys.platform", platform_name)
    monkeypatch.setenv("VIBE_HOME", str(tmp_path))
    monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 54321 10.0.0.2 22")

    def _failing_set(service: str, username: str, password: str) -> None:
        raise KeyringError("keyring unavailable")

    monkeypatch.setattr(keyring, "set_password", _failing_set)

    store = OidcCredentialStore()
    with pytest.raises(OidcStorageError):
        await store.save(tokens)
    assert not OIDC_TOKENS_FILE.path.exists()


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

    # 1. Direct KeyringError on delete.
    monkeypatch.setattr(
        keyring,
        "delete_password",
        lambda _s, _u: (_ for _ in ()).throw(KeyringError("locked")),
    )
    with pytest.raises(OidcStorageError) as del_exc:
        await store.clear()
    assert str(del_exc.value) == (
        "Could not remove OIDC credentials from keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK}"
    )
    assert "VIBE_TOKEN_STORE" not in str(del_exc.value)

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
        "Could not remove OIDC credentials from keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK}"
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
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK}"
    )
    assert "VIBE_TOKEN_STORE" not in str(verify_exc.value)

    # 4. has_any_stored_session (sign-out probe) with locked active keyring.
    with pytest.raises(OidcStorageError) as probe_exc:
        store.has_any_stored_session()
    assert str(probe_exc.value) == (
        "Could not read OIDC credentials from keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK}"
    )
    assert "VIBE_TOKEN_STORE" not in str(probe_exc.value)

    # 5. has_any_stored_session with locked leftover keyring under file store.
    monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
    reset_token_store_state()
    with pytest.raises(OidcStorageError) as leftover_exc:
        store.has_any_stored_session()
    assert str(leftover_exc.value) == (
        "Could not read leftover OIDC credentials from keyring: "
        f"macOS Keychain is locked or unavailable (common over SSH); {_MACOS_UNLOCK}"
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

        with pytest.raises(OidcStorageError) as save_exc:
            await store.save(tokens)
        assert str(save_exc.value) == "Could not save OIDC credentials to keyring"

        with pytest.raises(OidcStorageError) as read_exc:
            await store.load()
        assert str(read_exc.value) == "Could not read OIDC credentials from keyring"

        with pytest.raises(OidcStorageError) as clear_exc:
            await store.clear()
        assert str(clear_exc.value) == "Could not remove OIDC credentials from keyring"

        with pytest.raises(OidcStorageError) as probe_exc:
            store.has_any_stored_session()
        assert str(probe_exc.value) == "Could not read OIDC credentials from keyring"
