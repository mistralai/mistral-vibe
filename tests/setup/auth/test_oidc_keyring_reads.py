"""The CLI OIDC session and the CLI's auth mechanism on an app server's loop:
their keyring reads are left to a thread (``KeyringReads``).
"""

from __future__ import annotations

import asyncio
import functools
import os
import threading
import time

from keyring.errors import KeyringError
from pydantic import SecretStr
import pytest

from tests.stubs.loop_watch import watching_the_loop
from tests.stubs.slow_keyring import SlowKeyring
from tests.stubs.slow_oidc_keyring import SlowOidcKeyring
from vibe.core.paths import AUTH_MECHANISM_FILE
from vibe.setup.auth import _oidc_credentials
from vibe.setup.auth._auth_mechanism import (
    AuthMechanism,
    clear_auth_mechanism_cache,
    effective_cli_auth_mechanism,
)
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
    principal_for_tokens,
)
from vibe.setup.auth._oidc_config import OidcConfig
from vibe.setup.auth._oidc_credentials import (
    OidcCredentialStore,
    OidcSessionUnreadError,
    OidcTenant as StoredOidcTenant,
    OidcTokens,
    clear_oidc_token_cache,
)
from vibe.setup.auth._oidc_tenant import OidcTenantResolver
from vibe.utils.api_keys import process_keyring_reads, resolve_api_key
import vibe.utils.keyring as keyring_utils
from vibe.utils.keyring_reads import after_keyring_reads, traced_after_keyring_reads

# The slow keyrings take 0.5 s: a loop that waited on one would stall that long.
_RESPONSIVE_S = 0.2
_SETTLE_S = 5.0


@pytest.fixture
def oidc_env(monkeypatch: pytest.MonkeyPatch) -> OidcConfig:
    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    return OidcConfig.from_env()


@pytest.fixture
def tokens(oidc_env: OidcConfig) -> OidcTokens:
    return OidcTokens(
        issuer=oidc_env.issuer,
        client_id=oidc_env.client_id,
        audience=oidc_env.audience,
        subject="subject-1",
        access_token=SecretStr("access-secret"),
        refresh_token=SecretStr("refresh-secret"),
        id_token=SecretStr("id-secret"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
        tenant=StoredOidcTenant(
            selection="", organization_id="org-1", workspace_id="ws-1"
        ),
    )


def _principal(tokens: OidcTokens) -> str | None:
    return principal_for_tokens(tokens, OidcTenantResolver(), audience=tokens.audience)


async def _settle() -> None:
    settled = await asyncio.to_thread(process_keyring_reads().wait_for_reads, _SETTLE_S)
    assert settled


@pytest.mark.asyncio
async def test_a_cold_principal_on_the_loop_answers_at_once_then_the_account_once_read(
    monkeypatch: pytest.MonkeyPatch, tokens: OidcTokens
) -> None:
    """*Prepare*: A CLI sign-in stored in a keyring that takes 0.5 s, not read
        yet.
    *Do*: Ask the session's principal on the loop, then again once the
        keyring answered.
    *Assert*: The first answer comes at once, with no account; the keyring is
        read on a thread, and the account is known after.
    """
    # Prepare
    keyring = SlowOidcKeyring(tokens).install(monkeypatch)
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())

    async def principal() -> str | None:
        return provider.cached_principal()

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        cold, longest_stall = await watching_the_loop(principal())
        await _settle()
        warm = provider.cached_principal()

    # Assert
    assert cold is None
    assert longest_stall < _RESPONSIVE_S
    assert keyring.read_threads
    assert threading.current_thread() not in keyring.read_threads
    assert warm is not None
    assert warm == _principal(tokens)


@pytest.mark.asyncio
async def test_the_loop_never_waits_for_a_thread_reading_the_session(
    monkeypatch: pytest.MonkeyPatch, tokens: OidcTokens
) -> None:
    """*Prepare*: A worker thread reading the session from a keyring that takes
        0.5 s, and holding the credential store's lock meanwhile.
    *Do*: Ask whether the CLI has a credential, on the loop.
    *Assert*: The loop answers at once: it never waits for that lock.
    """
    # Prepare
    SlowOidcKeyring(tokens).install(monkeypatch)
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())
    worker = threading.Thread(target=OidcCredentialStore()._load)

    async def has_credential() -> bool:
        return provider.has_credential()

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        worker.start()
        await asyncio.sleep(0.05)
        _answer, longest_stall = await watching_the_loop(has_credential())
        await asyncio.to_thread(worker.join)
        await _settle()

    # Assert
    assert longest_stall < _RESPONSIVE_S
    assert provider.has_credential()


@pytest.mark.asyncio
async def test_a_failed_read_on_the_loop_is_read_again_after_the_failure_window(
    monkeypatch: pytest.MonkeyPatch, tokens: OidcTokens
) -> None:
    """*Prepare*: A keyring whose read of the session fails, then is unlocked.
    *Do*: Look the session up on the loop: once, again within the failure
        window, then after it.
    *Assert*: Within the window the failure stands and the keyring is not read
        again; after it, the keyring is read again and the session found.
    """
    # Prepare
    monkeypatch.setattr(_oidc_credentials, "READ_FAILURE_TTL_SECONDS", 0.3)
    keyring = SlowOidcKeyring(tokens, delay_s=0.05).install(monkeypatch)
    keyring.failing = True
    provider = CliOidcPlatformCredentialProvider(OidcTenantResolver())

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        first = provider.has_credential()
        await _settle()
        within_window = provider.has_credential()
        reads_within_window = len(keyring.read_threads)
        keyring.failing = False
        await asyncio.sleep(0.35)
        provider.has_credential()
        await _settle()
        after_window = provider.has_credential()

    # Assert
    assert not first
    assert not within_window
    assert reads_within_window == 1
    assert after_window


@pytest.mark.asyncio
async def test_a_session_emptied_while_its_read_ends_is_read_again_on_the_loop(
    monkeypatch: pytest.MonkeyPatch, tokens: OidcTokens
) -> None:
    """*Prepare*: A CLI sign-in in a keyring that takes 0.05 s, and a save or
        sign-out on another thread that empties the cached session just as the
        loop's first read of it ends.
    *Do*: Look the session up on the loop, then await it as a path that needs
        it does.
    *Assert*: The emptied cache is read again, and the session found: the
        keyring answered, so the session is never left unread for good.
    """
    # Prepare
    keyring = SlowOidcKeyring(tokens, delay_s=0.05).install(monkeypatch)
    store = OidcCredentialStore()
    load_now = OidcCredentialStore._load_now
    emptied: list[None] = []

    def load_now_then_emptied(self: OidcCredentialStore) -> OidcTokens | None:
        loaded = load_now(self)
        if not emptied:
            emptied.append(None)
            clear_oidc_token_cache()
        return loaded

    monkeypatch.setattr(OidcCredentialStore, "_load_now", load_now_then_emptied)

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        with pytest.raises(OidcSessionUnreadError):
            store._load()
        await _settle()
        loaded = await after_keyring_reads(store._load)

    # Assert
    assert emptied
    assert loaded == tokens
    assert len(keyring.read_threads) == 2


@pytest.mark.asyncio
async def test_a_session_emptied_during_the_wait_is_read_again_before_answering(
    monkeypatch: pytest.MonkeyPatch, tokens: OidcTokens
) -> None:
    """A reload that empties the cache during the wait must not leave the
    second action's cold answer standing while its own read is still running.
    """
    keyring = SlowOidcKeyring(tokens, delay_s=0.05).install(monkeypatch)
    store = OidcCredentialStore()
    load_now = OidcCredentialStore._load_now
    reads = 0

    def load_now_then_emptied(self: OidcCredentialStore) -> OidcTokens | None:
        nonlocal reads
        loaded = load_now(self)
        reads += 1
        if reads == 1:
            clear_oidc_token_cache()
        return loaded

    monkeypatch.setattr(OidcCredentialStore, "_load_now", load_now_then_emptied)

    with process_keyring_reads().off_loop(on_read=lambda: None):
        loaded = await after_keyring_reads(store._load)

    assert loaded == tokens
    assert reads == 2
    assert len(keyring.read_threads) == 2


@pytest.mark.asyncio
async def test_the_first_read_gets_the_full_timeout_after_a_slow_action(
    monkeypatch: pytest.MonkeyPatch, tokens: OidcTokens
) -> None:
    """Action time before the first read must not shrink the wait budget that
    the single-wait implementation gave that read.
    """
    SlowOidcKeyring(tokens, delay_s=0.2).install(monkeypatch)
    store = OidcCredentialStore()
    calls = 0

    def slow_first_load() -> OidcTokens | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            time.sleep(0.2)
        return store._load()

    with process_keyring_reads().off_loop(on_read=lambda: None):
        loaded = await after_keyring_reads(slow_first_load, timeout=0.3)

    assert loaded == tokens
    assert calls == 2


@pytest.mark.asyncio
async def test_the_auth_mechanism_on_the_loop_never_waits_for_the_keyring(
    monkeypatch: pytest.MonkeyPatch, oidc_env: OidcConfig
) -> None:
    """*Prepare*: A legacy setup: no auth mechanism chosen yet, no key in
        ``.env``, and a ``MISTRAL_API_KEY`` only in a keyring that takes
        0.5 s, not read yet.
    *Do*: Resolve the CLI's auth mechanism on the loop, then once the keyring
        answered.
    *Assert*: The loop answers at once with the API key, never "no API key",
        and persists nothing; once the keyring answered, the API key is
        persisted.
    """
    # Prepare
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    keyring = SlowKeyring("MISTRAL_API_KEY", "sk-legacy").install(monkeypatch)

    async def mechanism() -> AuthMechanism:
        return effective_cli_auth_mechanism()

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        cold, longest_stall = await watching_the_loop(mechanism())
        persisted_while_cold = AUTH_MECHANISM_FILE.path.exists()
        answered = await after_keyring_reads(effective_cli_auth_mechanism)

    # Assert
    assert longest_stall < _RESPONSIVE_S
    assert threading.current_thread() not in keyring.read_threads
    assert cold is AuthMechanism.API_KEY
    assert not persisted_while_cold
    assert answered is AuthMechanism.API_KEY
    assert AUTH_MECHANISM_FILE.path.exists()


@pytest.mark.asyncio
async def test_deciding_the_auth_mechanism_is_awaited_but_never_a_read_of_the_key(
    monkeypatch: pytest.MonkeyPatch, oidc_env: OidcConfig
) -> None:
    """*Prepare*: A legacy setup whose ``MISTRAL_API_KEY`` is only in a keyring
        that takes 0.5 s, and a wait that gives up before it answers.
    *Do*: Decide the CLI's auth mechanism on the loop, as a path that needs it
        to act does.
    *Assert*: The probe it started is awaited, yet it is no read of the key a
        model call sends: that key has no unanswered read to blame.
    """
    # Prepare
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    SlowKeyring("MISTRAL_API_KEY", "sk-legacy").install(monkeypatch)

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        _mechanism, wait = await traced_after_keyring_reads(
            effective_cli_auth_mechanism, timeout=0.05
        )
        problem_while_probing = wait.problem("MISTRAL_API_KEY")
        probing = bool(wait.started) and not all(
            read.done() for read in wait.started.values()
        )
        await _settle()

    # Assert
    assert probing
    assert problem_while_probing is None


@pytest.mark.asyncio
async def test_an_unreadable_keyring_is_no_legacy_key_when_deciding_the_mechanism(
    monkeypatch: pytest.MonkeyPatch, oidc_env: OidcConfig
) -> None:
    """*Prepare*: A legacy setup (no mechanism chosen yet, no CLI sign-in)
        whose keyring cannot be read.
    *Do*: Decide the CLI's auth mechanism on the loop, once the keyring
        answered, as a CLI connection's ``initialize`` does.
    *Assert*: It is decided as off the loop: an unreadable keyring holds no
        legacy key, so the default stands, never the API key.
    """

    # Prepare
    def locked(username: str, **_kwargs: object) -> str | None:
        raise KeyringError("The Keychain is locked")

    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", locked)
    off_the_loop = await asyncio.to_thread(effective_cli_auth_mechanism)
    clear_auth_mechanism_cache()

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        on_the_loop = await after_keyring_reads(effective_cli_auth_mechanism)
        await _settle()

    # Assert
    assert off_the_loop is AuthMechanism.OIDC
    assert on_the_loop is off_the_loop
    assert not AUTH_MECHANISM_FILE.path.exists()


@pytest.mark.asyncio
async def test_a_key_stored_after_deciding_the_mechanism_is_still_found(
    monkeypatch: pytest.MonkeyPatch, oidc_env: OidcConfig
) -> None:
    """*Prepare*: A legacy setup whose keyring holds no ``MISTRAL_API_KEY``
        yet, and the CLI's auth mechanism decided on the loop.
    *Do*: Another process stores the key in the keyring; read it on the loop,
        as a model call does.
    *Assert*: The key is found: deciding the mechanism never cached its
        absence for the reads that send it.
    """
    # Prepare
    stored: dict[str, str] = {}

    def keyring(username: str, **_kwargs: object) -> str | None:
        return stored.get(username)

    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", keyring)
    with process_keyring_reads().off_loop(on_read=lambda: None):
        await after_keyring_reads(effective_cli_auth_mechanism)
        await _settle()

        # Do
        stored["MISTRAL_API_KEY"] = "sk-stored-later"
        key = await after_keyring_reads(
            functools.partial(process_keyring_reads().read, "MISTRAL_API_KEY")
        )

    # Assert
    assert key == "sk-stored-later"


@pytest.mark.asyncio
async def test_a_probe_that_answers_as_before_tells_no_connection(
    monkeypatch: pytest.MonkeyPatch, oidc_env: OidcConfig
) -> None:
    """*Prepare*: A legacy setup whose keyring holds no ``MISTRAL_API_KEY``
        (a fresh or signed-out user), and the probe's answer kept 0.1 s.
    *Do*: Decide the CLI's auth mechanism on the loop three times, each once
        the last answer expired; then store the key, as another process would,
        and decide once more.
    *Assert*: The keyring is probed each time. The connections are told when
        the first answer came and when the stored key flipped it, never when
        an answer repeats the last one.
    """
    # Prepare
    probed: list[str] = []
    stored: dict[str, str] = {}

    def empty(username: str, **_kwargs: object) -> str | None:
        probed.append(username)
        return stored.get(username)

    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", empty)
    monkeypatch.setattr(keyring_utils, "READ_FAILURE_TTL_SECONDS", 0.1)
    told: list[None] = []

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: told.append(None)):
        for _ in range(3):
            await after_keyring_reads(effective_cli_auth_mechanism)
            await _settle()
            await asyncio.sleep(0.15)
        told_while_unchanged = len(told)
        stored["MISTRAL_API_KEY"] = "sk-stored-later"
        await after_keyring_reads(effective_cli_auth_mechanism)
        await _settle()
        await asyncio.sleep(0.05)

    # Assert
    assert probed.count("MISTRAL_API_KEY") == 4
    assert told_while_unchanged == 1
    assert len(told) == 2


@pytest.mark.asyncio
async def test_a_key_lookup_on_the_loop_never_waits_for_a_read_another_caller_left(
    monkeypatch: pytest.MonkeyPatch, oidc_env: OidcConfig
) -> None:
    """*Prepare*: A legacy setup whose ``MISTRAL_API_KEY`` is only in a keyring
        that takes 0.5 s, with a read of it the loop already left to a thread.
    *Do*: Resolve ``MISTRAL_API_KEY`` on the loop, which first decides whether
        the CLI signs in with OIDC.
    *Assert*: The loop answers at once: deciding never waits for that read.
    """
    # Prepare
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    SlowKeyring("MISTRAL_API_KEY", "sk-legacy").install(monkeypatch)

    async def resolve() -> str | None:
        return resolve_api_key("MISTRAL_API_KEY")

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        process_keyring_reads().read("MISTRAL_API_KEY")
        _key, longest_stall = await watching_the_loop(resolve())
        await _settle()

    # Assert
    assert longest_stall < _RESPONSIVE_S
