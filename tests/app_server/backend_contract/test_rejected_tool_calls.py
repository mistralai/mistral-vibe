"""No tool call the model makes can leave its Session unusable.

The model may send any arguments. The Runtime rejects the ones that miss a
tool's input schema and tells the model, and the Session must go on as before:
it reads, survives a restart, resumes, takes the user's next message and lists.
The invalid arguments come from each offered tool's own schema, as the model
received it: each breaks one constraint, at any depth, so a tool added later is
covered too.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, cast

import httpx
from jsonschema import Draft202012Validator
import pytest
import respx

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_client,
    connect_backend_contract_host,
    read_session,
    stop_session,
    until_idle,
)
from vibe.app_server import _unified_harness_backend_adapter as adapter_module
from vibe.app_server._client_provided_tools import (
    ClientToolCall,
    ClientToolDefinition,
    ClientToolResult,
    ClientTools,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server.client import AppServerClient
from vibe.app_server.events import TurnCompleted
from vibe.app_server.models import (
    PublicCallbackEntry,
    PublicHistoryEntry,
    PublicMessageEntry,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    SessionListParams,
    SessionListResponse,
    SessionOptions,
    SessionResumeParams,
    SessionResumeResponse,
    SessionStartParams,
    SessionStartResponse,
    TurnEnqueueParams,
    TurnStartParams,
)
from vibe.app_server.session import AppServerSession, AppServerTurnError

pytestmark = pytest.mark.both_paths

_CLIENT_TOOL = ClientToolDefinition(
    namespace="sandbox",
    name="lookup",
    model_access="both",
    input_schema={
        "type": "object",
        "properties": {
            "ids": {"type": "array", "items": {"type": "string"}, "minItems": 2}
        },
        "required": ["ids"],
        "additionalProperties": False,
    },
)

_ONE_OPTION_QUESTION: dict[str, object] = {
    "questions": [
        {
            "question": "Do you approve this reply?",
            "header": "Reply",
            "options": [{"label": "Post it"}, {"label": "Change it"}],
        },
        {
            "question": "Does the draft read right?",
            "header": "Draft",
            "options": [{"label": "See the draft below"}],
        },
    ]
}
_FOOTER_NOTE_AS_QUESTION: dict[str, object] = {
    "questions": [
        {"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]},
        {"footerNote": "Context: the design owner found the root cause."},
    ]
}
_VALID_QUESTION: dict[str, Any] = {
    "questions": [
        {"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}
    ]
}
_KNOWN_BREAKERS: dict[str, list[object]] = {
    "ask_user_question": [
        _ONE_OPTION_QUESTION,
        _FOOTER_NOTE_AS_QUESTION,
        {"questions": '[{"question": "Ship it?"}]'},
        {"questions": []},
        {**_VALID_QUESTION, "title": "A key the schema does not have"},
        {
            "questions": [
                {**_VALID_QUESTION["questions"][0], "kind": "A key it does not have"}
            ]
        },
    ]
}

_OFFERED = [
    "ask_user_question",
    "bash",
    "read_file",
    "write_file",
    "edit",
    "run_typescript",
    "todo",
    "cron",
    "skill",
    "wait",
    "create_goal",
    "update_goal",
    "unified_harness_scratchpad",
    "search_tool_functions",
    "send_to_session",
    "request_answer",
    "start_session",
    "read_session",
    "lookup",
]


class _Runner:
    async def call_tool(self, call: ClientToolCall) -> ClientToolResult:
        raise AssertionError(f"A call the Runtime rejected ran: {call}")


_EXTRA_KEY = "_not_in_the_schema"
_LENIENT_RUNTIME = {("run_typescript", True)}
"""A gap of the Runtime, not a choice: it runs a ``run_typescript`` call with a
key the offered schema refuses (``additionalProperties: false``), where it
refuses that call for every other tool. Remove the entry once it refuses it.
"""
_ANY_TYPE: list[object] = [12345, "text", [], {}, None, True]
_MAX_DEPTH = 4


def _resolved(schema: dict[str, Any], root: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        schema = root["$defs"][schema["$ref"].removeprefix("#/$defs/")]
    return schema


def _minimal(schema: dict[str, Any], root: dict[str, Any]) -> object:
    """The smallest instance ``schema`` accepts, built from its required parts."""
    schema = _resolved(schema, root)
    for key in ("anyOf", "oneOf"):
        if key in schema:
            options = [
                o for o in schema[key] if _resolved(o, root).get("type") != "null"
            ]
            return _minimal(options[0], root) if options else None
    if "enum" in schema:
        return schema["enum"][0]
    match schema.get("type"):
        case "object":
            properties = schema.get("properties", {})
            return {
                k: _minimal(properties[k], root) for k in schema.get("required", [])
            }
        case "array":
            item = _minimal(schema.get("items", {}), root)
            return [item] * schema.get("minItems", 0)
        case "string":
            return "x" * max(schema.get("minLength", 1), 1)
        case "integer" | "number":
            return schema.get("minimum", 1)
        case "boolean":
            return False
        case _:
            return None


def _broken(
    schema: dict[str, Any], root: dict[str, Any], depth: int = 0
) -> Iterator[object]:
    """Instances that break one constraint of ``schema``, or of a part nested in
    it, and keep the rest minimal and valid.
    """
    schema = _resolved(schema, root)
    yield from _ANY_TYPE
    if "enum" in schema:
        yield "not one of the choices"
    match schema.get("type"):
        case "string":
            if schema.get("minLength", 0) > 0:
                yield ""
            if "maxLength" in schema:
                yield "x" * (schema["maxLength"] + 1)
        case "integer" | "number":
            if "minimum" in schema:
                yield schema["minimum"] - 1
            if "maximum" in schema:
                yield schema["maximum"] + 1
        case "array":
            items = schema.get("items", {})
            item = _minimal(items, root)
            count = schema.get("minItems", 0)
            if count:
                yield [item] * (count - 1)
            if "maxItems" in schema:
                yield [item] * (schema["maxItems"] + 1)
            if depth < _MAX_DEPTH:
                for bad in _broken(items, root, depth + 1):
                    yield [bad, *[item] * max(count - 1, 0)]
        case "object":
            base = cast(dict[str, object], _minimal(schema, root))
            for key in schema.get("required", []):
                yield {k: v for k, v in base.items() if k != key}
            if schema.get("additionalProperties") is False:
                yield {**base, _EXTRA_KEY: True}
            if depth < _MAX_DEPTH:
                for key, part in schema.get("properties", {}).items():
                    for bad in _broken(part, root, depth + 1):
                        yield {**base, key: bad}
        case _:
            pass


def _invalid_arguments(tool: str, schema: dict[str, Any]) -> Iterator[str]:
    """Argument texts that ``schema`` refuses: text that is not JSON, then each
    instance that breaks one of its constraints, at any depth, and the calls
    that bricked real Sessions. Each is checked against ``schema``, so none of
    them can run the tool.
    """
    validator = Draft202012Validator(schema)
    assert validator.is_valid(cast(Any, _minimal(schema, schema))), tool
    yield '{"unterminated": '
    seen: set[str] = set()
    for instance in [*_broken(schema, schema), *_KNOWN_BREAKERS.get(tool, [])]:
        text = json.dumps(instance)
        if text in seen or validator.is_valid(cast(Any, instance)):
            continue
        seen.add(text)
        yield text


def _offered_schemas(request: httpx.Request) -> dict[str, dict[str, Any]]:
    body = json.loads(request.content)
    return {
        tool["function"]["name"]: tool["function"]["parameters"]
        for tool in body.get("tools") or []
    }


class _Model:
    """A model that answers its first request with ``calls`` to ``tool``, or with
    the invalid arguments ``tool``'s offered schema gives, then says it is done.
    """

    def __init__(
        self,
        tool: str,
        build_response: Callable[..., httpx.Response],
        calls: list[str] | None = None,
    ) -> None:
        self._tool = tool
        self._build = build_response
        self.calls = calls or []
        self._answered = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self._answered:
            return self._build("Done")
        self._answered = True
        schemas = _offered_schemas(request)
        assert self._tool in schemas, sorted(schemas)
        if not self.calls:
            self.calls = list(_invalid_arguments(self._tool, schemas[self._tool]))
        return self._build(
            "",
            tool_calls=[
                {
                    "id": f"call-{index}",
                    "index": index,
                    "function": {"name": self._tool, "arguments": arguments},
                }
                for index, arguments in enumerate(self.calls)
            ],
        )


@dataclass(frozen=True, slots=True)
class _Afterwards:
    tool_results: list[str]
    listed: list[str]
    read_session_id: str
    resumed_history: list[PublicHistoryEntry]
    turns_after_next_message: int


async def _turn_completed(session: AppServerSession) -> None:
    async for event in session.events():
        if isinstance(event, TurnCompleted):
            return


async def _connect(process_services: ProcessServices) -> BackendContractConnection:
    return await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(
            callback_kinds=["user_input", "approval"],
            session_peers=True,
            session_spawn=True,
        ),
        process_services=process_services,
        process=HarnessProcess(
            services=process_services,
            client_tools=ClientTools(definitions=[_CLIENT_TOOL], runner=_Runner()),
        ),
    )


async def _run_then_restart(
    model: _Model, api: respx.Route, process_services: ProcessServices
) -> _Afterwards:
    """Run a Turn of ``model``, restart the app server, then use the Session as a
    client does after a restart: list, read, resume and send a message.
    """
    api.mock(side_effect=model)
    first = await _connect(process_services)
    try:
        session = await first.host.open_session()
        try:
            _ = [event async for event in session.act("go")]
            session_id = session.session_id
            await read_session(first.client, session_id)
        finally:
            await session.close()
    finally:
        await first.host.close()
    restarted = await _connect(process_services)
    try:
        listed = [listed.id for listed in await restarted.host.list_sessions()]
        read = await read_session(restarted.client, session_id)
        resumed = await restarted.host.resume_session(session_id)
        try:
            history = list(resumed.history)
            await resumed.enqueue("and now?")
            await _turn_completed(resumed)
            turns = len(resumed.state.turns or [])
        finally:
            await resumed.close()
    finally:
        await restarted.host.close()
    answer = json.loads(api.calls[1].request.content)
    return _Afterwards(
        tool_results=[m["content"] for m in answer["messages"] if m["role"] == "tool"],
        listed=listed,
        read_session_id=read.state.session.id,
        resumed_history=history,
        turns_after_next_message=turns,
    )


def _assert_usable(afterwards: _Afterwards, calls: list[str]) -> None:
    assert len(afterwards.tool_results) == len(calls)
    assert afterwards.read_session_id in afterwards.listed
    assert not any(
        isinstance(entry, PublicCallbackEntry) for entry in afterwards.resumed_history
    )
    assert afterwards.turns_after_next_message == 2


@pytest.mark.parametrize("tool", _OFFERED)
@pytest.mark.asyncio
async def test_a_session_whose_model_sent_invalid_arguments_stays_usable(
    tool: str,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session whose model calls ``tool`` with arguments that
        miss its offered input schema in every way the schema tells.
    *Do*: Run the Turn, restart the app server, and list, read and resume the
        Session, then send it a message.
    *Assert*: The Runtime rejects each call and tells the model, and the
        Session lists, reads, resumes with no question to the user and runs
        the next message.
    """
    # Prepare
    model = _Model(tool, backend_contract_mistral_response)

    # Do
    afterwards = await _run_then_restart(
        model, backend_contract_mistral_api, process_services
    )

    # Assert
    _assert_usable(afterwards, model.calls)
    ran = [
        call
        for call, result in zip(model.calls, afterwards.tool_results, strict=True)
        if "InvalidToolCall" not in result
    ]
    assert ran == [
        call for call in model.calls if (tool, _EXTRA_KEY in call) in _LENIENT_RUNTIME
    ]


@pytest.mark.parametrize(
    "arguments",
    [_ONE_OPTION_QUESTION, _FOOTER_NOTE_AS_QUESTION],
    ids=["one-option", "footer-note-as-question"],
)
@pytest.mark.asyncio
async def test_a_question_call_that_bricked_a_real_session_leaves_it_usable(
    arguments: object,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session whose model asks the user with the arguments of a
        real Session that no read could open again afterwards: a question
        with one option, or the footer note sent as a question.
    *Do*: Run the Turn, restart the app server, and use the Session.
    *Assert*: The Session lists, reads, resumes with no question to the user
        and runs the next message.
    """
    # Prepare
    model = _Model(
        "ask_user_question",
        backend_contract_mistral_response,
        calls=[json.dumps(arguments)],
    )

    # Do
    afterwards = await _run_then_restart(
        model, backend_contract_mistral_api, process_services
    )

    # Assert
    _assert_usable(afterwards, model.calls)
    assert "InvalidToolCall" in afterwards.tool_results[0]


_PROGRAMS = {
    "app-server-tool": "await tools.vibe.list_sessions({ limit: 'all' });",
    "client-tool": "await tools.sandbox.lookup({ ids: 'one' });",
}


@pytest.mark.parametrize("program", _PROGRAMS.values(), ids=list(_PROGRAMS))
@pytest.mark.asyncio
async def test_a_session_whose_program_sent_invalid_arguments_stays_usable(
    program: str,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session whose model runs a program that calls a tool with
        arguments that miss its input schema, as it reaches MCP and connector
        tools.
    *Do*: Run the Turn, restart the app server, and use the Session.
    *Assert*: The Session lists, reads, resumes with no question to the user
        and runs the next message.
    """
    # Prepare
    code = f"async function main() {{ {program} }}"
    model = _Model(
        "run_typescript",
        backend_contract_mistral_response,
        calls=[json.dumps({"code": code})],
    )

    # Do
    afterwards = await _run_then_restart(
        model, backend_contract_mistral_api, process_services
    )

    # Assert
    _assert_usable(afterwards, model.calls)
    assert "Invalid arguments" in afterwards.tool_results[0]


async def _answer_to(client: AppServerClient, session_id: str, text: str) -> str:
    """The text of the assistant's answer to the user's ``text``, once given."""
    async with asyncio.timeout(10):
        while True:
            history = (await read_session(client, session_id)).state.history or []
            after_question = [
                entry
                for index, entry in enumerate(history)
                if isinstance(entry, PublicMessageEntry)
                and any(
                    isinstance(earlier, PublicMessageEntry)
                    and earlier.role == "user"
                    and earlier.content == [TextContentBlock(text=text)]
                    for earlier in history[:index]
                )
            ]
            for entry in after_question:
                if entry.role == "assistant":
                    return "".join(
                        block.text
                        for block in entry.content
                        if isinstance(block, TextContentBlock)
                    )
            await asyncio.sleep(0.02)


@pytest.mark.one_path
@pytest.mark.parametrize(
    "arguments",
    [_ONE_OPTION_QUESTION, _FOOTER_NOTE_AS_QUESTION],
    ids=["one-option", "footer-note-as-question"],
)
@pytest.mark.asyncio
async def test_a_target_session_whose_question_call_was_rejected_stays_usable(
    arguments: object,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session on the target runtime whose model asks the user
        with the arguments that bricked real Sessions.
    *Do*: Run the Turn, then from a new app server read, list and resume the
        Session and send it a message.
    *Assert*: Each request succeeds and the next message runs.
    """
    # Prepare
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target_model.mock(
        side_effect=_Model(
            "ask_user_question",
            backend_contract_mistral_response,
            calls=[json.dumps(arguments)],
        )
    )
    capabilities = ClientCapabilities(callback_kinds=["user_input", "approval"])
    first = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=capabilities,
        process_services=process_services,
    )
    try:
        started = SessionStartResponse.model_validate(
            await first.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await first.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="go")]
            ),
        )
        await until_idle(first, session_id)
        await stop_session(first, session_id)
    finally:
        await first.close()

    # Do
    restarted = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=capabilities,
        process_services=process_services,
    )
    try:
        read = await read_session(restarted, session_id)
        listed = SessionListResponse.model_validate(
            await restarted.request("session/list", SessionListParams())
        )
        resumed = SessionResumeResponse.model_validate(
            await restarted.request(
                "session/resume", SessionResumeParams(session_id=session_id)
            )
        )
        await restarted.request(
            "session/turn/enqueue",
            TurnEnqueueParams.model_validate({
                "sessionId": session_id,
                "idempotencyKey": "next",
                "entries": [
                    {
                        "role": "user",
                        "entryId": "next",
                        "content": [{"type": "text", "text": "and now?"}],
                    }
                ],
            }),
        )
        answer = await _answer_to(restarted, session_id, "and now?")
    finally:
        await restarted.close()

    # Assert
    assert read.state.session.id == session_id
    assert session_id in [session.id for session in listed.items]
    assert not any(
        isinstance(entry, PublicCallbackEntry) for entry in resumed.state.history or []
    )
    assert answer == "Done"


@pytest.mark.asyncio
async def test_a_question_no_client_can_be_shown_does_not_hold_its_turn(
    session_api_path: bool,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session whose model asks the user a question this build
        cannot show, as a projection bug can make it.
    *Do*: Run the Turn.
    *Assert*: The question is answered as one that could not be delivered,
        as when a client cannot show it, and the Turn ends instead of waiting
        for an answer nobody can give: the model reads the failure, or the
        direct path fails the Turn with it. After a restart the Session
        resumes with nothing open and runs the next message.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=_Model(
            "ask_user_question",
            backend_contract_mistral_response,
            calls=[json.dumps(_VALID_QUESTION)],
        )
    )
    project = adapter_module.project_callback_entry

    def unreadable_questions(raw: object, roots: Any) -> PublicCallbackEntry | None:
        callback = project(raw, roots)
        if callback is not None and callback.detail.kind == "user_input":
            return None
        return callback

    monkeypatch.setattr(adapter_module, "project_callback_entry", unreadable_questions)
    connection = await _connect(process_services)
    failures: list[str] = []

    # Do
    try:
        session = await connection.host.open_session()
        session_id = session.session_id
        try:
            async with asyncio.timeout(10):
                try:
                    _ = [event async for event in session.act("go")]
                except AppServerTurnError as exc:
                    failures.append(str(exc))
        finally:
            await session.close()
    finally:
        await connection.host.close()
    restarted = await _connect(process_services)
    try:
        resumed = await restarted.host.resume_session(session_id)
        try:
            still_open = list(resumed.state.active_callbacks)
            await resumed.enqueue("and now?")
            async with asyncio.timeout(10):
                await _turn_completed(resumed)
        finally:
            await resumed.close()
    finally:
        await restarted.host.close()

    # Assert
    assert still_open == []
    if session_api_path:
        answer = json.loads(backend_contract_mistral_api.calls[1].request.content)
        [result] = [m["content"] for m in answer["messages"] if m["role"] == "tool"]
        assert "could not" in result.lower()
    else:
        assert failures == [adapter_module.UNREADABLE_CALLBACK_MESSAGE]


def _open_callback(detail: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "callback",
        "id": "callback-1",
        "callbackId": "callback-1",
        "sessionId": "session-1",
        "turnId": "turn-1",
        "createdAt": 1,
        "updatedAt": 1,
        "generationStatus": "in_progress",
        "title": "Asked",
        "detail": detail,
        "state": {"status": "open"},
    }


_BAD_EFFECT = {"kind": "shell", "command": 12345}


@pytest.mark.parametrize(
    ("detail", "released"),
    [
        ({"kind": "approval", "effect": _BAD_EFFECT}, True),
        ({"kind": "user_input", "request": _ONE_OPTION_QUESTION}, True),
        ({"kind": "a_kind_a_newer_build_opens"}, False),
        (
            {"kind": "approval", "effect": _BAD_EFFECT, "aFieldANewerBuildAdds": 1},
            False,
        ),
        ({"kind": "user_input", "request": _ONE_OPTION_QUESTION, "newer": True}, False),
    ],
    ids=[
        "bad-approval-call",
        "bad-question",
        "unknown-kind",
        "newer-approval",
        "newer-question",
    ],
)
def test_only_a_callback_whose_model_data_failed_is_released(
    detail: dict[str, Any], released: bool
) -> None:
    """*Prepare*: Open callbacks no client can be shown: some because of what
        the model supplied, some because a newer build opened them.
    *Do*: Ask whether the app server answers them on the user's behalf.
    *Assert*: Only those whose model-supplied part failed are: one a newer
        build opened stays open for a client of that build.
    """
    # Do
    answer = adapter_module.releasable_callback(_open_callback(detail))

    # Assert
    assert answer is released
