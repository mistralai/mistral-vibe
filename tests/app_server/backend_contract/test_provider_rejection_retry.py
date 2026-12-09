"""A model request the provider rejected offers a retry on both runtimes."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
import json
from pathlib import Path
import re
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
import respx

from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    refused,
    until_idle,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    ATTACHMENTS_NOT_RESENT,
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    PublicError,
    PublicTurn,
    PublicTurnStatus,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    NOTHING_TO_RETRY_REASON,
    AgentConfig,
    ClientCapabilities,
    ProtocolErrorCode,
    SessionOptions,
    SessionStartParams,
    SessionStartResponse,
    TurnRetryParams,
    TurnRetryResponse,
    TurnStartParams,
    TurnStartResponse,
)
from vibe.utils.retry_prompt import build_retry_prompt, is_retry_prompt

pytestmark = pytest.mark.one_path


@pytest.fixture(params=["false", "true"], ids=["local", "target"])
def runtime(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", request.param)
    return request.param


@pytest_asyncio.fixture
async def session(
    runtime: str,
    tmp_path: Path,
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[tuple[AppServerClient, str]]:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        yield client, started.state.session.id
    finally:
        await client.close()


async def _retry(
    client: AppServerClient, session_id: str, failed: str, route: str
) -> None:
    if route == "turn/retry":
        await client.request(
            "turn/retry",
            TurnRetryParams(session_id=session_id, expected_turn_id=failed),
        )
        return
    # What the CLI's `/retry` sends: an injected turn carrying the retry prompt.
    await client.request(
        "turn/start",
        TurnStartParams(
            session_id=session_id,
            message=[TextContentBlock(text=build_retry_prompt(""))],
            injected=True,
        ),
    )


async def _failed_turn(client: AppServerClient, session_id: str) -> str:
    started = TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hi")]
            ),
        )
    )
    await until_idle(client, session_id)
    return started.turn.id


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 404, 422])
async def test_a_turn_the_provider_rejected_offers_a_retry_and_the_retry_runs(
    status: int,
    session: tuple[AppServerClient, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    client, session_id = session
    target_model.mock(
        return_value=httpx.Response(status, json={"message": "invalid request"})
    )
    failed = await _failed_turn(client, session_id)
    latest = (await read_session(client, session_id)).state.latest_turn
    assert latest is not None
    target_model.mock(return_value=backend_contract_mistral_response("recovered"))

    # Do
    retried = TurnRetryResponse.model_validate(
        await client.request(
            "turn/retry",
            TurnRetryParams(session_id=session_id, expected_turn_id=failed),
        )
    )
    await until_idle(client, session_id)

    # Assert
    assert latest.retryable
    assert retried.turn.id != failed


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_a_turn_the_provider_refused_the_credentials_of_offers_no_retry(
    status: int, session: tuple[AppServerClient, str], target_model: respx.Route
) -> None:
    # Prepare
    client, session_id = session
    target_model.mock(
        return_value=httpx.Response(status, json={"message": "unauthorized"})
    )
    failed = await _failed_turn(client, session_id)

    # Do
    error = await refused(
        client.request(
            "turn/retry",
            TurnRetryParams(session_id=session_id, expected_turn_id=failed),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"reason": NOTHING_TO_RETRY_REASON}
    latest = (await read_session(client, session_id)).state.latest_turn
    assert latest is not None
    assert not latest.retryable


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["turn/retry", "turn/start"])
@pytest.mark.parametrize("status", [400, 404, 422])
async def test_a_retry_after_a_rejection_sends_the_users_message_again(
    route: str,
    status: int,
    runtime: str,
    session: tuple[AppServerClient, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # The local runtime's requests are not captured by this route.
    if runtime != "true":
        pytest.skip("local requests are not captured by the target route")
    # Prepare
    client, session_id = session
    target_model.mock(
        return_value=httpx.Response(status, json={"message": "invalid request"})
    )
    failed = await _failed_turn(client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("recovered"))

    # Do
    await _retry(client, session_id, failed, route)
    await until_idle(client, session_id)

    # Assert
    retry_request = json.loads(target_model.calls.last.request.content)["messages"]
    users = [m["content"] for m in retry_request if m["role"] == "user"]
    assert sum(len(re.findall(r"(?:^|\n)hi(?:\n|$)", str(c))) for c in users) == 1
    assert "recovered" in (await read_session(client, session_id)).model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["turn/retry", "turn/start"])
async def test_a_retry_after_a_400_that_followed_a_tool_call_does_not_repeat_the_message(
    route: str,
    runtime: str,
    session: tuple[AppServerClient, str],
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # The message is still in the model's context: the runtime removed nothing.
    if runtime != "true":
        pytest.skip("local requests are not captured by the target route")
    # Prepare
    client, session_id = session
    (tmp_path / "workspace" / "notes.txt").write_text("notes")
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": json.dumps({"path": "notes.txt"}),
                        },
                    }
                ],
            ),
            httpx.Response(400, json={"message": "invalid request"}),
        ]
    )
    failed = await _failed_turn(client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("recovered"))

    # Do
    await _retry(client, session_id, failed, route)
    await until_idle(client, session_id)

    # Assert
    retry_request = json.loads(target_model.calls.last.request.content)["messages"]
    users = [str(m["content"]) for m in retry_request if m["role"] == "user"]
    assert sum(len(re.findall(r"(?:^|\n)hi(?:\n|$)", c)) for c in users) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["turn/retry", "turn/start"])
async def test_a_second_retry_after_another_400_still_sends_the_users_message(
    route: str,
    runtime: str,
    session: tuple[AppServerClient, str],
    target_model: respx.Route,
) -> None:
    if runtime != "true":
        pytest.skip("local requests are not captured by the target route")
    # Prepare
    client, session_id = session
    target_model.mock(
        return_value=httpx.Response(400, json={"message": "invalid request"})
    )
    failed = await _failed_turn(client, session_id)
    await _retry(client, session_id, failed, route)
    await until_idle(client, session_id)
    second = (await read_session(client, session_id)).state.latest_turn
    assert second is not None

    # Do
    await _retry(client, session_id, second.id, route)
    await until_idle(client, session_id)

    # Assert
    messages = json.loads(target_model.calls.last.request.content)["messages"]
    users = [str(m["content"]) for m in messages if m["role"] == "user"]
    assert sum(len(re.findall(r"(?:^|\n)hi(?:\n|$)", c)) for c in users) == 1
    assert sum(c.count(_RETRY_PROMPT_START) for c in users) == 1


def _rejected_turn(input_entry_id: str = "e1") -> PublicTurn:
    return PublicTurn(
        id="t1",
        session_id="s1",
        status=PublicTurnStatus.FAILED,
        input_entry_id=input_entry_id,
        started_at=1,
        error=PublicError(
            code="backend_error", message="x", details={"status_code": 400}
        ),
    )


def _adapter_whose_history_is(
    *entries: Mapping[str, object],
) -> UnifiedHarnessBackendAdapter:
    history = SimpleNamespace(entries=list(entries))
    state = SimpleNamespace(history=history)
    read = SimpleNamespace(snapshot=SimpleNamespace(state=state))
    return cast(
        UnifiedHarnessBackendAdapter,
        SimpleNamespace(
            runtime_host=SimpleNamespace(runtime_type="target"),
            session_id="s1",
            _session=SimpleNamespace(read=AsyncMock(return_value=read)),
        ),
    )


_RETRY_PROMPT_START = "interrupted before it finished"
_IMAGE = {"type": "image", "uri": "data:image/png;base64,AA", "mediaType": "image/png"}
_FILE = {
    "type": "resource",
    "resource": {"kind": "embedded", "uri": "file:///notes.txt", "text": "notes"},
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ([{"type": "text", "text": "hi"}], ["hi"]),
        (
            [{"type": "text", "text": "what is this?"}, _IMAGE],
            ["what is this?", ATTACHMENTS_NOT_RESENT],
        ),
        ([_IMAGE], [ATTACHMENTS_NOT_RESENT]),
        (
            [{"type": "text", "text": "read this"}, _FILE],
            ["read this", ATTACHMENTS_NOT_RESENT],
        ),
        ([{"type": "text", "text": ""}], []),
    ],
    ids=["text", "text and image", "image only", "text and file", "empty text"],
)
async def test_a_rejected_message_is_resent_with_a_note_about_its_attachments(
    content: list[dict[str, object]], expected: list[str]
) -> None:
    # Prepare
    adapter = _adapter_whose_history_is({
        "id": "e1",
        "type": "message",
        "turnId": "t1",
        "role": "user",
        "content": content,
    })

    # Do
    blocks = await UnifiedHarnessBackendAdapter._input_the_runtime_removed(
        adapter, _rejected_turn()
    )

    # Assert
    assert [block.text for block in blocks] == expected


def _user(entry_id: str, text: str, turn_id: str = "t1") -> dict[str, object]:
    return {
        "id": entry_id,
        "type": "message",
        "turnId": turn_id,
        "role": "user",
        "content": [{"type": "text", "text": text}],
    }


_ANSWER = {"id": "e9", "type": "message", "turnId": "t1", "role": "assistant"}
_TOOL_CALL = {"id": "e9", "type": "effect", "turnId": "t1"}
_COMPACTION = {"id": "e9", "type": "checkpoint", "turnId": "t1"}
_NOTICE = {"id": "e9", "type": "notice", "turnId": "t1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "after",
    [_ANSWER, _TOOL_CALL, _COMPACTION],
    ids=["answer", "tool call", "compaction"],
)
async def test_a_message_the_runtime_kept_is_not_resent(
    after: dict[str, object],
) -> None:
    # Prepare
    adapter = _adapter_whose_history_is(_user("e1", "hi"), after)

    # Do
    blocks = await UnifiedHarnessBackendAdapter._input_the_runtime_removed(
        adapter, _rejected_turn()
    )

    # Assert
    assert blocks == []


@pytest.mark.asyncio
async def test_a_message_followed_by_steering_and_notices_is_resent_alone() -> None:
    # The runtime replaces the Turn's first message whatever was delivered after it.
    # Prepare
    adapter = _adapter_whose_history_is(
        _user("e1", "hi"), _user("e2", "and also this"), _NOTICE
    )

    # Do
    blocks = await UnifiedHarnessBackendAdapter._input_the_runtime_removed(
        adapter, _rejected_turn(input_entry_id="e2")
    )

    # Assert
    assert [block.text for block in blocks] == ["hi"]


@pytest.mark.asyncio
async def test_a_retry_with_no_entries_of_its_own_resends_the_last_turns_message() -> (
    None
):
    # Prepare
    adapter = _adapter_whose_history_is(_user("e1", "hi", turn_id="t0"))

    # Do
    blocks = await UnifiedHarnessBackendAdapter._input_the_runtime_removed(
        adapter, _rejected_turn()
    )

    # Assert
    assert [block.text for block in blocks] == ["hi"]


def test_the_retry_prompt_the_cli_sends_is_recognised() -> None:
    golden = Path(__file__).parents[3] / "client-e2e/goldens/slash_command/retry"
    requests = json.loads((golden / "requests.json").read_text())
    sent = [
        request["params"]["message"][0]["text"]
        for request in requests
        if request.get("method") == "turn/start" and request["params"].get("injected")
    ]

    assert sent
    assert all(is_retry_prompt(text) for text in sent)


@pytest.mark.asyncio
async def test_an_injected_turn_that_is_not_a_retry_after_a_400_gets_no_resend(
    runtime: str,
    session: tuple[AppServerClient, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    if runtime != "true":
        pytest.skip("local requests are not captured by the target route")
    # Prepare
    client, session_id = session
    target_model.mock(
        return_value=httpx.Response(400, json={"message": "invalid request"})
    )
    await _failed_turn(client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("done"))

    # Do
    await client.request(
        "turn/start",
        TurnStartParams(
            session_id=session_id,
            message=[TextContentBlock(text="<vibe_warning>Keep going.</vibe_warning>")],
            injected=True,
        ),
    )
    await until_idle(client, session_id)

    # Assert
    messages = json.loads(target_model.calls.last.request.content)["messages"]
    users = [str(m["content"]) for m in messages if m["role"] == "user"]
    assert not any(re.search(r"(?:^|\n)hi(?:\n|$)", c) for c in users)
