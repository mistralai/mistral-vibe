"""Smart Approve decided in the app server, end to end, on both paths.

A Session in Smart Approve mode with ``smart_approve_in_app_server`` on runs
each gated call through the app server's classifier: a safe call runs on its
own and shows why, a first risky call fails back to the model, and its repeat
asks the user. The model calls the provider sees are the agent's and the
classifier's, in order.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import json
from pathlib import Path
import tomllib
from typing import Any
from uuid import uuid4

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import CallbackRequested
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    CompletedEffectState,
    FailedEffectState,
    PublicEffectEntry,
)
from vibe.app_server.protocol import ClientCapabilities, SessionOptions

_SAFE = '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "prints text"}'
_RISKY = '{"safe": false, "risk_level": "high", "user_authorization": "unknown", "reason": "Writes outside the project"}'

pytestmark = pytest.mark.both_paths


@pytest.fixture
def smart_approve_in_app_server(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["smart_approve_available"] = True
    config["smart_approve_in_app_server"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_in_app_server")
async def test_a_safe_call_runs_on_its_own_and_says_why(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session in Smart Approve mode; the classifier judges the call safe.
    *Do*: Run a Turn whose model calls ``bash`` once.
    *Assert*: No approval is asked, the call runs, and its result shows
        "Auto-approved: prints text".
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "printf ok"),
            backend_contract_mistral_response(_SAFE),
            backend_contract_mistral_response("done"),
        ]
    )
    connection = await _connect(tmp_path, process_services)
    try:
        session = await connection.host.open_session()

        # Do
        callbacks = [
            event
            async for event in session.act("print ok")
            if isinstance(event, CallbackRequested)
        ]

        # Assert
        effect = _effect(session.history)
        assert callbacks == []
        assert isinstance(effect.state, CompletedEffectState)
        assert effect.state.display is not None
        assert effect.state.display.approval_note == "Auto-approved: prints text"
        assert backend_contract_mistral_api.call_count == 3
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_in_app_server")
async def test_a_risky_call_fails_back_then_its_repeat_asks_the_user(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: The classifier judges the call risky, twice.
    *Do*: Run a Turn whose model calls the same command twice; approve when asked.
    *Assert*: The first call fails back with Smart Approve's reason, without a
        prompt; the repeat asks the user once with the reason, and runs.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "printf x", call_id="b1"),
            backend_contract_mistral_response(_RISKY),
            _bash_call(backend_contract_mistral_response, "printf x", call_id="b2"),
            backend_contract_mistral_response(_RISKY),
            backend_contract_mistral_response("done"),
        ]
    )
    connection = await _connect(tmp_path, process_services)
    try:
        session = await connection.host.open_session()

        # Do
        reasons: list[str | None] = []
        async for event in session.act("print x"):
            if not isinstance(event, CallbackRequested):
                continue
            detail = event.callback.detail
            assert isinstance(detail, ApprovalCallbackDetail)
            reasons.append(detail.reason)
            await session.respond_to_callback(
                event.callback.callback_id,
                ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                ),
            )

        # Assert
        first, second = [
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(first.state, FailedEffectState)
        assert first.state.error.message.startswith(
            "Smart approve blocked this action: Writes outside the project."
        )
        assert reasons == ["Writes outside the project"]
        assert isinstance(second.state, CompletedEffectState)
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_in_app_server")
async def test_parallel_tool_calls_are_classified_in_parallel(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A model turn that emits two ``bash`` calls together, and a
        classifier endpoint that holds each classification until both are in flight.
    *Do*: Run the Turn on the app-server Smart Approve path.
    *Assert*: Both classifications overlap, neither times out, and both tools run.
    """
    # Prepare
    in_flight = 0
    most_at_once = 0
    both_in_flight = asyncio.Event()
    turn_calls = 0

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, most_at_once, turn_calls
        body = json.loads(request.content)
        is_classifier = any(
            message.get("role") == "system"
            and "security classifier" in str(message.get("content", "")).lower()
            for message in body.get("messages", [])
        )
        if is_classifier:
            in_flight += 1
            most_at_once = max(most_at_once, in_flight)
            if in_flight >= 2:
                both_in_flight.set()
            await asyncio.wait_for(both_in_flight.wait(), timeout=2.0)
            in_flight -= 1
            return backend_contract_mistral_response(_SAFE)
        turn_calls += 1
        if turn_calls == 1:
            return backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "b1",
                        "index": 0,
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps({
                                "command": "printf one",
                                "timeout_seconds": 5,
                            }),
                        },
                    },
                    {
                        "id": "b2",
                        "index": 1,
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps({
                                "command": "printf two",
                                "timeout_seconds": 5,
                            }),
                        },
                    },
                ],
            )
        return backend_contract_mistral_response("done")

    backend_contract_mistral_api.mock(side_effect=handle)
    connection = await _connect(tmp_path, process_services)
    try:
        session = await connection.host.open_session()

        # Do
        callbacks = [
            event
            async for event in session.act("print one and two")
            if isinstance(event, CallbackRequested)
        ]

        # Assert
        effects = [
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        ]
        assert most_at_once == 2
        assert callbacks == []
        assert len(effects) == 2
        assert all(isinstance(effect.state, CompletedEffectState) for effect in effects)
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.one_path
@pytest.mark.usefixtures("smart_approve_in_app_server")
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize(
    ("folder", "held"),
    [
        pytest.param("/tmp", False, id="tmp"),
        pytest.param("{workspace}", False, id="workspace"),
        pytest.param("/opt/vibe-outside", True, id="outside"),
    ],
)
async def test_only_a_redirect_outside_the_roots_asks_on_both_runtimes(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
    runtime: str,
    folder: str,
    held: bool,
) -> None:
    """*Prepare*: A Session in Smart Approve mode on each runtime; the
        classifier judges the call safe.
    *Do*: Run a Turn whose model redirects ``echo`` to ``/tmp``, to the
        workspace, or to a folder outside both; refuse when asked.
    *Assert*: Only the write outside the writable roots and the temporary
        directories asks the user, the same on both runtimes.
    """
    # Prepare
    if runtime == "target":
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    else:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
    target = f"{folder.format(workspace=tmp_path)}/vibe-{uuid4().hex}.txt"
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, f"echo hi > {target}"),
            backend_contract_mistral_response(_SAFE),
            backend_contract_mistral_response("done"),
        ]
    )
    connection = await _connect(tmp_path, process_services)
    try:
        session = await connection.host.open_session()

        # Do
        reasons: list[str | None] = []
        async for event in session.act("write hi"):
            if not isinstance(event, CallbackRequested):
                continue
            detail = event.callback.detail
            assert isinstance(detail, ApprovalCallbackDetail)
            reasons.append(detail.reason)
            await session.respond_to_callback(
                event.callback.callback_id,
                ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.DENY)
                ),
            )

        # Assert
        effect = _effect(session.history)
        if held:
            assert len(reasons) == 1
            assert "outside the session's writable roots" in (reasons[0] or "")
            assert isinstance(effect.state, FailedEffectState)
        else:
            assert reasons == []
            assert isinstance(effect.state, CompletedEffectState)
    finally:
        await connection.host.close()
        Path(target).unlink(missing_ok=True)


@pytest.mark.asyncio
@pytest.mark.one_path
@pytest.mark.usefixtures("smart_approve_in_app_server")
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_guard_prompt_offers_no_remembering_answer_on_both_runtimes(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
    runtime: str,
) -> None:
    """*Prepare*: A Session in Smart Approve mode on each runtime; the
        classifier judges the call safe.
    *Do*: Run a Turn whose model redirects ``echo`` outside the writable roots,
        approve its prompt, then run the same call again.
    *Assert*: Both calls ask the user, and neither prompt offers to remember
        the answer, the same on both runtimes.
    """
    # Prepare
    if runtime == "target":
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    else:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
    command = f"echo hi > /opt/vibe-outside/vibe-{uuid4().hex}.txt"
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command, call_id="b1"),
            backend_contract_mistral_response(_SAFE),
            backend_contract_mistral_response("done"),
            _bash_call(backend_contract_mistral_response, command, call_id="b2"),
            backend_contract_mistral_response(_SAFE),
            backend_contract_mistral_response("done again"),
        ]
    )
    connection = await _connect(tmp_path, process_services)
    try:
        session = await connection.host.open_session()

        # Do
        prompts: list[ApprovalCallbackDetail] = []
        for message in ("write hi", "write it again"):
            async for event in session.act(message):
                if not isinstance(event, CallbackRequested):
                    continue
                detail = event.callback.detail
                assert isinstance(detail, ApprovalCallbackDetail)
                prompts.append(detail)
                await session.respond_to_callback(
                    event.callback.callback_id,
                    ApprovalCallbackOutput(
                        decision=ApprovalDecision(type=ApprovalDecisionType.APPROVE)
                    ),
                )

        # Assert
        assert len(prompts) == 2
        for detail in prompts:
            assert "outside the session's writable roots" in (detail.reason or "")
            assert ApprovalDecisionType.APPROVE_FOR_SESSION not in detail.choices
            assert ApprovalDecisionType.APPROVE_PERMANENTLY not in detail.choices
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.one_path
@pytest.mark.usefixtures("smart_approve_in_app_server")
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize(
    ("tool", "arguments", "permissions"),
    [
        pytest.param(
            "todo", {"action": "read"}, {"todo": {"permission": "ask"}}, id="todo"
        ),
        pytest.param(
            "start_session",
            {
                "prompt": "Fix the flaky test",
                "placement": "current_checkout",
                "link": "attached",
            },
            {},
            id="start_session",
        ),
    ],
)
async def test_a_vibe_tool_its_rules_ask_about_asks_the_user_on_both_runtimes(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    process_services: ProcessServices,
    runtime: str,
    tool: str,
    arguments: dict[str, str],
    permissions: dict[str, Any],
) -> None:
    """*Prepare*: A Session in Smart Approve mode on each runtime; the rules
        ask about ``start_session`` by default, and about ``todo`` once
        configured to; the classifier would judge either safe.
    *Do*: Run a Turn whose model calls the tool; refuse when asked.
    *Assert*: The user is asked once and the classifier never runs, the same
        on both runtimes.
    """
    # Prepare
    if runtime == "target":
        monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    else:
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", raising=False)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.setdefault("tools", {}).update(permissions)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    classified = 0
    turn_calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal classified, turn_calls
        body = json.loads(request.content)
        if any(
            message.get("role") == "system"
            and "security classifier" in str(message.get("content", "")).lower()
            for message in body.get("messages", [])
        ):
            classified += 1
            return backend_contract_mistral_response(_SAFE)
        turn_calls += 1
        if turn_calls == 1:
            return backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "t1",
                        "index": 0,
                        "function": {"name": tool, "arguments": json.dumps(arguments)},
                    }
                ],
            )
        return backend_contract_mistral_response("done")

    target_model.mock(side_effect=handle)
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=[tool], agent="smart-approve"
        ),
        capabilities=ClientCapabilities(
            callback_kinds=["approval"], session_spawn=True
        ),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()

        # Do
        asked: list[str] = []
        async for event in session.act("go"):
            if not isinstance(event, CallbackRequested):
                continue
            asked.append(event.callback.callback_id)
            await session.respond_to_callback(
                event.callback.callback_id,
                ApprovalCallbackOutput(
                    decision=ApprovalDecision(type=ApprovalDecisionType.DENY)
                ),
            )

        # Assert
        assert len(asked) == 1
        assert classified == 0
        assert isinstance(_effect(session.history).state, FailedEffectState)
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("in_app_server", [True, False], ids=["app-server", "harness"])
@pytest.mark.parametrize("model", ["mistral-5-0-flash", "mistral-5-0-nano"])
async def test_on_mistral_5_the_classifier_sends_no_temperature_or_top_p(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    in_app_server: bool,
    model: str,
) -> None:
    """*Prepare*: A Session in Smart Approve mode whose classifier runs on Mistral
        5 Flash or Nano, which refuse any temperature or top_p other than 1.0
        (HTTP 400, code 3051), in the app server or in the local runtime.
    *Do*: Run a Turn whose model calls ``bash`` once.
    *Assert*: The classifier request names the model and sends neither a
        temperature nor a top_p.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["smart_approve_available"] = True
    config["smart_approve_in_app_server"] = in_app_server
    config["models"].append({"name": model, "provider": "mistral", "alias": "m5"})
    config["utility_models"] = {"smart_approve": "m5"}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    classifier_bodies: list[dict[str, Any]] = []
    turn_calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal turn_calls
        body = json.loads(request.content)
        if any(
            message.get("role") == "system"
            and "security classifier" in str(message.get("content", "")).lower()
            for message in body.get("messages", [])
        ):
            classifier_bodies.append(body)
            return backend_contract_mistral_response(_SAFE)
        turn_calls += 1
        if turn_calls == 1:
            return _bash_call(backend_contract_mistral_response, "printf ok")
        return backend_contract_mistral_response("done")

    backend_contract_mistral_api.mock(side_effect=handle)
    connection = await _connect(tmp_path, process_services)
    try:
        session = await connection.host.open_session()

        # Do
        async for _ in session.act("print ok"):
            pass

        # Assert
        [body] = classifier_bodies
        assert body["model"] == model
        assert "temperature" not in body
        assert "top_p" not in body
    finally:
        await connection.host.close()


_SAMPLING_REFUSED = {
    "object": "error",
    "message": "temperature/top_p must be omitted or 1.0",
    "type": "invalid_request_message_error",
    "param": None,
    "code": "3051",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("in_app_server", [True, False], ids=["app-server", "harness"])
async def test_a_model_that_refuses_sampling_is_classified_without_it(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    in_app_server: bool,
) -> None:
    """*Prepare*: A Session in Smart Approve mode whose classifier runs on a model
        no table knows, which refuses any temperature or top_p (HTTP 400, code
        3051), in the app server or in the local runtime.
    *Do*: Run a Turn whose model calls ``bash`` twice, one call after the other.
    *Assert*: The first classification is sent again without temperature and
        top_p, the second is sent without them at once, and both calls run with
        no approval asked.
    """
    # Prepare
    model = f"mistral-next-{uuid4().hex[:8]}"
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["smart_approve_available"] = True
    config["smart_approve_in_app_server"] = in_app_server
    config["models"].append({"name": model, "provider": "mistral", "alias": "next"})
    config["utility_models"] = {"smart_approve": "next"}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    sampled: list[bool] = []
    turn_calls = 0

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal turn_calls
        body = json.loads(request.content)
        if any(
            message.get("role") == "system"
            and "security classifier" in str(message.get("content", "")).lower()
            for message in body.get("messages", [])
        ):
            sampled.append("temperature" in body or "top_p" in body)
            if sampled[-1]:
                return httpx.Response(400, json=_SAMPLING_REFUSED)
            return backend_contract_mistral_response(_SAFE)
        turn_calls += 1
        if turn_calls == 1:
            return _bash_call(backend_contract_mistral_response, "printf one")
        if turn_calls == 2:
            return _bash_call(
                backend_contract_mistral_response, "printf two", call_id="b2"
            )
        return backend_contract_mistral_response("done")

    backend_contract_mistral_api.mock(side_effect=handle)
    connection = await _connect(tmp_path, process_services)
    try:
        session = await connection.host.open_session()

        # Do
        callbacks = [
            event
            async for event in session.act("print one, then two")
            if isinstance(event, CallbackRequested)
        ]

        # Assert
        effects = [
            entry for entry in session.history if isinstance(entry, PublicEffectEntry)
        ]
        assert sampled == [True, False, False]
        assert callbacks == []
        assert len(effects) == 2
        assert all(isinstance(effect.state, CompletedEffectState) for effect in effects)
    finally:
        await connection.host.close()


async def _connect(tmp_path: Path, process_services: ProcessServices):
    return await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], agent="smart-approve"
        ),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )


def _bash_call(
    response: Callable[..., httpx.Response], command: str, *, call_id: str = "b1"
) -> httpx.Response:
    return response(
        "",
        tool_calls=[
            {
                "id": call_id,
                "index": 0,
                "function": {
                    "name": "bash",
                    "arguments": json.dumps({"command": command, "timeout_seconds": 5}),
                },
            }
        ],
    )


def _effect(history: Any) -> PublicEffectEntry:
    return next(entry for entry in history if isinstance(entry, PublicEffectEntry))
