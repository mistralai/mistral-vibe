"""A server that serves a smaller window than it advertises: the session learns it."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import contextlib
import json
from pathlib import Path
import tomllib

import httpx
import pytest
import pytest_asyncio
import respx
import tomli_w

from mistralai_vibe_local_harness.vibe.completion_profile import threshold_bounds
from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from tests.stubs.mistral_responses import mistral_completion
from vibe.app_server._context_limits import PROCESS_CONTEXT_LIMITS
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import AppServerEvent, ServerWarning, StatsUpdated
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.app_server.session import AppServerSession, AppServerTurnError

pytestmark = pytest.mark.both_paths

# What a MAIS 2026.11 install advertises for ministral-3b; it serves 16,384.
_ADVERTISED_WINDOW = 131_072

# The largest request the server of the second test takes: Vibe's prompt in
# these tests is about 48 kB.
_SERVED_REQUEST_BYTES = 120_000

# Harmattan's refusal when vLLM rejects a prompt over the served window: it
# states no limit.
_HARMATTAN_TOO_LONG = {
    "object": "error",
    "message": "The prompt exceeds the model's context limit. Reduce the prompt length.",
    "type": "invalid_request_prompt_too_long",
    "param": None,
    "code": "3059",
}


def _reply(content: str) -> httpx.Response:
    chunk = mistral_completion(content, prompt_tokens=100, completion_tokens=5)
    chunk["object"] = "chat.completion.chunk"
    choice = chunk["choices"][0]
    message = choice.pop("message")
    message.pop("tool_calls")
    choice["delta"] = message
    body = b"data: " + json.dumps(chunk).encode() + b"\n\ndata: [DONE]"
    return httpx.Response(
        200,
        stream=httpx.ByteStream(stream=body),
        headers={"Content-Type": "text/event-stream"},
    )


@pytest.fixture
def advertised_window(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][0]["max_context_length"] = _ADVERTISED_WINDOW
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@contextlib.asynccontextmanager
async def _session(
    process_services: ProcessServices,
) -> AsyncIterator[AppServerSession]:
    """A session on a connection of its own; a connection owns one session."""
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()
        try:
            yield session
        finally:
            await session.close()
    finally:
        await connection.host.close()


@pytest_asyncio.fixture
async def advertised_window_session(
    advertised_window: None,
    backend_contract_mistral_api: respx.Route,
    process_services: ProcessServices,
) -> AsyncIterator[AppServerSession]:
    async with _session(process_services) as session:
        yield session


async def _run_turn(
    session: AppServerSession, message: str
) -> tuple[str | None, list[ServerWarning]]:
    warnings: list[ServerWarning] = []
    explained = asyncio.Event()

    def observe(event: AppServerEvent) -> None:
        if isinstance(event, ServerWarning):
            warnings.append(event)
            if event.params.warning.code == "context_window_too_small":
                explained.set()

    async def follow_notices() -> None:
        async for event in session.events():
            observe(event)

    notices = asyncio.create_task(follow_notices())
    try:
        try:
            async for event in session.act(message):
                observe(event)
        except AppServerTurnError as failure:
            code = failure.error.code
            if code is None:
                raise
            if code.startswith("compaction_"):
                await explained.wait()
            return code, warnings

        [learned] = _learned_windows()
        while (
            session.resources.runtime.context_window
            != threshold_bounds(learned).default
        ):
            await asyncio.sleep(0)
        return None, warnings
    finally:
        notices.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await notices


def _learned_windows() -> list[int]:
    return sorted(PROCESS_CONTEXT_LIMITS.learned().values())


@pytest.mark.asyncio
async def test_a_window_too_small_for_vibes_prompt_is_learned_and_explained(
    backend_contract_mistral_api: respx.Route,
    advertised_window_session: AppServerSession,
) -> None:
    """*Prepare*: A model advertised at 131,072 tokens on a server that refuses
    every request as over its context limit, as MAIS does for ministral-3b, whose
    window is smaller than Vibe's own prompt.
    *Do*: Run a one-word turn.
    *Assert*: The turn fails as too long, the session learns a window well under
    the advertised one, and it tells the user to switch to a larger model.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=httpx.Response(400, json=_HARMATTAN_TOO_LONG)
    )

    # Do
    code, warnings = await _run_turn(advertised_window_session, "hello")

    # Assert
    assert code is not None and code.startswith("compaction_")
    [learned] = _learned_windows()
    assert learned < _ADVERTISED_WINDOW // 4
    too_small = [
        warning.params.warning
        for warning in warnings
        if warning.params.warning.code == "context_window_too_small"
    ]
    assert len(too_small) == 1
    assert "mistral-vibe-cli-latest" in too_small[0].message
    assert "larger context window" in too_small[0].message


@pytest.mark.asyncio
@pytest.mark.usefixtures("advertised_window")
async def test_a_new_session_runs_on_the_learned_window(
    backend_contract_mistral_api: respx.Route, process_services: ProcessServices
) -> None:
    """*Prepare*: The same server, which refuses a request of more than about
    2.5 times Vibe's prompt and answers anything smaller.
    *Do*: Run a turn with a long message, then open a new session on the same
    server and model and run a short turn.
    *Assert*: The first session compacts and answers; the new session compacts
    where the window the first one learned says, which leaves Vibe's prompt room, so no
    switch is suggested.
    """
    # Prepare
    long_message = "Remember this log line. " * 3_500

    def respond(request: httpx.Request) -> httpx.Response:
        if len(request.content) > _SERVED_REQUEST_BYTES:
            return httpx.Response(400, json=_HARMATTAN_TOO_LONG)
        return _reply("done")

    backend_contract_mistral_api.mock(side_effect=respond)
    async with _session(process_services) as first:
        code, warnings = await _run_turn(first, long_message)
    [learned] = _learned_windows()

    # Do
    async with _session(process_services) as session:
        events = [event async for event in session.act("hello")]

    # Assert
    assert code is None
    assert learned < _ADVERTISED_WINDOW // 2
    # The window a client shows is where the session compacts.
    shown = {
        event.params.context_window
        for event in events
        if isinstance(event, StatsUpdated)
    }
    assert shown == {threshold_bounds(learned).default}
    assert not any(
        warning.params.warning.code == "context_window_too_small"
        for warning in warnings
    )


@pytest.mark.asyncio
async def test_a_limit_the_refusal_states_is_learned_as_stated(
    backend_contract_mistral_api: respx.Route,
    advertised_window_session: AppServerSession,
) -> None:
    """*Prepare*: A server that refuses the same long request, saying in Mistral's
    words that the model's context is 40,000 tokens.
    *Do*: Run a turn with a long message.
    *Assert*: The session learns 40,000 tokens, not a step below the request.
    """
    # Prepare
    long_message = "Remember this log line. " * 3_500

    def respond(request: httpx.Request) -> httpx.Response:
        if len(request.content) > _SERVED_REQUEST_BYTES:
            return httpx.Response(
                400,
                json={
                    "object": "error",
                    "message": "Prompt contains 41000 tokens and 0 draft tokens,"
                    " too large for model with 40000 maximum context length",
                    "type": "invalid_request_message_error",
                    "param": None,
                    "code": "3051",
                },
            )
        return _reply("done")

    backend_contract_mistral_api.mock(side_effect=respond)

    # Do
    _ = await _run_turn(advertised_window_session, long_message)

    # Assert
    assert _learned_windows() == [40_000]
