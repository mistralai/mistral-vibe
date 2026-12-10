"""Keyring reads an app server's event loop leaves to a thread (``KeyringReads``)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
import functools
import threading
import time

from keyring.errors import NoKeyringError
import pytest

from mistralai_vibe_local_harness.vibe import (
    ProviderCredentialSnapshot,
    UtilityCompletionError,
)
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.fake_utility_completion import FakeUtilityCompletion
from tests.stubs.slow_keyring import SlowKeyring
from vibe.app_server._provider_credentials import ProviderCredentialService
from vibe.core.config import MissingAPIKeyError, ModelConfig, ProviderConfig
import vibe.core.llm.completion as completion_module
from vibe.core.llm.completion import CompletionTransport, complete_once
from vibe.core.types import LLMMessage, Role
from vibe.utils.api_keys import (
    connection_api_key_policy,
    process_keyring_reads,
    resolve_api_key,
)
import vibe.utils.keyring as keyring_utils
from vibe.utils.keyring_reads import after_keyring_reads, traced_after_keyring_reads

_ENV_KEY = "ACME_API_KEY"
_KEY = "sk-acme-from-the-keyring"
_PROVIDER = ProviderConfig(
    name="acme", api_base="https://acme.example/v1", api_key_env_var=_ENV_KEY
)
_MODEL = ModelConfig(name="acme-small", provider="acme", alias="acme-small")
# The slow keyring takes 0.5 s: a loop that waited on it would stall that long.
_RESPONSIVE_S = 0.2


@pytest.fixture
def slow_keyring(monkeypatch: pytest.MonkeyPatch) -> SlowKeyring:
    monkeypatch.delenv(_ENV_KEY, raising=False)
    return SlowKeyring(_ENV_KEY, _KEY).install(monkeypatch)


async def _watching_the_loop[T](action: Awaitable[T]) -> tuple[T, float]:
    """``action``'s result, and the longest the loop went without running."""
    longest = 0.0
    done = asyncio.Event()

    async def tick() -> None:
        nonlocal longest
        last = time.monotonic()
        while not done.is_set():
            await asyncio.sleep(0.01)
            now = time.monotonic()
            longest = max(longest, now - last)
            last = now

    ticker = asyncio.create_task(tick())
    await asyncio.sleep(0)
    try:
        result = await action
    finally:
        done.set()
        await ticker
    return result, longest


@pytest.mark.asyncio
async def test_the_first_model_call_after_a_cold_start_waits_for_a_slow_keyring_off_the_loop(
    monkeypatch: pytest.MonkeyPatch, slow_keyring: SlowKeyring
) -> None:
    # Prepare
    completion = FakeUtilityCompletion("hello").install(monkeypatch)
    loop_thread = threading.current_thread()
    call = complete_once(
        provider=_PROVIDER,
        model=_MODEL,
        messages=[LLMMessage(role=Role.user, content="hi")],
        max_tokens=16,
        metadata={"call_type": "secondary_call"},
        transport=CompletionTransport(
            timeout_s=3.0,
            retry_budget_s=0,
            stream_idle_timeout_s=30.0,
            enable_system_trust_store=True,
        ),
    )

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        _reply, longest_stall = await _watching_the_loop(call)

    # Assert
    [request] = completion.requests
    sent_the_keyring_key = request.credential.token == _KEY
    assert sent_the_keyring_key
    assert longest_stall < _RESPONSIVE_S
    assert slow_keyring.read_threads
    assert loop_thread not in slow_keyring.read_threads


@pytest.mark.asyncio
async def test_the_first_turn_after_a_cold_start_reads_a_slow_keyring_off_the_loop(
    slow_keyring: SlowKeyring,
) -> None:
    # Prepare
    config = build_test_vibe_config(
        providers=[_PROVIDER], models=[_MODEL], active_model=_MODEL.alias
    )
    service = ProviderCredentialService(FakeConfigOrchestrator(config))
    loop_thread = threading.current_thread()

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        resolved, longest_stall = await _watching_the_loop(service.resolve())

    # Assert
    assert isinstance(resolved, ProviderCredentialSnapshot)
    sends_the_keyring_key = resolved.token == _KEY
    assert sends_the_keyring_key
    assert longest_stall < _RESPONSIVE_S
    assert loop_thread not in slow_keyring.read_threads


@pytest.mark.asyncio
async def test_on_the_loop_a_cold_read_answers_at_once_then_the_key_once_read(
    slow_keyring: SlowKeyring,
) -> None:
    # Prepare
    reads_done = asyncio.Event()
    keyring_reads = process_keyring_reads()

    # Do
    with keyring_reads.off_loop(on_read=reads_done.set):
        started = time.monotonic()
        cold = resolve_api_key(_ENV_KEY)
        cold_took = time.monotonic() - started
        pending_while_read = keyring_reads.pending(_ENV_KEY)
        await asyncio.wait_for(reads_done.wait(), timeout=5)
        warm_matches = resolve_api_key(_ENV_KEY) == _KEY

    # Assert
    assert cold is None
    assert cold_took < _RESPONSIVE_S
    assert pending_while_read
    assert warm_matches
    assert not keyring_reads.pending(_ENV_KEY)
    assert len(slow_keyring.read_threads) == 1


@pytest.mark.asyncio
async def test_a_key_needed_to_act_is_awaited_rather_than_taken_for_missing(
    slow_keyring: SlowKeyring,
) -> None:
    # Prepare
    def key_or_raise() -> str:
        if (key := resolve_api_key(_ENV_KEY)) is None:
            raise LookupError(_ENV_KEY)
        return key

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        key, longest_stall = await _watching_the_loop(after_keyring_reads(key_or_raise))

    # Assert
    assert key == _KEY
    assert longest_stall < _RESPONSIVE_S


@pytest.mark.asyncio
async def test_a_wait_that_runs_out_says_the_keyring_has_not_answered(
    slow_keyring: SlowKeyring,
) -> None:
    # Prepare
    config = build_test_vibe_config(
        providers=[_PROVIDER], models=[_MODEL], active_model=_MODEL.alias
    )

    # Do: the wait gives up before the 0.5 s read answers.
    with process_keyring_reads().off_loop(on_read=lambda: None):
        with pytest.raises(MissingAPIKeyError) as exc_info:
            await after_keyring_reads(
                config.require_active_provider_api_key, timeout=0.05
            )

    # Assert
    assert exc_info.value.env_key == _ENV_KEY
    assert exc_info.value.keyring_error == "it has not answered yet"
    assert "Unlock the system keyring" in str(exc_info.value)


@pytest.mark.asyncio
async def test_a_model_call_whose_keyring_wait_runs_out_is_not_sent_without_its_key(
    monkeypatch: pytest.MonkeyPatch, slow_keyring: SlowKeyring
) -> None:
    # Prepare: the call's wait gives up before the 0.5 s read answers.
    completion = FakeUtilityCompletion("hello").install(monkeypatch)
    monkeypatch.setattr(
        completion_module,
        "traced_after_keyring_reads",
        functools.partial(traced_after_keyring_reads, timeout=0.05),
    )

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        with pytest.raises(UtilityCompletionError) as exc_info:
            await complete_once(
                provider=_PROVIDER,
                model=_MODEL,
                messages=[LLMMessage(role=Role.user, content="hi")],
                max_tokens=16,
                metadata={"call_type": "secondary_call"},
                transport=CompletionTransport(
                    timeout_s=3.0,
                    retry_budget_s=0,
                    stream_idle_timeout_s=30.0,
                    enable_system_trust_store=True,
                ),
            )

    # Assert
    assert completion.requests == []
    # ``explanation`` is the line a summary shows the user.
    explanation = exc_info.value.explanation or ""
    assert "it has not answered yet" in explanation
    assert "Unlock the system keyring" in explanation


@pytest.mark.asyncio
async def test_a_model_call_whose_keyring_read_failed_is_not_sent_without_its_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: a keyring that cannot be read (a backend that broke).
    def broken(username: str, **_kwargs: object) -> str | None:
        raise RuntimeError("the backend broke")

    monkeypatch.delenv(_ENV_KEY, raising=False)
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", broken)
    completion = FakeUtilityCompletion("hello").install(monkeypatch)

    # Do: the call awaits the read the loop left to a thread, which fails.
    with process_keyring_reads().off_loop(on_read=lambda: None):
        with pytest.raises(UtilityCompletionError) as exc_info:
            await complete_once(
                provider=_PROVIDER,
                model=_MODEL,
                messages=[LLMMessage(role=Role.user, content="hi")],
                max_tokens=16,
                metadata={"call_type": "secondary_call"},
                transport=CompletionTransport(
                    timeout_s=3.0,
                    retry_budget_s=0,
                    stream_idle_timeout_s=30.0,
                    enable_system_trust_store=True,
                ),
            )

    # Assert
    assert completion.requests == []
    assert "the backend broke" in (exc_info.value.explanation or "")


@pytest.mark.asyncio
async def test_a_read_another_caller_left_running_never_fails_a_call_that_reads_no_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: a CLI connection's read of the Mistral key stays unanswered
    # until the test ends; a Desktop connection borrows no CLI sign-in and no
    # ambient Mistral key, so its resolution reads no keyring.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    answer = threading.Event()

    def held_read(
        username: str, *, search_legacy_services: bool, migrate_legacy: bool = True
    ) -> str | None:
        del username, search_legacy_services, migrate_legacy
        answer.wait(timeout=10)
        return "sk-cli-key"

    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", held_read)
    completion = FakeUtilityCompletion("hello").install(monkeypatch)
    mistral = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
    )
    model = ModelConfig(name="mistral-small", provider="mistral", alias="small")

    # Do
    try:
        with process_keyring_reads().off_loop(on_read=lambda: None):
            assert process_keyring_reads().read("MISTRAL_API_KEY") is None
            with connection_api_key_policy(
                allow_cli_oidc=False, allow_ambient_mistral_api_key=False
            ):
                await complete_once(
                    provider=mistral,
                    model=model,
                    messages=[LLMMessage(role=Role.user, content="hi")],
                    max_tokens=16,
                    metadata={"call_type": "secondary_call"},
                    transport=CompletionTransport(
                        timeout_s=3.0,
                        retry_budget_s=0,
                        stream_idle_timeout_s=30.0,
                        enable_system_trust_store=True,
                    ),
                )
            read_still_running = process_keyring_reads().pending("MISTRAL_API_KEY")
    finally:
        answer.set()

    # Assert: sent as before, the other connection's read not in its way.
    assert read_still_running
    [request] = completion.requests
    assert request.credential.token is None


@pytest.mark.asyncio
async def test_a_failed_read_another_caller_left_cached_never_fails_a_call_that_reads_no_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: a CLI connection's read of the Mistral key failed, and the
    # failure is cached; a Desktop connection borrows no CLI sign-in and no
    # ambient Mistral key, so its resolution reads no keyring.
    def broken(username: str, **_kwargs: object) -> str | None:
        raise RuntimeError("the backend broke")

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", broken)
    completion = FakeUtilityCompletion("hello").install(monkeypatch)
    mistral = ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
    )
    model = ModelConfig(name="mistral-small", provider="mistral", alias="small")

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        await after_keyring_reads(
            lambda: process_keyring_reads().read("MISTRAL_API_KEY")
        )
        failure_cached = keyring_utils.keyring_read_failure("MISTRAL_API_KEY")
        with connection_api_key_policy(
            allow_cli_oidc=False, allow_ambient_mistral_api_key=False
        ):
            await complete_once(
                provider=mistral,
                model=model,
                messages=[LLMMessage(role=Role.user, content="hi")],
                max_tokens=16,
                metadata={"call_type": "secondary_call"},
                transport=CompletionTransport(
                    timeout_s=3.0,
                    retry_budget_s=0,
                    stream_idle_timeout_s=30.0,
                    enable_system_trust_store=True,
                ),
            )

    # Assert: sent as before, the other connection's failure not in its way.
    assert failure_cached == "the backend broke"
    [request] = completion.requests
    assert request.credential.token is None


@pytest.mark.asyncio
async def test_a_read_off_the_loop_thread_stays_synchronous(
    slow_keyring: SlowKeyring,
) -> None:
    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        from_a_worker = await asyncio.to_thread(resolve_api_key, _ENV_KEY)

    # Assert
    assert from_a_worker == _KEY
    assert not process_keyring_reads().pending(_ENV_KEY)


@pytest.mark.asyncio
async def test_a_process_that_keeps_no_reads_off_its_loop_reads_synchronously(
    slow_keyring: SlowKeyring,
) -> None:
    # Do: vibe-acp and the CLI never call ``off_loop``.
    key = resolve_api_key(_ENV_KEY)

    # Assert
    assert key == _KEY
    assert slow_keyring.read_threads == [threading.current_thread()]


@pytest.mark.asyncio
async def test_every_server_on_the_loop_is_told_when_a_read_is_done(
    slow_keyring: SlowKeyring,
) -> None:
    # Prepare
    keyring_reads = process_keyring_reads()
    first, second = asyncio.Event(), asyncio.Event()

    # Do
    with (
        keyring_reads.off_loop(on_read=first.set),
        keyring_reads.off_loop(on_read=second.set),
    ):
        resolve_api_key(_ENV_KEY)
        await asyncio.wait_for(asyncio.gather(first.wait(), second.wait()), timeout=5)

    # Assert
    assert not keyring_reads.pending(_ENV_KEY)
    assert len(slow_keyring.read_threads) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error", [NoKeyringError(), RuntimeError("the backend broke")], ids=str
)
async def test_a_read_that_leaves_nothing_cached_is_not_started_again_at_once(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    # Prepare: no keyring backend, which is never cached, or one that raises,
    # cached as a failure until its window ends.
    read_threads: list[threading.Thread] = []

    def unreadable(username: str, **_kwargs: object) -> str | None:
        read_threads.append(threading.current_thread())
        raise error

    monkeypatch.delenv(_ENV_KEY, raising=False)
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", unreadable)
    told: list[None] = []
    read_done = asyncio.Event()

    def on_read() -> None:
        told.append(None)
        read_done.set()

    # Do: the connections told look up again.
    with process_keyring_reads().off_loop(on_read=on_read):
        first = resolve_api_key(_ENV_KEY)
        await asyncio.wait_for(read_done.wait(), timeout=5)
        again = [resolve_api_key(_ENV_KEY) for _ in range(3)]
        await asyncio.sleep(0.1)

    # Assert
    assert first is None
    assert again == [None, None, None]
    assert len(read_threads) == 1
    assert len(told) == 1


@pytest.mark.asyncio
async def test_a_broken_keyring_backend_is_named_rather_than_taken_for_a_missing_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: a backend that raises outside ``KeyringError``.
    def broken(username: str, **_kwargs: object) -> str | None:
        raise RuntimeError("the backend broke")

    monkeypatch.delenv(_ENV_KEY, raising=False)
    monkeypatch.setattr(keyring_utils, "_is_keyring_disabled", lambda: False)
    monkeypatch.setattr(keyring_utils, "_get_uncached_password", broken)
    config = build_test_vibe_config(
        providers=[_PROVIDER], models=[_MODEL], active_model=_MODEL.alias
    )

    # Do: the start's check awaits the read the loop left to a thread.
    with process_keyring_reads().off_loop(on_read=lambda: None):
        with pytest.raises(MissingAPIKeyError) as exc_info:
            await after_keyring_reads(config.require_active_provider_api_key)

    # Assert
    assert exc_info.value.keyring_error == "the backend broke"
