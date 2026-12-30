"""A client's commands on a target runtime Session (the opt-in is on)."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from contextlib import (
    AsyncExitStack,
    aclosing,
    asynccontextmanager,
    nullcontext,
    suppress,
)
import dataclasses
from functools import partial
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
import tomllib
from types import SimpleNamespace
from typing import Any, Literal, NoReturn, cast
from unittest.mock import AsyncMock, Mock
import uuid

import httpx
from mistralai.vibe.harness.app_server.session import (
    local_store,
    procedures as target_procedures,
)

try:
    from mistralai.vibe.harness.app_server.session import (
        AgentHarnessState as TargetAgentConfig,
    )
except ImportError:  # mistralai-vibe-harness < 0.2.0
    from mistralai.vibe.harness.app_server.session import (  # type: ignore[no-redef]
        AgentConfig as TargetAgentConfig,
    )
from mistralai.vibe.harness.app_server.session.local import LocalManagerAttachment
from mistralai.vibe.harness.app_server.session.models import PageRequest
from mistralai.vibe.harness.app_server.session.transport import (
    SessionConfigRejectedError,
)
from mistralai.vibe.harness.runtime.agents.control_plane import (
    SESSION_IN_USE,
    SessionControlPlaneError,
)
from pydantic import JsonValue
import pytest
import pytest_asyncio
import respx
import tomli_w

from mistralai_vibe_local_harness.vibe import _recovery_attempts as ra
from mistralai_vibe_local_harness.vibe._mcp_models import MCPSourceState
from mistralai_vibe_local_harness.vibe._session_owner import write_owner
from mistralai_vibe_local_harness.vibe._storage import SessionLease
from tests.app_server.backend_contract.conftest import (
    add_alternate_model,
    connect_backend_contract_client,
    read_session,
    refused,
    stop_session,
    until_idle,
    wait_for_background_integrations,
)
from tests.constants import MISTRAL_BASE_URL
from tests.mock.utils import utility_reply
from tests.stubs import fake_mcp_stdio_server
from tests.stubs.app_server import FakeSessionBackendServices
from vibe.app_server import (
    _mcp_discovery_service,
    _session_api_commands,
    _session_api_path,
    _target_recovery,
    _target_session_pins,
    _target_session_store,
    _target_tail_reads,
    _vertex_credentials,
    _vision,
)
from vibe.app_server._config_writer import SessionConfigWriter
from vibe.app_server._local_projects import LocalProjectStore
from vibe.app_server._mcp_auth import MCPAuthenticationService
from vibe.app_server._patch import apply_json_patch
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    TARGET_RUNTIME_UNSUPPORTED,
    OpenRequest,
    sessions_dir,
)
from vibe.app_server._session_api_path import WINDOW_MAX_BYTES, SessionApiPath
from vibe.app_server._session_api_streams import SessionApiStreams
from vibe.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendError,
    SessionBackendHost,
)
from vibe.app_server._session_capabilities import (
    TARGET_SESSION_CAPABILITIES,
    SessionCapabilities,
)
from vibe.app_server._subscription_index import subscription_index
from vibe.app_server._target_connectors import TargetSessionConnectors
from vibe.app_server._target_mcp import TargetSessionMCP
from vibe.app_server._target_runtime import TargetRuntimeHost
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._target_session_store import TargetSessionStore, _RuntimeState
from vibe.app_server._target_session_transport import TargetSessionApiTransport
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    UnifiedHarnessBackendHostAdapter,
)
from vibe.app_server.approvals.gate import (
    USER_DENIAL_REASON,
    ApprovalGate,
    OpenApproval,
    UserAnswer,
)
from vibe.app_server.approvals.policy import (
    AskUser,
    ConversationFacts,
    GatedCall,
    PolicyAnswer,
    RuleOutcome,
    Settlement,
)
from vibe.app_server.approvals.session_api import SessionApiApprovalTransport
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    CompletedEffectState,
    FailedEffectState,
    FileEditEffectDetail,
    FileEditEffectOutput,
    GenericEffectDetail,
    GoalNoticeDetail,
    GoalStatus,
    HookNoticeDetail,
    ImageAttachment,
    ImageContentBlock,
    InlineImageSource,
    MessageAnnotations,
    PublicCallbackEntry,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicNoticeEntry,
    PublicSessionProject,
    PublicTurnStatus,
    PublicTurnStopReason,
    SessionTextContentBlock,
    SkillEffectDetail,
    TextContentBlock,
    TurnContextInputEntry,
    TurnUserInputEntry,
)
from vibe.app_server.protocol import (
    AgentConfig,
    AgentSwitchParams,
    ApprovalPolicySwitchParams,
    AppServerResponseError,
    BackgroundProcessOutputAvailableResponse,
    BackgroundProcessOutputParams,
    BackgroundProcessStopParams,
    BackgroundProcessStopResponse,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultParams,
    ClientCapabilities,
    ClientHookDefinitionParams,
    ClientInfo,
    ConfigReadParams,
    ConfigReadResponse,
    ConfigReloadParams,
    ConfigWriteOpWire,
    ConfigWriteParams,
    ConfigWriteResponse,
    ConnectionEnvironment,
    ContextInjectParams,
    ContextInjectResponse,
    GoalSetParams,
    HistoryEntryUpdatedParams,
    LoopsCreateParams,
    LoopsCreateResponse,
    LoopsListParams,
    LoopsListResponse,
    LoopsRunParams,
    MCPAddParams,
    MCPReadParams,
    MCPReadResponse,
    MCPToggleParams,
    ModelConfigWriteParams,
    NewWorktreeInput,
    Notification,
    ProtocolErrorCode,
    ProtocolModel,
    RuntimeMutationResponse,
    RuntimeMutationStatus,
    RuntimeReadParams,
    RuntimeReadResponse,
    RuntimeSnapshot,
    ServerRequest,
    ServerWarningParams,
    SessionArchiveParams,
    SessionCompactParams,
    SessionCompactResponse,
    SessionContinueParams,
    SessionDeleteParams,
    SessionForkParams,
    SessionForkResponse,
    SessionHistoryClearParams,
    SessionHistoryClearResponse,
    SessionHistoryListParams,
    SessionListParams,
    SessionListResponse,
    SessionMessageSender,
    SessionMoveParams,
    SessionMoveResponse,
    SessionMoveToLocalProject,
    SessionMoveToNoProject,
    SessionOptions,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionReadResponse,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionRewindParams,
    SessionRewindReadParams,
    SessionRewindReadResponse,
    SessionRewindResponse,
    SessionRewindSummarizeParams,
    SessionRewindSummarizeResponse,
    SessionSettingsUpdateParams,
    SessionShellCommandParams,
    SessionStartParams,
    SessionStartResponse,
    SessionTitleUpdateParams,
    SessionTurnsListParams,
    SessionTurnsListResponse,
    SkillsSetEnabledParams,
    TurnEnqueueParams,
    TurnEnqueueResponse,
    TurnInterruptParams,
    TurnQueueEditSaveParams,
    TurnQueueEditSaveResponse,
    TurnQueueEditStartParams,
    TurnQueueEditStartResponse,
    TurnQueueReadParams,
    TurnQueueReadResponse,
    TurnQueueReplaceParams,
    TurnQueueReplaceResponse,
    TurnQueueResumeParams,
    TurnQueueResumeResponse,
    TurnRetryParams,
    TurnRetryResponse,
    TurnStartParams,
    TurnStartResponse,
    TurnSteerParams,
)
from vibe.core.llm.completion import UtilityReply
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.trusted_folders import trusted_folders_manager
from vibe.user_content import UserDisplayContent
from vibe.utils import keyring_reads
from vibe.utils.images import MAX_IMAGE_BYTES
from vibe.utils.retry_prompt import build_retry_prompt

pytestmark = pytest.mark.one_path


@pytest.fixture(autouse=True)
def _opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


@pytest.fixture
def alternate_model(config_dir: Path) -> None:
    """Added before the app server starts, which reads the models then."""
    add_alternate_model(config_dir)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """The folder target Sessions run their tools in."""
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@asynccontextmanager
async def _another_client(
    process_services: ProcessServices,
    *,
    environment: ConnectionEnvironment | None = None,
) -> AsyncIterator[AppServerClient]:
    """A client of a new app server: each one acts as its own Vibe process."""
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
        environment=environment,
    )
    try:
        yield client
    finally:
        await client.close()


def _client_environment(
    workspace: Path, *, key: str = "client-key", **extra: str
) -> ConnectionEnvironment:
    return ConnectionEnvironment(
        vars={"PATH": os.environ.get("PATH", ""), "MISTRAL_API_KEY": key, **extra},
        cwd=str(workspace),
    )


@pytest_asyncio.fixture
async def vibe_client(
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[AppServerClient]:
    async with _another_client(process_services) as client:
        yield client


@pytest_asyncio.fixture
async def session_id(vibe_client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    return started.state.session.id


@pytest.fixture
def session_folder(tmp_path: Path, session_id: str) -> Path:
    return tmp_path / "sessions" / "unified" / session_id


async def _start_turn(
    client: AppServerClient, session_id: str, text: str, key: str | None = None
) -> str:
    started = TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                idempotency_key=key,
                message=[TextContentBlock(text=text)],
            ),
        )
    )
    return started.turn.id


async def _run_turn(
    client: AppServerClient, session_id: str, text: str, key: str | None = None
) -> str:
    turn_id = await _start_turn(client, session_id, text, key)
    await until_idle(client, session_id)
    return turn_id


async def _enqueue(
    client: AppServerClient, session_id: str, text: str, *, entry_id: str | None = None
) -> TurnEnqueueResponse:
    message_id = entry_id or str(uuid.uuid4())
    return TurnEnqueueResponse.model_validate(
        await client.request(
            "session/turn/enqueue",
            TurnEnqueueParams.model_validate({
                "sessionId": session_id,
                "idempotencyKey": message_id,
                "entries": [
                    {
                        "role": "user",
                        "entryId": message_id,
                        "content": [{"type": "text", "text": text}],
                    }
                ],
            }),
        )
    )


async def _resume(client: AppServerClient, session_id: str) -> object:
    return await client.request(
        "session/resume", SessionResumeParams(session_id=session_id)
    )


def _saved_user_message_id(session_folder: Path, text: str) -> str:
    record = json.loads((session_folder / "target" / "session.record.json").read_text())
    [entry_id] = [
        entry["id"]
        for entry in record["state"]["history"]["items"]
        if entry.get("role") == "user"
        and any(block.get("text") == text for block in entry.get("content") or [])
    ]
    return entry_id


def _meta(session_folder: Path) -> dict[str, Any]:
    return json.loads((session_folder / "meta.json").read_text())


def _texts(read: SessionReadResponse) -> list[str]:
    return [
        block.text
        for entry in read.state.history or []
        for block in getattr(entry, "content", None) or []
        if isinstance(block, TextContentBlock)
    ]


def _approval(
    session_id: str, callback_id: str, choice: str, *, feedback: str | None = None
) -> CallbackResultParams:
    output: dict[str, Any] = {"type": "approval", "decision": {"type": choice}}
    if feedback is not None:
        output["feedback"] = feedback
    return CallbackResultParams(
        session_id=session_id,
        result=CallbackResult(callback_id=callback_id, output=output),
    )


def _bash_call(build: Callable[..., httpx.Response], command: str) -> httpx.Response:
    """A model answer that runs ``command``, which the user is asked to approve."""
    return _tool_call(build, "bash", {"command": command})


def _tool_call(
    build: Callable[..., httpx.Response], name: str, arguments: dict[str, Any]
) -> httpx.Response:
    return build(
        "",
        tool_calls=[
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    )


async def _run_answering(
    client: AppServerClient, session_id: str, text: str, choice: str
) -> list[str]:
    """Run a Turn, answering each approval with ``choice``; return callback IDs."""
    prompts: list[str] = []
    incoming = client.incoming()

    async def answer() -> None:
        while True:
            request = await _next_message(incoming, ServerRequest, "callback/call")
            callback_id = CallbackCallParams.model_validate(
                request.params
            ).callback.callback_id
            await client.respond(
                request.id, CallbackCallResponse(callback_id=callback_id)
            )
            prompts.append(callback_id)
            await client.request(
                "callback/result", _approval(session_id, callback_id, choice)
            )

    answering = asyncio.create_task(answer())
    try:
        await _run_turn(client, session_id, text)
    finally:
        answering.cancel()
        with suppress(asyncio.CancelledError, TimeoutError):
            await answering
        await incoming.aclose()
    return prompts


async def _next_message[MessageT](
    incoming: AsyncIterator[object], kind: type[MessageT], method: str
) -> MessageT:
    while True:
        message = await asyncio.wait_for(anext(incoming), timeout=10)
        if isinstance(message, kind) and getattr(message, "method", None) == method:
            return message


@pytest_asyncio.fixture
async def waiting_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> AsyncIterator[tuple[str, str]]:
    """The Session's Turn waits for an approval to write ``note.txt``.

    Yields the Turn ID and the approval's callback ID.
    """
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()
    try:
        turn_id = await _start_turn(vibe_client, session_id, "write it")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback_id = CallbackCallParams.model_validate(
            request.params
        ).callback.callback_id
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback_id)
        )
        yield turn_id, callback_id
    finally:
        await incoming.aclose()


@pytest_asyncio.fixture
async def finished_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> str:
    """The Session's first Turn, ``hi``, answered ``Done``; returns its ID."""
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    return await _run_turn(vibe_client, session_id, "hi")


@pytest.mark.asyncio
async def test_a_turn_runs_on_the_target_and_saves_the_session(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    assert _texts(await read_session(vibe_client, session_id)) == ["hi", "Hello"]
    assert _meta(session_folder)["runtime"] == "target"
    assert (session_folder / "target" / "session.json").is_file()


def _roots_cfg(
    cwd: Path, ex: Path, ac: Path, *, trust: bool = False, auto_approve: bool = True
) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "cwd": str(cwd),
        "workspaceRoots": [str(cwd), str(ex)],
        "accessRoots": [str(ac)],
        "autoApprove": auto_approve,
    }
    return {**cfg, "trustWorkspace": True} if trust else cfg


def _last_turn(route: respx.Route) -> tuple[str, str]:
    msgs = json.loads(route.calls[-1].request.content.decode())["messages"]
    i0 = max(
        i
        for i, m in enumerate(msgs)
        if m.get("role") == "user" and "restarted" not in str(m.get("content", ""))
    )
    out = "\n".join(str(m["content"]) for m in msgs[i0:] if m.get("role") == "tool")
    return str(msgs[i0]["content"]), out


def _user_message_with(route: respx.Route, text: str) -> str:
    """The user message holding ``text`` in the last model request, or "" if none does.

    A subagent's result can reach the parent during a Turn, after the user's message.
    """
    msgs = json.loads(route.calls[-1].request.content.decode())["messages"]
    return next(
        (
            str(m["content"])
            for m in reversed(msgs)
            if m.get("role") == "user" and text in str(m.get("content", ""))
        ),
        "",
    )


def _rd_turns(
    r: Callable[..., httpx.Response], *groups: tuple[Path, ...]
) -> list[httpx.Response]:
    rd = lambda p: _tool_call(r, "read_file", {"path": str(p)})
    return [x for g in groups for x in (*(rd(p) for p in g), r("ok"))]


@pytest.mark.asyncio
@pytest.mark.usefixtures("quick_idle_unload", "backend_contract_persistent_config")
async def test_target_extra_roots_tools_mentions_display_moves_and_worktree(
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai.vibe.harness.sandbox_helpers import path_policy

    for tool in ("read_file", "write_file", "edit", "run_typescript", "enter_worktree"):
        _set_tool(config_dir, tool, permission="always")
    scopes: dict[str, bool] = {}
    gate_opened = ApprovalGate.opened

    def record_scope(gate: ApprovalGate, approval: OpenApproval) -> None:
        path = approval.arguments.get("path") or approval.arguments.get("file_path")
        if isinstance(path, str):
            scopes[path] = approval.outside_default_scope
        gate_opened(gate, approval)

    monkeypatch.setattr(ApprovalGate, "opened", record_scope)
    fake_tmp = tmp_path / "sandbox-tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(path_policy, "_TEMPORARY_PATH", fake_tmp)
    ns = ("repo", "ex", "aa", "ab", "out", "other")
    repo, ex, aa, ab, out, other = [(tmp_path / n).resolve() for n in ns]
    for d in (repo, ex, aa, ab, out, other):
        d.mkdir()
    _repository_with_instructions(repo)
    note = ex / "note.txt"
    for f, t in (
        (note, "from-ws\n"),
        (aa / "a.txt", "acc-a\n"),
        (ab / "b.txt", "acc-b\n"),
        (out / "s.txt", "sec\n"),
    ):
        f.write_text(t)
    (ex / "link.txt").symlink_to(out / "s.txt")
    projects = LocalProjectStore()
    proj = projects.create(name="proj", root_path=repo)
    projects.set_roots(proj.id, [repo, aa])

    r, out_f = backend_contract_mistral_response, str(aa / "out.txt")
    js = json.dumps(str(note))
    ts = f"async function main(){{return tools.file_system.read_file({{path:{js}}});}}"
    ed = {"file_path": out_f, "old_string": "1", "new_string": "2"}
    wt = _tool_call(r, "enter_worktree", {"name": "wt"})
    target_model.mock(
        side_effect=[
            _program_call(r, ts),
            _tool_call(r, "read_file", {"path": str(note)}),
            _tool_call(r, "write_file", {"path": out_f, "content": "1\n"}),
            _tool_call(r, "edit", ed),
            *_rd_turns(r, (out / "s.txt", ex / "link.txt"), (note,)),
            *_rd_turns(r, (ab / "b.txt", aa / "a.txt")),
            wt,
            *_rd_turns(r, (note, repo / "where.txt"), (note,)),
        ]
    )
    caps = ClientCapabilities(agent_worktrees=True)
    cli = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=caps,
        process_services=process_services,
    )
    try:
        cfg = {"agentConfig": _roots_cfg(repo, ex, aa, auto_approve=False)}
        sid = (await cli.request("session/start", cfg))["state"]["session"]["id"]

        async def check(
            prompt: str, *want: str, deny: int = 0, forbid: tuple[str, ...] = ()
        ) -> str:
            await _run_turn(cli, sid, prompt)
            u, t = _last_turn(target_model)
            assert all(tok in t for tok in want), t
            assert t.count("Tool execution denied by approval callback") == deny, t
            assert all(tok not in t for tok in forbid), t
            return u

        u1 = await check(f"see @{note}", "from-ws", deny=2, forbid=("sec",))
        assert "from-ws" in u1 and (aa / "out.txt").read_text() == "2\n"
        assert scopes[out_f] is False
        assert scopes[str(out / "s.txt")] is True
        hist = (await read_session(cli, sid)).state.history or []
        msgs = [
            getattr(e.detail.display, "message", None)
            for e in hist
            if isinstance(e, PublicEffectEntry)
        ]
        assert "note.txt" in msgs
        await asyncio.sleep(0.3)
        await check("idle", "from-ws")
        projects.set_roots(proj.id, [repo, ab])
        await _move(cli, sid, SessionMoveToLocalProject(id=proj.id))
        await check("access", "acc-b", deny=1, forbid=("acc-a",))
        assert scopes[str(ab / "b.txt")] is False
        assert scopes[str(aa / "a.txt")] is True
        await check("wt", "from-ws", deny=1)
        await _relocate(cli, sid, other)
        await check("rel", "from-ws")
    finally:
        await cli.close()


@pytest.mark.asyncio
async def test_an_interrupted_turn_is_retried(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    interrupted, callback_id = waiting_turn
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "cancel_turn")
    )
    await until_idle(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("recovered"))

    # Do
    retried = TurnRetryResponse.model_validate(
        await vibe_client.request(
            "turn/retry",
            TurnRetryParams(session_id=session_id, expected_turn_id=interrupted),
        )
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert retried.turn.id != interrupted
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    # The retry prompt reaches the model, but is not shown as the user's.
    assert sent[-1] == {"role": "user", "content": build_retry_prompt("")}
    assert _texts(await read_session(vibe_client, session_id)) == [
        "write it",
        "recovered",
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
async def test_a_target_session_is_deleted_with_its_folder(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
    closed: bool,
) -> None:
    # Prepare
    assert (session_folder / "target" / "session.json").is_file()
    if closed:
        await stop_session(vibe_client, session_id)
    deleting = _another_client(process_services) if closed else nullcontext(vibe_client)

    # Do
    async with deleting as client:
        await client.request(
            "session/delete", SessionDeleteParams(session_id=session_id)
        )
        error = await refused(_resume(client, session_id))

    # Assert
    assert not session_folder.exists()
    assert error.code is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_a_target_session_left_unused_is_deleted(
    vibe_client: AppServerClient, session_id: str, session_folder: Path
) -> None:
    """The target never started it: there is nothing to delete there."""
    # Do
    await vibe_client.request(
        "session/delete", SessionDeleteParams(session_id=session_id)
    )

    # Assert
    assert not session_folder.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
@pytest.mark.parametrize("picked", [False, True], ids=["read", "picked"])
async def test_a_target_session_left_unused_saves_nothing(
    vibe_client: AppServerClient, session_id: str, session_folder: Path, picked: bool
) -> None:
    """It starts in the target runtime only on its first command; a model
    picked before it waits in memory for the start.
    """
    # Do
    if picked:
        await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    read = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)

    # Assert
    assert read.state.session.id == session_id
    assert _texts(read) == []
    assert not session_folder.exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
@pytest.mark.parametrize("session_only", [True, False], ids=["session", "default"])
async def test_a_model_picked_before_the_first_prompt_runs_it(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="alternate", session_only=session_only
        ),
    )
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    sent = json.loads(target_model.calls.last.request.content)
    assert sent["model"] == "alternate-model"


def _sent_model(target_model: respx.Route) -> str:
    return json.loads(target_model.calls.last.request.content)["model"]


async def _pick_model(
    client: AppServerClient, session_id: str, alias: str, *, session_only: bool
) -> ConfigWriteResponse:
    return ConfigWriteResponse.model_validate(
        await client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, model_alias=alias, session_only=session_only
            ),
        )
    )


_PICK_SCOPES = pytest.mark.parametrize(
    "session_only", [True, False], ids=["session", "default"]
)


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
@_PICK_SCOPES
async def test_a_model_picked_after_a_turn_runs_from_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    picked = await _pick_model(
        vibe_client, session_id, "alternate", session_only=session_only
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
async def test_a_start_whose_record_fails_still_serves_the_next_turns(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target holds the Session once it started: it is not started again."""

    # Prepare
    def failing(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", failing
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert target_model.call_count == 2


@pytest.mark.asyncio
async def test_a_start_cancelled_once_the_target_holds_the_session_saves_its_pins() -> (
    None
):
    """The Session is never started again, so its records are saved all the same."""
    # Prepare
    reached, release = threading.Event(), threading.Event()
    saved = asyncio.Event()
    derived = object()

    def held(*_: object) -> None:
        reached.set()
        release.wait(10)

    async def save_pins(started_on: object) -> None:
        saved.set()

    store = SimpleNamespace(_save_provider=held, _start_records={})
    session = SimpleNamespace(
        session_id="cancelled", provider="mistral", derived=derived, save_pins=save_pins
    )
    finishing = asyncio.create_task(
        _target_session_store.TargetSessionStore._finish_start(
            cast(Any, store),
            cast(Any, None),
            cast(Any, session),
            cast(Any, None),
            cast(Any, None),
            cast(Any, derived),
        )
    )
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    finishing.cancel()
    tracked = set(store._start_records)
    release.set()

    # Assert
    with pytest.raises(asyncio.CancelledError):
        await finishing
    await asyncio.wait_for(saved.wait(), 5)
    # A delete and the close wait for them meanwhile.
    assert tracked == {"cancelled"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_failed_provider_record_still_saves_the_pins_and_writes_the_pick(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each step after the start runs even when an earlier one fails."""
    # Prepare
    reached, release = threading.Event(), threading.Event()

    def failing(*_: object) -> None:
        reached.set()
        release.wait(10)
        raise OSError("disk full")

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", failing
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    first = asyncio.create_task(_run_turn(vibe_client, session_id, "hi"))
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    pick = asyncio.create_task(
        _pick_model(vibe_client, session_id, "alternate", session_only=True)
    )
    await asyncio.sleep(0.2)
    release.set()
    await first
    await pick
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"
    assert (session_folder / "target" / "pins.json").is_file()


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_while_the_session_starts_runs_from_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start already read the model: the pick is written once it ends."""
    # Prepare
    reached, release = threading.Event(), threading.Event()
    save_provider = _target_session_store.TargetSessionStore._save_provider

    def held(
        store: _target_session_store.TargetSessionStore, session_id: str, provider: str
    ) -> None:
        reached.set()
        release.wait(10)
        save_provider(store, session_id, provider)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", held
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    first = asyncio.create_task(_run_turn(vibe_client, session_id, "hi"))
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    pick = asyncio.create_task(
        _pick_model(vibe_client, session_id, "alternate", session_only=True)
    )
    await asyncio.sleep(0.2)
    release.set()
    await first
    await pick
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider")
async def test_a_model_of_another_provider_picked_while_the_session_starts_is_written(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The start writes it before any command runs, with its provider's key."""
    # Prepare
    reached, release = threading.Event(), threading.Event()
    save_provider = _target_session_store.TargetSessionStore._save_provider

    def held(
        store: _target_session_store.TargetSessionStore, session_id: str, provider: str
    ) -> None:
        reached.set()
        release.wait(10)
        save_provider(store, session_id, provider)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_save_provider", held
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    first = asyncio.create_task(_run_turn(vibe_client, session_id, "hi"))
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    try:
        picked = await _pick_model(
            vibe_client, session_id, "alternate", session_only=True
        )
    finally:
        release.set()
    await first
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "other-model"
    headers = target_model.calls.last.request.headers
    assert headers["authorization"] == "Bearer other-key"
    assert (session_folder / "target" / "provider").read_text() == "other"


@pytest.mark.asyncio
@pytest.mark.usefixtures("unsupported_provider_model")
@pytest.mark.parametrize("held_at", ["connector read", "provider save"])
async def test_a_model_of_a_provider_the_target_cannot_run_picked_while_it_starts_is_refused(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    held_at: str,
) -> None:
    """Refused when picked, as after the start, not answered as applied while
    the start cannot write it: from the start's first step, its read of the
    connectors, to the save of its provider.
    """
    # Prepare
    reached, release = threading.Event(), threading.Event()
    if held_at == "provider save":
        save_provider = _target_session_store.TargetSessionStore._save_provider

        def held(
            store: _target_session_store.TargetSessionStore,
            session_id: str,
            provider: str,
        ) -> None:
            reached.set()
            release.wait(10)
            save_provider(store, session_id, provider)

        monkeypatch.setattr(
            _target_session_store.TargetSessionStore, "_save_provider", held
        )
    else:
        read = TargetSessionConnectors.read

        async def held_read(connectors: TargetSessionConnectors) -> Any:
            if not reached.is_set():
                reached.set()
                await asyncio.to_thread(release.wait, 10)
            return await read(connectors)

        monkeypatch.setattr(TargetSessionConnectors, "read", held_read)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    first = asyncio.create_task(_run_turn(vibe_client, session_id, "hi"))
    assert await asyncio.to_thread(reached.wait, 10)

    # Do
    try:
        error = await refused(
            _pick_model(vibe_client, session_id, "unsupported", session_only=True)
        )
    finally:
        release.set()
    await first
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "API style of provider 'unsupported'" in error.message
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
@_PICK_SCOPES
async def test_a_model_picked_during_a_turn_waits_for_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    # Prepare
    _, callback_id = waiting_turn

    # Do
    picked = await _pick_model(
        vibe_client, session_id, "alternate", session_only=session_only
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    finished_on = _sent_model(target_model)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.PENDING
    assert finished_on == "mistral-vibe-cli-latest"
    assert _sent_model(target_model) == "alternate-model"


@pytest.fixture
def other_provider_model(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A model with the alias ``other`` on a second, OpenAI-style provider."""
    monkeypatch.setenv("OTHER_API_KEY", "other-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "other",
        "api_base": "https://other.example/v1",
        "api_key_env_var": "OTHER_API_KEY",
        "backend": "generic",
        "api_style": "openai",
    })
    config["models"].append({
        "name": "other-model",
        "provider": "other",
        "alias": "other",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider", "finished_turn")
@_PICK_SCOPES
async def test_a_model_of_another_provider_runs_from_the_next_turn_and_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_only: bool,
) -> None:
    """As on a local Session: the Session moves to that provider and its key,
    and a resume keeps them.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    picked = await _pick_model(
        vibe_client, session_id, "alternate", session_only=session_only
    )
    await _run_turn(vibe_client, session_id, "again")
    next_turn = target_model.calls.last.request
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "later")
    resumed = target_model.calls.last.request

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    for request in (next_turn, resumed):
        assert json.loads(request.content)["model"] == "other-model"
        assert request.headers["authorization"] == "Bearer other-key"
    assert (session_folder / "target" / "provider").read_text() == "other"


@pytest.fixture
def unsupported_provider_model(config_dir: Path) -> None:
    """A model with the alias ``unsupported`` on a provider whose API style
    target Sessions cannot run.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "unsupported",
        "api_base": "https://unsupported.example/v1",
        "api_key_env_var": "MISTRAL_API_KEY",
        "backend": "generic",
        "api_style": "bedrock-anthropic",
        "region": "us-east-1",
    })
    config["models"].append({
        "name": "unsupported-model",
        "provider": "unsupported",
        "alias": "unsupported",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("unsupported_provider_model")
async def test_a_model_of_a_provider_the_target_cannot_run_is_refused(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Refused before it is saved, during a Turn as when idle, as any model the
    Session cannot take: it keeps its model.
    """
    # Prepare
    _, callback_id = waiting_turn

    # Do
    during = await refused(
        _pick_model(vibe_client, session_id, "unsupported", session_only=True)
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    idle = await refused(
        _pick_model(vibe_client, session_id, "unsupported", session_only=False)
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    for error in (during, idle):
        assert error.code == ProtocolErrorCode.INVALID_PARAMS
        assert "API style of provider 'unsupported'" in error.message
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.fixture
def vertex_provider_model(config_dir: Path) -> None:
    """A model with the alias ``vertex`` on a Vertex AI provider."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "vertex",
        "api_base": "https://us-east5-aiplatform.googleapis.com/v1",
        "api_style": "vertex-anthropic",
        "backend": "generic",
        "project_id": "a-project",
        "region": "us-east5",
        "extra_headers": {"X-Static": "v1", "X-Tenant": "fallback"},
        "env_http_headers": {"x-tenant": "VERTEX_TENANT"},
    })
    config["models"].append({
        "name": "claude-sonnet-4-5@20250929",
        "provider": "vertex",
        "alias": "vertex",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


_VERTEX_TURN = (
    b'event: message_start\ndata: {"type":"message_start","message":{"id":"m","type":"message","role":"assistant","content":[],"model":"c","stop_reason":null,"usage":{"input_tokens":5,"output_tokens":0}}}\n\n'
    b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n'
    b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Hello"}}\n\n'
    b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n'
    b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":3}}\n\n'
    b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
)


@pytest.mark.asyncio
@pytest.mark.usefixtures("vertex_provider_model", "finished_turn")
async def test_a_model_on_a_vertex_provider_runs_from_the_next_turn_on_a_running_session(
    vibe_client: AppServerClient, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As on a local Session: the pick moves the Session to Vertex AI, and its
    next Turn calls the provider's project and region with the Google token
    and configured headers (preserved across 401 refresh).
    """
    # Prepare
    monkeypatch.setenv("VERTEX_TENANT", "env-tenant")
    tokens = ["google-1", "google-2"]
    monkeypatch.setattr(_vertex_credentials, "vertex_access_token", lambda: tokens[0])
    monkeypatch.setattr(
        _vertex_credentials,
        "clear_vertex_credentials",
        lambda: tokens.pop(0) if len(tokens) > 1 else None,
    )
    url = (
        "https://us-east5-aiplatform.googleapis.com/v1/projects/a-project"
        "/locations/us-east5/publishers/anthropic/models"
        "/claude-sonnet-4-5@20250929:streamRawPredict"
    )

    # Do
    picked = await _pick_model(vibe_client, session_id, "vertex", session_only=True)
    with respx.mock(using="httpcore", assert_all_called=False) as router:
        vertex = router.post(url).mock(
            side_effect=[
                httpx.Response(401, json={"error": {"message": "expired"}}),
                httpx.Response(
                    200,
                    stream=httpx.ByteStream(_VERTEX_TURN),
                    headers={"Content-Type": "text/event-stream"},
                ),
            ]
        )
        await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert [
        (
            c.request.headers["authorization"],
            c.request.headers["x-static"],
            c.request.headers.get_list("x-tenant"),
        )
        for c in vertex.calls
    ] == [
        ("Bearer google-1", "v1", ["env-tenant"]),
        ("Bearer google-2", "v1", ["env-tenant"]),
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider")
async def test_a_parked_pick_whose_provider_is_gone_at_its_apply_is_dropped(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pick parked during a Turn whose provider the folder's config no longer
    has when the Turn ends is refused as one the target cannot run: it is
    dropped, not kept parked and tried again at each boundary, and the
    Session keeps its model.
    """
    # Prepare
    _, callback_id = waiting_turn
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)

    tries: list[object] = []

    def removed(context: object, derived: object) -> NoReturn:
        tries.append(derived)
        raise ValueError("Provider 'other' not found in configuration.")

    monkeypatch.setattr(_target_session_store, "_provider_config", removed)

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _run_turn(vibe_client, session_id, "again")
    turns = (await read_session(vibe_client, session_id)).state.turns or []

    # Assert
    assert picked.status == RuntimeMutationStatus.PENDING
    assert len(tries) == 1
    assert turns[-1].status.value == "completed"
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model")
async def test_a_session_resumed_after_the_default_moved_provider_keeps_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A change applied later, such as the approval policy, does not fail on it."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = "other"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        switched = RuntimeMutationResponse.model_validate(
            await client.request(
                "session/approvalPolicy/update",
                ApprovalPolicySwitchParams(
                    session_id=session_id, approval_policy="auto-approve"
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert switched.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_model_picked_after_the_provider_moved_its_credential_keeps_the_sessions(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A model of the same provider keeps the endpoint and credential variable
    the Session runs: only the model changes.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    monkeypatch.setenv("MOVED_MISTRAL_API_KEY", "moved-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for provider in config["providers"]:
        if provider["name"] == "mistral":
            provider["api_key_env_var"] = "MOVED_MISTRAL_API_KEY"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        picked = await _pick_model(client, session_id, "alternate", session_only=True)
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_provider_setting_the_target_cannot_run_added_later_fails_no_apply(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The Session keeps its provider's settings: only the model is rewritten."""
    # Prepare
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for provider in config["providers"]:
        if provider["name"] == "mistral":
            provider["extra_headers"] = {"x-added": "later"}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        switched = RuntimeMutationResponse.model_validate(
            await client.request(
                "session/approvalPolicy/update",
                ApprovalPolicySwitchParams(
                    session_id=session_id, approval_policy="auto-approve"
                ),
            )
        )
        picked = await _pick_model(client, session_id, "alternate", session_only=True)
        await _run_turn(client, session_id, "again")

    # Assert
    assert switched.status == RuntimeMutationStatus.APPLIED
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
@_PICK_SCOPES
async def test_a_model_picked_after_a_turn_is_restored_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    session_only: bool,
) -> None:
    """The Session reopens on the model it ran, as a local one does."""
    # Prepare
    await _pick_model(vibe_client, session_id, "alternate", session_only=session_only)
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"


@pytest.fixture
def no_resident_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reopened Sessions keep none of their saved history in memory."""
    reads = _target_tail_reads.TAIL_READS
    assert reads is not None
    policy = dataclasses.replace(reads.residency_policy, resident_history_bytes=1)
    monkeypatch.setattr(
        _target_tail_reads,
        "TAIL_READS",
        dataclasses.replace(reads, residency_policy=policy),
    )


@pytest.mark.asyncio
@pytest.mark.target_tail_reads
@pytest.mark.usefixtures("no_resident_history")
async def test_a_resumed_session_never_reads_its_whole_saved_history(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session ran two Turns and was stopped; a reopen keeps none of its saved
        history in memory, and reading a saved record whole fails.
    *Do*: Resume it in another app server and run a Turn.
    *Assert*: The resume finds the last user message among the entries left on disk, the
        Turn sends the model the whole conversation, and neither the reopen nor the Turn
        read the saved history back whole: only bounded pages of it.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    await stop_session(vibe_client, session_id)

    def whole_record(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("the whole saved record was read")

    second = _saved_user_message_id(session_folder, "second")
    monkeypatch.setattr(local_store, "_load_snapshot", whole_record)
    whole_reads: list[int] = []
    reads = _target_tail_reads.TAIL_READS
    assert reads is not None
    entries = reads.cold_history.entries

    def bounded_entries(
        self: Any, start: int = 0, stop: int | None = None
    ) -> list[Any]:
        if start == 0 and stop is None and self.count:
            whole_reads.append(self.count)
        return entries(self, start, stop)

    monkeypatch.setattr(reads.cold_history, "entries", bounded_entries)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        store = process_services.target_runtimes.for_storage_root(
            str(session_folder.parent.parent)
        )._store
        assert store is not None
        resumed_summary = store._snapshot_summaries[session_id].saved_message_id
        resumed_message = await store._saved_message_id(session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert (resumed_summary, resumed_message) == (second, second)
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    texts = [
        message.get("content") for message in sent if message.get("role") == "user"
    ]
    assert [text for text in texts if text in {"first", "second", "again"}] == [
        "first",
        "second",
        "again",
    ]
    assert whole_reads == []


@pytest.mark.asyncio
@pytest.mark.target_tail_reads
@pytest.mark.target_compact_pages
@pytest.mark.usefixtures("no_resident_history")
async def test_a_compaction_of_a_resumed_session_never_reads_its_whole_saved_history(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session ran two Turns and was stopped; a reopen keeps none of its saved
        history in memory.
    *Do*: Resume it in another app server and compact it.
    *Assert*: The compaction answers with its summary and the state the app server reads, the
        target's own reply carries no history page the caller did not ask for, and no read took
        the whole saved history from disk: only bounded pages of it.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    await stop_session(vibe_client, session_id)
    whole_reads: list[int] = []
    reads = _target_tail_reads.TAIL_READS
    assert reads is not None
    entries = reads.cold_history.entries

    def bounded_entries(
        self: Any, start: int = 0, stop: int | None = None
    ) -> list[Any]:
        if start == 0 and stop is None and self.count:
            whole_reads.append(self.count)
        return entries(self, start, stop)

    monkeypatch.setattr(reads.cold_history, "entries", bounded_entries)
    compactions: list[Any] = []
    send = TargetSessionApiTransport._request

    async def recording(self: Any, method: str, params: Any, result_type: Any) -> Any:
        result = await send(self, method, params, result_type)
        if method.endswith("session/compact"):
            compactions.append(result)
        return result

    monkeypatch.setattr(TargetSessionApiTransport, "_request", recording)
    target_model.mock(
        return_value=backend_contract_mistral_response(
            "<summary>The first two turns.</summary>"
        )
    )

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        response = SessionCompactResponse.model_validate(
            await client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )

    # Assert
    assert response.summary
    assert response.state.history
    assert [(reply.state.history, reply.state.turns) for reply in compactions] == [
        (None, None)
    ]
    assert whole_reads == []


@pytest.mark.asyncio
async def test_a_resumed_session_on_a_harness_without_the_tail_reopen_runs_its_whole_history(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Session ran two Turns and was stopped, and the harness offers no reopen with
        only the newest history.
    *Do*: Resume it in another app server and run a Turn.
    *Assert*: The resume finds the last user message and the Turn sends the model the whole
        conversation, as a reopen did before that reopen existed.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    await stop_session(vibe_client, session_id)
    monkeypatch.setattr(_target_tail_reads, "TAIL_READS", None)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        store = process_services.target_runtimes.for_storage_root(
            str(session_folder.parent.parent)
        )._store
        assert store is not None
        resumed_message = await store._saved_message_id(session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    second = _saved_user_message_id(session_folder, "second")
    assert resumed_message == second
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    texts = [
        message.get("content") for message in sent if message.get("role") == "user"
    ]
    assert [text for text in texts if text in {"first", "second", "again"}] == [
        "first",
        "second",
        "again",
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model")
async def test_a_session_resumed_after_the_default_moved_provider_accepts_an_unrelated_write(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The resumed Session restores the model it runs, as a local one does, so
    a write that changes no model is not refused for the default's provider.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = "other"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        written = ConfigWriteResponse.model_validate(
            await client.request(
                "config/write",
                ConfigWriteParams(
                    session_id=session_id,
                    ops=[
                        ConfigWriteOpWire(
                            op="set",
                            path="/keep_awake",
                            value=True,
                            target_layer="overrides",
                        )
                    ],
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert written.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("other_provider_model", "finished_turn")
async def test_a_session_saved_without_its_provider_keeps_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Which models its provider serves is unknown: a pick is refused, and a
    write that changes no model still applies.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "provider").unlink()
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        written = ConfigWriteResponse.model_validate(
            await client.request(
                "config/write",
                ConfigWriteParams(
                    session_id=session_id,
                    ops=[
                        ConfigWriteOpWire(
                            op="set",
                            path="/keep_awake",
                            value=True,
                            target_layer="overrides",
                        )
                    ],
                ),
            )
        )
        error = await refused(
            _pick_model(client, session_id, "other", session_only=True)
        )
        level = ConfigWriteResponse.model_validate(
            await client.request(
                "config/model/write",
                ModelConfigWriteParams(
                    session_id=session_id, reasoning_effort="high", session_only=True
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert written.status == RuntimeMutationStatus.APPLIED
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "saved without the provider" in error.message
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"
    # The model it runs still takes a new thinking level.
    assert level.status == RuntimeMutationStatus.APPLIED
    assert _sent_settings(target_model)[2] == "high"


@pytest.fixture
def sampled_models(config_dir: Path) -> None:
    """The default model with its own thinking level and sampling, and the
    alternate model with others; written before the app server starts.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][0].update({
        "temperature": 0.3,
        "top_p": 0.9,
        "thinking": "high",
        "thinking_levels": ["off", "high"],
    })
    config["models"].append({
        "name": "alternate-model",
        "provider": "mistral",
        "alias": "alternate",
        "temperature": 0.7,
        "thinking": "off",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _sent_settings(target_model: respx.Route) -> tuple[object, object, object]:
    """The temperature, top_p and thinking level of the last model request."""
    sent = json.loads(target_model.calls.last.request.content)
    return sent.get("temperature"), sent.get("top_p"), sent.get("reasoning_effort")


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models")
async def test_the_models_thinking_level_and_sampling_reach_the_target(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As the local runtime sends them, from the first Turn."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    assert _sent_settings(target_model) == (0.3, 0.9, "high")


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models", "finished_turn")
@_PICK_SCOPES
async def test_a_thinking_level_picked_after_a_turn_reaches_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    """It used to answer applied while the target kept the start's level."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    picked = ConfigWriteResponse.model_validate(
        await vibe_client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, reasoning_effort="off", session_only=session_only
            ),
        )
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    # Mistral's name for off.
    assert _sent_settings(target_model) == (0.3, 0.9, "none")


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models", "finished_turn")
async def test_a_model_picked_after_a_turn_brings_its_own_settings(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "alternate-model"
    # It names no thinking levels: off goes out as no field.
    assert _sent_settings(target_model) == (0.7, None, None)


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_session_run_from_an_enqueued_prompt_reopens_on_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The Rust CLI sends its prompts through the queue, which the target does
    not have: the prompt starts its Turn and pins the model as a start does.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _enqueue(vibe_client, session_id, "hi")
    await until_idle(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = "alternate"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


def _set_default_model(config_dir: Path, alias: str) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = alias
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


async def _write_other_setting(client: AppServerClient, session_id: str) -> None:
    """A write that changes no model, which still sends the model the Session
    derives to the target.
    """
    written = ConfigWriteResponse.model_validate(
        await client.request(
            "config/write",
            ConfigWriteParams(
                session_id=session_id,
                ops=[
                    ConfigWriteOpWire(
                        op="set",
                        path="/keep_awake",
                        value=True,
                        target_layer="overrides",
                    )
                ],
            ),
        )
    )
    assert written.status == RuntimeMutationStatus.APPLIED


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.usefixtures("alternate_model")
async def test_a_session_a_shell_command_started_reopens_on_its_model(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The command starts the Session on the target, which keeps its model
    across a reopen, as after a Turn.
    """
    # Prepare
    await vibe_client.request("session/shellCommand", _shell(session_id, "true"))
    await stop_session(vibe_client, session_id)
    _set_default_model(config_dir, "alternate")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_for_a_session_no_turn_ran_in_is_restored_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The target runs the pick from the write, before any Turn pins it."""
    # Prepare
    await vibe_client.request("session/shellCommand", _shell(session_id, "true"))
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_session_saved_without_a_model_pin_reopens_on_the_model_it_runs(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A Session saved before it kept pins reopens on the model the target saved."""
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "pins.json").unlink()
    _set_default_model(config_dir, "alternate")
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_session_saved_without_its_provider_refuses_settings_of_another_model(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """It runs a model the config no longer names: a thinking level for the
    default is refused, not answered as applied while the target keeps its own.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "provider").unlink()
    (session_folder / "target" / "pins.json").unlink()
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"] = [m for m in config["models"] if m["alias"] != "alternate"]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        error = await refused(
            client.request(
                "config/model/write",
                ModelConfigWriteParams(
                    session_id=session_id, reasoning_effort="low", session_only=True
                ),
            )
        )
        await _run_turn(client, session_id, "again")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "saved without the provider" in error.message
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_session_saved_without_its_provider_refuses_another_compaction_model(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Which models its provider serves is unknown: it keeps its compaction
    model as it keeps its model.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "target" / "provider").unlink()
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        error = await refused(
            client.request(
                "config/write",
                ConfigWriteParams(
                    session_id=session_id,
                    ops=[
                        ConfigWriteOpWire(
                            op="set",
                            path="/compaction_model",
                            value={
                                "name": "summary-model",
                                "provider": "mistral",
                                "alias": "summary",
                            },
                            target_layer="overrides",
                        )
                    ],
                ),
            )
        )

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert "saved without the provider" in error.message


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider", "finished_turn")
async def test_a_pick_of_another_provider_the_check_missed_is_written_at_its_apply(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pick the check did not write is written at its apply, with its
    provider's key, not answered as applied while the Session keeps its model.
    """

    # Prepare
    async def checked_before_the_start(
        session: TargetRuntimeSession, config: object
    ) -> None:
        return None

    monkeypatch.setattr(
        TargetRuntimeSession, "check_config_fits", checked_before_the_start
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "other-model"
    headers = target_model.calls.last.request.headers
    assert headers["authorization"] == "Bearer other-key"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_turn_started_before_the_last_ones_end_settled_runs_the_parked_pick(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target admits a Turn as soon as the last one ends: one started
    before the adapter settles that end still runs the pick parked during it.
    """
    # Prepare
    _, callback_id = waiting_turn
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)

    def not_settled_yet(adapter: object) -> asyncio.Future[None]:
        unsettled = asyncio.get_running_loop().create_future()
        unsettled.set_result(None)
        return unsettled

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter,
        "_settle_configuration_at_turn_end",
        not_settled_yet,
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.PENDING
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampled_models", "finished_turn")
@pytest.mark.parametrize(
    ("pick_kind", "case"),
    [("config/model/write", "model"), ("config/model/write", "level")]
    + [("config/write", "model"), ("config/write", "level")],
    ids=[
        "model-pick another model",
        "model-pick another level",
        "raw-write another model",
        "raw-write another level",
    ],
)
async def test_a_pick_reopened_before_any_turn_keeps_its_thinking_level(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    pick_kind: str,
    case: str,
) -> None:
    """The Turn pinned the default's level, high: a pick the target took sets
    the level the Session reopens on, not that one. The Rust CLI's
    session-only pickers send either ``config/model/write`` or a raw
    ``config/write``: both keep the picked level across the reopen.
    """
    # Prepare
    if pick_kind == "config/model/write":
        if case == "model":
            pick, level = {"model_alias": "alternate"}, None
        else:
            pick, level = {"reasoning_effort": "off"}, "none"
        picked = ConfigWriteResponse.model_validate(
            await vibe_client.request(
                "config/model/write",
                ModelConfigWriteParams(
                    session_id=session_id, session_only=True, **pick
                ),
            )
        )
    else:
        config = tomllib.loads((config_dir / "config.toml").read_text(encoding="utf-8"))
        if case == "model":
            alias, level = "alternate", None
        else:
            alias, level = config["models"][0]["alias"], "none"
        ops = [
            ConfigWriteOpWire(
                op="set",
                path=f"/models/{alias}/thinking",
                value="off",
                target_layer="overrides",
            )
        ]
        if case == "model":
            ops.insert(
                0,
                ConfigWriteOpWire(
                    op="set",
                    path="/active_model",
                    value=alias,
                    target_layer="overrides",
                ),
            )
        picked = ConfigWriteResponse.model_validate(
            await vibe_client.request(
                "config/write", ConfigWriteParams(session_id=session_id, ops=ops)
            )
        )
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _write_other_setting(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_settings(target_model)[2] == level


_CRAMPED_WINDOW = 32_768
"""A small model's window: its compaction threshold still fits the system
prompt and tool catalog, and not the image message below."""

# A valid 1x1 PNG: the runtime reads the file's dimensions to cost the image.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


@pytest.fixture
def cramped_model(config_dir: Path) -> Path:
    """A roomy model the Session runs and a cramped one, both reading images;
    written before the app server starts.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"] = [
        {
            "name": "roomy-model",
            "provider": "mistral",
            "alias": "roomy",
            "supports_images": True,
        },
        {
            "name": "cramped-model",
            "provider": "mistral",
            "alias": "cramped",
            "supports_images": True,
            "max_context_length": _CRAMPED_WINDOW,
        },
    ]
    config["active_model"] = "roomy"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return config_file


@pytest.mark.asyncio
@_PICK_SCOPES
async def test_a_model_the_conversation_does_not_fit_is_refused_before_it_is_saved(
    cramped_model: Path,
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    session_only: bool,
) -> None:
    """*Prepare*: A target Session whose newest message holds an image and more
    text than a cramped model's compaction threshold. A message with an image
    cannot be truncated, so the context cannot move to that model.
    *Do*: Pick the cramped model, the way `/model` does, then run a Turn.
    *Assert*: The pick is refused as invalid params before it is saved, as on a
    local Session: config.toml still names the roomy model, and the Turn runs
    on it.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("noted"))
    await vibe_client.request(
        "turn/start",
        TurnStartParams(
            session_id=session_id,
            message=[
                TextContentBlock(text="look " * 30_000),
                ImageContentBlock(
                    attachment=ImageAttachment(
                        source=InlineImageSource(
                            data=base64.b64encode(_PNG).decode("ascii")
                        ),
                        alias="shot.png",
                        mime_type="image/png",
                    )
                ),
            ],
        ),
    )
    await until_idle(vibe_client, session_id)

    # Do
    error = await refused(
        _pick_model(vibe_client, session_id, "cramped", session_only=session_only)
    )
    shown = ConfigReadResponse.model_validate(
        await vibe_client.request(
            "config/read", ConfigReadParams(session_id=session_id)
        )
    )
    await _run_turn(vibe_client, session_id, "still here?")

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert shown.config.active_model.alias == "roomy"
    assert _sent_model(target_model) == "roomy-model"
    persisted = tomllib.loads(cramped_model.read_text(encoding="utf-8"))
    assert persisted["active_model"] == "roomy"


_MAX_OUTPUT = 4_096
"""The max output of the models ``output_caps`` sets up."""


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_failed_manual_compaction_preserves_the_context(
    vibe_client: AppServerClient, session_id: str, target_model: respx.Route
) -> None:
    before = await read_session(vibe_client, session_id)
    release = asyncio.Event()

    class RejectedSummary(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            await release.wait()
            yield b'{"message":"summary rejected"}'

    target_model.mock(return_value=httpx.Response(400, stream=RejectedSummary()))
    request = asyncio.create_task(
        refused(
            vibe_client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
    )
    incoming = vibe_client.incoming()
    try:
        while True:
            added = await _next_message(incoming, Notification, "history/entryAdded")
            entry = added.params["entry"]
            if isinstance(entry, dict) and entry.get("kind") == "compaction":
                running = PublicCheckpointEntry.model_validate(entry)
                break
        assert running.generation_status == "in_progress"
        assert running.details == {"trigger": "manual"}
        assert not request.done()
        assert running in (
            (await read_session(vibe_client, session_id)).state.history or []
        )
    finally:
        release.set()
        error = await request
        await incoming.aclose()
    assert error.code is ProtocolErrorCode.COMPACTION_FAILED
    final = await read_session(vibe_client, session_id)
    checkpoints = [
        e
        for e in final.state.history or []
        if isinstance(e, PublicCheckpointEntry) and e.kind == "compaction"
    ]
    (terminal,) = checkpoints
    assert terminal.id == running.id
    assert terminal.generation_status == "completed"
    # runtime/session/events/production.py:302 closes a failed summary with
    # outcome="failed" and the error's fields at the top level of details.
    assert isinstance(terminal.details, dict)
    assert terminal.details["trigger"] == "manual"
    assert terminal.details["outcome"] == "failed"
    assert isinstance(terminal.details["error"], dict)
    assert terminal.message == "Context compaction failed"
    assert terminal.details["error"]["message"] == terminal.details["message"]
    assert _texts(final) == _texts(before)
    assert final.state.session.context_usage == before.state.session.context_usage


@pytest.fixture
def output_caps(config_dir: Path, request: pytest.FixtureRequest) -> tuple[int, int]:
    """Vibe's agent and compaction output caps set to the test's values, on
    models whose max output is ``_MAX_OUTPUT`` and whose window leaves more
    room than that.

    Also adds ``smaller``, a model whose max output is half as large.
    """
    agent_cap, compaction_cap = request.param
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["agent_max_output_tokens"] = agent_cap
    config["compaction_max_output_tokens"] = compaction_cap
    config["models"].append({
        "name": "smaller-model",
        "provider": "mistral",
        "alias": "smaller",
    })
    for model in config["models"]:
        model["max_output_tokens"] = _MAX_OUTPUT
        model["max_context_length"] = 262_144
        model["auto_compact_threshold"] = 200_000
    config["models"][-1]["max_output_tokens"] = _MAX_OUTPUT // 2
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return agent_cap, compaction_cap


async def _sent_requests(
    client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    answer: Callable[..., httpx.Response],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A Turn's request and a compaction's."""
    target_model.mock(return_value=answer("Done"))
    await _run_turn(client, session_id, "hi")
    await client.request("session/compact", SessionCompactParams(session_id=session_id))
    agent, *_, compaction = (
        json.loads(call.request.content) for call in target_model.calls
    )
    return agent, compaction


async def _sent_caps(
    client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    answer: Callable[..., httpx.Response],
) -> tuple[int | None, int | None]:
    """The ``max_tokens`` of a Turn's request and of a compaction's."""
    agent, compaction = await _sent_requests(client, session_id, target_model, answer)
    return agent.get("max_tokens"), compaction.get("max_tokens")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_caps", "sent"),
    [
        ((100_000, 100_000), (_MAX_OUTPUT, _MAX_OUTPUT)),
        ((1_000, 2_000), (1_000, 2_000)),
        ((1_000, 0), (1_000, None)),
        ((0, 0), (None, None)),
    ],
    ids=["above-max-output", "within-bounds", "agent-only", "none"],
    indirect=["output_caps"],
)
async def test_output_caps_reach_the_target_held_to_the_models_max_output(
    output_caps: tuple[int, int],
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    sent: tuple[int | None, int | None],
) -> None:
    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == sent


@pytest.mark.asyncio
@pytest.mark.parametrize("output_caps", [(100_000, 100_000)], indirect=True)
async def test_output_caps_follow_a_model_picked_before_the_first_prompt(
    output_caps: tuple[int, int],
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="smaller", session_only=True
        ),
    )

    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == (_MAX_OUTPUT // 2, _MAX_OUTPUT // 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("output_caps", [(100_000, 100_000)], indirect=True)
async def test_compaction_follows_a_model_picked_after_a_turn(
    output_caps: tuple[int, int],
    finished_turn: str,
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Compaction runs on the picked model, with its bound, as on the local runtime."""
    # Prepare
    await _pick_model(vibe_client, session_id, "smaller", session_only=True)
    target_model.calls.clear()

    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == (_MAX_OUTPUT // 2, _MAX_OUTPUT // 2)
    assert _sent_model(target_model) == "smaller-model"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_caps", "sent"),
    [((0, 0), (500, 500)), ((1_000, 300), (500, 300))],
    ids=["no-cap", "capped"],
    indirect=["output_caps"],
)
async def test_the_sessions_own_limit_reaches_the_target(
    output_caps: tuple[int, int],
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    sent: tuple[int, int],
) -> None:
    """Sent on every request as the local runtime sends it, with or without caps."""
    # Prepare
    await vibe_client.request(
        "session/settings/update",
        SessionSettingsUpdateParams(session_id=session_id, max_tokens=500),
    )

    # Do
    caps = await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert caps == sent


@pytest.fixture
def summary_model(config_dir: Path, output_caps: tuple[int, int]) -> str:
    """A compaction model named in the config, after ``output_caps`` wrote it."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["compaction_model"] = {
        "name": "summary-model",
        "provider": "mistral",
        "alias": "summary",
        "max_output_tokens": _MAX_OUTPUT // 4,
    }
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return "summary-model"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output_caps", "sent"),
    [((0, 0), None), ((100_000, 100_000), _MAX_OUTPUT // 4)],
    ids=["no-cap", "capped"],
    indirect=["output_caps"],
)
async def test_a_configured_compaction_model_compacts_with_its_own_bound(
    summary_model: str,
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    sent: int | None,
) -> None:
    # Do
    await _sent_caps(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    compaction = json.loads(target_model.calls.last.request.content)
    assert (compaction["model"], compaction.get("max_tokens")) == (summary_model, sent)


def _configure(
    config_dir: Path, every_model: dict[str, Any] | None = None, **settings: Any
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for model in config["models"]:
        model.update(every_model or {})
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def sampling(config_dir: Path) -> None:
    """Sampling settings on the agent's models and on a compaction model."""
    _configure(
        config_dir,
        {"temperature": 0.3, "top_p": 0.9, "thinking": "high"},
        compaction_model={
            "name": "summary-model",
            "provider": "mistral",
            "alias": "summary",
            "temperature": 0.5,
            "top_p": 0.6,
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("sampling")
async def test_the_models_sampling_settings_reach_the_target(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Do
    agent, compaction = await _sent_requests(
        vibe_client, session_id, target_model, backend_contract_mistral_response
    )

    # Assert
    assert (agent["temperature"], agent["top_p"], agent["reasoning_effort"]) == (
        0.3,
        0.9,
        "high",
    )
    assert (compaction["temperature"], compaction["top_p"]) == (0.5, 0.6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model_settings", "context"),
    [
        ({"max_context_length": 40_000}, 22_000),
        ({"auto_compact_threshold": 60_000}, 65_000),
    ],
    ids=["window", "threshold"],
)
async def test_a_target_session_compacts_where_the_model_config_says(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    model_settings: dict[str, int],
    context: int,
) -> None:
    """The first answer brings the context to ``context`` tokens, below the
    runtime's own default threshold for the model.
    """
    # Prepare
    _configure(config_dir, model_settings)
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first", completion_tokens=context),
            backend_contract_mistral_response("<summary>first</summary>"),
            backend_contract_mistral_response("second"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "one")
        await _run_turn(client, session_id, "two")

    # Assert: the second Turn compacted before its model call.
    assert target_model.call_count == 3


@pytest.mark.asyncio
async def test_a_configured_compaction_model_brings_its_own_window(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    _configure(
        config_dir,
        compaction_model={
            "name": "summary-model",
            "provider": "mistral",
            "alias": "summary",
            "max_context_length": 32_000,
        },
    )
    compactions: list[Any] = []
    current = _target_session_store._agent_config

    def recorded(*args: Any, **kwargs: Any) -> Any:
        agent, provider = current(*args, **kwargs)
        compactions.append(agent.compaction_completion)
        return agent, provider

    monkeypatch.setattr(_target_session_store, "_agent_config", recorded)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "hi")

    # Assert
    [compaction] = compactions
    assert compaction["context_window"] == 32_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "strip_initial_limits",
    [False, True],
    ids=["changed_after_start", "started_without_limits"],
)
async def test_a_resumed_target_session_uses_the_current_context_limits(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    monkeypatch: pytest.MonkeyPatch,
    strip_initial_limits: bool,
) -> None:
    """Resuming applies the current context limits, including to Sessions saved without them."""
    # Prepare
    _configure(
        config_dir, {"max_context_length": 200_000, "auto_compact_threshold": 150_000}
    )
    if strip_initial_limits:
        original = _target_session_store._agent_config

        def without_limits(*args: Any, **kwargs: Any) -> Any:
            agent, provider = original(*args, **kwargs)
            return (
                agent.model_copy(
                    update={
                        "completion": _target_session_store._with_window(
                            agent.completion, None
                        ),
                        "compaction_completion": _target_session_store._with_window(
                            agent.compaction_completion or {}, None
                        ),
                        "auto_compact_threshold": None,
                    }
                ),
                provider,
            )

        monkeypatch.setattr(_target_session_store, "_agent_config", without_limits)

    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first", completion_tokens=1_000),
            backend_contract_mistral_response("second", completion_tokens=25_000),
            backend_contract_mistral_response("<summary>summary</summary>"),
            backend_contract_mistral_response("third"),
        ]
    )

    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "one")
        await stop_session(client, session_id)

    # Do: lower both limits and resume in a fresh app server.
    _configure(
        config_dir, {"max_context_length": 40_000, "auto_compact_threshold": 20_000}
    )
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "two")
        await _run_turn(client, session_id, "three")

    # Assert: the resumed Session compacted at the updated limits.
    assert target_model.call_count == 4


@pytest.mark.asyncio
async def test_a_resumed_target_session_keeps_its_history(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resumed in another app server, with the opt-in off: the saved runtime wins."""
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            backend_contract_mistral_response("second"),
        ]
    )
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")
        read = await read_session(client, session_id)

    # Assert
    assert _texts(read) == ["hi", "first", "again", "second"]
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    assert [message["content"] for message in sent[1:]] == ["hi", "first", "again"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session/resume", "session/continue"])
async def test_a_client_that_sends_its_environment_can_resume_continue_and_fork_a_target_session(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    method: str,
) -> None:
    """*Prepare*: A stored target-runtime Session, and a shared-server client
      that sends its own environment.
    *Do*: Reopen the Session via resume or continue, run a Turn, then fork it
      and run a Turn on the fork.
    *Assert*: Both the reopened Session and its fork run on the target runtime
      with the client's API key.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            backend_contract_mistral_response("second"),
            backend_contract_mistral_response("third"),
        ]
    )
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    env = _client_environment(workspace)

    # Do
    async with _another_client(process_services, environment=env) as client:
        if method == "session/continue":
            await client.request(
                "session/continue",
                SessionContinueParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        else:
            await _resume(client, session_id)
        await _run_turn(client, session_id, "again")
        read = await read_session(client, session_id)
        reopen_auth = target_model.calls.last.request.headers["authorization"]
        forked = await _fork(client, session_id)
        fork_id = forked.state.session.id
        await _run_turn(client, fork_id, "branch")
        fork_auth = target_model.calls.last.request.headers["authorization"]

    # Assert
    assert _texts(read) == ["hi", "first", "again", "second"]
    assert reopen_auth == "Bearer client-key"
    assert _meta(tmp_path / "sessions" / "unified" / fork_id)["runtime"] == "target"
    assert fork_auth == "Bearer client-key"


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["target", "local"])
async def test_a_client_that_sends_its_environment_selects_the_configured_runtime(
    vibe_client: AppServerClient,
    tmp_path: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
) -> None:
    """*Prepare*: A shared-server client that sends its environment with the
      target runtime opted in or opted out.
    *Do*: Start a Session from that client and run a Turn; then run one in a
      matching Session of a client that sends no environment.
    *Assert*: The Session is stored with the requested runtime and offers the
      model the same tools as a non-environment Session on that runtime.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    env = _client_environment(
        workspace,
        key=os.environ.get("MISTRAL_API_KEY", "client-key"),
        VIBE_EXPERIMENTAL_TARGET_RUNTIME="true" if runtime == "target" else "false",
    )

    # Do
    async with _another_client(process_services, environment=env) as client:
        session_id = await _start_session(client, workspace)
        await _run_turn(client, session_id, "hi")
    with_environment = _sent_tool_names(target_model)
    if runtime == "local":
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME")
    await _run_turn(vibe_client, await _start_session(vibe_client, workspace), "hi")

    # Assert
    assert _meta(tmp_path / "sessions" / "unified" / session_id)["runtime"] == runtime
    assert with_environment == _sent_tool_names(target_model)


@pytest.mark.asyncio
async def test_a_client_that_sends_its_environment_can_rollback_a_target_session(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Client-env VIBE_ROLLBACK_TARGET_SESSIONS=1 converts a stored target Session to local."""
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            backend_contract_mistral_response("second"),
        ]
    )
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    env = _client_environment(
        workspace,
        VIBE_EXPERIMENTAL_TARGET_RUNTIME="false",
        VIBE_ROLLBACK_TARGET_SESSIONS="1",
    )

    # Do
    async with _another_client(process_services, environment=env) as client:
        resumed = SessionResumeResponse.model_validate(
            await _resume(client, session_id)
        )
        resumed_id = resumed.state.session.id
        await _run_turn(client, resumed_id, "again")
        read = await read_session(client, resumed_id)

    # Assert
    assert resumed_id != session_id
    assert _meta(tmp_path / "sessions" / "unified" / resumed_id)["runtime"] == "local"
    assert _texts(read) == ["hi", "first", "again", "second"]


async def _start_session(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    return started.state.session.id


def _sent_tool_names(model: respx.Route) -> list[str]:
    """The tools the last model call offered, by name."""
    sent = json.loads(model.calls.last.request.content)
    return sorted(tool["function"]["name"] for tool in sent.get("tools") or [])


def _sent_metadata(model: respx.Route) -> list[dict[str, str]]:
    """The metadata of each model call ``model`` answered, in order."""
    return [
        json.loads(call.request.content)["metadata"]
        for call in model.calls
        if call.request.url.path.endswith("/chat/completions")
    ]


def _sent_message_ids(model: respx.Route) -> list[str | None]:
    return [metadata.get("message_id") for metadata in _sent_metadata(model)]


@pytest.mark.asyncio
async def test_each_model_call_carries_vibes_attribution_across_turns_and_resume(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target-runtime Session whose first Turn runs a tool.
    *Do*: Queue a prompt as the CLI does, start a Turn with a client message
        ID, then resume the Session in another app server and start a third.
    *Assert*: Every model call carries the Session, the message it answers,
        its call type and Vibe's launch context, as local Sessions send them.
    """
    # Prepare
    (workspace / "note.txt").write_text("hello", encoding="utf-8")
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "note.txt"}
            ),
            backend_contract_mistral_response("read"),
            backend_contract_mistral_response("second"),
            backend_contract_mistral_response("third"),
        ]
    )

    async def run(client: AppServerClient, text: str, message_id: str) -> None:
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text=text)],
                client_user_message_id=message_id,
            ),
        )
        await until_idle(client, session_id)

    # Do
    await _enqueue(vibe_client, session_id, "read it", entry_id="user-1")
    await until_idle(vibe_client, session_id)
    await run(vibe_client, "again", "user-2")
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await run(client, "once more", "user-3")

    # Assert
    sent = _sent_metadata(target_model)
    assert [
        (metadata["session_id"], metadata["message_id"], metadata["call_type"])
        for metadata in sent
    ] == [
        (session_id, "user-1", "main_call"),
        (session_id, "user-1", "secondary_call"),
        (session_id, "user-2", "main_call"),
        (session_id, "user-3", "main_call"),
    ]
    for metadata in sent:
        assert {
            key: metadata.get(key)
            for key in ("call_source", "host_kind", "parent_session_id")
        } == {
            "call_source": "vibe_code",
            "host_kind": "local",
            "parent_session_id": None,
        }
        assert metadata["version"]
        assert metadata["agent_entrypoint"]


@pytest.mark.asyncio
async def test_a_resumed_left_turn_attributes_the_model_call_it_resends(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target-runtime Turn whose model call has started.
    *Do*: Stop the app server while that call is open, then resume the Session.
    *Assert*: The call the runtime resends carries the Session and the message,
        as a call started after resume does.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            ),
            backend_contract_mistral_response("continued"),
        ]
    )
    try:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="hi")],
                client_user_message_id="user-left",
            ),
        )
        await asyncio.wait_for(started.wait(), timeout=10)
        await stop_session(vibe_client, session_id)
    finally:
        release.set()

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await until_idle(client, session_id)

    # Assert
    sent = _sent_metadata(target_model)
    assert len(sent) >= 2
    resent = sent[-1]
    assert (resent["session_id"], resent["message_id"]) == (session_id, "user-left")
    assert {
        key: resent.get(key)
        for key in ("call_source", "host_kind", "parent_session_id")
    } == {"call_source": "vibe_code", "host_kind": "local", "parent_session_id": None}
    assert resent["version"]
    assert resent["agent_entrypoint"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_during_a_resumed_left_turn_waits_for_its_end(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The Turn the stopped process left runs on after the resume: a pick made
    meanwhile applies from the next Turn, not to that one's later calls.
    """
    # Prepare
    left, release_left = asyncio.Event(), asyncio.Event()
    resent, release_resent = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=left, release=release_left
            ),
            backend_contract_gated_mistral_response(
                "continued", started=resent, release=release_resent
            ),
            backend_contract_mistral_response("next"),
        ]
    )
    try:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text="hi")]
            ),
        )
        await asyncio.wait_for(left.wait(), timeout=10)
        await stop_session(vibe_client, session_id)
    finally:
        release_left.set()

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        try:
            await asyncio.wait_for(resent.wait(), timeout=10)
            picked = await _pick_model(
                client, session_id, "alternate", session_only=True
            )
        finally:
            release_resent.set()
        await until_idle(client, session_id)
        resumed_turn_model = json.loads(target_model.calls[1].request.content)["model"]
        await _run_turn(client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.PENDING
    assert resumed_turn_model == "mistral-vibe-cli-latest"
    assert _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
async def test_a_session_resumed_on_its_own_connection_keeps_its_attribution(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target-runtime Session that ran a Turn.
    *Do*: Resume it on the connection that has it open, which closes the
        view it replaces, then start a Turn.
    *Assert*: The new Turn's model call still carries the Session and its message.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            backend_contract_mistral_response("second"),
        ]
    )

    async def run(text: str, message_id: str) -> None:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text=text)],
                client_user_message_id=message_id,
            ),
        )
        await until_idle(vibe_client, session_id)

    await run("hi", "user-1")

    # Do
    await _resume(vibe_client, session_id)
    await run("again", "user-2")

    # Assert
    assert [
        (metadata["session_id"], metadata["message_id"])
        for metadata in _sent_metadata(target_model)
    ] == [(session_id, "user-1"), (session_id, "user-2")]


@pytest.mark.asyncio
async def test_a_prompt_refused_during_a_turn_leaves_the_turns_message_on_its_calls(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target-runtime Session whose Turn, started with a client
        message ID, waits for an approval.
    *Do*: Start another prompt, which is refused while the Turn runs, then
        approve.
    *Assert*: The Turn's later model call still names the message it answers.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()
    try:
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="write it")],
                client_user_message_id="user-1",
            ),
        )
        request = await _next_message(incoming, ServerRequest, "callback/call")
    finally:
        await incoming.aclose()
    callback_id = CallbackCallParams.model_validate(request.params).callback.callback_id
    await vibe_client.respond(request.id, CallbackCallResponse(callback_id=callback_id))

    # Do
    await refused(
        vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="while busy")],
                client_user_message_id="user-refused",
            ),
        )
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert _sent_message_ids(target_model) == ["user-1", "user-1"]


@pytest.mark.asyncio
async def test_a_turn_started_without_a_message_id_names_its_message_on_every_call(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target-runtime Session whose Turn runs a tool.
    *Do*: Start the Turn without a client message ID, as ``vibe -p`` does.
    *Assert*: Both model calls name the Turn's user message by its history ID.
    """
    # Prepare
    (workspace / "note.txt").write_text("hello", encoding="utf-8")
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "note.txt"}
            ),
            backend_contract_mistral_response("read"),
        ]
    )

    # Do
    await _run_turn(vibe_client, session_id, "read it")

    # Assert
    read = await read_session(vibe_client, session_id)
    [user] = [
        entry.id
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert _sent_message_ids(target_model) == [user, user]


@pytest.mark.asyncio
async def test_a_resume_that_interrupts_the_left_turn_ends_it(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Turn a stopped process left waiting on an approval ends as interrupted,
    and only the resume that ended one says so.
    """
    # Prepare
    turn_id, _ = waiting_turn
    opened = _record_opened_sessions(monkeypatch)
    await stop_session(vibe_client, session_id)
    resume = SessionResumeParams(session_id=session_id, interrupt_left_turn=True)

    # Do
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)
        await until_idle(client, session_id)
        after_resume = (await read_session(client, session_id)).state.turns or []
        target_model.mock(return_value=backend_contract_mistral_response("Done"))
        await _run_turn(client, session_id, "again")
        after_prompt = (await read_session(client, session_id)).state.turns or []
        await stop_session(client, session_id)
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)

    # Assert
    assert (after_resume[-1].id, after_resume[-1].status.value) == (
        turn_id,
        "interrupted",
    )
    assert after_prompt[-1].status.value == "completed"
    assert not (workspace / "note.txt").exists()
    assert [session.ended_left_turn for session in opened] == [True, False]


@pytest.mark.asyncio
async def test_a_resume_that_interrupts_the_left_turn_sends_no_model_call(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target-runtime Session stopped while its Turn's model call runs.
    *Do*: Resume it from another app server, interrupting the left Turn.
    *Assert*: The Turn ends as interrupted, the model is not called again, and
    only that resume says it ended a Turn, not a later one.
    """
    # Prepare
    started, release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            ),
            backend_contract_mistral_response("resent"),
        ]
    )
    try:
        turn_id = await _start_turn(vibe_client, session_id, "hello")
        await asyncio.wait_for(started.wait(), timeout=10)
        await stop_session(vibe_client, session_id)
    finally:
        release.set()
    calls = target_model.call_count
    opened = _record_opened_sessions(monkeypatch)
    resume = SessionResumeParams(session_id=session_id, interrupt_left_turn=True)

    # Do
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)
        await until_idle(client, session_id)
        turns = (await read_session(client, session_id)).state.turns or []
        await stop_session(client, session_id)
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)

    # Assert
    assert (turns[-1].id, turns[-1].status.value) == (turn_id, "interrupted")
    assert target_model.call_count == calls
    assert [session.ended_left_turn for session in opened] == [True, False]


@dataclasses.dataclass
class _AsksTheUser:
    """A Smart Approve policy that asks the user about each call once let decide."""

    deciding: asyncio.Event
    asked: int = 0

    async def decide(
        self, call: GatedCall, rules: RuleOutcome, facts: ConversationFacts
    ) -> PolicyAnswer:
        await self.deciding.wait()
        self.asked += 1
        return PolicyAnswer(AskUser("held"), None)

    async def settled(self, call: GatedCall, settlement: Settlement) -> None:
        return None

    def close_session(self, session_id: str) -> None:
        return None


@pytest.fixture(params=[False, True], ids=["ask", "smart-approve"])
def held_decision(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, _AsksTheUser | None]:
    """The gate decides an approval only while the event is set; it starts set.

    With Smart Approve, a policy that asks the user holds the decision; without
    it, the gate's own. Requested before the app server starts.
    """
    decide = asyncio.Event()
    decide.set()
    if not request.param:
        decide_approval = ApprovalGate._decide

        async def held(gate: ApprovalGate, approval: OpenApproval) -> object:
            await decide.wait()
            return await decide_approval(gate, approval)

        monkeypatch.setattr(ApprovalGate, "_decide", held)
        return decide, None
    request.getfixturevalue("smart_approve_default")
    policy = _AsksTheUser(decide)
    monkeypatch.setattr(_session_api_path, "smart_approve_policy", lambda **_: policy)
    return decide, policy


@pytest.mark.asyncio
async def test_a_turn_a_crash_left_waiting_on_an_approval_asks_it_again_on_resume(
    held_decision: tuple[asyncio.Event, _AsksTheUser | None],
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    session_folder: Path,
    workspace: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A Turn waits on an approval when its app server crashes.
    *Do*: A new app server resumes the Session. Its approval gate asks about the
        approval again, and the client answers the prompt re-sent to it at once,
        before the prompt reaches the Session's event stream.
    *Assert*: No prompt is sent before the gate asks; the one answer is taken,
        and the same Turn completes with the approved command run once.
    """
    # Prepare
    decide, policy = held_decision
    turn_id, callback_id = waiting_turn
    # A crash leaves the Session's files as they are at this point: keep them,
    # let the app server release the Session, then put them back.
    crashed = tmp_path / "crashed"
    shutil.copytree(session_folder, crashed)
    await stop_session(vibe_client, session_id)
    shutil.rmtree(session_folder)
    shutil.copytree(crashed, session_folder)
    decide.clear()
    asked = asyncio.Event()
    shows: list[Callable[[], None]] = []
    show_approval = SessionApiPath._show_approval

    def hold_show(path: SessionApiPath, session_id: str, callback_id: str) -> None:
        # The gate holds the prompt's answer already: only the stream is late.
        shows.append(partial(show_approval, path, session_id, callback_id))
        asked.set()

    read_open_callbacks = SessionApiPath.read_open_callbacks
    before_asked: list[PublicCallbackEntry] = []
    held_open: list[str | None] = []

    async def read_once_asked(path: SessionApiPath) -> list[PublicCallbackEntry]:
        # The resume reads the open callbacks after the gate asks, before the
        # prompt reaches the stream.
        if not decide.is_set():
            # Open in the Session, but hidden until the gate asks.
            before_asked.extend(await read_open_callbacks(path))
            held_open.append(path.callback_tool_call_id(session_id, callback_id))
            decide.set()
            await asyncio.wait_for(asked.wait(), timeout=10)
        return await read_open_callbacks(path)

    monkeypatch.setattr(SessionApiPath, "_show_approval", hold_show)
    monkeypatch.setattr(SessionApiPath, "read_open_callbacks", read_once_asked)

    # Do
    async with _another_client(process_services) as client:
        incoming = client.incoming()
        try:
            resumed = SessionResumeResponse.model_validate(
                await _resume(client, session_id)
            )
            request = await _next_message(incoming, ServerRequest, "callback/call")
            resent = CallbackCallParams.model_validate(request.params).callback
            await client.respond(
                request.id, CallbackCallResponse(callback_id=resent.callback_id)
            )
            answered = await client.request(
                "callback/result", _approval(session_id, resent.callback_id, "approve")
            )
            for show in shows:
                show()
            await until_idle(client, session_id)
        finally:
            await incoming.aclose()
        after = (await read_session(client, session_id)).state

    # Assert
    assert [(turn.id, turn.status.value) for turn in resumed.state.turns or []] == [
        (turn_id, "in_progress")
    ]
    assert resumed.state.active_callbacks == []
    assert before_asked == []
    assert [tool_call_id is not None for tool_call_id in held_open] == [True]
    assert len(shows) == 1
    assert (resent.callback_id, resent.turn_id) == (callback_id, turn_id)
    assert answered["accepted"] is True
    assert [(turn.id, turn.status.value) for turn in after.turns or []] == [
        (turn_id, "completed")
    ]
    [effect] = [
        entry for entry in after.history or [] if isinstance(entry, PublicEffectEntry)
    ]
    assert isinstance(effect.state, CompletedEffectState)
    assert (workspace / "note.txt").read_text(encoding="utf-8") == "ran\n"
    assert policy is None or policy.asked == 2


async def _gate_asking_on_resume(
    session_id: str,
) -> tuple[
    UnifiedHarnessBackendAdapter,
    SessionApiPath,
    PublicCallbackEntry,
    asyncio.Task[UserAnswer],
    list[CallbackResultParams],
]:
    """A gated Session whose gate asks about an approval its stream has not
    shown yet: the adapter, its path, the approval, the gate's wait for the
    answer, and each answer that went to the Runtime past the gate.

    The path's real ``read_open_callbacks`` runs: only the transport's tree
    answer, the child's page read and ``commands.ensure_open`` are mocked, so
    the child absent from ``_states`` is read and reset for real, as a subagent
    no stream follows yet is.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        ApprovalCallback as ApiApprovalCallback,
        Page as ApiPage,
        Session as ApiSession,
        SessionState as ApiSessionReadState,
        TreeCallback,
    )
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        CallbacksTreeResponse,
        SessionReadResponse as ApiSessionReadResponse,
    )
    from mistralai_vibe_local_harness.vibe._session_api_extensions import (
        CALLBACK_DETAILS,
        VibeSessionReadResponse,
    )
    from vibe.app_server._approval_prompts import ApprovalPrompts
    from vibe.app_server._earlier_inputs import EarlierInputs
    from vibe.app_server.approvals._tools import GatedTool, ToolGate
    from vibe.app_server.approvals.gate import RuleAnswer
    from vibe.app_server.models import (
        ApprovalCallbackDetail,
        ApprovalDecisionType,
        OpenCallbackState,
        PublicEntryGenerationStatus,
    )
    from vibe.utils.tool_presentation import EffectCallDisplay

    api_callback = ApiApprovalCallback(
        id="cb-resumed",
        turn_id="turn-1",
        tool_call_id="call-1",
        name="bash",
        title="Approve bash",
        input={"command": "echo hi"},
    )
    callback = PublicCallbackEntry(
        id="cb-resumed",
        session_id=session_id,
        turn_id="turn-1",
        created_at=1,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        callback_id="cb-resumed",
        title="Approve bash",
        detail=ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="bash",
                input={"command": "echo hi"},
                display=EffectCallDisplay(
                    summary="bash: echo hi",
                    verb="Running",
                    message="echo hi",
                    settled_verb="Ran",
                    settled_message="echo hi",
                    status_text="Running command",
                ),
            ),
            choices=[ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY],
            reason="held",
        ),
        state=OpenCallbackState(),
    )
    # The stream never shows the prompt here: only the gate knows it asks. The
    # Runtime's tree holds the approval open in the child Session.
    tree = CallbacksTreeResponse(
        session_id="root",
        callbacks=[
            TreeCallback(
                session_id=session_id,
                parent_session_id="root",
                agent_path=f"/root/{session_id}",
                callback=api_callback,
            )
        ],
    )
    read = ApiSessionReadResponse(
        state=ApiSessionReadState(
            session=ApiSession(
                id=session_id,
                root_session_id="root",
                parent_session_id="root",
                status="running",
                created_at=1,
                updated_at=1,
            ),
            active_turn_id="turn-1",
            active_callbacks=[api_callback],
            history=ApiPage(),
            turns=ApiPage(),
        ),
        last_event_id="1",
    )
    extensions = VibeSessionReadResponse(
        session_id=session_id,
        last_event_id="1",
        extensions={
            CALLBACK_DETAILS: {
                "cb-resumed": {"openedAt": 1, "choices": ["approve", "deny"]}
            }
        },
    )
    path = object.__new__(SessionApiPath)
    path._approvals = ApprovalPrompts(lambda *_: None)
    path._states = {}
    # ``__init__`` sets this and the real ``read_open_callbacks`` the helper
    # runs reads it in ``_read_state_with``. The Session here is not a target
    # one (``commands.on_target`` is False), so it is never consulted: a
    # constant generation keeps it inert and deterministic.
    path._earlier_inputs = EarlierInputs(lambda: 0, byte_cap=WINDOW_MAX_BYTES)
    commands = Mock()
    commands.ensure_open = AsyncMock()
    commands.on_target = False
    commands.transport = Mock()
    commands.transport.request = AsyncMock(return_value=tree)
    path.commands = cast(Any, commands)
    path._read_page = AsyncMock(return_value=(read, extensions))  # type: ignore[method-assign]
    sent: list[CallbackResultParams] = []

    async def past_the_gate(params: CallbackResultParams) -> NoReturn:
        sent.append(params)
        raise AssertionError("The answer went to the Runtime past the gate")

    adapter = object.__new__(UnifiedHarnessBackendAdapter)
    adapter._api_path = path
    path._adapter = adapter
    adapter._session = cast(
        Any,
        SimpleNamespace(
            session_id="root",
            cwd=None,
            workspace=SimpleNamespace(cwd=Path("/work"), roots=()),
        ),
    )
    adapter._events_subscribed = False
    adapter._closed = False
    adapter._event_id = 0
    adapter._callback_releases = set()
    adapter._open_callbacks = {}
    adapter._timed_out_callbacks = {}
    adapter._approval_timeouts = Mock()
    adapter._record_tool_approval_resolved = Mock()  # type: ignore[method-assign]
    adapter._send_callback_result = past_the_gate  # type: ignore[method-assign]
    shown = asyncio.Event()
    path._approvals.on_shown(lambda *_: shown.set())
    asked = asyncio.create_task(
        path._approvals.ask(
            OpenApproval(
                callback_id="cb-resumed",
                session_id=session_id,
                turn_id="turn-1",
                tool_call_id="call-1",
                tool_id="bash",
                arguments={"command": "echo hi"},
                builtin=True,
            ),
            GatedTool(gate=ToolGate.BUILTIN, route="bash"),
            RuleAnswer(decision="ask", reason="held"),
            None,
        )
    )
    await asyncio.wait_for(shown.wait(), 1)
    return adapter, path, callback, asked, sent


def _build_subscribe_snapshot(
    adapter: UnifiedHarnessBackendAdapter, path: SessionApiPath, states: dict[str, Any]
) -> None:
    """Run the path's real subscribe snapshot over ``states``, the states its
    streams follow; only what the snapshot seeds besides its callbacks is mocked.
    """
    path._states = states
    path._root_has_older = False
    path._runtime_state = Mock()  # type: ignore[method-assign]
    path._read_response = Mock()  # type: ignore[method-assign]
    path._child_public_state = Mock()  # type: ignore[method-assign]
    adapter._child_states = {}
    adapter._callback_inputs = {}
    for seeded in (
        "_publish_startup_notices",
        "_seed_tool_telemetry",
        "_seed_artifact_effects",
        "_seed_stats",
        "_track_context_tokens",
        "_state_with_child_summaries",
    ):
        setattr(adapter, seeded, Mock())
    path._build_subscribe_snapshot_locked(Mock(), 0)


@pytest.mark.asyncio
async def test_a_resumed_subagents_asked_approval_takes_its_first_answer_at_the_gate() -> (
    None
):
    """*Prepare*: A resumed Session's gate asks about a subagent's approval; the
        stream follows no subagent yet, so the read takes its details itself.
    *Do*: Re-send the open callbacks, take the subscribe snapshot of the
        followed states, which hold no subagent, and answer the approval at once.
    *Assert*: The gate takes the one answer; nothing reaches the Runtime past it.
    """
    # Prepare
    adapter, path, callback, asked, sent = await _gate_asking_on_resume("child-1")
    assert "child-1" not in path._states

    try:
        # Do
        resent = await adapter.read_open_callbacks()
        _build_subscribe_snapshot(adapter, path, {})
        answered = await adapter.respond_to_callback(
            _approval("child-1", callback.callback_id, "approve")
        )

        # Assert
        assert resent == [callback]
        assert answered.response.accepted is True
        assert sent == []
        assert (await asyncio.wait_for(asked, 1)).choice == "approve"
        adapter._record_tool_approval_resolved.assert_called_once()  # type: ignore[attr-defined]
    finally:
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [True, False], ids=["closed", "forgotten"])
async def test_a_subscribe_snapshot_holds_no_approval_closed_since_it_was_re_sent(
    closed: bool,
) -> None:
    """*Prepare*: A resumed Session re-sends a subagent's approval its gate asks
        about.
    *Do*: Close the Session or let the Runtime close the approval, then take
        the subscribe snapshot of the followed states, which hold no subagent.
    *Assert*: The approval is no longer held, and an answer grants nothing.
    """
    # Prepare
    adapter, path, callback, asked, _sent = await _gate_asking_on_resume("child-1")
    try:
        await adapter.read_open_callbacks()

        # Do
        if closed:
            adapter._closed = True
        else:
            path._approvals.forget(callback.callback_id)  # type: ignore[union-attr]
        _build_subscribe_snapshot(adapter, path, {})

        # Assert
        assert adapter._open_callbacks == {}
        assert (
            adapter._approval_answer(
                _approval("child-1", callback.callback_id, "approve")
            )
            is None
        )
        assert not asked.done()
    finally:
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)


@pytest.mark.asyncio
async def test_a_subscribe_snapshot_holds_its_own_version_of_a_re_sent_approval() -> (
    None
):
    """*Prepare*: A resumed Session re-sends a subagent's approval its gate asks
        about.
    *Do*: Take the subscribe snapshot of a stream that now follows the subagent
        and holds the approval with other choices and reason.
    *Assert*: The snapshot's approval is held: its choices check the answer.
    """
    from vibe.app_server.models import ApprovalCallbackDetail, ApprovalDecisionType

    # Prepare
    adapter, path, callback, asked, sent = await _gate_asking_on_resume("child-1")
    assert isinstance(callback.detail, ApprovalCallbackDetail)
    newer = callback.model_copy(
        update={
            "detail": callback.detail.model_copy(
                update={"choices": [ApprovalDecisionType.DENY], "reason": "newer"}
            )
        }
    )
    followed = SimpleNamespace(
        open_callback_entries=lambda: [newer.model_dump(mode="json", by_alias=True)]
    )
    try:
        await adapter.read_open_callbacks()

        # Do
        _build_subscribe_snapshot(adapter, path, {"child-1": followed})
        with pytest.raises(SessionBackendError) as refused:
            await adapter.respond_to_callback(
                _approval("child-1", callback.callback_id, "approve")
            )

        # Assert
        [held] = adapter._open_callbacks.values()
        assert (held.session_id, held.id) == ("child-1", callback.id)
        assert isinstance(held.detail, ApprovalCallbackDetail)
        assert (held.detail.choices, held.detail.reason) == (
            [ApprovalDecisionType.DENY],
            "newer",
        )
        assert refused.value.code is ProtocolErrorCode.INVALID_PARAMS
        assert sent == []
        assert not asked.done()
    finally:
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", ["root", "child-1"], ids=["root", "subagent"])
async def test_a_subscribe_snapshot_drops_an_approval_its_followed_state_misses(
    session_id: str,
) -> None:
    """*Prepare*: A resumed Session re-sends an approval its gate still shows.
    *Do*: Take the subscribe snapshot of a stream that now follows the Session,
        whose fresh read no longer holds the approval open.
    *Assert*: The approval is no longer held, and no user work waits.
    """
    from vibe.app_server._session_api_session import ApiSessionState

    # Prepare
    adapter, path, callback, asked, _sent = await _gate_asking_on_resume(session_id)
    read, extensions = cast(AsyncMock, path._read_page).return_value
    missed = read.model_copy(
        update={"state": read.state.model_copy(update={"active_callbacks": []})}
    )
    followed = ApiSessionState(
        session_id,
        (),
        approvals=path._approvals,
        inputs_from_history=False,
        root=session_id == "root",
    )
    followed.reset(missed, extensions)
    adapter._prompt_queue = None
    adapter._session.turn_queue = SimpleNamespace(items=[], paused=False)  # type: ignore[attr-defined]
    try:
        await adapter.read_open_callbacks()
        assert path._approvals is not None
        assert path._approvals.shown(callback.callback_id) is not None

        # Do
        _build_subscribe_snapshot(adapter, path, {session_id: followed})

        # Assert
        assert adapter._open_callbacks == {}
        assert adapter._user_work_waiting() is False
        assert not asked.done()
    finally:
        asked.cancel()
        await asyncio.gather(asked, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", [True, False], ids=["closed", "resolved"])
async def test_a_session_closed_while_its_callbacks_are_re_sent_holds_none_again(
    closed: bool,
) -> None:
    """*Prepare*: A gated Session re-sends its open callbacks; its read waits
        on a callback release in flight.
    *Do*: Close the Session or resolve its approval while the read waits, then
        let the release end.
    *Assert*: No approval is held again, and an answer grants nothing.
    """
    # Prepare
    adapter, path, callback, asked, _sent = await _gate_asking_on_resume("child-1")
    waiting, release = asyncio.Event(), asyncio.Event()

    async def held_release() -> None:
        waiting.set()
        await release.wait()

    adapter._await_callback_releases = held_release  # type: ignore[method-assign]
    reading = asyncio.create_task(adapter.read_open_callbacks())
    await asyncio.wait_for(waiting.wait(), 1)

    # Do
    if closed:
        adapter._closed = True
    else:
        assert path._approvals is not None
        path._approvals.forget(callback.callback_id)
    release.set()
    await asyncio.wait_for(reading, 1)

    # Assert
    assert adapter._open_callbacks == {}
    assert (
        adapter._approval_answer(_approval("child-1", callback.callback_id, "approve"))
        is None
    )
    assert not asked.done()
    asked.cancel()
    await asyncio.gather(asked, return_exceptions=True)


def _record_opened_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> list[TargetRuntimeSession]:
    """The target Sessions opened from now on, in order."""
    opened: list[TargetRuntimeSession] = []

    class _Recorded(TargetRuntimeSession):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            opened.append(self)

    monkeypatch.setattr(_target_session_store, "TargetRuntimeSession", _Recorded)
    return opened


@pytest.mark.asyncio
async def test_a_resumed_target_session_keeps_the_credential_of_its_provider(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The active model moved to another provider meanwhile: its key must not
    reach the endpoint the Session was saved with.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    monkeypatch.setenv("OTHER_API_KEY", "other-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "other",
        "api_base": "https://api.mistral.ai/v1",
        "api_key_env_var": "OTHER_API_KEY",
        "backend": "mistral",
    })
    config["models"].append({
        "name": "other-model",
        "provider": "other",
        "alias": "other",
    })
    config["active_model"] = "other"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")

    # Assert
    headers = target_model.calls.last.request.headers
    assert headers["authorization"] == "Bearer mock"


def _edit_providers(config_dir: Path, names: tuple[str, ...], **fields: object) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    for provider in config["providers"]:
        if provider["name"] in names:
            provider.update(fields)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _edit_mistral_provider(config_dir: Path, **fields: object) -> None:
    _edit_providers(config_dir, ("mistral",), **fields)


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config")
@pytest.mark.parametrize(
    "style",
    [{"backend": "mistral"}, {"backend": "generic", "api_style": "reasoning"}],
    ids=["mistral", "reasoning"],
)
async def test_a_mistral_chat_provider_sends_its_extra_headers(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    style: dict[str, str],
) -> None:
    """The Mistral backend and the ``reasoning`` API style both speak Mistral's
    chat API, and send the provider's ``extra_headers`` with its key.
    """
    # Prepare
    _edit_mistral_provider(config_dir, extra_headers={"x-team": "qa"}, **style)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        await _run_turn(client, started.state.session.id, "hi")

    # Assert
    headers = target_model.calls.last.request.headers
    assert (headers["x-team"], headers["authorization"]) == ("qa", "Bearer mock")


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_an_authorization_extra_header_replaces_the_providers_key(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """As on a local Session, whatever the header's case."""
    # Prepare
    _edit_mistral_provider(
        config_dir, extra_headers={"authorization": "Bearer gateway"}
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        await _run_turn(client, started.state.session.id, "hi")

    # Assert
    sent = target_model.calls.last.request.headers.get_list("authorization")
    assert sent == ["Bearer gateway"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_a_resumed_session_whose_provider_was_removed_fails_naming_it(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The Session cannot move to another provider, so its Turn fails rather
    than call the removed provider's endpoint with whatever key it finds.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    default = config["active_model"]
    config["providers"].append({
        "name": "gateway",
        "api_base": "https://api.mistral.ai/v1",
        "api_key_env_var": "MISTRAL_API_KEY",
        "backend": "mistral",
    })
    config["models"].append({
        "name": "mistral-vibe-cli-latest",
        "provider": "gateway",
        "alias": "gw",
    })
    config["active_model"] = "gw"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "hi")
        await stop_session(client, session_id)
    config["providers"].pop()
    config["models"].pop()
    config["active_model"] = default
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    calls = target_model.call_count

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "again")
        turns = (await read_session(client, session_id)).state.turns or []

    # Assert
    last = turns[-1]
    assert last.status.value == "failed"
    assert last.error is not None
    assert last.error.message == "Provider 'gateway' is no longer configured"
    assert target_model.call_count == calls


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_target_session_another_app_server_holds_is_refused_on_resume(
    session_id: str, process_services: ProcessServices
) -> None:
    # Do
    async with _another_client(process_services) as client:
        error = await refused(_resume(client, session_id))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"harnessCode": "session_busy"}
    assert error.message == f"Session is already open: {session_id}"


@pytest.mark.asyncio
async def test_a_prompt_on_a_session_another_app_server_took_is_refused_as_busy(
    vibe_client: AppServerClient, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The target reopens a Session that left its memory, and refuses it when
    another process took its lock meanwhile.
    """
    # Prepare
    send = TargetSessionApiTransport._send

    async def refusing(
        self: TargetSessionApiTransport, method: str, *args: Any
    ) -> dict[str, Any]:
        if method == "app_server/session/turn/start":
            raise SessionControlPlaneError(SESSION_IN_USE, "held elsewhere")
        return await send(self, method, *args)

    monkeypatch.setattr(TargetSessionApiTransport, "_send", refusing)

    # Do
    error = await refused(_start_turn(vibe_client, session_id, "hi"))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"harnessCode": "session_busy"}
    assert error.message == f"Session is already open: {session_id}"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_compaction_the_provider_refuses_is_a_compaction_failure(
    vibe_client: AppServerClient, session_id: str, target_model: respx.Route
) -> None:
    # Prepare
    target_model.mock(
        return_value=httpx.Response(400, json={"message": "provider rejected it"})
    )

    # Do
    error = await refused(
        vibe_client.request(
            "session/compact", SessionCompactParams(session_id=session_id)
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.COMPACTION_FAILED
    assert error.data == {
        "reason": "completion_rejected",
        "details": {"status_code": 400},
    }


@pytest.fixture
def priced_model(config_dir: Path) -> None:
    """The model priced so one reply of the suite (100 input and 50 output
    tokens) costs $0.0002. Set before the app server starts, which reads it then.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][0] |= {"input_price": 1.0, "output_price": 2.0}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


_RUN_LIMITS = [
    # One reply spends 150 tokens and $0.0002.
    pytest.param({"max_session_tokens": 150}, "token_limit", id="tokens"),
    pytest.param({"max_price": 0.0002}, "price_limit", id="price"),
]


async def _start_with_limits(
    client: AppServerClient, workspace: Path, limits: dict[str, Any]
) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace), **limits)),
        )
    )
    return started.state.session.id


async def _turn_ending(
    client: AppServerClient, session_id: str, text: str
) -> tuple[str, str | None]:
    """How the Turn that ``text`` starts ends, and its budget stop reason."""
    await _run_turn(client, session_id, text)
    turn = ((await read_session(client, session_id)).state.turns or [])[-1]
    return turn.status.value, turn.budget_stop_reason


def _prompts_sent(model: respx.Route) -> list[str]:
    """The last user message of each model call."""
    return [
        json.loads(call.request.content)["messages"][-1]["content"]
        for call in model.calls
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("priced_model")
@pytest.mark.parametrize(("limits", "reason"), _RUN_LIMITS)
async def test_a_spent_run_limit_interrupts_the_next_turn_before_its_model_call(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    limits: dict[str, Any],
    reason: str,
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    session_id = await _start_with_limits(vibe_client, workspace, limits)

    # Do
    endings = [
        await _turn_ending(vibe_client, session_id, "first"),
        await _turn_ending(vibe_client, session_id, "second"),
    ]

    # Assert
    assert endings == [("completed", None), ("interrupted", reason)]
    assert "second" not in _prompts_sent(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("priced_model", "finished_turn")
@pytest.mark.parametrize(("limits", "reason"), _RUN_LIMITS)
async def test_a_resumed_target_session_spends_the_new_runs_limit(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    limits: dict[str, Any],
    reason: str,
) -> None:
    """A resumed Session is held to the limits its resume sets."""
    # Prepare
    await stop_session(vibe_client, session_id)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await client.request(
            "session/resume",
            SessionResumeParams(
                session_id=session_id,
                agent_config=AgentConfig(cwd=str(workspace), **limits),
            ),
        )
        endings = [
            await _turn_ending(client, session_id, "first"),
            await _turn_ending(client, session_id, "second"),
        ]

    # Assert
    assert endings == [("completed", None), ("interrupted", reason)]
    assert "second" not in _prompts_sent(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_refused_resume_leaves_no_limit_to_the_next_resume(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A resume refused while another app server holds the Session sets no
    limit on a later resume without one.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    async with _another_client(process_services) as client:
        await refused(
            client.request(
                "session/resume",
                SessionResumeParams(
                    session_id=session_id,
                    agent_config=AgentConfig(
                        cwd=str(workspace), max_session_tokens=150
                    ),
                ),
            )
        )
        await stop_session(vibe_client, session_id)
        await _resume(client, session_id)
        endings = [
            await _turn_ending(client, session_id, "first"),
            await _turn_ending(client, session_id, "second"),
        ]

    # Assert
    assert endings == [("completed", None), ("completed", None)]


@pytest.mark.asyncio
@pytest.mark.usefixtures("priced_model")
async def test_a_run_without_limits_is_not_stopped(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    endings = [
        await _turn_ending(vibe_client, session_id, "first"),
        await _turn_ending(vibe_client, session_id, "second"),
    ]

    # Assert
    assert endings == [("completed", None), ("completed", None)]


@pytest.fixture
def other_folder(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """A trusted folder with its own instructions and a file only it has.

    Trusted as a client's trust prompt does before a move: its AGENTS.md
    applies only then.
    """
    # Apart from the Session's folder and the tests' own folders.
    folder = tmp_path_factory.mktemp("other")
    (folder / "AGENTS.md").write_text("Answer like a pirate.")
    (folder / "only-here.txt").write_text("found it")
    trusted_folders_manager.trust_for_session(folder)
    yield folder
    trusted_folders_manager.revoke_session_trust(folder)


async def _runtime(client: AppServerClient, session_id: str) -> RuntimeSnapshot:
    return RuntimeReadResponse.model_validate(
        await client.request("runtime/read", RuntimeReadParams(session_id=session_id))
    ).runtime


async def _relocate(
    client: AppServerClient, session_id: str, cwd: Path
) -> SessionRelocateResponse:
    return SessionRelocateResponse.model_validate(
        await client.request(
            "session/relocate",
            SessionRelocateParams(session_id=session_id, cwd=str(cwd)),
        )
    )


def _system_prompt(target_model: respx.Route) -> str:
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    return "\n".join(m["content"] for m in sent if m["role"] == "system")


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_session_moves_and_its_next_turn_runs_in_the_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The tools run there, the model reads its instructions and is told of the
    move, and clients see the move as on a local Session.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                # As the runtime asks about it: a relative path would be
                # judged inside the previous folder too.
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    moved = await _relocate(vibe_client, session_id, other_folder)
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")

    # Assert
    assert prompts == []
    assert moved.state.session.cwd == str(other_folder)
    [checkpoint] = [
        entry
        for entry in moved.state.history or []
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "relocation"
    ]
    assert checkpoint.details == {
        "cwd": str(other_folder),
        "previousCwd": str(workspace),
    }
    assert "Answer like a pirate." in _system_prompt(target_model)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert f"The working directory changed from {workspace} to {other_folder}" in sent
    assert "found it" in sent
    assert _meta(session_folder)["environment"]["working_directory"] == str(
        other_folder
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_move_whose_read_fails_still_runs_in_the_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runtime moved the Session with its config/write: a failed read after
    it must not leave Vibe judging its calls in the previous folder.
    """
    # Prepare
    read = SessionApiPath.read
    moving = True

    async def failing_while_moving(self: SessionApiPath, params: Any) -> Any:
        # Only the read after the runtime moved it, not those that prepare it.
        if moving and self._adapter.cwd == str(other_folder):
            raise RuntimeError("read failed")
        return await read(self, params)

    monkeypatch.setattr(SessionApiPath, "read", failing_while_moving)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    error = await refused(_relocate(vibe_client, session_id, other_folder))
    moving = False
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")
    moved = await read_session(vibe_client, session_id)

    # Assert
    assert error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert prompts == []
    assert moved.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_moved_session_streams_paths_from_its_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The events a client follows show paths as a read of the moved Session does."""
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    await _relocate(vibe_client, session_id, other_folder)
    incoming = vibe_client.incoming()
    streamed: list[str] = []

    async def follow() -> None:
        async for message in incoming:
            if isinstance(message, Notification):
                streamed.append(message.model_dump_json())

    following = asyncio.create_task(follow())

    # Do
    try:
        await _run_turn(vibe_client, session_id, "read it")
    finally:
        following.cancel()
        with suppress(asyncio.CancelledError):
            await following
        await incoming.aclose()

    # Assert
    sent = "\n".join(streamed)
    assert '"summary":"Reading only-here.txt"' in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_model_picked_for_the_session_survives_a_move(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The move keeps the Session's own model, as a local move keeps its pin."""
    # Prepare
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="alternate", session_only=True
        ),
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    sent = json.loads(target_model.calls.last.request.content)
    assert sent["model"] == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_an_approval_policy_picked_for_the_session_survives_a_move(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The move keeps the Session's policy, and the gate answers by it."""
    # Prepare
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="auto-approve"
        ),
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    prompts = await _run_answering(vibe_client, session_id, "write it", "deny")
    runtime = await _runtime(vibe_client, session_id)

    # Assert
    assert prompts == []
    assert (other_folder / "note.txt").exists()
    assert runtime.active_approval_policy.name == "auto-approve"


@pytest.fixture
def reviewer_agent_active(config_dir: Path) -> None:
    """``reviewer`` the default agent, before the app server starts."""
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "reviewer.toml").write_text(
        'display_name = "Reviewer"\ninstructions = "Review the code."\n',
        encoding="utf-8",
    )
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["default_agent"] = "reviewer"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent_active", "finished_turn")
async def test_the_agent_a_session_runs_survives_a_move(
    vibe_client: AppServerClient, session_id: str, other_folder: Path
) -> None:
    """The new folder's own default agent does not replace the agent a target
    Session runs.
    """
    # Prepare
    (other_folder / ".vibe").mkdir(exist_ok=True)
    (other_folder / ".vibe" / "config.toml").write_text(
        'default_agent = "default"\n', encoding="utf-8"
    )

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    runtime = await _runtime(vibe_client, session_id)

    # Assert
    assert runtime.active_agent.name == "reviewer"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_move_reply_covers_the_events_of_the_move(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client that applies the reply is not sent the move's checkpoint again,
    even when the stream publishes the move's events after the reply's read.
    """
    # Prepare
    publish = SessionApiPath._batch_events

    async def publish_late(
        self: SessionApiPath, *args: Any, **kwargs: Any
    ) -> list[Any]:
        await asyncio.sleep(0.3)
        return await publish(self, *args, **kwargs)

    monkeypatch.setattr(SessionApiPath, "_batch_events", publish_late)
    incoming = vibe_client.incoming()
    added: list[tuple[int, str]] = []

    async def follow() -> None:
        async for message in incoming:
            if isinstance(message, Notification) and message.method == (
                "history/entryAdded"
            ):
                params = cast(dict[str, Any], message.params)
                added.append((params["eventId"], params["entry"]["type"]))

    following = asyncio.create_task(follow())

    # Do
    try:
        moved = await _relocate(vibe_client, session_id, other_folder)
        await until_idle(vibe_client, session_id)
        await asyncio.sleep(0.2)
    finally:
        following.cancel()
        with suppress(asyncio.CancelledError):
            await following
        await incoming.aclose()

    # Assert
    checkpoints = [event for event, kind in added if kind == "checkpoint"]
    assert checkpoints
    assert all(event <= moved.state.event_id for event in checkpoints)


@pytest.mark.asyncio
async def test_a_session_moved_before_its_first_turn_starts_in_the_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The runtime has no Session to move yet: it starts in the new folder."""
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    moved = await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "read it")

    # Assert
    assert moved.state.session.cwd == str(other_folder)
    assert "Answer like a pirate." in _system_prompt(target_model)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_model_picked_after_a_move_before_the_first_prompt_runs_it(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The Session starts from the configuration of the folder it moved to."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _relocate(vibe_client, session_id, other_folder)

    # Do
    await vibe_client.request(
        "config/model/write",
        ModelConfigWriteParams(
            session_id=session_id, model_alias="alternate", session_only=True
        ),
    )
    await _run_turn(vibe_client, session_id, "hi")

    # Assert
    sent = json.loads(target_model.calls.last.request.content)
    assert sent["model"] == "alternate-model"


@pytest.mark.asyncio
async def test_a_session_saved_without_its_folder_can_move_and_runs_there(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target Session saved without its folder accepts a folder assignment and runs there."""
    # Prepare
    started_with = _target_session_store._agent_config

    def without_folder(*args: Any, **kwargs: Any) -> Any:
        agent_config, provider = started_with(*args, **kwargs)
        return agent_config.model_copy(update={"workdir": None}), provider

    monkeypatch.setattr(_target_session_store, "_agent_config", without_folder)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    await _run_turn(vibe_client, session_id, "read it")

    # Assert
    read = await read_session(vibe_client, session_id)
    assert read.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_moved_session_reopens_in_its_new_folder(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    await _relocate(vibe_client, session_id, other_folder)
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "read it")
        read = await read_session(client, session_id)

    # Assert
    assert read.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
@pytest.mark.parametrize("read_model_saved", [True, False], ids=["saved", "lost"])
async def test_a_moved_session_reopens_in_its_new_folder_without_its_metadata(
    read_model_saved: bool,
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The runtime's journal committed the move, but ``meta.json`` still names
    the old folder, as when the process stops before writing it; so may the
    runtime's read model, saved after the journal. The reopen follows the journal.
    """
    # Prepare
    await _relocate(vibe_client, session_id, other_folder)
    await stop_session(vibe_client, session_id)
    meta = _meta(session_folder)
    meta["environment"]["working_directory"] = str(workspace)
    (session_folder / "meta.json").write_text(json.dumps(meta))
    if not read_model_saved:
        record = session_folder / "target" / "session.record.json"
        saved = json.loads(record.read_text())
        saved["agentConfig"]["workdir"] = str(workspace)
        record.write_text(json.dumps(saved))
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        prompts = await _run_answering(client, session_id, "read it", "deny")
        read = await read_session(client, session_id)

    # Assert
    assert prompts == []
    assert read.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_move_the_runtime_refuses_is_a_configuration_refusal(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    other_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As a refused model write is: the Session stays where it was."""

    # Prepare
    async def refuse(self: SessionConfigWriter, change: Any, **kwargs: Any) -> Any:
        raise SessionConfigRejectedError(
            "The folder is not allowed", code="invalid_workdir"
        )

    monkeypatch.setattr(SessionConfigWriter, "update", refuse)

    # Do
    error = await refused(_relocate(vibe_client, session_id, other_folder))
    monkeypatch.undo()
    read = await read_session(vibe_client, session_id)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert "The folder is not allowed" in error.message
    assert read.state.session.cwd == str(workspace)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_session_moved_into_a_managed_worktree_reopens_there(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As Desktop moves a Session into a worktree: Vibe holds the worktree for
    the Session, and a reopen in another process opens the Session there.
    """
    # Prepare
    from git import Repo

    from vibe.core.git.worktree import WorktreeRepository
    from vibe.core.git.worktree.record import WorktreeClaim

    repository = Repo.init(workspace, initial_branch="main")
    repository.config_writer().set_value("user", "name", "Tester").release()
    repository.config_writer().set_value("user", "email", "t@example.com").release()
    (workspace / "only-in-git.txt").write_text("tracked\n", encoding="utf-8")
    repository.index.add(["only-in-git.txt"])
    repository.index.commit("initial")
    with WorktreeRepository.open(workspace) as worktrees:
        worktree = worktrees.prepare("moved-here").path.resolve()

    # Do
    moved = await _relocate(vibe_client, session_id, worktree)
    claim = WorktreeClaim.locate(worktree)
    record = None if claim is None else claim.read()
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-in-git.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "read it")
        read = await read_session(client, session_id)

    # Assert
    assert moved.state.session.cwd == str(worktree)
    assert record is not None
    assert record.ever_held
    assert read.state.session.cwd == str(worktree)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "tracked" in sent


@pytest.fixture
def separate_compaction_model(config_dir: Path) -> None:
    """A compaction model apart from the agent's, before the app server starts."""
    _configure(
        config_dir,
        compaction_model={
            "name": "summary-model",
            "provider": "mistral",
            "alias": "summary",
            "max_context_length": 32_000,
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("separate_compaction_model", "finished_turn")
async def test_a_move_writes_the_new_folders_compaction_window(
    vibe_client: AppServerClient,
    session_id: str,
    other_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The new folder's config gives the compaction model another window."""
    # Prepare
    (other_folder / ".vibe").mkdir(exist_ok=True)
    (other_folder / ".vibe" / "config.toml").write_text(
        tomli_w.dumps({
            "compaction_model": {
                "name": "summary-model",
                "provider": "mistral",
                "alias": "summary",
                "max_context_length": 16_000,
            }
        }),
        encoding="utf-8",
    )
    written: list[Any] = []
    write = _session_api_commands._with_target_model

    def recorded(current: Any, **kwargs: Any) -> Any:
        agent = write(current, **kwargs)
        written.append(agent)
        return agent

    monkeypatch.setattr(_session_api_commands, "_with_target_model", recorded)

    # Do
    await _relocate(vibe_client, session_id, other_folder)

    # Assert
    [moved] = written
    assert moved.compaction_completion is not None
    assert moved.compaction_completion["context_window"] == 16_000


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider", "finished_turn")
@pytest.mark.parametrize("closed", [False, True], ids=["open", "closed"])
async def test_a_move_to_a_folder_whose_model_runs_on_another_provider_moves_its_key(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    closed: bool,
) -> None:
    """The new folder maps the Session's model to another provider: the move
    writes that provider, and the Session calls it with that provider's key —
    open or closed and reopened.
    """
    # Prepare
    if closed:
        await stop_session(vibe_client, session_id)
    (other_folder / ".vibe").mkdir(exist_ok=True)
    (other_folder / ".vibe" / "config.toml").write_text(
        tomli_w.dumps({
            "models": [
                {"name": "other-model", "provider": "other", "alias": "devstral-latest"}
            ]
        }),
        encoding="utf-8",
    )
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))

    # Do
    if closed:
        async with _another_client(process_services) as client:
            await _relocate(client, session_id, other_folder)
            await _resume(client, session_id)
            await _run_turn(client, session_id, "again")
    else:
        await _relocate(vibe_client, session_id, other_folder)
        await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert _sent_model(target_model) == "other-model"
    headers = target_model.calls.last.request.headers
    assert headers["authorization"] == "Bearer other-key"
    assert (session_folder / "target" / "provider").read_text() == "other"


@pytest.mark.asyncio
async def test_a_move_before_the_first_message_shows_from_that_message(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Nothing is saved at the move, as on the local runtime; the first message
    starts the Session where it opened and moves it, so its history shows it.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    saved_at_the_move = (session_folder / "target").exists()
    await _run_turn(vibe_client, session_id, "hi")
    read = await read_session(vibe_client, session_id)

    # Assert
    assert not saved_at_the_move
    history = read.state.history or []
    [checkpoint] = [
        entry
        for entry in history
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "relocation"
    ]
    assert checkpoint.details == {
        "cwd": str(other_folder),
        "previousCwd": str(workspace),
    }
    first_message = next(
        entry for entry in history if isinstance(entry, PublicMessageEntry)
    )
    assert history.index(checkpoint) < history.index(first_message)
    assert read.state.session.cwd == str(other_folder)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_session_moves_and_reopens_in_another_app_server(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As Desktop moves a Session it shows but has not open, then opens it: the
    move is saved, and the open binds the Session in its new folder with its
    credential, as an open that followed no move does.
    """
    # Prepare
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        moved = await _relocate(client, session_id, other_folder)
        await _resume(client, session_id)
        prompts = await _run_answering(client, session_id, "read it", "deny")
        read = await read_session(client, session_id)

    # Assert
    assert moved.state.session.cwd == str(other_folder)
    [checkpoint] = [
        entry
        for entry in moved.state.history or []
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "relocation"
    ]
    assert checkpoint.details == {
        "cwd": str(other_folder),
        "previousCwd": str(workspace),
    }
    assert _meta(session_folder)["environment"]["working_directory"] == str(
        other_folder
    )
    # The runtime tells the model of the move: no second note waits for it.
    assert _meta(session_folder).get("pending_context_notes", []) == []
    assert prompts == []
    assert read.state.session.cwd == str(other_folder)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent
    assert "Answer like a pirate." in _system_prompt(target_model)
    assert target_model.calls.last.request.headers.get("authorization")


async def _move(
    client: AppServerClient,
    session_id: str,
    project: SessionMoveToLocalProject | SessionMoveToNoProject,
) -> SessionMoveResponse:
    return SessionMoveResponse.model_validate(
        await client.request(
            "session/move", SessionMoveParams(session_id=session_id, project=project)
        )
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_session_moves_to_a_project_and_its_next_turn_runs_there(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As a client moves a Session to a project: it runs in the project's
    folder, with its instructions, and is stamped with the project.
    """
    # Prepare
    project = LocalProjectStore().create(name="other", root_path=other_folder)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": str(other_folder / "only-here.txt")},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    moved = await _move(
        vibe_client, session_id, SessionMoveToLocalProject(id=project.id)
    )
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")

    # Assert
    assert prompts == []
    assert moved.state.session.cwd == str(other_folder)
    assert moved.state.session.project == PublicSessionProject(
        kind="local", id=project.id
    )
    assert _meta(session_folder)["project"]["id"] == project.id
    assert "Answer like a pirate." in _system_prompt(target_model)
    sent = json.dumps(json.loads(target_model.calls.last.request.content)["messages"])
    assert "found it" in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_session_moves_out_of_its_project_and_reopens_there(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    process_services: ProcessServices,
) -> None:
    """As a client moves a Session it shows but has not open out of any
    project: it gets a scratch folder of its own, where it reopens.
    """
    # Prepare
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        moved = await _move(client, session_id, SessionMoveToNoProject())
        await _resume(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    assert moved.state.session.project == PublicSessionProject(kind="none")
    assert moved.state.session.cwd not in (None, str(workspace))
    assert read.state.session.cwd == moved.state.session.cwd
    assert _meta(session_folder)["runtime"] == "target"
    assert _meta(session_folder)["environment"]["working_directory"] == (
        moved.state.session.cwd
    )


@pytest.mark.asyncio
async def test_a_closed_session_with_a_turn_left_running_is_not_moved(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Refused as a running Turn refuses a move, without carrying the Turn on
    in a process no client follows.
    """
    # Prepare
    started, release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            ),
            backend_contract_mistral_response("carried on"),
        ]
    )
    try:
        await _start_turn(vibe_client, session_id, "hi")
        await asyncio.wait_for(started.wait(), timeout=10)
        await stop_session(vibe_client, session_id)
    finally:
        release.set()
    calls = len(target_model.calls)

    # Do
    async with _another_client(process_services) as client:
        error = await refused(_relocate(client, session_id, other_folder))
        await asyncio.sleep(0.5)

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert len(target_model.calls) == calls
    assert _meta(session_folder)["environment"]["working_directory"] == str(workspace)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_move_survives_a_failed_close(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The move has landed by the close: a failed close does not undo it."""
    # Prepare
    await stop_session(vibe_client, session_id)

    async def failing_close(self: Any) -> None:
        raise RuntimeError("close failed")

    monkeypatch.setattr(
        _session_api_commands.SessionApiCommands, "close", failing_close
    )

    # Do
    async with _another_client(process_services) as client:
        moved = await _relocate(client, session_id, other_folder)

    # Assert
    assert moved.state.session.cwd == str(other_folder)
    assert _meta(session_folder)["environment"]["working_directory"] == str(
        other_folder
    )


@pytest.mark.asyncio
async def test_a_move_is_refused_while_a_turn_runs(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    other_folder: Path,
    waiting_turn: tuple[str, str],
) -> None:
    # Do
    error = await refused(
        vibe_client.request(
            "session/relocate",
            SessionRelocateParams(session_id=session_id, cwd=str(other_folder)),
        )
    )

    # Assert
    read = await read_session(vibe_client, session_id)
    assert error.code is ProtocolErrorCode.CONFLICT
    assert read.state.session.cwd == str(workspace)


def _repository_with_instructions(workspace: Path) -> None:
    """A git checkout whose AGENTS.md and ``where.txt`` are committed, then
    edited in the checkout only: a new worktree has the committed ones.
    """
    from git import Repo

    repository = Repo.init(workspace, initial_branch="main")
    repository.config_writer().set_value("user", "name", "Tester").release()
    repository.config_writer().set_value("user", "email", "t@example.com").release()
    (workspace / "AGENTS.md").write_text("Answer like a pirate.", encoding="utf-8")
    (workspace / "where.txt").write_text("committed\n", encoding="utf-8")
    repository.index.add(["AGENTS.md", "where.txt"])
    repository.index.commit("initial")
    (workspace / "where.txt").write_text("checkout edit\n", encoding="utf-8")
    (workspace / "AGENTS.md").write_text("Answer like a robot.", encoding="utf-8")


async def _start_in_new_worktree(client: AppServerClient, workspace: Path) -> str:
    """Start a Session in a new worktree of ``workspace``, as Vibe Desktop's
    new-worktree placement does.
    """
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace),
                    worktree=NewWorktreeInput(branch="feature", name="feature"),
                    trust_workspace=True,
                )
            ),
        )
    )
    return started.state.session.id


def _relocations(read: SessionReadResponse) -> list[PublicCheckpointEntry]:
    return [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "relocation"
    ]


@pytest.mark.asyncio
async def test_a_session_started_in_a_new_worktree_runs_there(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As on a local Session: its first Turn runs in the new worktree, on its
    branch, with the worktree's instructions, and no move is recorded; a
    reopen in another process opens it there.
    """
    # Prepare
    from git import Repo

    _repository_with_instructions(workspace)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "where.txt"}
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    session_id = await _start_in_new_worktree(vibe_client, workspace)
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")
    read = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    cwd = read.state.session.cwd
    worktree = read.state.session.worktree
    assert cwd is not None
    assert Path(cwd) != workspace
    assert Repo(cwd).active_branch.name == "feature"
    assert worktree is not None
    assert (worktree.path, worktree.branch) == (cwd, "feature")
    assert prompts == []
    assert "committed" in _tool_result_the_model_read(target_model)
    assert "Answer like a pirate." in _system_prompt(target_model)
    assert "Answer like a robot." not in _system_prompt(target_model)
    assert _relocations(read) == []
    session_folder = tmp_path / "sessions" / "unified" / session_id
    assert _meta(session_folder)["environment"]["working_directory"] == cwd
    assert reopened.state.session.cwd == cwd
    assert _capabilities(read).supports_worktrees


@pytest.mark.asyncio
async def test_a_session_started_in_a_new_worktree_shows_the_worktree_row(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """Where a local Session's first Turn puts it: after that Turn's message,
    live and after a reopen in another process.
    """
    # Prepare
    _repository_with_instructions(workspace)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    session_id = await _start_in_new_worktree(vibe_client, workspace)
    turn_id = await _run_turn(vibe_client, session_id, "hi")
    await _run_turn(vibe_client, session_id, "again")
    live = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    expected = [
        "user: hi",
        "worktree completed:",
        "assistant: Done",
        "user: again",
        "assistant: Done",
    ]
    assert _rows(live) == expected
    assert _rows(reopened) == expected
    worktree = next(
        entry
        for entry in reopened.state.history or []
        if isinstance(entry, PublicEffectEntry) and entry.detail.kind == "worktree"
    )
    assert worktree.turn_id == turn_id
    assert worktree.title == "worktree"


@pytest.mark.asyncio
async def test_context_sent_while_the_new_worktree_is_made_waits_for_it(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Context starts a target Session in the runtime, in the folder it runs
    in: sent before the worktree exists, it waits for it, so the Session
    starts there, as a Turn does, and no move is recorded.
    """
    # Prepare
    from vibe.app_server._worktree_session import SessionWorktrees

    _repository_with_instructions(workspace)
    start_waits, worktree_may_land = asyncio.Event(), asyncio.Event()
    resolve = SessionWorktrees.resolve_for_start
    wait_to_start = TargetRuntimeSession.wait_to_start

    async def signalling_wait(session: TargetRuntimeSession) -> None:
        start_waits.set()
        await wait_to_start(session)

    async def resolve_when_allowed(
        worktrees: SessionWorktrees, options: SessionOptions, *args: Any, **kwargs: Any
    ) -> Any:
        if options.worktree is not None:
            await worktree_may_land.wait()
        return await resolve(worktrees, options, *args, **kwargs)

    monkeypatch.setattr(TargetRuntimeSession, "wait_to_start", signalling_wait)
    monkeypatch.setattr(SessionWorktrees, "resolve_for_start", resolve_when_allowed)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "where.txt"}
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    session_id = await _start_in_new_worktree(vibe_client, workspace)
    inject = asyncio.create_task(
        vibe_client.request(
            "session/context/inject",
            ContextInjectParams(
                session_id=session_id, input=[TextContentBlock(text="the build is red")]
            ),
        )
    )
    await asyncio.wait(
        {inject, asyncio.create_task(start_waits.wait())},
        timeout=5,
        return_when=asyncio.FIRST_COMPLETED,
    )
    held = start_waits.is_set() and not inject.done()
    worktree_may_land.set()
    await inject
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")
    read = await read_session(vibe_client, session_id)

    # Assert
    cwd = read.state.session.cwd
    assert held
    assert cwd is not None
    assert Path(cwd) != workspace
    assert prompts == []
    assert "committed" in _tool_result_the_model_read(target_model)
    assert "the build is red" in target_model.calls.last.request.content.decode()
    assert _relocations(read) == []


@pytest.mark.asyncio
async def test_context_after_a_failed_worktree_move_starts_where_the_session_opened(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move into the new worktree that fails deletes the worktree: the
    Session stays where it opened, as a local one does, so context sent then
    starts it there, not in the deleted worktree.
    """
    # Prepare
    _repository_with_instructions(workspace)
    adopt_attempted = asyncio.Event()

    async def failing_adopt(
        _backend: UnifiedHarnessBackendAdapter, _context: Any
    ) -> None:
        adopt_attempted.set()
        raise RuntimeError("adoption failed")

    monkeypatch.setattr(UnifiedHarnessBackendAdapter, "adopt_context", failing_adopt)

    # Do
    session_id = await _start_in_new_worktree(vibe_client, workspace)
    await asyncio.wait_for(adopt_attempted.wait(), timeout=5)
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    read = await read_session(vibe_client, session_id)

    # Assert
    session_folder = tmp_path / "sessions" / "unified" / session_id
    assert read.state.session.cwd == str(workspace)
    assert _meta(session_folder)["environment"]["working_directory"] == str(workspace)
    assert _relocations(read) == []


@pytest.mark.asyncio
async def test_a_move_after_a_failed_worktree_adoption_starts_in_the_checkout(
    vibe_client: AppServerClient,
    workspace: Path,
    other_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move after the worktree's cleanup does not start the runtime in the
    deleted worktree first: it starts in the checkout, then moves.
    """
    # Prepare
    from vibe.app_server._worktree_session import SessionWorktrees

    _repository_with_instructions(workspace)
    removed = asyncio.Event()
    cleanup = SessionWorktrees.cleanup

    async def cleanup_and_signal(worktrees: SessionWorktrees, resolution: Any) -> None:
        try:
            await cleanup(worktrees, resolution)
        finally:
            removed.set()

    async def failing_adopt(
        _backend: UnifiedHarnessBackendAdapter, _context: Any
    ) -> None:
        raise RuntimeError("adoption failed")

    monkeypatch.setattr(SessionWorktrees, "cleanup", cleanup_and_signal)
    monkeypatch.setattr(UnifiedHarnessBackendAdapter, "adopt_context", failing_adopt)

    # Do
    session_id = await _start_in_new_worktree(vibe_client, workspace)
    await asyncio.wait_for(removed.wait(), timeout=5)
    await _relocate(vibe_client, session_id, other_folder)
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    read = await read_session(vibe_client, session_id)

    # Assert
    assert read.state.session.cwd == str(other_folder)
    [checkpoint] = _relocations(read)
    assert checkpoint.details == {
        "cwd": str(other_folder),
        "previousCwd": str(workspace),
    }


@pytest.mark.asyncio
async def test_a_move_failing_after_adopting_the_worktree_starts_in_the_checkout(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move that fails once the worktree's context is adopted still deletes
    the worktree: context sent then starts the Session in the checkout it
    opened in, not in the deleted worktree.
    """
    # Prepare
    _repository_with_instructions(workspace)
    failed = asyncio.Event()

    async def failing_after_adoption(
        _backend: UnifiedHarnessBackendAdapter, _previous: Any
    ) -> None:
        failed.set()
        raise RuntimeError("adoption failed")

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter,
        "_adopted_permission_store",
        failing_after_adoption,
    )

    # Do
    session_id = await _start_in_new_worktree(vibe_client, workspace)
    await asyncio.wait_for(failed.wait(), timeout=5)
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    read = await read_session(vibe_client, session_id)

    # Assert
    session_folder = tmp_path / "sessions" / "unified" / session_id
    assert read.state.session.cwd == str(workspace)
    assert _meta(session_folder)["environment"]["working_directory"] == str(workspace)


@pytest.mark.asyncio
async def test_a_move_cancelled_after_adopting_the_worktree_starts_there(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A move cancelled once the worktree's context is adopted keeps the
    worktree, and the tools run in it: context sent then starts the Session
    there, not in the checkout it opened in.
    """
    # Prepare
    _repository_with_instructions(workspace)
    cancelled = asyncio.Event()

    async def cancelled_after_adoption(
        _backend: UnifiedHarnessBackendAdapter, _previous: Any
    ) -> None:
        cancelled.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter,
        "_adopted_permission_store",
        cancelled_after_adoption,
    )

    # Do
    session_id = await _start_in_new_worktree(vibe_client, workspace)
    await asyncio.wait_for(cancelled.wait(), timeout=5)
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    read = await read_session(vibe_client, session_id)

    # Assert
    cwd = read.state.session.cwd
    session_folder = tmp_path / "sessions" / "unified" / session_id
    assert cwd is not None
    assert Path(cwd) != workspace
    assert Path(cwd).is_dir()
    assert _meta(session_folder)["environment"]["working_directory"] == cwd
    assert _relocations(read) == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_target_session_is_pinned_in_its_metadata(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
) -> None:
    """The target runtime cannot read a closed Session, which a pin needs not."""
    # Prepare
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        pinned = SessionPinResponse.model_validate(
            await client.request(
                "session/pin", SessionPinParams(session_id=session_id, pinned=True)
            )
        )

    # Assert
    meta = _meta(session_folder)
    assert pinned.pinned_at is not None
    assert meta["pinned_at"] is not None
    assert meta["runtime"] == "target"


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_target_session_with_unreadable_meta_json_is_refused_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    process_services: ProcessServices,
) -> None:
    """Its folder is unknown, so its tools must not run in the caller's."""
    # Prepare
    await stop_session(vibe_client, session_id)
    (session_folder / "meta.json").write_text("{not json")

    # Do
    async with _another_client(process_services) as client:
        error = await refused(
            client.request(
                "session/resume",
                SessionResumeParams(
                    session_id=session_id,
                    agent_config=AgentConfig(cwd=str(workspace.parent)),
                ),
            )
        )

    # Assert
    assert error.code is ProtocolErrorCode.INTERNAL_ERROR
    assert "has no recorded folder" in error.message


async def _start_with_turn_limit(
    client: AppServerClient, workspace: Path, max_turns: int | None
) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace), auto_approve=True, max_turns=max_turns
                )
            ),
        )
    )
    return started.state.session.id


async def _resume_with_turn_limit(
    client: AppServerClient, session_id: str, workspace: Path, max_turns: int | None
) -> None:
    await client.request(
        "session/resume",
        SessionResumeParams(
            session_id=session_id,
            agent_config=AgentConfig(
                cwd=str(workspace), auto_approve=True, max_turns=max_turns
            ),
        ),
    )


def _two_calls(target_model: respx.Route, build: Callable[..., httpx.Response]) -> None:
    """The next Turn takes two model calls: a command, then the answer."""
    target_model.mock(side_effect=[_bash_call(build, "echo ran"), build("Done")])


async def _last_turn_stop(client: AppServerClient, session_id: str) -> object:
    turns = (await read_session(client, session_id)).state.turns or []
    return (turns[-1].status.value, turns[-1].stop_reason)


@pytest.mark.asyncio
async def test_a_turn_limit_stops_the_turn_on_the_call_past_it(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """``--max-turns 1`` stops after one model call, as on the local runtime."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    _two_calls(target_model, backend_contract_mistral_response)

    # Do
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count == 1
    assert await _last_turn_stop(vibe_client, session_id) == (
        "completed",
        PublicTurnStopReason.LIMIT,
    )


@pytest.mark.asyncio
async def test_a_resume_with_a_turn_limit_stops_the_turn_on_the_call_past_it(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, None)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    async with _another_client(process_services) as client:
        await _resume_with_turn_limit(client, session_id, workspace, 1)
        await _run_turn(client, session_id, "run it")
        stop = await _last_turn_stop(client, session_id)

    # Assert
    assert target_model.call_count - before == 1
    assert stop == ("completed", PublicTurnStopReason.LIMIT)


@pytest.mark.asyncio
async def test_a_resume_without_a_turn_limit_lifts_the_one_the_start_set(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A resume binds the Session with its own limit, as on the local runtime."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    async with _another_client(process_services) as client:
        await _resume_with_turn_limit(client, session_id, workspace, None)
        await _run_turn(client, session_id, "run it")
        stop = await _last_turn_stop(client, session_id)

    # Assert
    assert target_model.call_count - before == 2
    assert stop == ("completed", None)


@pytest.mark.asyncio
async def test_a_resume_in_the_same_app_server_keeps_an_unchanged_turn_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    await _resume_with_turn_limit(vibe_client, session_id, workspace, 1)
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count - before == 1
    assert await _last_turn_stop(vibe_client, session_id) == (
        "completed",
        PublicTurnStopReason.LIMIT,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial", "resumed", "calls", "stop"),
    [(1, None, 2, None), (1, 2, 2, None), (None, 1, 1, PublicTurnStopReason.LIMIT)],
    ids=["lifted", "raised", "tightened"],
)
async def test_a_resume_in_the_same_app_server_applies_a_new_turn_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    initial: int | None,
    resumed: int | None,
    calls: int,
    stop: PublicTurnStopReason | None,
) -> None:
    """Resuming a bound Session with another turn limit updates the live limit."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, initial)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    await _resume_with_turn_limit(vibe_client, session_id, workspace, resumed)
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count - before == calls
    assert await _last_turn_stop(vibe_client, session_id) == ("completed", stop)


@pytest.mark.asyncio
async def test_a_resume_after_another_session_took_the_connection_applies_the_new_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Starting another Session leaves the first bound; resuming it updates its limit."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await _start_with_turn_limit(vibe_client, workspace, None)
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    await _resume_with_turn_limit(vibe_client, session_id, workspace, None)
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count - before == 2
    assert await _last_turn_stop(vibe_client, session_id) == ("completed", None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initial", "updated", "calls", "stop"),
    [(None, 1, 1, PublicTurnStopReason.LIMIT), (1, 2, 2, None), (1, 0, 2, None)],
    ids=["tightened", "raised", "lifted"],
)
@pytest.mark.parametrize("started", [False, True], ids=["unstarted", "started"])
async def test_updating_max_turns_on_an_open_session_applies_the_new_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    initial: int | None,
    updated: int,
    calls: int,
    stop: PublicTurnStopReason | None,
    started: bool,
) -> None:
    """``session/settings/update`` changes the turn limit of an open target Session."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, initial)
    if started:
        target_model.mock(return_value=backend_contract_mistral_response("Done"))
        await _run_turn(vibe_client, session_id, "hi")
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    await vibe_client.request(
        "session/settings/update",
        SessionSettingsUpdateParams(session_id=session_id, max_turns=updated),
    )
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count - before == calls
    assert await _last_turn_stop(vibe_client, session_id) == ("completed", stop)


@pytest.mark.asyncio
async def test_updating_max_turns_on_a_stacked_open_persists_after_it_closes(
    vibe_client: AppServerClient,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Closing a stacked open of the same Session keeps an updated turn limit."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    store = next(
        host._store
        for host in process_services.target_runtimes._hosts.values()
        if host._store is not None
    )
    stacked_obs = _target_session_store.TargetObservationQueue()
    store._open_stack[session_id].append(
        dataclasses.replace(store._open_stack[session_id][-1], observations=stacked_obs)
    )
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    await vibe_client.request(
        "session/settings/update",
        SessionSettingsUpdateParams(session_id=session_id, max_turns=2),
    )
    store._pop_open_record(session_id, stacked_obs)
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert target_model.call_count - before == 2
    assert await _last_turn_stop(vibe_client, session_id) == ("completed", None)


@pytest.mark.asyncio
async def test_resuming_with_a_new_turn_limit_updates_stacked_opens(
    vibe_client: AppServerClient,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Closing a resumed view of an already-open Session keeps its new turn limit."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    store = next(
        host._store
        for host in process_services.target_runtimes._hosts.values()
        if host._store is not None
    )
    older_obs = _target_session_store.TargetObservationQueue()
    store._open_stack[session_id].insert(
        0,
        dataclasses.replace(store._open_stack[session_id][-1], observations=older_obs),
    )

    # Do
    await _resume_with_turn_limit(vibe_client, session_id, workspace, max_turns=2)
    await stop_session(vibe_client, session_id)

    # Assert
    assert store.turn_limit(session_id) == 2
    store._pop_open_record(session_id, older_obs)


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider")
async def test_provider_switch_applies_the_current_turn_limit(
    vibe_client: AppServerClient,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A model write that switches providers also writes ``max_iterations``."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    store = next(
        host._store
        for host in process_services.target_runtimes._hosts.values()
        if host._store is not None
    )
    store.set_turn_limit(session_id, 2)
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "run it")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert target_model.call_count - before == 2
    assert await _last_turn_stop(vibe_client, session_id) == ("completed", None)


@pytest.mark.asyncio
async def test_a_prompt_queued_while_idle_starts_a_turn_that_names_it(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The CLI enqueues every prompt and marks it sent when its Turn starts."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("queued answer"))
    incoming = vibe_client.incoming()

    # Do
    try:
        queued = await _enqueue(vibe_client, session_id, "hi")
        started = await _next_message(incoming, Notification, "turn/started")
    finally:
        await incoming.aclose()
    await until_idle(vibe_client, session_id)

    # Assert
    turn = started.params["turn"]
    assert isinstance(turn, dict)
    assert turn["queueItemId"] == queued.queue_item_id
    assert _texts(await read_session(vibe_client, session_id)) == [
        "hi",
        "queued answer",
    ]


@pytest.mark.asyncio
async def test_a_prompt_queued_while_a_turn_runs_waits_then_starts(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The app server owns the prompt queue on the target runtime too."""
    # Prepare
    _, callback_id = waiting_turn
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("queued answer"),
        ]
    )
    incoming = vibe_client.incoming()

    # Do
    try:
        queued = await _enqueue(vibe_client, session_id, "while busy")
        await vibe_client.request(
            "callback/result", _approval(session_id, callback_id, "approve")
        )
        started = await _next_message(incoming, Notification, "turn/started")
    finally:
        await incoming.aclose()
    await until_idle(vibe_client, session_id)

    # Assert
    assert queued.waits is True
    turn = started.params["turn"]
    assert isinstance(turn, dict)
    assert turn["queueItemId"] == queued.queue_item_id
    texts = _texts(await read_session(vibe_client, session_id))
    assert "while busy" in texts
    assert "queued answer" in texts


async def _wait_queue_empty(client: AppServerClient, session_id: str) -> None:
    for _ in range(50):
        current = TurnQueueReadResponse.model_validate(
            await client.request(
                "session/turn/queue/read", TurnQueueReadParams(session_id=session_id)
            )
        )
        if not current.queue.items:
            return
        await asyncio.sleep(0.05)
    pytest.fail("Queue did not drain")


async def _enqueue_and_run(client: AppServerClient, session_id: str, text: str) -> None:
    incoming = client.incoming()
    try:
        await _enqueue(client, session_id, text)
        await _next_message(incoming, Notification, "turn/started")
    finally:
        await incoming.aclose()
    await until_idle(client, session_id)


@pytest.mark.asyncio
async def test_a_standalone_context_entry_queued_while_busy_reaches_the_next_turn(
    seeing_model: None,
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A standalone context entry (with text and a workspace image) queued while busy drains into the next Turn."""
    _, callback_id = waiting_turn
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("Saw the context"),
        ]
    )
    image = workspace / "ctx-shot.png"
    image.write_bytes(_PNG)

    queued = TurnEnqueueResponse.model_validate(
        await vibe_client.request(
            "session/turn/enqueue",
            TurnEnqueueParams.model_validate({
                "sessionId": session_id,
                "entries": [
                    {
                        "role": "context",
                        "content": [
                            {"type": "text", "text": "remember zebra-42"},
                            {
                                "type": "image",
                                "uri": str(image),
                                "mediaType": "image/png",
                            },
                        ],
                    }
                ],
            }),
        )
    )
    queue_state = TurnQueueReadResponse.model_validate(
        await vibe_client.request(
            "session/turn/queue/read", TurnQueueReadParams(session_id=session_id)
        )
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    await _wait_queue_empty(vibe_client, session_id)
    await _enqueue_and_run(vibe_client, session_id, "what was in context?")

    assert queued.waits is True
    assert [item.id for item in queue_state.queue.items] == [queued.queue_item_id]
    assert "remember zebra-42" in target_model.calls[-1].request.content.decode()
    assert _sent_images(target_model) == [_PNG_DATA_URL]


@pytest.mark.asyncio
async def test_a_context_entry_paired_with_a_user_prompt_reaches_the_turn(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A plain context entry queued ahead of a user prompt reaches that Turn."""
    # Prepare
    _, callback_id = waiting_turn
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("Paired answer"),
        ]
    )

    # Do
    incoming = vibe_client.incoming()
    try:
        queued = TurnEnqueueResponse.model_validate(
            await vibe_client.request(
                "session/turn/enqueue",
                TurnEnqueueParams(
                    session_id=session_id,
                    entries=[
                        TurnContextInputEntry(
                            content=[
                                SessionTextContentBlock(text="paired context note")
                            ]
                        ),
                        TurnUserInputEntry(
                            content=[SessionTextContentBlock(text="paired prompt")]
                        ),
                    ],
                ),
            )
        )
        await vibe_client.request(
            "callback/result", _approval(session_id, callback_id, "approve")
        )
        await _next_message(incoming, Notification, "turn/started")
    finally:
        await incoming.aclose()
    await until_idle(vibe_client, session_id)

    # Assert
    assert queued.waits is True
    last_request = json.loads(target_model.calls[-1].request.content)
    payload = json.dumps(last_request)
    assert "paired context note" in payload
    assert "paired prompt" in payload


@pytest.mark.asyncio
async def test_a_queued_context_entry_can_be_edited_replaced_and_resumed(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Queued context entries support edit, replace, and resume on target Sessions."""
    # Prepare
    turn_id, _ = waiting_turn
    target_model.mock(
        return_value=backend_contract_mistral_response("Saw replaced context")
    )

    # Do
    queued = TurnEnqueueResponse.model_validate(
        await vibe_client.request(
            "session/turn/enqueue",
            TurnEnqueueParams(
                session_id=session_id,
                entries=[
                    TurnContextInputEntry(
                        content=[SessionTextContentBlock(text="original context")]
                    )
                ],
            ),
        )
    )
    assert queued.queue_item_id is not None
    edit_id = uuid.uuid4()
    TurnQueueEditStartResponse.model_validate(
        await vibe_client.request(
            "session/turn/queue/edit/start",
            TurnQueueEditStartParams(
                session_id=session_id,
                queue_item_id=queued.queue_item_id,
                edit_id=edit_id,
            ),
        )
    )
    saved = TurnQueueEditSaveResponse.model_validate(
        await vibe_client.request(
            "session/turn/queue/edit/save",
            TurnQueueEditSaveParams(
                idempotency_key="save-ctx-1",
                session_id=session_id,
                queue_item_id=queued.queue_item_id,
                edit_id=edit_id,
                entries=[
                    TurnContextInputEntry(
                        content=[SessionTextContentBlock(text="edited context")]
                    )
                ],
            ),
        )
    )
    replaced = TurnQueueReplaceResponse.model_validate(
        await vibe_client.request(
            "session/turn/queue/replace",
            TurnQueueReplaceParams(
                session_id=session_id,
                queue_item_id=saved.queue_item_id,
                entries=[
                    TurnContextInputEntry(
                        content=[SessionTextContentBlock(text="replaced context")]
                    )
                ],
            ),
        )
    )
    assert replaced.queue_item_id is not None
    # Interrupting the running Turn pauses the queue so we can resume it.
    await vibe_client.request(
        "turn/interrupt",
        TurnInterruptParams(session_id=session_id, expected_turn_id=turn_id),
    )
    await until_idle(vibe_client, session_id)
    paused_queue = TurnQueueReadResponse.model_validate(
        await vibe_client.request(
            "session/turn/queue/read", TurnQueueReadParams(session_id=session_id)
        )
    )
    assert paused_queue.queue.paused is True
    assert len(paused_queue.queue.items) == 1
    TurnQueueResumeResponse.model_validate(
        await vibe_client.request(
            "session/turn/queue/resume", TurnQueueResumeParams(session_id=session_id)
        )
    )
    await _wait_queue_empty(vibe_client, session_id)
    await _enqueue_and_run(vibe_client, session_id, "what context did you get?")

    # Assert
    last_request = json.loads(target_model.calls[-1].request.content)
    payload = json.dumps(last_request)
    assert "replaced context" in payload
    assert "original context" not in payload
    assert "edited context" not in payload


@pytest.mark.asyncio
async def test_a_queued_prompt_with_plain_context_and_invoked_skill_delivers_both(
    vibe_client: AppServerClient,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A queued prompt carrying plain context and an invoked skill delivers both."""
    # Prepare
    skill_file = config_dir / "skills" / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text(
        "---\nname: demo\ndescription: Demo skill\n---\nFollow demo-skill-body.\n",
        encoding="utf-8",
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    started = SessionStartResponse.model_validate(
        await vibe_client.request("session/start", SessionStartParams())
    )
    sid = started.state.session.id

    # Do
    incoming = vibe_client.incoming()
    try:
        await vibe_client.request(
            "session/turn/enqueue",
            TurnEnqueueParams(
                session_id=sid,
                entries=[
                    TurnContextInputEntry(
                        content=[SessionTextContentBlock(text="extra plain context")]
                    ),
                    TurnUserInputEntry(
                        content=[SessionTextContentBlock(text="/demo run")]
                    ),
                ],
            ),
        )
        await _next_message(incoming, Notification, "turn/started")
    finally:
        await incoming.aclose()
    await until_idle(vibe_client, sid)

    # Assert
    last_request = json.loads(target_model.calls[-1].request.content)
    payload = json.dumps(last_request)
    assert "extra plain context" in payload
    assert "Follow demo-skill-body." in payload


@pytest.mark.asyncio
async def test_a_queued_context_entry_with_a_disallowed_image_file_is_refused_at_enqueue(
    seeing_model: None, vibe_client: AppServerClient, session_id: str, tmp_path: Path
) -> None:
    """A queued context entry pointing to an image outside the workspace is refused up-front."""
    outside = tmp_path / "outside-ctx.png"
    outside.write_bytes(_PNG)

    error = await refused(
        vibe_client.request(
            "session/turn/enqueue",
            TurnEnqueueParams.model_validate({
                "sessionId": session_id,
                "entries": [
                    {
                        "role": "context",
                        "content": [
                            {
                                "type": "image",
                                "uri": str(outside),
                                "mediaType": "image/png",
                            }
                        ],
                    }
                ],
            }),
        )
    )

    assert error.code is ProtocolErrorCode.INVALID_PARAMS


@pytest.mark.asyncio
async def test_a_turn_start_while_a_turn_runs_is_a_turn_conflict(
    vibe_client: AppServerClient, session_id: str, waiting_turn: tuple[str, str]
) -> None:
    # Prepare
    turn_id, _ = waiting_turn

    # Do
    error = await refused(_start_turn(vibe_client, session_id, "another"))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {
        "harnessCode": "turn_conflict",
        "details": {"active_turn_id": turn_id},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "turn/steer",
            lambda sid: TurnSteerParams(
                session_id=sid,
                expected_turn_id="another-turn",
                message=[TextContentBlock(text="also this")],
            ),
            id="steer",
        ),
        pytest.param(
            "turn/interrupt",
            lambda sid: TurnInterruptParams(
                session_id=sid, expected_turn_id="another-turn"
            ),
            id="interrupt",
        ),
    ],
)
async def test_a_command_that_names_another_turn_is_stale_and_names_the_active_one(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    # Prepare
    turn_id, _ = waiting_turn

    # Do
    error = await refused(vibe_client.request(method, params(session_id)))

    # Assert
    assert error.code is ProtocolErrorCode.STALE_TURN
    assert error.data == {"activeTurnId": turn_id}


@pytest.mark.asyncio
async def test_an_interrupt_with_no_active_turn_is_a_conflict(
    vibe_client: AppServerClient, session_id: str, finished_turn: str
) -> None:
    # Do
    error = await refused(
        vibe_client.request(
            "turn/interrupt",
            TurnInterruptParams(session_id=session_id, expected_turn_id=finished_turn),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.message == "No active turn"


def _shell(session_id: str, command: str) -> SessionShellCommandParams:
    """A manual ``!`` command, as the CLI sends it."""
    return SessionShellCommandParams(session_id=session_id, command=command)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.parametrize(
    "turned", [False, True], ids=["before any turn", "after a turn"]
)
async def test_a_shell_command_reaches_the_next_turn_without_starting_one(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    turned: bool,
) -> None:
    """As on the local runtime, the output reaches the model with the next prompt."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    if turned:
        await _run_turn(vibe_client, session_id, "hi")
    turns = (await read_session(vibe_client, session_id)).state.turns or []

    # Do
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf marker-1198")
    )
    after = (await read_session(vibe_client, session_id)).state.turns or []
    await _run_turn(vibe_client, session_id, "what did it print?")

    # Assert
    assert len(after) == len(turns)
    sent = target_model.calls.last.request.content.decode()
    assert "Manual `!` command result" in sent
    assert "marker-1198" in sent


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_shell_command_that_mentions_a_file_reaches_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Vibe adds the mentioned file to the context, as on the local runtime."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    (workspace / "notes.md").write_text("marker-in-the-file\n", encoding="utf-8")

    # Do
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf 'see @notes.md'")
    )
    await _run_turn(vibe_client, session_id, "what does it say?")

    # Assert
    sent = target_model.calls.last.request.content.decode()
    assert "see @notes.md" in sent
    assert "marker-in-the-file" in sent


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_shell_command_before_a_close_reaches_the_turn_after_a_reopen(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The command saves the Session it starts, and the target keeps the output."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf marker-1198")
    )
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "what did it print?")

    # Assert
    assert _meta(session_folder)["runtime"] == "target"
    assert "marker-1198" in target_model.calls.last.request.content.decode()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_shell_command_while_a_turn_runs_is_left_out_of_context(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    waiting_turn: tuple[str, str],
) -> None:
    """As on the local runtime: the command runs, but its output reaches no model."""
    # Prepare
    _, callback_id = waiting_turn

    # Do
    response = await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf marker-1198")
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert response["contextInjected"] is False
    assert target_model.call_count == 2
    for call in target_model.calls:
        assert "marker-1198" not in call.request.content.decode()


def _rows(read: SessionReadResponse) -> list[str]:
    """The transcript's messages and app-server rows, as a client lists them."""
    rows: list[str] = []
    for entry in read.state.history or []:
        if isinstance(entry, PublicMessageEntry):
            rows.append(f"{entry.role}: {entry.text}")
        elif isinstance(entry, PublicEffectEntry) and entry.detail.kind in {
            "shell",
            "worktree",
        }:
            status = getattr(entry.state, "status", None)
            output = getattr(entry.state, "output_text", None) or ""
            rows.append(f"{entry.detail.kind} {status}: {output}".rstrip())
    return rows


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_shell_command_block_shows_live_and_after_a_reopen(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """As a local Session keeps it in its history: in place, before and after a
    Turn, and in another process after a reopen.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await vibe_client.request("session/shellCommand", _shell(session_id, "printf one"))
    await _run_turn(vibe_client, session_id, "hi")
    await vibe_client.request("session/shellCommand", _shell(session_id, "printf two"))
    live = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        # As a picker's preview reads it, with no open.
        closed = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    expected = [
        "shell completed: one",
        "user: hi",
        "assistant: Done",
        "shell completed: two",
    ]
    assert _rows(live) == expected
    assert _rows(closed) == expected
    assert _rows(reopened) == expected


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
async def test_a_rewind_drops_the_shell_blocks_it_cuts(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """As the local runtime cuts its history: a block run after the message a
    rewind goes back to is gone, also after a reopen.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await vibe_client.request("session/shellCommand", _shell(session_id, "printf kept"))
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    await vibe_client.request("session/shellCommand", _shell(session_id, "printf cut"))
    second = next(
        entry
        for entry in (await read_session(vibe_client, session_id)).state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.text == "second"
    )

    # Do
    await vibe_client.request(
        "session/rewind",
        SessionRewindParams(
            session_id=session_id, entry_id=second.id, inplace=True, restore_files=False
        ),
    )
    rewound = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    expected = ["shell completed: kept", "user: first", "assistant: Done"]
    assert _rows(rewound) == expected
    assert _rows(reopened) == expected


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="uses POSIX shell commands")
@pytest.mark.parametrize(
    ("at", "expected"),
    [
        pytest.param(
            None,
            [
                "shell completed: before",
                "user: first",
                "assistant: Done",
                "shell completed: between",
                "user: second",
                "assistant: Done",
            ],
            id="the whole conversation",
        ),
        pytest.param(
            "first",
            ["shell completed: before", "user: first", "assistant: Done"],
            id="at a message",
        ),
    ],
)
async def test_a_fork_keeps_the_shell_blocks_of_the_history_it_copies(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    at: str | None,
    expected: list[str],
) -> None:
    """The fork shows the blocks its model sees: those up to its last Turn's
    end, also after a reopen.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf before")
    )
    await _run_turn(vibe_client, session_id, "first")
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf between")
    )
    await _run_turn(vibe_client, session_id, "second")
    await vibe_client.request(
        "session/shellCommand", _shell(session_id, "printf after")
    )
    entry_id = (
        None
        if at is None
        else _user_entry_id(await read_session(vibe_client, session_id), at)
    )

    # Do
    forked = await _fork(vibe_client, session_id, entry_id=entry_id, attach=False)
    fork_id = forked.state.session.id
    async with _another_client(process_services) as client:
        await _resume(client, fork_id)
        reopened = await read_session(client, fork_id)

    # Assert
    assert _rows(SessionReadResponse(state=forked.state)) == expected
    assert _rows(reopened) == expected


@pytest.mark.asyncio
async def test_context_a_client_adds_between_turns_reaches_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    await _run_turn(vibe_client, session_id, "why?")

    # Assert
    assert "the build is red" in target_model.calls.last.request.content.decode()


def _messages(read: SessionReadResponse) -> list[tuple[str, str | None, str]]:
    """The transcript's messages as a client lists them: role, source, text."""
    return [
        (entry.role, entry.source, entry.text)
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry)
    ]


async def _queue_from_another_session(
    client: AppServerClient, session_id: str, key: str | None = None
) -> TurnEnqueueResponse:
    """``CI is green`` from another Session, left for the next Turn."""
    return TurnEnqueueResponse.model_validate(
        await client.request(
            "session/turn/enqueue",
            TurnEnqueueParams(
                session_id=session_id,
                idempotency_key=key,
                entries=[
                    TurnUserInputEntry(
                        entry_id=key,
                        content=[SessionTextContentBlock(text="CI is green")],
                    )
                ],
                sender=SessionMessageSender(session_id="peer", title="CI watcher"),
                delivery="queue",
            ),
        )
    )


@pytest.mark.asyncio
async def test_a_message_from_another_session_while_a_turn_runs_reaches_the_model(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session whose Turn waits for an approval.
    *Do*: Another Session sends it a message, then the approval is answered.
    *Assert*: The message is delivered, not refused: it joins the running Turn,
        and the model reads it.
    """
    # Prepare
    turn_id, callback_id = waiting_turn
    target_model.mock(return_value=backend_contract_mistral_response("Seen"))

    # Do
    response = await _send_peer_message(vibe_client, session_id, "CI is green")
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert response.turn_id == turn_id
    assert not response.waits
    assert "CI is green" in target_model.calls.last.request.content.decode()


def _use_runtime(monkeypatch: pytest.MonkeyPatch, runtime: str) -> None:
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )


async def _read_with_message(
    client: AppServerClient, session_id: str, message: tuple[str, str, str]
) -> SessionReadResponse:
    """The Session's read once ``message`` (role, source, text) shows in it, and
    the Session is idle.
    """
    async with asyncio.timeout(10):
        while True:
            await until_idle(client, session_id)
            read = await read_session(client, session_id)
            if message in _messages(read):
                return read
            await asyncio.sleep(0.1)


async def _read_with_texts(
    client: AppServerClient, session_id: str, *texts: str
) -> SessionReadResponse:
    """The Session's read once every text shows as a user message, started or
    steered into a Turn, and the Session is idle.
    """
    async with asyncio.timeout(10):
        while True:
            await until_idle(client, session_id)
            read = await read_session(client, session_id)
            shown = {text for role, _, text in _messages(read) if role == "user"}
            if shown.issuperset(texts):
                return read
            await asyncio.sleep(0.1)


async def _send_peer_message(
    client: AppServerClient, session_id: str, text: str, **fields: Any
) -> TurnEnqueueResponse:
    """``text`` from another Session, which a client sends as a peer message."""
    return TurnEnqueueResponse.model_validate(
        await asyncio.wait_for(
            client.request(
                "session/turn/enqueue",
                TurnEnqueueParams(
                    session_id=session_id,
                    entries=[
                        TurnUserInputEntry(content=[SessionTextContentBlock(text=text)])
                    ],
                    sender=SessionMessageSender(session_id="peer", title="CI watcher"),
                    **fields,
                ),
            ),
            15,
        )
    )


async def _start_slow_turn(
    client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
) -> tuple[str, str]:
    """A Session whose Turn runs ``sleep 3`` in auto-approve; its ID and the
    Turn's. The model answers ``Done`` once the command ends.
    """
    session_id = await _start_in_mode(client, workspace, "auto-approve")
    target_model.mock(
        side_effect=[_bash_call(build, "sleep 3"), build("Done"), build("Seen")]
    )
    turn_id = await _start_turn(client, session_id, "slow one")
    await asyncio.sleep(1)
    return session_id, turn_id


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("delivery", [None, "queue"])
async def test_a_message_from_another_session_while_a_tool_runs_joins_the_turn(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
    delivery: str | None,
) -> None:
    """*Prepare*: A Session on the local or the target runtime, whose Turn runs
        a command for a few seconds.
    *Do*: Another Session sends it a message; then the Session is reopened.
    *Assert*: The message is delivered at once, as the running Turn's steering,
        and the sender is told the Turn it joined; the model reads it, and
        the transcript keeps it after a reopen.
    """
    # Prepare
    _use_runtime(monkeypatch, runtime)
    build = backend_contract_mistral_response
    async with _another_client(process_services) as client:
        session_id, turn_id = await _start_slow_turn(
            client, workspace, target_model, build
        )

        # Do
        fields = {} if delivery is None else {"delivery": delivery}
        response = await _send_peer_message(client, session_id, "CI is green", **fields)
        await until_idle(client, session_id)
        live = await read_session(client, session_id)
        await stop_session(client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    assert response.turn_id == turn_id
    assert not response.waits
    assert "CI is green" in target_model.calls.last.request.content.decode()
    expected = [
        ("user", "turn_start", "slow one"),
        ("user", "turn_steer", "CI is green"),
        ("assistant", "harness", "Done"),
    ]
    assert _messages(live) == expected
    assert _messages(reopened) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_messages_from_other_sessions_while_a_turn_runs_each_reach_the_model_once(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    # Prepare
    _use_runtime(monkeypatch, runtime)
    build = backend_contract_mistral_response
    async with _another_client(process_services) as client:
        session_id, turn_id = await _start_slow_turn(
            client, workspace, target_model, build
        )

        # Do
        responses = await asyncio.gather(
            _send_peer_message(client, session_id, "peer-message-A"),
            _send_peer_message(client, session_id, "peer-message-B"),
        )
        await until_idle(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    assert [response.turn_id for response in responses] == [turn_id, turn_id]
    steering = [text for _, source, text in _messages(read) if source == "turn_steer"]
    assert sorted(steering) == ["peer-message-A", "peer-message-B"]
    if runtime == "target":
        # The route records the target's requests, not the local runtime's.
        sent = target_model.calls.last.request.content.decode()
        assert sent.count("peer-message-A") == sent.count("peer-message-B") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_message_from_another_session_right_after_an_interrupt_starts_the_next_turn(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    # Prepare
    _use_runtime(monkeypatch, runtime)
    build = backend_contract_mistral_response
    async with _another_client(process_services) as client:
        session_id, turn_id = await _start_slow_turn(
            client, workspace, target_model, build
        )
        await client.request(
            "turn/interrupt",
            TurnInterruptParams(session_id=session_id, expected_turn_id=turn_id),
        )

        # Do
        response = await _send_peer_message(client, session_id, "after the stop")
        read = await _read_with_message(
            client, session_id, ("user", "turn_start", "after the stop")
        )

    # Assert
    assert response.turn_id not in {None, turn_id}
    assert ("user", "turn_start", "after the stop") in _messages(read)


@pytest.fixture
def held_compaction(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Every compaction waits for this event before it runs."""
    from vibe.app_server._session_api_commands import SessionApiCommands

    release = asyncio.Event()
    compact = SessionApiCommands.compact

    async def held(self: Any, instructions: Any) -> Any:
        await release.wait()
        return await compact(self, instructions)

    monkeypatch.setattr(SessionApiCommands, "compact", held)
    return release


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_message_from_another_session_during_a_compaction_waits_and_is_delivered(
    monkeypatch: pytest.MonkeyPatch,
    held_compaction: asyncio.Event,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """*Prepare*: A Session on the local or the target runtime, compacting.
    *Do*: Another Session sends it a message; the compaction ends.
    *Assert*: The message is not refused: it waits, then starts the next Turn,
        which the model answers.
    """
    # Prepare
    _use_runtime(monkeypatch, runtime)
    target_model.mock(return_value=backend_contract_mistral_response("Seen"))
    async with _another_client(process_services) as client:
        session_id = await _start_in_mode(client, workspace, "auto-approve")
        await _run_turn(client, session_id, "hi")
        compacting = asyncio.ensure_future(
            client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
        await asyncio.sleep(0.5)

        # Do
        sending = asyncio.ensure_future(
            _send_peer_message(client, session_id, "during the compaction")
        )
        await asyncio.sleep(0.5)
        waited = not sending.done()
        held_compaction.set()
        response = await sending
        await compacting
        read = await _read_with_message(
            client, session_id, ("user", "turn_start", "during the compaction")
        )

    # Assert
    assert waited
    assert response.turn_id is not None
    assert ("user", "turn_start", "during the compaction") in _messages(read)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_resent_message_from_another_session_during_a_compaction_gets_its_first_answer(
    monkeypatch: pytest.MonkeyPatch,
    held_compaction: asyncio.Event,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """*Prepare*: Another Session's message was delivered under an
    idempotency key, then the Session started compacting.
    *Do*: The sender sends the same message again.
    *Assert*: It answers at once with the first response, and the message
    reached the Session once.
    """
    # Prepare
    _use_runtime(monkeypatch, runtime)
    target_model.mock(return_value=backend_contract_mistral_response("Seen"))
    async with _another_client(process_services) as client:
        session_id = await _start_in_mode(client, workspace, "auto-approve")
        first = await _send_peer_message(
            client, session_id, "CI is green", idempotency_key="resend-key"
        )
        await until_idle(client, session_id)
        compacting = asyncio.ensure_future(
            client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
        await asyncio.sleep(0.5)

        # Do
        again = await asyncio.wait_for(
            _send_peer_message(
                client, session_id, "CI is green", idempotency_key="resend-key"
            ),
            timeout=3,
        )
        held_compaction.set()
        await compacting
        await until_idle(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    assert again == first
    texts = [text for role, _, text in _messages(read) if role == "user"]
    assert texts.count("CI is green") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_message_from_another_session_and_a_queued_prompt_during_a_compaction_both_run(
    monkeypatch: pytest.MonkeyPatch,
    held_compaction: asyncio.Event,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """*Prepare*: A compacting Session, with a prompt the user queued meanwhile.
    *Do*: Another Session sends a message; the compaction ends.
    *Assert*: Both reach the Session: the message starts a Turn or joins the
    one the user's prompt started.
    """
    # Prepare
    _use_runtime(monkeypatch, runtime)
    target_model.mock(return_value=backend_contract_mistral_response("Seen"))
    async with _another_client(process_services) as client:
        session_id = await _start_in_mode(client, workspace, "auto-approve")
        await _run_turn(client, session_id, "hi")
        compacting = asyncio.ensure_future(
            client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
        await asyncio.sleep(0.5)
        await _enqueue(client, session_id, "the user's prompt")

        # Do
        sending = asyncio.ensure_future(
            _send_peer_message(client, session_id, "the peer's message")
        )
        await asyncio.sleep(0.5)
        held_compaction.set()
        await sending
        await compacting
        await _read_with_texts(
            client, session_id, "the user's prompt", "the peer's message"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_message_from_another_session_is_refused_as_busy_when_the_compaction_lasts_too_long(
    monkeypatch: pytest.MonkeyPatch,
    held_compaction: asyncio.Event,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    # Prepare
    from vibe.app_server import _unified_harness_backend_adapter as adapter

    _use_runtime(monkeypatch, runtime)
    monkeypatch.setattr(adapter, "_SESSION_MESSAGE_REWRITE_WAIT_SECONDS", 0.5)
    target_model.mock(return_value=backend_contract_mistral_response("Seen"))
    async with _another_client(process_services) as client:
        session_id = await _start_in_mode(client, workspace, "auto-approve")
        await _run_turn(client, session_id, "hi")
        compacting = asyncio.ensure_future(
            client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        )
        await asyncio.sleep(0.5)

        # Do
        error = await refused(_send_peer_message(client, session_id, "too late"))
        held_compaction.set()
        await compacting

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.message == "The session is busy. Try again."
    assert error.data == {"refusal": "busy"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_queued_message_from_another_session_shows_before_the_next_prompt(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    process_services: ProcessServices,
) -> None:
    """As a local Session records it: it starts no Turn, the next Turn's model
    reads it, and it shows before that Turn's prompt, which stays its start.
    """
    # Prepare
    turns = (await read_session(vibe_client, session_id)).state.turns or []

    # Do
    response = await _queue_from_another_session(vibe_client, session_id)
    queued = await read_session(vibe_client, session_id)
    await _run_turn(vibe_client, session_id, "status?")
    live = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        closed = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    assert response.waits
    assert len(queued.state.turns or []) == len(turns)
    assert "CI is green" in target_model.calls.last.request.content.decode()
    expected = [
        ("user", "turn_start", "hi"),
        ("assistant", "harness", "Done"),
        ("user", "harness", "CI is green"),
        ("user", "turn_start", "status?"),
        ("assistant", "harness", "Done"),
    ]
    assert _messages(live) == expected
    assert _messages(closed) == expected
    assert _messages(reopened) == expected


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_queued_message_sent_again_after_a_restart_reaches_the_model_once(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    process_services: ProcessServices,
) -> None:
    """The sender resends under the same key when its first send's answer was
    lost: the app server that restarted finds the message it kept, and answers
    as the first send did: it waits for the next Turn.
    """
    # Prepare
    await _queue_from_another_session(vibe_client, session_id, key="message-1")
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        again = await _queue_from_another_session(client, session_id, key="message-1")
        await _run_turn(client, session_id, "status?")
        read = await read_session(client, session_id)

    # Assert
    assert again.queue_item_id == "message-1"
    assert again.waits
    assert again.turn_id is None
    assert target_model.calls.last.request.content.decode().count("CI is green") == 1
    assert [text for _, _, text in _messages(read)].count("CI is green") == 1


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_context_message_a_client_adds_is_kept_in_the_history(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    process_services: ProcessServices,
) -> None:
    """``asMessage``: the reply names the entry, which a reopen still shows."""
    # Do
    response = ContextInjectResponse.model_validate(
        await vibe_client.request(
            "session/context/inject",
            ContextInjectParams(
                session_id=session_id,
                input=[TextContentBlock(text="the build is red")],
                as_message=True,
            ),
        )
    )
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "why?")
        reopened = await read_session(client, session_id)

    # Assert
    [entry] = response.entries
    assert isinstance(entry, PublicMessageEntry)
    assert (entry.role, entry.source, entry.text) == (
        "user",
        "harness",
        "the build is red",
    )
    assert entry.id in {e.id for e in reopened.state.history or []}
    assert _messages(reopened)[2:4] == [
        ("user", "harness", "the build is red"),
        ("user", "turn_start", "why?"),
    ]
    assert "the build is red" in target_model.calls.last.request.content.decode()


@pytest.mark.asyncio
async def test_a_turn_start_that_reuses_a_key_gets_the_first_turn_back(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The target runtime does not compare a repeat's input with the first's."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    first = await _run_turn(vibe_client, session_id, "first", key="key-1")

    # Do
    second = await _start_turn(vibe_client, session_id, "second", key="key-1")

    # Assert
    turns = (await read_session(vibe_client, session_id)).state.turns or []
    assert second == first
    assert [turn.id for turn in turns] == [first]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("choice", "ran", "saved"),
    [
        pytest.param("approve", True, False, id="approve"),
        pytest.param("approve_for_session", True, False, id="approve for the session"),
        pytest.param("approve_permanently", True, True, id="approve permanently"),
        pytest.param("deny", False, False, id="deny"),
    ],
)
async def test_each_approval_choice_reaches_the_target(
    vibe_client: AppServerClient,
    process_services: ProcessServices,
    session_id: str,
    session_folder: Path,
    waiting_turn: tuple[str, str],
    workspace: Path,
    config_dir: Path,
    choice: str,
    ran: bool,
    saved: bool,
) -> None:
    """Only a permanent approval is saved, scoped to the command, as on local."""
    # Prepare
    _, callback_id = waiting_turn

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, choice)
    )
    await until_idle(vibe_client, session_id)

    # Assert
    history = (await read_session(vibe_client, session_id)).state.history or []
    assert (workspace / "note.txt").exists() is ran
    [effect] = [entry for entry in history if isinstance(entry, PublicEffectEntry)]
    if ran:
        assert isinstance(effect.state, CompletedEffectState)
        assert effect.state.decision == "execute"
        assert effect.state.approval_type == "ask"
        assert effect.state.approval_source == "user"
    else:
        # Same as a local denial, so a headless run warns about it.
        assert isinstance(effect.state, FailedEffectState)
        assert effect.state.error.code == "tool_denied"
        assert effect.state.decision == "skip"
        assert effect.state.approval_type == "ask"
        assert effect.state.approval_source == "user"
    tools = tomllib.loads((config_dir / "config.toml").read_text()).get("tools", {})
    expected = {"bash": {"allowlist_extra": ["echo ran > note.txt"]}} if saved else {}
    assert tools == expected

    # Approval decision persists in tool-calls.jsonl and survives a reopen.
    tool_calls_file = session_folder / "tool-calls.jsonl"
    records = [json.loads(line) for line in tool_calls_file.read_text().splitlines()]
    assert any(
        r.get("approval")
        == {"decision": "execute" if ran else "skip", "type": "ask", "source": "user"}
        for r in records
    )
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        closed = (await read_session(client, session_id)).state.history or []
        await _resume(client, session_id)
        reopened = (await read_session(client, session_id)).state.history or []
    for history_after_stop in (closed, reopened):
        [persisted_effect] = [
            entry
            for entry in history_after_stop
            if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(
            persisted_effect.state, CompletedEffectState if ran else FailedEffectState
        )
        assert persisted_effect.state.decision == ("execute" if ran else "skip")
        assert persisted_effect.state.approval_type == "ask"
        assert persisted_effect.state.approval_source == "user"


@pytest.mark.asyncio
async def test_an_answer_the_runtime_closed_first_logs_no_error(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: The gate is passing the user's answer on to the runtime.
    *Do*: The user stops the Turn before the answer arrives.
    *Assert*: The runtime refuses the answer as settled, and the gate leaves
      the closed approval with an info line, not an error.
    """
    # Prepare
    caplog.set_level(logging.INFO, logger="vibe.app_server.approvals.gate")
    turn_id, callback_id = waiting_turn
    answering, interrupted = asyncio.Event(), asyncio.Event()
    answer = SessionApiApprovalTransport.answer

    async def answer_after_the_interrupt(
        self: SessionApiApprovalTransport,
        session_id: str,
        callback_id: str,
        output: Any,
    ) -> None:
        answering.set()
        await interrupted.wait()
        await answer(self, session_id, callback_id, output)

    monkeypatch.setattr(
        SessionApiApprovalTransport, "answer", answer_after_the_interrupt
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await asyncio.wait_for(answering.wait(), timeout=5)

    # Do
    await vibe_client.request(
        "turn/interrupt",
        TurnInterruptParams(session_id=session_id, expected_turn_id=turn_id),
    )
    await until_idle(vibe_client, session_id)
    interrupted.set()

    # Assert
    async with asyncio.timeout(5):
        while not (
            lines := [
                (record.levelname, record.getMessage())
                for record in caplog.records
                if record.name == "vibe.app_server.approvals.gate"
            ]
        ):
            await asyncio.sleep(0.01)
    assert lines == [("INFO", f"Approval {callback_id} was already closed")]


@pytest.mark.asyncio
async def test_a_session_approval_covers_the_same_command_without_a_prompt(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran >> note.txt"),
            _bash_call(backend_contract_mistral_response, "echo ran >> note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(
        vibe_client, session_id, "write it twice", "approve_for_session"
    )

    # Assert
    assert len(prompts) == 1
    assert (workspace / "note.txt").read_text() == "ran\nran\n"


@pytest.mark.asyncio
async def test_an_approval_names_the_runtimes_tool_as_on_local(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The card names the call's tool by the runtime's ID, as a local Session's
    card does, so what its answers grant reads as on local: the command.
    """
    # Prepare
    command = "echo ran > note.txt"
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()

    # Do
    try:
        await _start_turn(vibe_client, session_id, "write it")
        request = await _next_message(incoming, ServerRequest, "callback/call")
    finally:
        await incoming.aclose()

    # Assert
    callback = CallbackCallParams.model_validate(request.params).callback
    detail = callback.model_dump(mode="json", by_alias=True)["detail"]
    assert detail["effect"]["toolName"] == "file_system.bash"
    exact_command = [{"kind": "exact_command", "subject": command}]
    assert detail["grantScopes"] == {
        "approve_for_session": exact_command,
        "approve_permanently": exact_command,
    }


@pytest.mark.asyncio
async def test_allowlisted_target_call_runs_without_ever_attaching_a_client(
    config_dir: Path,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare: the real host opens the Session; no client or subscription exists.
    command = "echo unattended-marker"
    _set_bash(config_dir, allowlist_extra=[command])
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done"),
        ]
    )
    process = HarnessProcess(services=process_services)
    host = process.create_session_backend_host(FakeSessionBackendServices())
    try:
        opened = await host.start(
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace)))
        )
        backend = opened.backend

        # Do
        await backend.start_turn(
            TurnStartParams(
                session_id=backend.session_id,
                message=[TextContentBlock(text="write it")],
            )
        )
        async with asyncio.timeout(5):
            while True:
                read = await backend.read(
                    SessionReadParams(session_id=backend.session_id)
                )
                if (
                    read.state.latest_turn is not None
                    and read.state.latest_turn.status != PublicTurnStatus.IN_PROGRESS
                ):
                    break
                await asyncio.sleep(0.02)

        # Assert: the tool actually executed once and its approval closed.
        [effect] = [
            entry
            for entry in read.state.history or []
            if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(effect.state, CompletedEffectState)
        assert effect.state.output_text == "unattended-marker\n"
        assert read.state.latest_turn is not None
        assert read.state.latest_turn.status == PublicTurnStatus.COMPLETED
        assert read.state.active_callbacks == []
        assert target_model.call_count == 2
    finally:
        await host.shutdown()
        await process.close()


@asynccontextmanager
async def _unattended_host(
    process_services: ProcessServices,
) -> AsyncIterator[SessionBackendHost]:
    process = HarnessProcess(services=process_services)
    host = process.create_session_backend_host(FakeSessionBackendServices())
    try:
        yield host
    finally:
        await host.shutdown()
        await process.close()


async def _unattended_turn(backend: SessionBackend, text: str = "run it") -> None:
    result = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=text)]
        )
    )
    if result.after_response is not None:
        result.after_response()


async def _unattended_idle(backend: SessionBackend) -> SessionReadResponse:
    async with asyncio.timeout(5):
        while True:
            read = await backend.read(SessionReadParams(session_id=backend.session_id))
            if (
                read.state.latest_turn is not None
                and read.state.latest_turn.status != PublicTurnStatus.IN_PROGRESS
            ):
                return read
            await asyncio.sleep(0.02)


async def _unattended_prompt(backend: SessionBackend) -> PublicCallbackEntry:
    async with asyncio.timeout(5):
        while True:
            read = await backend.read(SessionReadParams(session_id=backend.session_id))
            if read.state.active_callbacks:
                [callback] = read.state.active_callbacks
                return callback
            await asyncio.sleep(0.02)


@pytest.fixture
def accepted_target_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[str, str, dict[str, JsonValue]]]:
    accepted: list[tuple[str, str, dict[str, JsonValue]]] = []
    answer = SessionApiApprovalTransport.answer

    async def recorded(
        transport: SessionApiApprovalTransport,
        session_id: str,
        callback_id: str,
        output: Mapping[str, JsonValue],
    ) -> None:
        await answer(transport, session_id, callback_id, output)
        accepted.append((session_id, callback_id, dict(output)))

    monkeypatch.setattr(SessionApiApprovalTransport, "answer", recorded)
    return accepted


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["ask", "accept-edits", "auto-approve"])
async def test_unattended_target_file_call_uses_existing_rules_and_mode(
    mode: str,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
) -> None:
    # Prepare: reads are rule-allowed; accept-edits and bypass permit writes.
    tool = "read_file" if mode == "ask" else "write_file"
    arguments = (
        {"path": "note.txt"}
        if mode == "ask"
        else {"path": "note.txt", "content": "ran"}
    )
    (workspace / "note.txt").write_text("before", encoding="utf-8")
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, tool, arguments),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workspace), approval_policy=mode)
                )
            )
        ).backend

        # Do
        await _unattended_turn(backend)
        read = await _unattended_idle(backend)

        # Assert
        [effect] = [
            entry
            for entry in read.state.history or []
            if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(effect.state, CompletedEffectState)
        assert (workspace / "note.txt").read_text(encoding="utf-8") == (
            "before" if mode == "ask" else "ran"
        )
        assert target_model.call_count == 2
        if mode == "ask":
            assert "before" in _tool_result_the_model_read(target_model)
        assert read.state.active_callbacks == []
        assert [output for _, _, output in accepted_target_answers] == [
            {"decision": "allow", "scope": "once"}
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_approve", [False, True], ids=["ask", "bypass"])
async def test_unattended_target_denylist_wins_over_bypass(
    auto_approve: bool,
    config_dir: Path,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
) -> None:
    # Prepare
    _set_bash(config_dir, denylist=["echo"])
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo denied > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(
                        cwd=str(workspace), auto_approve=auto_approve
                    )
                )
            )
        ).backend

        # Do
        await _unattended_turn(backend)
        read = await _unattended_idle(backend)

        # Assert
        [effect] = [
            entry
            for entry in read.state.history or []
            if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(effect.state, FailedEffectState)
        assert effect.state.error.code == "tool_denied"
        assert "denylist" in _tool_result_the_model_read(target_model)
        assert not (workspace / "note.txt").exists()
        assert read.state.active_callbacks == []
        assert len(accepted_target_answers) == 1
        assert accepted_target_answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_unattended_target_headless_denies_an_unapproved_file_write(
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
) -> None:
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "ran"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(
                        cwd=str(workspace), approval_policy="ask", headless=True
                    )
                )
            )
        ).backend

        # Do
        await _unattended_turn(backend)
        read = await _unattended_idle(backend)

        # Assert
        [effect] = [
            entry
            for entry in read.state.history or []
            if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(effect.state, FailedEffectState)
        assert effect.state.error.code == "tool_denied"
        assert not (workspace / "note.txt").exists()
        assert read.state.active_callbacks == []
        assert len(accepted_target_answers) == 1
        assert accepted_target_answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_unattended_target_manual_prompt_survives_late_follow_and_grants_next_call(
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
) -> None:
    # Prepare: a file write in ask mode needs a real user's decision.
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "first"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workspace), approval_policy="ask")
                )
            )
        ).backend
        await _unattended_turn(backend)
        callback = await _unattended_prompt(backend)
        assert not (workspace / "note.txt").exists()
        assert accepted_target_answers == []
        pending = await backend.read(SessionReadParams(session_id=backend.session_id))
        assert pending.state.latest_turn is not None
        assert pending.state.latest_turn.status == PublicTurnStatus.IN_PROGRESS

        # Do: attach late, answer once, and detach before the next call.
        subscription = await backend.subscribe(
            SessionReadParams(session_id=backend.session_id)
        )
        assert [
            entry.callback_id for entry in subscription.snapshot.state.active_callbacks
        ] == [callback.callback_id]
        await backend.respond_to_callback(
            _approval(backend.session_id, callback.callback_id, "approve_for_session")
        )
        await _unattended_idle(backend)

        # Consume the real subscription before closing it: an unstarted async
        # generator's close does not detach the path's pending subscriber.
        async def follow() -> None:
            async for _ in subscription.events:
                pass

        following = asyncio.create_task(follow())
        adapter = cast(UnifiedHarnessBackendAdapter, backend)
        async with asyncio.timeout(5):
            while not adapter._events_subscribed:
                await asyncio.sleep(0.01)
        following.cancel()
        with suppress(asyncio.CancelledError):
            await following
        assert not adapter._events_subscribed
        target_model.mock(
            side_effect=[
                _tool_call(
                    backend_contract_mistral_response,
                    "write_file",
                    {"path": "note.txt", "content": "second"},
                ),
                backend_contract_mistral_response("Done again"),
            ]
        )
        await _unattended_turn(backend, "again")
        read = await _unattended_idle(backend)

        # Assert: the app-server grant, not a runtime-wide grant, clears the call.
        assert (workspace / "note.txt").read_text(encoding="utf-8") == "second"
        assert read.state.active_callbacks == []
        assert [output for _, _, output in accepted_target_answers] == [
            {"decision": "allow", "scope": "once"},
            {"decision": "allow", "scope": "once"},
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "concurrent_subscriber", [False, True], ids=["unfollowed", "concurrent-follow"]
)
async def test_unattended_target_recovers_approval_opened_before_gate_attachment_once(
    concurrent_subscriber: bool,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare: hold only gate startup, after the real stream baseline is installed.
    baseline, concurrent, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    starts = 0
    start_gate = SessionApiPath._start_gate

    async def held(path: SessionApiPath, *, initial: bool = False) -> None:
        nonlocal starts
        starts += 1
        baseline.set()
        if starts == 2:
            concurrent.set()
        await release.wait()
        await start_gate(path, initial=initial)

    monkeypatch.setattr(SessionApiPath, "_start_gate", held)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "ran"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
                )
            )
        ).backend
        await asyncio.wait_for(baseline.wait(), 5)
        await _unattended_turn(backend)
        adapter = cast(UnifiedHarnessBackendAdapter, backend)
        path = adapter._api_path
        assert path is not None and path.commands.approvals is not None
        async with asyncio.timeout(5):
            while not (
                opened := await path.commands.approvals.open_approvals(
                    backend.session_id
                )
            ):
                await asyncio.sleep(0.02)
        [approval] = opened
        assert not (workspace / "note.txt").exists()
        assert accepted_target_answers == []
        subscribing = (
            asyncio.create_task(
                backend.subscribe(SessionReadParams(session_id=backend.session_id))
            )
            if concurrent_subscriber
            else None
        )

        # Do: live stream delivery and callbacks/tree reconciliation race.
        if subscribing is not None:
            await asyncio.wait_for(concurrent.wait(), 5)
        release.set()
        read = await _unattended_idle(backend)
        if subscribing is not None:
            subscription = await asyncio.wait_for(subscribing, 5)
            assert subscription.snapshot.state.active_callbacks == []

        # Assert: one accepted allow-once, one actual tool effect, no stale prompt.
        assert (workspace / "note.txt").read_text(encoding="utf-8") == "ran"
        assert read.state.active_callbacks == []
        assert accepted_target_answers == [
            (
                backend.session_id,
                approval.callback_id,
                {"decision": "allow", "scope": "once"},
            )
        ]
        assert target_model.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail_first_read", [False, True], ids=["normal", "startup-retry"]
)
async def test_unattended_target_reopened_approval_keeps_its_original_deadline(
    fail_first_read: bool,
    config_dir: Path,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        EventsReadParams,
    )
    from mistralai_vibe_local_harness.vibe._session_api_extensions import StreamBatch
    from vibe.app_server._approval_timeout import ApprovalTimeoutState
    from vibe.app_server._time import now_ms

    # Prepare: leave a real open approval, then advance only the gate's clock.
    _configure(config_dir, approval_timeout_seconds=60)
    elapsed_ms = 0
    initialize = ApprovalTimeoutState.__init__

    def with_clock(
        state: ApprovalTimeoutState, timeout_seconds: Callable[[], float | None]
    ) -> None:
        initialize(state, timeout_seconds, now_ms=lambda: now_ms() + elapsed_ms)

    monkeypatch.setattr(ApprovalTimeoutState, "__init__", with_clock)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "ran"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workspace), approval_policy="ask")
                )
            )
        ).backend
        await _unattended_turn(backend)
        callback = await _unattended_prompt(backend)
        session_id = backend.session_id
        assert accepted_target_answers == []
    elapsed_ms = 61_000
    failed_reads = 0
    open_approvals = SessionApiApprovalTransport.open_approvals
    root_streams: list[str] = []
    read_stream = TargetSessionApiTransport.read_stream

    async def fail_once(
        transport: SessionApiApprovalTransport, root_session_id: str
    ) -> Sequence[OpenApproval]:
        nonlocal failed_reads
        approvals = await open_approvals(transport, root_session_id)
        if fail_first_read and approvals and failed_reads == 0:
            failed_reads += 1
            raise ConnectionResetError("startup approval read failed")
        return approvals

    async def counted_stream(
        transport: TargetSessionApiTransport, params: EventsReadParams
    ) -> AsyncIterator[StreamBatch]:
        root_streams.append(params.session_id)
        async with aclosing(read_stream(transport, params)) as stream:
            async for batch in stream:
                yield batch

    monkeypatch.setattr(SessionApiApprovalTransport, "open_approvals", fail_once)
    monkeypatch.setattr(TargetSessionApiTransport, "read_stream", counted_stream)

    # Do: a new host reopens with no client. The original deadline is past.
    async with _unattended_host(process_services) as host:
        backend = (
            await host.resume(SessionResumeParams(session_id=session_id))
        ).backend
        read = await _unattended_idle(backend)

        # Assert: a fresh deadline would leave it pending for another minute.
        [effect] = [
            entry
            for entry in read.state.history or []
            if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(effect.state, FailedEffectState)
        assert effect.state.error.code == "tool_denied"
        assert not (workspace / "note.txt").exists()
        assert read.state.active_callbacks == []
        assert len(accepted_target_answers) == 1
        assert accepted_target_answers[0][:2] == (session_id, callback.callback_id)
        assert accepted_target_answers[0][2]["decision"] == "deny"
        assert "timed out after 1m" in str(accepted_target_answers[0][2]["reason"])
        assert failed_reads == int(fail_first_read)
        assert (
            any(
                record.name == "vibe.app_server._session_follower"
                and record.getMessage()
                == "The Session follower could not start; retrying"
                for record in caplog.records
            )
            is fail_first_read
        )
        assert root_streams == [session_id]
        assert target_model.call_count == 2


@pytest.mark.asyncio
async def test_unattended_target_close_cancels_held_initial_reconciliation(
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    # Prepare: the baseline's stream is installed, but reconciliation is held.
    reading, cancelled = asyncio.Event(), asyncio.Event()

    async def held(
        transport: SessionApiApprovalTransport, root_session_id: str
    ) -> Sequence[OpenApproval]:
        reading.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("The startup read must be cancelled")

    monkeypatch.setattr(SessionApiApprovalTransport, "open_approvals", held)
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace)))
            )
        ).backend
        await asyncio.wait_for(reading.wait(), 5)
        path = cast(UnifiedHarnessBackendAdapter, backend)._api_path
        assert path is not None and path._streams is not None
        streams = path._streams

        # Do: close the real backend while its follower is still starting.
        await asyncio.wait_for(backend.shutdown(), 5)

        # Assert: neither the held startup nor its root stream outlives close.
        assert cancelled.is_set()
        assert streams._followers == {}
        assert path._streams is None
        assert path._gate is None
        assert accepted_target_answers == []
        assert target_model.call_count == 0


@pytest.mark.asyncio
async def test_unattended_target_pending_prompt_survives_detachment_and_close_cancels_it(
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
) -> None:
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "ran"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workspace), approval_policy="ask")
                )
            )
        ).backend
        await _unattended_turn(backend)
        callback = await _unattended_prompt(backend)
        subscription = await backend.subscribe(
            SessionReadParams(session_id=backend.session_id)
        )
        adapter = cast(UnifiedHarnessBackendAdapter, backend)
        path = adapter._api_path
        assert path is not None and path._approvals is not None
        shown = path._approvals.shown(callback.callback_id)
        assert shown is not None

        async def follow() -> None:
            async for _ in subscription.events:
                pass

        following = asyncio.create_task(follow())
        async with asyncio.timeout(5):
            while not adapter._events_subscribed:
                await asyncio.sleep(0.01)

        # Do: detach the last subscriber, leaving the Session itself open.
        following.cancel()
        with suppress(asyncio.CancelledError):
            await following
        pending = await _unattended_prompt(backend)
        assert pending.callback_id == callback.callback_id
        assert not shown.answer.done()
        assert accepted_target_answers == []
        assert not (workspace / "note.txt").exists()
        await backend.shutdown()

        # Assert: close cancels the real prompt wait without allowing execution.
        assert shown.answer.cancelled()
        assert accepted_target_answers == []
        assert not (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_unattended_target_subagent_approval_uses_roots_rules(
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
) -> None:
    # Prepare: a plain child reads a file the root's rules permit.
    (workspace / "note.txt").write_text("child-marker", encoding="utf-8")

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "note.txt"}
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace)))
            )
        ).backend

        # Do
        await _unattended_turn(backend, "delegate")
        await _unattended_idle(backend)
        path = cast(UnifiedHarnessBackendAdapter, backend)._api_path
        assert path is not None
        waited = await (await path.subagents()).wait(10_000)

        # Assert: the child executed and read its result with no root subscriber.
        assert waited.settled
        child_results = [
            call.request
            for call in target_model.calls
            if _is_child_call(call.request) and _has_tool_result(call.request)
        ]
        assert len(child_results) == 1
        assert "child-marker" in _tool_results(child_results[0])[-1]
        assert any(
            session_id != backend.session_id
            for session_id, _, _ in accepted_target_answers
        )
        assert all(
            output == {"decision": "allow", "scope": "once"}
            for _, _, output in accepted_target_answers
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fail_child_read", [False, True], ids=["normal", "child-read-recovery"]
)
async def test_unattended_target_reopened_child_approval_keeps_its_original_deadline(
    fail_child_read: bool,
    config_dir: Path,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        PageRequest as ApiPageRequest,
        ToolResultHistoryEntry,
    )
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        SessionReadParams as ApiSessionReadParams,
    )
    from vibe.app_server._approval_timeout import ApprovalTimeoutState
    from vibe.app_server._session_api_streams import SessionRead
    from vibe.app_server._time import now_ms

    # Prepare: close a real tree while its child waits for a manual approval.
    _configure(config_dir, approval_timeout_seconds=60)
    elapsed_ms = 0
    initialize = ApprovalTimeoutState.__init__

    def with_clock(
        state: ApprovalTimeoutState, timeout_seconds: Callable[[], float | None]
    ) -> None:
        initialize(state, timeout_seconds, now_ms=lambda: now_ms() + elapsed_ms)

    monkeypatch.setattr(ApprovalTimeoutState, "__init__", with_clock)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "child.txt", "content": "ran"},
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    async with _unattended_host(process_services) as host:
        backend = (
            await host.start(
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workspace), approval_policy="ask")
                )
            )
        ).backend
        path = cast(UnifiedHarnessBackendAdapter, backend)._api_path
        assert path is not None and path._approvals is not None
        child_prompt = asyncio.Event()
        path._approvals.on_shown(lambda *_: child_prompt.set())
        await _unattended_turn(backend, "delegate")
        await asyncio.wait_for(child_prompt.wait(), 5)
        await _unattended_idle(backend)
        [callback] = await cast(
            UnifiedHarnessBackendAdapter, backend
        ).read_open_callbacks()
        session_id, child_id = backend.session_id, callback.session_id
        assert child_id != session_id
        assert not (workspace / "child.txt").exists()
    accepted_target_answers.clear()
    elapsed_ms = 61_000
    failed_reads = 0
    recovering, release, attached = (asyncio.Event(), asyncio.Event(), asyncio.Event())
    read_with_extensions = TargetSessionApiTransport.read_with_extensions
    start_gate = SessionApiPath._start_gate
    prompts_before_baseline: list[str] = []

    async def child_read(
        transport: TargetSessionApiTransport, params: ApiSessionReadParams
    ) -> SessionRead:
        nonlocal failed_reads
        if fail_child_read and params.session_id == child_id:
            if failed_reads == 0:
                failed_reads += 1
                raise ConnectionResetError("initial child baseline read failed")
            recovering.set()
            await release.wait()
        return await read_with_extensions(transport, params)

    async def observe_start(path: SessionApiPath, *, initial: bool = False) -> None:
        assert path._approvals is not None
        path._approvals.on_shown(
            lambda sid, cid: (
                prompts_before_baseline.append(cid)
                if sid == child_id and sid not in path._states
                else None
            )
        )
        await start_gate(path, initial=initial)
        if initial:
            attached.set()

    monkeypatch.setattr(TargetSessionApiTransport, "read_with_extensions", child_read)
    monkeypatch.setattr(SessionApiPath, "_start_gate", observe_start)

    # Do: reopen with no client; only the child's baseline fails, once.
    async with _unattended_host(process_services) as host:
        backend = (
            await host.resume(SessionResumeParams(session_id=session_id))
        ).backend
        path = cast(UnifiedHarnessBackendAdapter, backend)._api_path
        assert path is not None and path._approvals is not None
        try:
            await asyncio.wait_for(attached.wait(), 5)
            if fail_child_read:
                await asyncio.wait_for(recovering.wait(), 5)
                await path._attach_gate()
                assert child_id not in path._states
                assert path._approvals.shown(callback.callback_id) is None
                assert accepted_target_answers == []
        finally:
            release.set()
        waited = await (await path.subagents()).wait(2_000)

        # Assert: recovery denies once at the old deadline, never executing the tool.
        assert prompts_before_baseline == []
        assert waited.settled
        assert failed_reads == int(fail_child_read)
        assert len(accepted_target_answers) == 1
        assert accepted_target_answers[0][:2] == (child_id, callback.callback_id)
        assert accepted_target_answers[0][2]["decision"] == "deny"
        assert "timed out after 1m" in str(accepted_target_answers[0][2]["reason"])
        assert path._approvals.shown(callback.callback_id) is None
        assert not (workspace / "child.txt").exists()
        child_readback, _ = await path.commands.transport.read_with_extensions(
            ApiSessionReadParams(session_id=child_id, history=ApiPageRequest(limit=50))
        )
        assert child_readback.state.active_callbacks == []
        assert child_readback.state.history is not None
        [result] = [
            entry
            for entry in child_readback.state.history.items
            if isinstance(entry, ToolResultHistoryEntry)
        ]
        assert result.error is not None and result.error.code == "permission_denied"
        assert "timed out after 1m" in result.error.message
        assert _child_calls(target_model) == 2


@pytest.mark.asyncio
async def test_unattended_target_stale_child_cursor_recovery_keeps_original_deadline(
    config_dir: Path,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A child baseline installed before its model opens an approval.
    *Do*: Lose the stream, open the approval, then recover past its timeout
        with one failed child read and the retry held.
    *Assert*: No decision starts from stale state; recovery denies once at the
        original deadline, without a prompt or tool execution.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        PageRequest as ApiPageRequest,
        ToolResultHistoryEntry,
    )
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        SessionReadParams as ApiSessionReadParams,
    )
    from vibe.app_server._approval_timeout import ApprovalTimeoutState
    from vibe.app_server._session_api_streams import SessionRead
    from vibe.app_server._time import now_ms

    # Prepare
    _configure(config_dir, approval_timeout_seconds=60)
    elapsed_ms = 0
    initialize = ApprovalTimeoutState.__init__

    def with_clock(
        state: ApprovalTimeoutState, timeout_seconds: Callable[[], float | None]
    ) -> None:
        initialize(state, timeout_seconds, now_ms=lambda: now_ms() + elapsed_ms)

    monkeypatch.setattr(ApprovalTimeoutState, "__init__", with_clock)
    model_started, release_model = asyncio.Event(), asyncio.Event()
    recovering, release_read = asyncio.Event(), asyncio.Event()
    failed_reads = 0
    prompts: list[str] = []

    class HeldChildWrite(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            model_started.set()
            await release_model.wait()
            response = _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "child.txt", "content": "ran"},
            )
            async for chunk in response.aiter_bytes():
                yield chunk

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return httpx.Response(
                200,
                stream=HeldChildWrite(),
                headers={"Content-Type": "text/event-stream"},
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    async with _unattended_host(process_services) as host:
        try:
            backend = (
                await host.start(
                    SessionStartParams(
                        agent_config=AgentConfig(
                            cwd=str(workspace), approval_policy="ask"
                        )
                    )
                )
            ).backend
            await _unattended_turn(backend, "delegate")
            await asyncio.wait_for(model_started.wait(), 5)
            await _unattended_idle(backend)
            path = cast(UnifiedHarnessBackendAdapter, backend)._api_path
            assert path is not None and path._approvals is not None
            assert path.commands.approvals is not None
            path._approvals.on_shown(lambda _sid, cid: prompts.append(cid))
            async with asyncio.timeout(5):
                while len(path._states) != 2:
                    await asyncio.sleep(0)
            [child_id] = [sid for sid in path._states if sid != backend.session_id]
            old_child = path._states[child_id]
            assert old_child.open_callbacks() == ()
            accepted_target_answers.clear()  # The root's spawn already settled.
            cursor = path._last_root_event_id
            assert cursor is not None
            read_with_extensions = TargetSessionApiTransport.read_with_extensions

            async def child_read(
                transport: TargetSessionApiTransport, params: ApiSessionReadParams
            ) -> SessionRead:
                nonlocal failed_reads
                if params.session_id == child_id:
                    if failed_reads == 0:
                        failed_reads += 1
                        raise ConnectionResetError("child baseline read failed")
                    recovering.set()
                    await release_read.wait()
                return await read_with_extensions(transport, params)

            # Do: keep the pump from recovering until the outage approval exists.
            async with path._start_lock:
                assert path._streams is not None
                await path._close_stream(path._streams)
                release_model.set()
                async with asyncio.timeout(5):
                    while not (
                        opened := await path.commands.approvals.open_approvals(
                            backend.session_id
                        )
                    ):
                        await asyncio.sleep(0)
                [approval] = opened
                assert approval.session_id == child_id
                assert path._callback_opened_at(child_id, approval.callback_id) is None
                elapsed_ms = 61_000
                monkeypatch.setattr(
                    TargetSessionApiTransport, "read_with_extensions", child_read
                )
                assert await path._try_resume_stream(cursor)
                await path._attach_gate()
                await asyncio.wait_for(recovering.wait(), 5)
                assert path._states[child_id] is old_child
                assert path._gate is not None
                assert approval.callback_id not in path._gate._tasks
                assert prompts == []
                assert accepted_target_answers == []
            await path._start_gate(initial=True)
            assert approval.callback_id not in path._gate._tasks
            assert prompts == []
            assert accepted_target_answers == []
            release_read.set()
            waited = await (await path.subagents()).wait(2_000)
            # Repeated reconciliation must not start another accepted decision.
            await path._start_gate(initial=True)
            await path._attach_gate()

            # Assert
            assert waited.settled
            assert failed_reads == 1
            assert prompts == []
            assert len(accepted_target_answers) == 1
            assert accepted_target_answers[0][:2] == (child_id, approval.callback_id)
            assert accepted_target_answers[0][2]["decision"] == "deny"
            assert "timed out after 1m" in str(accepted_target_answers[0][2]["reason"])
            assert not (workspace / "child.txt").exists()
            child_readback, _ = await path.commands.transport.read_with_extensions(
                ApiSessionReadParams(
                    session_id=child_id, history=ApiPageRequest(limit=50)
                )
            )
            assert child_readback.state.active_callbacks == []
            assert child_readback.state.history is not None
            [result] = [
                entry
                for entry in child_readback.state.history.items
                if isinstance(entry, ToolResultHistoryEntry)
            ]
            assert result.error is not None and result.error.code == "permission_denied"
            assert "timed out after 1m" in result.error.message
            assert _child_calls(target_model) == 2
        finally:
            release_model.set()
            release_read.set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reconcile_after_replay", [False, True], ids=["replay", "repeated-reconcile"]
)
async def test_unattended_target_stale_root_cursor_recovery_keeps_original_deadline(
    reconcile_after_replay: bool,
    config_dir: Path,
    workspace: Path,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    accepted_target_answers: list[tuple[str, str, dict[str, JsonValue]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A root baseline installed before its model opens an approval.
    *Do*: Lose the stream, open the approval, and let the real pump reconcile
        before replay, past the original deadline.
    *Assert*: Only replay dispatches the approval, with its original timestamp;
        one timeout denial closes it without a prompt or tool execution.
    """
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        PageRequest as ApiPageRequest,
        ToolResultHistoryEntry,
    )
    from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
        SessionReadParams as ApiSessionReadParams,
    )
    from vibe.app_server._approval_timeout import ApprovalTimeoutState
    from vibe.app_server._time import now_ms
    from vibe.app_server.approvals import ApprovalGate

    # Prepare
    _configure(config_dir, approval_timeout_seconds=60)
    elapsed_ms = 0
    initialize = ApprovalTimeoutState.__init__

    def with_clock(
        state: ApprovalTimeoutState, timeout_seconds: Callable[[], float | None]
    ) -> None:
        initialize(state, timeout_seconds, now_ms=lambda: now_ms() + elapsed_ms)

    monkeypatch.setattr(ApprovalTimeoutState, "__init__", with_clock)
    model_started, release_model = asyncio.Event(), asyncio.Event()
    reconciled, release_replay = asyncio.Event(), asyncio.Event()
    prompt_shown, release_answer = asyncio.Event(), asyncio.Event()
    dispatches: list[int | None] = []
    prompts: list[str] = []

    class HeldRootWrite(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            model_started.set()
            await release_model.wait()
            response = _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "root.txt", "content": "ran"},
            )
            async for chunk in response.aiter_bytes():
                yield chunk

    target_model.mock(
        side_effect=[
            httpx.Response(
                200,
                stream=HeldRootWrite(),
                headers={"Content-Type": "text/event-stream"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _unattended_host(process_services) as host:
        try:
            backend = (
                await host.start(
                    SessionStartParams(
                        agent_config=AgentConfig(
                            cwd=str(workspace), approval_policy="ask"
                        )
                    )
                )
            ).backend
            await _unattended_turn(backend)
            await asyncio.wait_for(model_started.wait(), 5)
            path = cast(UnifiedHarnessBackendAdapter, backend)._api_path
            assert path is not None and path._approvals is not None
            assert path.commands.approvals is not None
            async with asyncio.timeout(5):
                while path._streams is None or path._gate is None:
                    await asyncio.sleep(0)
            gate = path._gate
            old_root = path._states[backend.session_id]
            assert path._last_root_event_id is not None

            def shown(_sid: str, cid: str) -> None:
                prompts.append(cid)
                prompt_shown.set()

            path._approvals.on_shown(shown)
            attach_gate = path._attach_gate
            opened = ApprovalGate.opened
            answer = SessionApiApprovalTransport.answer

            async def reconcile_before_replay() -> None:
                await attach_gate()
                reconciled.set()
                await release_replay.wait()

            def observe_dispatch(owner: ApprovalGate, approval: OpenApproval) -> None:
                if owner is gate and approval.callback_id not in owner._tasks:
                    dispatches.append(approval.opened_at_ms)
                opened(owner, approval)

            async def answer_after_inspection(
                transport: SessionApiApprovalTransport,
                session_id: str,
                callback_id: str,
                output: Mapping[str, JsonValue],
            ) -> None:
                await release_answer.wait()
                await answer(transport, session_id, callback_id, output)

            monkeypatch.setattr(path, "_attach_gate", reconcile_before_replay)
            monkeypatch.setattr(ApprovalGate, "opened", observe_dispatch)
            monkeypatch.setattr(
                SessionApiApprovalTransport, "answer", answer_after_inspection
            )

            # Do: the real pump waits on the existing startup lock during the outage.
            async with path._start_lock:
                assert path._streams is not None
                await path._close_stream(path._streams)
                release_model.set()
                async with asyncio.timeout(5):
                    while not (
                        approvals := await path.commands.approvals.open_approvals(
                            backend.session_id
                        )
                    ):
                        await asyncio.sleep(0)
                [approval] = approvals
                assert approval.session_id == backend.session_id
                assert (
                    path._callback_opened_at(backend.session_id, approval.callback_id)
                    is None
                )
                elapsed_ms = 61_000
            await asyncio.wait_for(reconciled.wait(), 5)
            assert path._states[backend.session_id] is old_root
            if dispatches:
                await asyncio.wait_for(prompt_shown.wait(), 5)
            assert dispatches == [], (dispatches, prompts, accepted_target_answers)
            assert prompts == []
            assert accepted_target_answers == []
            release_replay.set()
            async with asyncio.timeout(5):
                while (
                    original_opened_at := path._callback_opened_at(
                        backend.session_id, approval.callback_id
                    )
                ) is None:
                    await asyncio.sleep(0)
            if reconcile_after_replay:
                await path._start_gate(initial=True)
                await path._attach_gate()
            assert dispatches == [original_opened_at]
            release_answer.set()
            read = await _unattended_idle(backend)

            # Assert
            assert prompts == []
            assert len(accepted_target_answers) == 1
            assert accepted_target_answers[0][:2] == (
                backend.session_id,
                approval.callback_id,
            )
            assert accepted_target_answers[0][2]["decision"] == "deny"
            assert "timed out after 1m" in str(accepted_target_answers[0][2]["reason"])
            assert read.state.active_callbacks == []
            assert (
                await path.commands.approvals.open_approvals(backend.session_id) == []
            )
            assert not (workspace / "root.txt").exists()
            [effect] = [
                entry
                for entry in read.state.history or []
                if isinstance(entry, PublicEffectEntry)
            ]
            assert isinstance(effect.state, FailedEffectState)
            assert effect.state.error.code == "tool_denied"
            root_readback, _ = await path.commands.transport.read_with_extensions(
                ApiSessionReadParams(
                    session_id=backend.session_id, history=ApiPageRequest(limit=50)
                )
            )
            assert root_readback.state.active_callbacks == []
            assert root_readback.state.history is not None
            [result] = [
                entry
                for entry in root_readback.state.history.items
                if isinstance(entry, ToolResultHistoryEntry)
            ]
            assert result.error is not None and result.error.code == "permission_denied"
            assert "timed out after 1m" in result.error.message
            assert "timed out after 1m" in _tool_result_the_model_read(target_model)
            assert target_model.call_count == 2
        finally:
            release_model.set()
            release_replay.set()
            release_answer.set()


_APPROVAL_MODES = ["ask", "accept-edits", "smart-approve", "auto-approve"]


def _set_tool(config_dir: Path, tool: str, **settings: object) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.setdefault("tools", {}).setdefault(tool, {}).update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _set_bash(config_dir: Path, **settings: object) -> None:
    """Set ``[tools.bash]``; before the app server starts, which reads it then."""
    _set_tool(config_dir, "bash", **settings)


@pytest.fixture
def bash_never(config_dir: Path) -> None:
    """``bash`` set to ``never``."""
    _set_bash(config_dir, permission="never")


@pytest.fixture
def touch_denylisted(config_dir: Path) -> None:
    """``touch`` on the bash denylist."""
    _set_bash(config_dir, denylist=["touch"])


async def _start_in_mode(client: AppServerClient, workspace: Path, mode: str) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), approval_policy=mode)
            ),
        )
    )
    return started.state.session.id


async def _only_effect(client: AppServerClient, session_id: str) -> PublicEffectEntry:
    read = await read_session(client, session_id)
    [effect] = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicEffectEntry)
    ]
    return effect


def _tool_result_the_model_read(route: respx.Route) -> str:
    request = json.loads(route.calls[1].request.content)
    [result] = [m for m in request["messages"] if m["role"] == "tool"]
    return str(result["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _APPROVAL_MODES)
@pytest.mark.parametrize(
    ("tool", "arguments", "sensitive"),
    [
        pytest.param(
            "read_file", {"path": "note.txt"}, False, id="a file the rules allow"
        ),
        pytest.param("read_file", {"path": ".env"}, True, id="a sensitive file"),
        pytest.param("bash", {"command": "cat .env"}, True, id="a shell read of .env"),
    ],
)
async def test_vibes_rules_decide_whether_a_read_asks(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    mode: str,
    tool: str,
    arguments: dict[str, Any],
    sensitive: bool,
) -> None:
    """The runtime asks about every read; the gate shows only what Vibe asks.

    ``.env`` matches the default sensitive patterns. Auto-approve asks nothing,
    as on a local Session. Smart Approve does not run on a target Session yet,
    so it asks as "ask" does.
    """
    # Prepare
    (workspace / "note.txt").write_text("hello")
    (workspace / ".env").write_text("SECRET=1")
    session_id = await _start_in_mode(vibe_client, workspace, mode)
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, tool, arguments),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "read it", "deny")

    # Assert
    effect = await _only_effect(vibe_client, session_id)
    prompted = sensitive and mode != "auto-approve"
    assert len(prompts) == int(prompted)
    expected = FailedEffectState if prompted else CompletedEffectState
    assert isinstance(effect.state, expected)
    assert (await read_session(vibe_client, session_id)).state.active_callbacks == []


async def _refused_call_effect(
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    call: Callable[[Callable[..., httpx.Response]], httpx.Response],
    *,
    answer: str = "approve",
) -> FailedEffectState:
    target_model.mock(side_effect=[call(build), build("Done")])
    async with _another_client(process_services) as client:
        session_id = await _start_in_mode(client, workspace, "ask")
        await _run_answering(client, session_id, "do it", answer)
        effect = await _only_effect(client, session_id)
    assert isinstance(effect.state, FailedEffectState)
    return effect.state


def _approval_fields(state: FailedEffectState) -> tuple[object, object, object]:
    return state.decision, state.approval_type, state.approval_source


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("config_fixture", "command", "reason_part"),
    [
        ("bash_never", "echo ran > note.txt", ""),
        ("touch_denylisted", "touch denied.txt", "matches denylist pattern 'touch'"),
    ],
    ids=["never-tool", "denylist"],
)
async def test_a_call_the_settings_refuse_shows_the_reason_and_its_source(
    request: pytest.FixtureRequest,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    config_fixture: str,
    command: str,
    reason_part: str,
) -> None:
    # Prepare
    request.getfixturevalue(config_fixture)

    # Do
    state = await _refused_call_effect(
        process_services,
        workspace,
        target_model,
        backend_contract_mistral_response,
        lambda build: _bash_call(build, command),
    )

    # Assert
    assert state.error.code == "tool_denied"
    assert state.error.message != USER_DENIAL_REASON
    assert reason_part in state.error.message
    assert state.display.message == state.error.message
    assert _approval_fields(state) == ("skip", "never", "never")
    assert state.error.message == _tool_result_the_model_read(target_model)


@pytest.mark.asyncio
async def test_a_denial_by_the_user_still_reads_as_the_users_denial(
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Do
    state = await _refused_call_effect(
        process_services,
        workspace,
        target_model,
        backend_contract_mistral_response,
        lambda build: _bash_call(build, "echo ran > note.txt"),
        answer="deny",
    )

    # Assert
    assert state.error.code == "tool_denied"
    assert state.error.message == USER_DENIAL_REASON
    assert _approval_fields(state) == ("skip", "ask", "user")


@pytest.mark.asyncio
async def test_a_user_denial_with_custom_feedback_reaches_the_model_and_history(
    vibe_client: AppServerClient,
    process_services: ProcessServices,
    session_id: str,
    session_folder: Path,
    waiting_turn: tuple[str, str],
    workspace: Path,
    target_model: respx.Route,
) -> None:
    """Custom denial feedback reaches the model, tool-calls.jsonl, and reopened history."""
    # Prepare
    _, callback_id = waiting_turn
    feedback = "QA_CUSTOM_DENY_NOTE_7788"

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "deny", feedback=feedback)
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert not (workspace / "note.txt").exists()
    assert _tool_result_the_model_read(target_model) == feedback

    history = (await read_session(vibe_client, session_id)).state.history or []
    [effect] = [entry for entry in history if isinstance(entry, PublicEffectEntry)]
    assert isinstance(effect.state, FailedEffectState)
    assert effect.state.error.code == "tool_denied"
    assert effect.state.error.message == feedback
    assert effect.state.display.message == feedback
    assert effect.state.display.approval_note is None
    assert _approval_fields(effect.state) == ("skip", "ask", "user")

    tool_calls_file = session_folder / "tool-calls.jsonl"
    records = [json.loads(line) for line in tool_calls_file.read_text().splitlines()]
    assert any(
        r.get("approval") == {"decision": "skip", "type": "ask", "source": "user"}
        for r in records
    )

    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        closed = (await read_session(client, session_id)).state.history or []
        await _resume(client, session_id)
        reopened = (await read_session(client, session_id)).state.history or []
    for history_after_stop in (closed, reopened):
        [persisted_effect] = [
            entry
            for entry in history_after_stop
            if isinstance(entry, PublicEffectEntry)
        ]
        assert isinstance(persisted_effect.state, FailedEffectState)
        assert persisted_effect.state.error.code == "tool_denied"
        assert persisted_effect.state.error.message == feedback
        assert persisted_effect.state.display.message == feedback
        assert persisted_effect.state.display.approval_note is None
        assert _approval_fields(persisted_effect.state) == ("skip", "ask", "user")


@pytest.mark.asyncio
async def test_a_user_denial_with_blank_feedback_keeps_default_reason(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
    target_model: respx.Route,
) -> None:
    """Whitespace-only denial feedback falls back to USER_DENIAL_REASON cleanly."""
    # Prepare
    _, callback_id = waiting_turn

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "deny", feedback="   ")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert not (workspace / "note.txt").exists()
    assert _tool_result_the_model_read(target_model) == USER_DENIAL_REASON
    history = (await read_session(vibe_client, session_id)).state.history or []
    [effect] = [entry for entry in history if isinstance(entry, PublicEffectEntry)]
    assert isinstance(effect.state, FailedEffectState)
    assert effect.state.error.code == "tool_denied"
    assert effect.state.error.message == USER_DENIAL_REASON
    assert effect.state.display.approval_note is None
    assert _approval_fields(effect.state) == ("skip", "ask", "user")


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0,
    reason="A file the process cannot read needs POSIX permissions and no root.",
)
@pytest.mark.asyncio
async def test_a_file_the_operating_system_refuses_shows_the_error_and_no_denial(
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    locked = workspace / "locked.txt"
    locked.write_text("secret", encoding="utf-8")
    locked.chmod(0)

    # Do
    try:
        state = await _refused_call_effect(
            process_services,
            workspace,
            target_model,
            backend_contract_mistral_response,
            lambda build: _tool_call(build, "read_file", {"path": "locked.txt"}),
        )
    finally:
        locked.chmod(0o600)

    # Assert
    assert state.error.code != "tool_denied"
    assert state.error.code == "permission_denied"
    assert "ermission" in state.error.message
    assert state.decision != "skip"
    assert state.approval_source != "never"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _APPROVAL_MODES)
async def test_a_never_tool_is_refused_in_every_mode(
    bash_never: None,
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    mode: str,
) -> None:
    """Without a prompt. Unlike a local Session, auto-approve refuses it too:
    the approval gate never lets auto-approve override a refusal.
    """
    # Prepare
    session_id = await _start_in_mode(vibe_client, workspace, mode)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "write it", "approve")

    # Assert
    effect = await _only_effect(vibe_client, session_id)
    assert prompts == []
    assert not (workspace / "note.txt").exists()
    assert isinstance(effect.state, FailedEffectState)
    assert effect.state.error.code == "tool_denied"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", _APPROVAL_MODES)
async def test_a_denylisted_command_is_refused_in_every_mode(
    touch_denylisted: None,
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    mode: str,
) -> None:
    """Without a prompt, and the model reads why. Unlike a local Session,
    auto-approve refuses it too: the approval gate never lets auto-approve
    override a refusal.
    """
    # Prepare
    session_id = await _start_in_mode(vibe_client, workspace, mode)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "touch denied.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "touch it", "approve")

    # Assert
    effect = await _only_effect(vibe_client, session_id)
    assert prompts == []
    assert not (workspace / "denied.txt").exists()
    assert isinstance(effect.state, FailedEffectState)
    assert effect.state.error.code == "tool_denied"
    assert "matches denylist pattern 'touch'" in _tool_result_the_model_read(
        target_model
    )


@pytest.mark.asyncio
async def test_auto_approve_runs_a_command_without_a_prompt(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(
        vibe_client, started.state.session.id, "write it", "deny"
    )

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_switching_to_auto_approve_after_a_turn_stops_the_prompts(
    vibe_client: AppServerClient,
    session_id: str,
    finished_turn: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="auto-approve"
        ),
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "write it", "deny")

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


async def _stopped_session(
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    policy: str = "auto-approve",
) -> str:
    """A Session started with ``policy`` (``yolo``: ``--auto-approve``), run once, then stopped."""
    config = (
        AgentConfig(cwd=str(workspace), auto_approve=True)
        if policy == "yolo"
        else AgentConfig(cwd=str(workspace), approval_policy=policy)
    )
    target_model.mock(return_value=build("Done"))
    async with _another_client(process_services) as client:
        session_id = SessionStartResponse.model_validate(
            await client.request(
                "session/start", SessionStartParams(agent_config=config)
            )
        ).state.session.id
        await _run_turn(client, session_id, "hi")
        await stop_session(client, session_id)
    return session_id


async def _resumed_policy_and_prompts(
    process_services: ProcessServices,
    workspace: Path,
    session_id: str,
    requested: str | None,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    *,
    method: str = "session/resume",
    as_agent: bool = False,
) -> tuple[str | None, list[str]]:
    """Resume or continue in another app server naming ``requested``; the policy shown and the approvals a ``bash`` call asked."""
    target_model.mock(
        side_effect=[_bash_call(build, "echo ran > note.txt"), build("Done")]
    )
    async with _another_client(process_services) as client:
        config = (
            AgentConfig(cwd=str(workspace), agent=requested)
            if as_agent
            else AgentConfig(cwd=str(workspace), approval_policy=requested)
        )
        await client.request(
            method,
            SessionContinueParams(agent_config=config)
            if method == "session/continue"
            else SessionResumeParams(session_id=session_id, agent_config=config),
        )
        shown = (await read_session(client, session_id)).state.session.approval_policy
        prompts = await _run_answering(client, session_id, "write it", "deny")
        await stop_session(client, session_id)
    return (None if shown is None else shown.name), prompts


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize(
    ("saved", "requested", "expected"),
    [
        ("auto-approve", None, "auto-approve"),
        ("auto-approve", "ask", "ask"),
        ("yolo", "ask", "ask"),
        ("ask", "auto-approve", "auto-approve"),
    ],
)
async def test_an_explicit_approval_policy_wins_over_the_saved_one_on_resume(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
    saved: str,
    requested: str | None,
    expected: str,
) -> None:
    """The policy named on resume applies, else the saved one."""
    # Prepare
    _use_runtime(monkeypatch, runtime)
    build = backend_contract_mistral_response
    session_id = await _stopped_session(
        process_services, workspace, target_model, build, saved
    )

    # Do
    shown, prompts = await _resumed_policy_and_prompts(
        process_services, workspace, session_id, requested, target_model, build
    )

    # Assert
    assert shown == expected
    assert len(prompts) == (1 if expected == "ask" else 0)
    assert (workspace / "note.txt").exists() == (expected != "ask")


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("method", ["session/resume", "session/continue"])
async def test_an_approval_policy_named_as_the_agent_wins_over_the_saved_one_on_resume(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
    method: str,
) -> None:
    """``--agent <policy>`` names the policy as ``--approval-policy`` does, and the next plain resume keeps it."""
    # Prepare
    _use_runtime(monkeypatch, runtime)
    build = backend_contract_mistral_response
    session_id = await _stopped_session(
        process_services, workspace, target_model, build
    )

    # Do
    shown, prompts = await _resumed_policy_and_prompts(
        process_services,
        workspace,
        session_id,
        "ask",
        target_model,
        build,
        as_agent=True,
        method=method,
    )
    again, _ = await _resumed_policy_and_prompts(
        process_services, workspace, session_id, None, target_model, build
    )

    # Assert
    assert (shown, again) == ("ask", "ask")
    assert len(prompts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_the_approval_policy_named_on_resume_is_kept_by_the_next_resume(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """The policy named on resume is kept by the next plain resume."""
    # Prepare
    _use_runtime(monkeypatch, runtime)
    build = backend_contract_mistral_response
    session_id = await _stopped_session(
        process_services, workspace, target_model, build
    )
    await _resumed_policy_and_prompts(
        process_services, workspace, session_id, "ask", target_model, build
    )
    (workspace / "note.txt").unlink(missing_ok=True)

    # Do
    shown, prompts = await _resumed_policy_and_prompts(
        process_services, workspace, session_id, None, target_model, build
    )

    # Assert
    assert shown == "ask"
    assert len(prompts) == 1


@pytest.mark.asyncio
async def test_an_explicit_approval_policy_wins_over_a_saved_policy_named_as_the_agent(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A Session saved by a build from before agents and policies split holds its
    policy in the agent pin alone.
    """
    # Prepare
    _use_runtime(monkeypatch, "target")
    build = backend_contract_mistral_response
    session_id = await _stopped_session(
        process_services, workspace, target_model, build
    )
    pins = tmp_path / "sessions" / "unified" / session_id / "target" / "pins.json"
    saved = json.loads(pins.read_text(encoding="utf-8"))
    saved.pop("approval_policy", None)
    saved["agent_name"] = "auto-approve"
    pins.write_text(json.dumps(saved), encoding="utf-8")

    # Do
    shown, prompts = await _resumed_policy_and_prompts(
        process_services, workspace, session_id, "ask", target_model, build
    )

    # Assert
    assert shown == "ask"
    assert len(prompts) == 1


@pytest.mark.asyncio
async def test_a_target_session_started_with_auto_approve_keeps_it_on_resume(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)

    # Do
    _, prompts = await _resumed_policy_and_prompts(
        process_services,
        workspace,
        session_id,
        None,
        target_model,
        backend_contract_mistral_response,
    )

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


async def _reopened_policy_and_prompts(
    process_services: ProcessServices,
    workspace: Path,
    session_id: str,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    *,
    method: str = "session/resume",
    auto_approve: bool = False,
) -> tuple[str | None, list[str], bool]:
    """Open the Session in another app server and run a ``bash`` call there:
    the policy shown, the approvals it asked (each denied), and whether the
    call ran.
    """
    (workspace / "note.txt").unlink(missing_ok=True)
    target_model.mock(
        side_effect=[_bash_call(build, "echo ran > note.txt"), build("Done")]
    )
    async with _another_client(process_services) as client:
        config = AgentConfig(cwd=str(workspace), auto_approve=auto_approve)
        await client.request(
            method,
            SessionContinueParams(agent_config=config)
            if method == "session/continue"
            else SessionResumeParams(session_id=session_id, agent_config=config),
        )
        shown = (await read_session(client, session_id)).state.session.approval_policy
        prompts = await _run_answering(client, session_id, "write it", "deny")
        await stop_session(client, session_id)
    ran = (workspace / "note.txt").exists()
    return (None if shown is None else shown.name), prompts, ran


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("saved", ["ask", None])
@pytest.mark.parametrize("method", ["session/resume", "session/continue"])
async def test_auto_approve_on_resume_becomes_the_saved_auto_approve_policy(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
    saved: str | None,
    method: str,
) -> None:
    """*Prepare*: A Session on the local or the target runtime, started in
        ``ask`` or with no policy named, one Turn run, then stopped.
    *Do*: Reopen it with auto-approve and no policy (``--auto-approve``), then
        again with neither.
    *Assert*: Both reopens show ``auto-approve`` and ask no approval: the flag
        applies as the policy a new session starts in, and is saved.
    """
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    build = backend_contract_mistral_response
    target_model.mock(return_value=build("Done"))
    async with _another_client(process_services) as client:
        session_id = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(workspace), approval_policy=saved)
                ),
            )
        ).state.session.id
        await _run_turn(client, session_id, "hi")
        await stop_session(client, session_id)

    # Do
    flagged = await _reopened_policy_and_prompts(
        process_services,
        workspace,
        session_id,
        target_model,
        build,
        method=method,
        auto_approve=True,
    )
    plain = await _reopened_policy_and_prompts(
        process_services, workspace, session_id, target_model, build
    )

    # Assert
    assert flagged == ("auto-approve", [], True)
    assert plain == ("auto-approve", [], True)


@pytest.mark.asyncio
async def test_a_failed_first_pins_write_leaves_the_session_running(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next Turn runs, and its pin write saves what the first one missed."""
    # Prepare
    write = _target_session_pins.atomic_replace
    failed: list[Path] = []

    async def fail_once(path: Path, content: str) -> None:
        if not failed:
            failed.append(path)
            raise OSError("disk full")
        await write(path, content)

    monkeypatch.setattr(_target_session_pins, "atomic_replace", fail_once)
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    await _run_turn(vibe_client, session_id, "hi")
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert failed
    read = await read_session(vibe_client, session_id)
    assert _texts(read) == ["hi", "Done", "again", "Done"]
    pins = json.loads(failed[0].read_text())
    assert pins["agent_name"] == "auto-approve"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_custom_agent_and_its_approval_policy_are_kept_on_resume(
    vibe_client: AppServerClient,
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The agent pin restores the agent the target runs, model included."""
    # Prepare
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "reviewer.toml").write_text(
        'display_name = "Reviewer"\nactive_model = "alternate"\n', encoding="utf-8"
    )
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace), agent="reviewer", approval_policy="auto-approve"
                )
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    before = (await read_session(vibe_client, session_id)).state.session
    model_before = _sent_model(target_model)
    await stop_session(vibe_client, session_id)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        resumed = SessionResumeResponse.model_validate(
            await _resume(client, session_id)
        ).state.session
        prompts = await _run_answering(client, session_id, "write it", "deny")

    # Assert
    assert before.agent is not None and before.approval_policy is not None
    assert (before.agent.name, before.approval_policy.name) == (
        "reviewer",
        "auto-approve",
    )
    assert (resumed.agent, resumed.approval_policy, resumed.model) == (
        before.agent,
        before.approval_policy,
        before.model,
    )
    assert prompts == []
    assert model_before == _sent_model(target_model) == "alternate-model"


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("named_in", ["spawnedBySessionId", "startedBySessionId"])
async def test_a_session_a_stopped_starter_asked_for_runs_its_saved_policy(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    runtime: str,
    named_in: str,
) -> None:
    """Started in another app server, as Desktop's pool may, the Session runs
    the policy its starter saved: auto-approve here, as from a local starter.
    A client from before ``spawnedBySessionId`` names only ``startedBySessionId``.
    """
    # Prepare
    if runtime == "local":
        monkeypatch.delenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME")
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    starter = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, starter, "hi")
    await stop_session(vibe_client, starter)
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        child = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams.model_validate({
                    "agentConfig": {"cwd": str(workspace)},
                    named_in: starter,
                }),
            )
        ).state.session.id
        prompts = await _run_answering(client, child, "write it", "deny")
        policy = (await read_session(client, child)).state.session.approval_policy

    # Assert
    assert policy is not None and policy.name == "auto-approve"
    assert prompts == []
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_an_approval_policy_picked_after_the_start_is_kept_on_resume(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    # Prepare
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="auto-approve"
        ),
    )
    await stop_session(vibe_client, session_id)

    # Do
    _, prompts = await _resumed_policy_and_prompts(
        process_services,
        workspace,
        session_id,
        None,
        target_model,
        backend_contract_mistral_response,
    )

    # Assert
    assert prompts == []
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_switching_back_to_ask_after_auto_approve_asks_again(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    switched = RuntimeMutationResponse.model_validate(
        await vibe_client.request(
            "session/approvalPolicy/update",
            ApprovalPolicySwitchParams(session_id=session_id, approval_policy="ask"),
        )
    )
    prompts = await _run_answering(vibe_client, session_id, "write it", "deny")

    # Assert
    assert switched.status == RuntimeMutationStatus.APPLIED
    assert len(prompts) == 1
    assert not (workspace / "note.txt").exists()


@pytest.fixture
def reviewer_agent(config_dir: Path) -> None:
    """An agent with its own instructions, added before the app server starts."""
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "reviewer.toml").write_text(
        'display_name = "Reviewer"\ninstructions = "Review the code."\n',
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_a_target_session_reports_what_it_supports(
    vibe_client: AppServerClient, session_id: str
) -> None:
    # Do
    read = await read_session(vibe_client, session_id)

    # Assert
    capabilities = _capabilities(read)
    assert capabilities == TARGET_SESSION_CAPABILITIES
    assert capabilities.supports_session_fork
    assert capabilities.supports_changing_agent_in_session


def _capabilities(
    response: SessionReadResponse | SessionStartResponse,
) -> SessionCapabilities:
    capabilities = response.state.session.capabilities
    assert capabilities is not None
    return capabilities


async def _switch_agent(
    client: AppServerClient, session_id: str, agent: str
) -> RuntimeMutationResponse:
    return RuntimeMutationResponse.model_validate(
        await client.request(
            "session/agent/update",
            AgentSwitchParams(session_id=session_id, agent_name=agent),
        )
    )


def _last_user_texts(target_model: respx.Route) -> str:
    return "\n".join(_user_texts(target_model.calls.last.request))


_AGENT_DROPPED = "Instructions `vibe.agent` no longer apply."


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_an_agent_switch_applies_from_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The Session keeps the instructions it started with: the next Turn reads
    the new agent's under a key, and switching back drops them.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")

    # Do
    switched = await _switch_agent(vibe_client, session_id, "reviewer")
    await _run_turn(vibe_client, session_id, "second")
    as_reviewer = _last_user_texts(target_model)
    await _switch_agent(vibe_client, session_id, "default")
    await _run_turn(vibe_client, session_id, "third")
    as_default = _last_user_texts(target_model)

    # Assert
    assert switched.status == RuntimeMutationStatus.APPLIED
    assert switched.runtime.active_agent.name == "reviewer"
    assert "Review the code." in as_reviewer
    assert _AGENT_DROPPED not in as_reviewer
    assert _AGENT_DROPPED in as_default
    assert "Review the code." not in _system_prompt(target_model)


@pytest.mark.asyncio
async def test_an_agent_switch_applies_the_agents_tool_rules(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A tool the new agent turns off is refused from the next call."""
    # Prepare
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "reader.toml").write_text(
        'disabled_tools = ["bash"]\n', encoding="utf-8"
    )
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _switch_agent(vibe_client, session_id, "reader")
    prompts = await _run_answering(vibe_client, session_id, "write it", "allow")

    # Assert
    assert prompts == []
    assert not (workspace / "note.txt").exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_fork_after_an_agent_switch_follows_the_agent(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A fork of a Session that switched agent keeps that agent's instructions."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")

    # Do
    forked = await _fork(vibe_client, session_id)
    await _run_turn(vibe_client, forked.state.session.id, "second")

    # Assert
    assert forked.state.session.id != session_id
    assert "Review the code." in _last_user_texts(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_reopened_session_drops_the_agent_instructions_on_a_switch_back(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The agent the Session's instructions were built for is saved while it
    runs another one, so a reopen knows the key to drop.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened_on = (await _runtime(client, session_id)).active_agent.name
        await _switch_agent(client, session_id, "default")
        await _run_turn(client, session_id, "again")
    pins = json.loads((session_folder / "target" / "pins.json").read_text())

    # Assert
    assert reopened_on == "reviewer"
    assert _AGENT_DROPPED in _last_user_texts(target_model)
    assert "instructions_agent" not in pins


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_move_after_an_agent_switch_builds_the_instructions_for_it(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A move writes the instructions of the agent the Session runs, so the
    ones an agent switch held under a key are dropped.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "moved")
    pins = json.loads((session_folder / "target" / "pins.json").read_text())

    # Assert
    assert "Review the code." in _system_prompt(target_model)
    assert _AGENT_DROPPED in _last_user_texts(target_model)
    assert "instructions_agent" not in pins


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_move_that_fails_to_drop_the_agent_instructions_drops_them_later(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key the move could not drop is dropped at the next Turn boundary."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")
    write = _session_api_commands.SessionApiCommands.write_agent_instructions
    failed = False

    async def fail_first_drop(
        self: _session_api_commands.SessionApiCommands, content: str | None
    ) -> None:
        nonlocal failed
        if content is None and not failed:
            failed = True
            raise RuntimeError("transport lost")
        await write(self, content)

    monkeypatch.setattr(
        _session_api_commands.SessionApiCommands,
        "write_agent_instructions",
        fail_first_drop,
    )

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "moved")
    moved = _last_user_texts(target_model)
    pins = json.loads((session_folder / "target" / "pins.json").read_text())

    # Assert
    assert failed
    assert _AGENT_DROPPED in moved
    assert "instructions_agent" not in pins


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_move_that_fails_to_save_the_dropped_agent_instructions_saves_it_later(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The moved instructions are built for the agent the Session runs, even
    when saving that fails: a switch to the start agent then gives its
    instructions under the key.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")
    write = _target_session_pins.atomic_replace
    failed = False

    async def fail_first_clear(path: Path, content: str) -> None:
        nonlocal failed
        if not failed and "instructions_agent" not in content:
            failed = True
            raise OSError("disk full")
        await write(path, content)

    monkeypatch.setattr(_target_session_pins, "atomic_replace", fail_first_clear)

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "moved")
    await _switch_agent(vibe_client, session_id, "default")
    await _run_turn(vibe_client, session_id, "back")
    pins = json.loads((session_folder / "target" / "pins.json").read_text())

    # Assert
    assert failed
    assert 'you now run as the agent "default"' in _last_user_texts(target_model)
    assert pins["instructions_agent"] == "reviewer"


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_move_that_fails_to_save_the_agent_pin_clears_it_later(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pin the move could not save still names the agent the prompt was
    built for before it. The next boundary clears it, and switching back
    writes that agent's instructions over the prompt the move wrote.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")
    persist = _target_session_pins.TargetSessionPins.persist_instructions_agent
    failed = False

    async def fail_first_save(
        self: _target_session_pins.TargetSessionPins, agent: str | None
    ) -> None:
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("disk full")
        await persist(self, agent)

    monkeypatch.setattr(
        _target_session_pins.TargetSessionPins,
        "persist_instructions_agent",
        fail_first_save,
    )

    # Do
    await _relocate(vibe_client, session_id, other_folder)
    await _run_turn(vibe_client, session_id, "moved")
    # A Turn start waits for the last Turn end's boundary, which clears the pin.
    await _run_turn(vibe_client, session_id, "settled")
    pins = json.loads((session_folder / "target" / "pins.json").read_text())
    await _switch_agent(vibe_client, session_id, "default")
    await _run_turn(vibe_client, session_id, "back")
    switched_pins = json.loads((session_folder / "target" / "pins.json").read_text())

    # Assert
    assert failed
    assert "instructions_agent" not in pins
    assert "Review the code." in _system_prompt(target_model)
    assert 'you now run as the agent "default"' in _last_user_texts(target_model)
    assert switched_pins["instructions_agent"] == "reviewer"


@pytest.mark.asyncio
async def test_a_move_away_from_a_folder_agent_builds_the_instructions_for_the_one_it_runs(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A move to a folder without the agent the Session ran builds the
    instructions for the agent it runs there: no key is held for the gone one.
    """
    # Prepare
    agents = workspace / ".vibe" / "agents"
    agents.mkdir(parents=True)
    (agents / "local.toml").write_text(
        'instructions = "Local rules."\n', encoding="utf-8"
    )
    trusted_folders_manager.trust_for_session(workspace)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    try:
        started = SessionStartResponse.model_validate(
            await vibe_client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(vibe_client, session_id, "first")
        await _switch_agent(vibe_client, session_id, "local")
        await _run_turn(vibe_client, session_id, "local turn")

        # Do
        await _relocate(vibe_client, session_id, other_folder)
        await _run_turn(vibe_client, session_id, "moved")
        await _run_turn(vibe_client, session_id, "settled")
        running = (await _runtime(vibe_client, session_id)).active_agent.name
        forked = await _fork(vibe_client, session_id, attach=False)
    finally:
        trusted_folders_manager.revoke_session_trust(workspace)
    pins_file = tmp_path / "sessions" / "unified" / session_id / "target" / "pins.json"
    pins = json.loads(pins_file.read_text())

    # Assert
    assert running != "local"
    assert "instructions_agent" not in pins
    assert forked.state.session.id != session_id


@pytest.mark.asyncio
async def test_a_reopen_right_after_a_move_away_from_a_folder_agent_writes_no_note(
    vibe_client: AppServerClient,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """The move saves the agent it runs: a reopen before the next Turn finds
    the instructions built for it, with no key to give.
    """
    # Prepare
    agents = workspace / ".vibe" / "agents"
    agents.mkdir(parents=True)
    (agents / "local.toml").write_text(
        'instructions = "Local rules."\n', encoding="utf-8"
    )
    trusted_folders_manager.trust_for_session(workspace)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    try:
        started = SessionStartResponse.model_validate(
            await vibe_client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(vibe_client, session_id, "first")
        await _switch_agent(vibe_client, session_id, "local")
        await _run_turn(vibe_client, session_id, "local turn")
        await _relocate(vibe_client, session_id, other_folder)
        await stop_session(vibe_client, session_id)

        # Do
        async with _another_client(process_services) as client:
            await _resume(client, session_id)
            await _run_turn(client, session_id, "reopened")
            forked = await _fork(client, session_id, attach=False)
    finally:
        trusted_folders_manager.revoke_session_trust(workspace)

    # Assert
    after_drop = _last_user_texts(target_model).rsplit(_AGENT_DROPPED, 1)[1]
    assert 'Instructions key="vibe.agent"' not in after_drop
    assert forked.state.session.id != session_id


@pytest.mark.asyncio
async def test_a_closed_session_moved_away_from_a_folder_agent_reopens_with_no_note(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A move of a closed Session saves the agent the new folder runs: its
    reopen finds the instructions built for it, with no key to give.
    """
    # Prepare
    agents = workspace / ".vibe" / "agents"
    agents.mkdir(parents=True)
    (agents / "local.toml").write_text(
        'instructions = "Local rules."\n', encoding="utf-8"
    )
    trusted_folders_manager.trust_for_session(workspace)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    try:
        started = SessionStartResponse.model_validate(
            await vibe_client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(vibe_client, session_id, "first")
        await _switch_agent(vibe_client, session_id, "local")
        await _run_turn(vibe_client, session_id, "local turn")
        await stop_session(vibe_client, session_id)

        # Do
        async with _another_client(process_services) as client:
            await _relocate(client, session_id, other_folder)
            await _resume(client, session_id)
            await _run_turn(client, session_id, "reopened")
            forked = await _fork(client, session_id, attach=False)
    finally:
        trusted_folders_manager.revoke_session_trust(workspace)
    pins_file = tmp_path / "sessions" / "unified" / session_id / "target" / "pins.json"
    pins = json.loads(pins_file.read_text())

    # Assert
    after_drop = _last_user_texts(target_model).rsplit(_AGENT_DROPPED, 1)[1]
    assert 'Instructions key="vibe.agent"' not in after_drop
    assert "instructions_agent" not in pins
    assert forked.state.session.id != session_id


@pytest.fixture
def huge_agent(config_dir: Path) -> None:
    """An agent whose instructions Core does not fit, added before the app
    server starts.
    """
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "huge.toml").write_text(
        f'instructions = "{"Review every line. " * 20_000}"\n', encoding="utf-8"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("huge_agent")
async def test_an_agent_whose_instructions_do_not_fit_is_refused(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Core refuses instructions past the room it gives them: the switch is
    refused as an invalid configuration, and the Session keeps its agent.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")

    # Do
    error = await refused(_switch_agent(vibe_client, session_id, "huge"))
    running = (await _runtime(vibe_client, session_id)).active_agent.name
    await _run_turn(vibe_client, session_id, "again")
    pins = json.loads((session_folder / "target" / "pins.json").read_text())

    # Assert
    assert error.code == ProtocolErrorCode.INVALID_PARAMS
    assert running == "default"
    assert "instructions_agent" not in pins
    assert 'Instructions key="vibe.agent"' not in _last_user_texts(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("huge_agent")
async def test_an_agent_picked_during_a_turn_whose_instructions_do_not_fit_is_dropped(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A switch settled at the Turn's end whose instructions Core refuses puts
    the Session back on the agent it ran, and saves that.
    """
    # Prepare
    started = asyncio.Event()
    release = asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            ),
            *[backend_contract_mistral_response("Done")] * 4,
        ]
    )
    turn = asyncio.create_task(_run_turn(vibe_client, session_id, "first"))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)

        # Do
        await _switch_agent(vibe_client, session_id, "huge")
    finally:
        release.set()
    await turn
    await _run_turn(vibe_client, session_id, "next")
    running = (await _runtime(vibe_client, session_id)).active_agent.name
    pins = json.loads((session_folder / "target" / "pins.json").read_text())

    # Assert
    assert running == "default"
    assert pins.get("agent_name") != "huge"
    assert "instructions_agent" not in pins
    assert 'Instructions key="vibe.agent"' not in _last_user_texts(target_model)


@pytest.mark.asyncio
async def test_a_reopen_without_the_start_agent_gives_the_running_ones_instructions(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A Session started on an agent removed before its reopen runs another
    one: the instructions it started with no longer apply.
    """
    # Prepare
    (config_dir / "agents").mkdir()
    (config_dir / "agents" / "planner.toml").write_text(
        'instructions = "Plan first."\n', encoding="utf-8"
    )
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), agent="planner")
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await stop_session(vibe_client, session_id)
    (config_dir / "agents" / "planner.toml").unlink()

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened_on = (await _runtime(client, session_id)).active_agent.name
        await _run_turn(client, session_id, "again")

    # Assert
    assert reopened_on != "planner"
    assert (
        f'you now run as the agent "{reopened_on}", not "planner"'
        in _last_user_texts(target_model)
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_reopen_without_the_switched_agent_gives_the_running_ones_instructions(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A reopen that falls back from an agent since removed gives the
    instructions of the agent it runs, not the removed one's.
    """
    # Prepare
    (config_dir / "agents" / "planner.toml").write_text(
        'instructions = "Plan first."\n', encoding="utf-8"
    )
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), agent="planner")
            ),
        )
    )
    session_id = started.state.session.id
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")
    await stop_session(vibe_client, session_id)
    (config_dir / "agents" / "reviewer.toml").unlink()

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened_on = (await _runtime(client, session_id)).active_agent.name
        await _run_turn(client, session_id, "again")

    # Assert
    assert reopened_on != "reviewer"
    assert f'you now run as the agent "{reopened_on}"' in _last_user_texts(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("reviewer_agent")
async def test_a_rewind_before_an_agent_switch_keeps_the_agent_instructions(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The rewind undoes the key it cuts, and the Session still runs the agent
    the user picked, so its instructions are held again.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _switch_agent(vibe_client, session_id, "reviewer")
    await _run_turn(vibe_client, session_id, "second")
    read = await read_session(vibe_client, session_id)

    # Do
    await vibe_client.request(
        "session/rewind",
        SessionRewindParams(
            session_id=session_id,
            entry_id=_user_entry_id(read, "first"),
            inplace=True,
            restore_files=False,
        ),
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert "Review the code." in _last_user_texts(target_model)


@pytest.fixture
def smart_approve_default(config_dir: Path) -> None:
    """Smart Approve offered and the default policy, before the app server starts."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["smart_approve_available"] = True
    config["default_approval_policy"] = "smart-approve"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_default")
async def test_a_session_can_start_in_smart_approve(
    vibe_client: AppServerClient, workspace: Path
) -> None:
    started = await vibe_client.request(
        "session/start",
        SessionStartParams(
            agent_config=AgentConfig(
                cwd=str(workspace), approval_policy="smart-approve"
            )
        ),
    )

    read = await read_session(vibe_client, started["state"]["session"]["id"])
    assert read.state.session.approval_policy is not None
    assert read.state.session.approval_policy.name == "smart-approve"


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_default")
async def test_a_session_can_switch_to_smart_approve(
    vibe_client: AppServerClient, session_id: str
) -> None:
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(session_id=session_id, approval_policy="ask"),
    )
    await vibe_client.request(
        "session/approvalPolicy/update",
        ApprovalPolicySwitchParams(
            session_id=session_id, approval_policy="smart-approve"
        ),
    )

    read = await read_session(vibe_client, session_id)
    assert read.state.session.approval_policy is not None
    assert read.state.session.approval_policy.name == "smart-approve"


@pytest.mark.asyncio
async def test_cancelling_the_turn_from_an_approval_stops_it(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
) -> None:
    # Prepare
    _, callback_id = waiting_turn

    # Do
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "cancel_turn")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    turns = (await read_session(vibe_client, session_id)).state.turns or []
    assert not (workspace / "note.txt").exists()
    assert turns[-1].status.value == "interrupted"


@pytest.mark.asyncio
async def test_an_answer_the_target_rejects_is_invalid_and_a_corrected_one_is_accepted(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
) -> None:
    # Prepare
    _, callback_id = waiting_turn
    # Not a Vibe approval, so it reaches the target with an unknown scope.
    rejected = CallbackResultParams(
        session_id=session_id,
        result=CallbackResult(
            callback_id=callback_id, output={"decision": "allow", "scope": "always"}
        ),
    )

    # Do
    error = await refused(vibe_client.request("callback/result", rejected))
    still_open = (await read_session(vibe_client, session_id)).state.active_callbacks
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert [callback.callback_id for callback in still_open] == [callback_id]
    assert (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_a_different_second_answer_to_an_answered_approval_is_a_conflict(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    workspace: Path,
) -> None:
    # Prepare
    _, callback_id = waiting_turn
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "deny")
    )
    await until_idle(vibe_client, session_id)

    # Do: repeating the same answer still succeeds; a different answer conflicts.
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "deny")
    )
    error = await refused(
        vibe_client.request(
            "callback/result", _approval(session_id, callback_id, "approve")
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert not (workspace / "note.txt").exists()


@pytest.mark.asyncio
@pytest.mark.usefixtures("waiting_turn")
@pytest.mark.parametrize(
    "unknown_callback_id",
    [
        pytest.param(str(uuid.uuid4()), id="uuid"),
        pytest.param("not-a-uuid", id="non-uuid"),
    ],
)
async def test_an_answer_to_a_callback_the_target_does_not_know_is_not_found(
    vibe_client: AppServerClient, session_id: str, unknown_callback_id: str
) -> None:
    """Unknown callback IDs return NOT_FOUND, matching local Sessions."""
    # Do
    error = await refused(
        vibe_client.request(
            "callback/result", _approval(session_id, unknown_callback_id, "approve")
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_an_open_target_session_is_archived_and_keeps_running(
    vibe_client: AppServerClient, session_id: str, session_folder: Path
) -> None:
    """Archiving rewrites its catalog and the app server's ``meta.json``."""
    # Do
    await vibe_client.request(
        "session/archive", SessionArchiveParams(session_id=session_id, archived=True)
    )
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    meta = _meta(session_folder)
    assert meta["archived_at"] is not None
    assert meta["runtime"] == "target"
    assert _texts(await read_session(vibe_client, session_id)) == [
        "hi",
        "Done",
        "again",
        "Done",
    ]


async def _fork(
    client: AppServerClient,
    session_id: str,
    *,
    entry_id: str | None = None,
    attach: bool = True,
) -> SessionForkResponse:
    return SessionForkResponse.model_validate(
        await client.request(
            "session/fork",
            SessionForkParams(
                source_session_id=session_id, entry_id=entry_id, attach=attach
            ),
        )
    )


def _user_entry_id(read: SessionReadResponse, text: str) -> str:
    return next(
        entry.id
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and entry.text == text
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_fork_runs_on_the_target_with_the_sources_conversation(
    vibe_client: AppServerClient, session_id: str, tmp_path: Path, workspace: Path
) -> None:
    # Do
    forked = await _fork(vibe_client, session_id)
    fork_id = forked.state.session.id
    await _run_turn(vibe_client, fork_id, "again")

    # Assert
    assert fork_id != session_id
    assert forked.source_session_id == session_id
    assert _texts(SessionReadResponse(state=forked.state)) == ["hi", "Done"]
    assert _texts(await read_session(vibe_client, fork_id)) == [
        "hi",
        "Done",
        "again",
        "Done",
    ]
    await _resume(vibe_client, session_id)
    assert _texts(await read_session(vibe_client, session_id)) == ["hi", "Done"]
    meta = _meta(tmp_path / "sessions" / "unified" / fork_id)
    assert meta["runtime"] == "target"
    assert forked.state.session.cwd == str(workspace)


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
@pytest.mark.parametrize(
    ("attach", "at_message"),
    [(True, False), (False, False), (False, True)],
    ids=["fork", "branch", "fork-at-a-message"],
)
async def test_a_fork_keeps_its_sources_session_id_suffix(
    vibe_client: AppServerClient, session_id: str, attach: bool, at_message: bool
) -> None:
    """Data groups a Session with its forks by the last 12 characters of its ID."""
    # Prepare
    entry_id = (
        _user_entry_id(await read_session(vibe_client, session_id), "hi")
        if at_message
        else None
    )

    # Do
    forked = await _fork(vibe_client, session_id, entry_id=entry_id, attach=attach)
    fork_id = forked.state.session.id
    refork_id = (await _fork(vibe_client, fork_id, attach=attach)).state.session.id

    # Assert
    assert fork_id != session_id
    assert str(uuid.UUID(fork_id)) == fork_id
    assert fork_id[-12:] == session_id[-12:]
    assert refork_id not in {session_id, fork_id}
    assert str(uuid.UUID(refork_id)) == refork_id
    assert refork_id[-12:] == session_id[-12:]


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_fork_in_its_sources_folder_keeps_its_sources_instructions(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
) -> None:
    """The target changes a Session's instructions only with its folder."""
    # Prepare
    trusted_folders_manager.trust_for_session(workspace)
    (workspace / "AGENTS.md").write_text("Answer like a pirate.")

    # Do
    try:
        forked = await _fork(vibe_client, session_id)
        await _run_turn(vibe_client, forked.state.session.id, "again")
    finally:
        trusted_folders_manager.revoke_session_trust(workspace)

    # Assert
    assert forked.state.session.cwd == str(workspace)
    assert "Answer like a pirate." not in _system_prompt(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_branched_session_reopens_in_another_app_server(
    vibe_client: AppServerClient,
    session_id: str,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As ``/branch`` forks; ``vibe --resume`` reopens it on its source's model."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "hi")

    # Do
    forked = await _fork(vibe_client, session_id, attach=False)
    fork_id = forked.state.session.id
    async with _another_client(process_services) as client:
        await _resume(client, fork_id)
        await _run_turn(client, fork_id, "again")
        reopened_on = _sent_model(target_model)
        picked = await _pick_model(
            client, fork_id, "devstral-latest", session_only=True
        )
        await _run_turn(client, fork_id, "once more")
        read = await read_session(client, fork_id)

    # Assert
    assert reopened_on == "alternate-model"
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "mistral-vibe-cli-latest"
    assert _texts(read) == ["hi", "Done", "again", "Done", "once more", "Done"]


@pytest.mark.asyncio
async def test_a_fork_at_a_message_copies_through_the_turn_it_started(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As Desktop forks at a message."""
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("First answer"),
            backend_contract_mistral_response("Second answer"),
        ]
    )
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    entry_id = _user_entry_id(await read_session(vibe_client, session_id), "first")

    # Do
    forked = await _fork(vibe_client, session_id, entry_id=entry_id, attach=False)

    # Assert
    assert _texts(SessionReadResponse(state=forked.state)) == ["first", "First answer"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_fork_at_a_message_the_session_lacks_is_refused(
    vibe_client: AppServerClient, session_id: str
) -> None:
    """As on a local Session."""
    # Do
    error = await refused(_fork(vibe_client, session_id, entry_id="no-such-entry"))

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {
        "harnessCode": "fork_entry_not_found",
        "details": {"entry_id": "no-such-entry"},
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_fork_that_fails_after_the_target_made_it_is_deleted(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No Session is left whose folder the failed fork's cleanup removes."""

    # Prepare
    def failing(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(_target_session_store, "copy_target_pins", failing)

    # Do
    await refused(_fork(vibe_client, session_id))

    # Assert
    assert [path.name for path in session_folder.parent.iterdir() if path.is_dir()] == [
        session_id
    ]
    assert _texts(await read_session(vibe_client, session_id)) == ["hi", "Done"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_fork_whose_setup_fails_after_the_target_returned_it_is_deleted(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:

    # Prepare
    async def failing(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "copy_subscriptions_from_fork", failing
    )

    # Do
    await refused(_fork(vibe_client, session_id))

    # Assert
    assert [path.name for path in session_folder.parent.iterdir() if path.is_dir()] == [
        session_id
    ]
    assert _texts(await read_session(vibe_client, session_id)) == ["hi", "Done"]


@pytest.mark.asyncio
async def test_a_fork_whose_source_release_fails_is_deleted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No caller gets the fork's ID, so the store deletes it."""
    # Prepare
    store = _target_session_store.TargetSessionStore(AsyncMock(), tmp_path)
    deleted: list[str] = []
    responses = {
        "app_server/session/config/read": SimpleNamespace(
            config=SimpleNamespace(workdir=None)
        ),
        "app_server/session/fork": SimpleNamespace(
            state=SimpleNamespace(session=SimpleNamespace(id="fork"))
        ),
    }

    async def request(method: str, *_: object) -> object:
        return responses[method]

    async def close() -> None:
        raise ConnectionResetError("transport gone")

    async def delete(session_id: str) -> None:
        deleted.append(session_id)

    monkeypatch.setattr(
        _target_session_store.LocalSessionTransport,
        "attach",
        Mock(return_value=SimpleNamespace(request=request, close=close)),
    )
    monkeypatch.setattr(store, "delete", delete)
    request_ = cast(OpenRequest, SimpleNamespace(cwd=None))

    # Do
    try:
        with pytest.raises(ConnectionResetError):
            await store.fork("source", request_, entry_id=None)
    finally:
        await store.close()

    # Assert
    assert deleted == ["fork"]


@pytest.mark.asyncio
async def test_a_cancelled_fork_deletes_its_session_before_it_returns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller removes the fork's folder once ``fork`` returns."""
    # Prepare
    store = _target_session_store.TargetSessionStore(AsyncMock(), tmp_path)
    opened = asyncio.Event()
    deleting = asyncio.Event()
    release = asyncio.Event()
    deleted: list[str] = []

    async def fork_source(*_: object, **__: object) -> object:
        return SimpleNamespace(
            state=SimpleNamespace(session=SimpleNamespace(id="fork"))
        )

    async def open_locked(*_: object, **__: object) -> NoReturn:
        opened.set()
        await asyncio.Event().wait()
        raise AssertionError

    async def delete(session_id: str) -> None:
        deleting.set()
        await release.wait()
        deleted.append(session_id)

    monkeypatch.setattr(store, "_fork_source", fork_source)
    monkeypatch.setattr(store, "_unload_session", AsyncMock(return_value=True))
    monkeypatch.setattr(store, "_open_locked", open_locked)
    monkeypatch.setattr(store, "delete", delete)
    monkeypatch.setattr(_target_session_store, "_copy_started_records", Mock())
    caller = asyncio.create_task(
        store.fork("source", cast(OpenRequest, object()), entry_id=None)
    )
    await opened.wait()

    # Do
    try:
        caller.cancel()
        await deleting.wait()
        caller.cancel()
        await asyncio.sleep(0)
        returned_early = caller.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
    finally:
        await store.close()

    # Assert
    assert not returned_early
    assert deleted == ["fork"]


@pytest.mark.asyncio
async def test_a_fork_cancelled_during_its_copy_is_deleted_once_the_copy_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancellation cannot stop the copy's thread."""
    # Prepare
    store = _target_session_store.TargetSessionStore(AsyncMock(), tmp_path)
    copying = threading.Event()
    release_copy = threading.Event()
    events: list[str] = []

    async def fork_source(*_: object, **__: object) -> object:
        return SimpleNamespace(
            state=SimpleNamespace(session=SimpleNamespace(id="fork"))
        )

    def copy(*_: object) -> None:
        copying.set()
        release_copy.wait(10)
        events.append("copied")

    async def delete(session_id: str) -> None:
        events.append(f"deleted {session_id}")

    monkeypatch.setattr(store, "_fork_source", fork_source)
    monkeypatch.setattr(store, "delete", delete)
    monkeypatch.setattr(_target_session_store, "_copy_started_records", copy)
    caller = asyncio.create_task(
        store.fork("source", cast(OpenRequest, object()), entry_id=None)
    )
    await asyncio.to_thread(copying.wait, 10)

    # Do
    try:
        caller.cancel()
        await asyncio.sleep(0.05)
        release_copy.set()
        with pytest.raises(asyncio.CancelledError):
            await caller
    finally:
        release_copy.set()
        await store.close()

    # Assert
    assert events == ["copied", "deleted fork"]


@pytest.mark.asyncio
async def test_a_fork_during_a_turn_copies_the_session_before_that_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As on a local Session: the running Turn is not copied, nor stopped."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()
    try:
        await _start_turn(vibe_client, session_id, "write it")
        await _next_message(incoming, ServerRequest, "callback/call")

        # Do
        forked = await _fork(vibe_client, session_id, attach=False)
    finally:
        await incoming.aclose()

    # Assert
    assert _texts(SessionReadResponse(state=forked.state)) == ["hi", "Done"]
    assert _texts(await read_session(vibe_client, session_id))[-1] == "write it"


@pytest.mark.asyncio
async def test_a_fork_at_a_message_before_the_latest_compaction_is_refused(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The compaction merged that message's Turn with the others."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    await vibe_client.request(
        "session/compact", SessionCompactParams(session_id=session_id)
    )
    await _run_turn(vibe_client, session_id, "third")
    entry_id = _user_entry_id(await read_session(vibe_client, session_id), "first")

    # Do
    error = await refused(_fork(vibe_client, session_id, entry_id=entry_id))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"harnessCode": "before_compaction"}
    assert error.message == (
        "Cannot fork at this message: it comes before the conversation was last "
        "compacted. Fork at a later message."
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_fork_keeps_the_scheduled_loops_of_its_source(
    vibe_client: AppServerClient, session_id: str
) -> None:
    # Prepare
    created = LoopsCreateResponse.model_validate(
        await vibe_client.request(
            "loops/create",
            LoopsCreateParams(session_id=session_id, interval="1h", prompt="check"),
        )
    )

    # Do
    forked = await _fork(vibe_client, session_id)
    listed = LoopsListResponse.model_validate(
        await vibe_client.request(
            "loops/list", LoopsListParams(session_id=forked.state.session.id)
        )
    )

    # Assert
    assert [(loop.id, loop.prompt) for loop in listed.loops] == [
        (created.loop.id, "check")
    ]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_a_fork_of_a_session_in_a_managed_worktree_gets_its_own(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As on a local Session, so the two do not edit the same files."""
    # Prepare
    from git import Repo

    from vibe.core.git.worktree import ManagedWorktree, WorktreeRepository

    repository = Repo.init(workspace, initial_branch="main")
    repository.config_writer().set_value("user", "name", "Tester").release()
    repository.config_writer().set_value("user", "email", "t@example.com").release()
    (workspace / "only-in-git.txt").write_text("tracked\n", encoding="utf-8")
    repository.index.add(["only-in-git.txt"])
    repository.index.commit("initial")
    with WorktreeRepository.open(workspace) as worktrees:
        worktree = worktrees.prepare("moved-here").path.resolve()
    await _relocate(vibe_client, session_id, worktree)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")

    # Do
    forked = await _fork(vibe_client, session_id)
    fork_id = forked.state.session.id
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "pwd > where.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    await _run_answering(vibe_client, fork_id, "where", "approve")

    # Assert
    fork_cwd = Path(forked.state.session.cwd or "")
    assert fork_cwd not in (worktree, workspace)
    assert ManagedWorktree.at(fork_cwd) is not None
    assert (fork_cwd / "where.txt").is_file()
    assert not (worktree / "where.txt").exists()
    await _resume(vibe_client, session_id)
    assert (await read_session(vibe_client, session_id)).state.session.cwd == str(
        worktree
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_closed_target_session_is_read_in_another_app_server(
    vibe_client: AppServerClient, session_id: str, process_services: ProcessServices
) -> None:
    """Another app server has no adapter for it: it reads it through a short-lived
    open, as a picker's preview does.
    """
    # Prepare
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        read = SessionReadResponse.model_validate(
            await client.request(
                "session/read", SessionReadParams(session_id=session_id)
            )
        )

    # Assert
    assert read.state.session.id == session_id
    assert read.state.history


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "session/rename",
            lambda sid: SessionTitleUpdateParams(session_id=sid, title="new"),
            id="rename",
        ),
        pytest.param(
            "session/archive",
            lambda sid: SessionArchiveParams(session_id=sid, archived=True),
            id="archive",
        ),
    ],
)
async def test_a_closed_target_session_with_an_unfinished_turn_can_be_renamed_or_archived(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    waiting_turn: tuple[str, str],
    process_services: ProcessServices,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    """Catalog metadata updates under the file lock without carrying the Turn on."""
    # Prepare
    turn_id, _ = waiting_turn
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        await client.request(method, params(session_id))
        read = await read_session(client, session_id)

    # Assert
    if method == "session/rename":
        assert read.state.session.title == "new"
        assert any(
            turn.id == turn_id and turn.status is PublicTurnStatus.INTERRUPTED
            for turn in (read.state.turns or ())
        )
    else:
        assert read.state.session.archived_at is not None
        assert _meta(session_folder).get("archived_at") is not None
        assert any(
            turn.id == turn_id and turn.completed_at is None
            for turn in (read.state.turns or ())
        )
    store = process_services.target_runtimes.for_storage_root(
        str(session_folder.parent.parent)
    )._loaded()
    assert await store.saved_running_turn(session_id) == turn_id


@pytest.mark.asyncio
async def test_a_closed_target_session_with_an_unfinished_turn_is_previewed(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    process_services: ProcessServices,
) -> None:
    """The preview reads its saved state, so the Turn is not carried on."""
    # Prepare
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        read = await read_session(client, session_id)

    # Assert
    assert read.state.session.id == session_id
    assert read.state.history


@pytest_asyncio.fixture
async def closed_session(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> str:
    """A target Session saved by one Turn, then closed."""
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "persist me")
    await stop_session(vibe_client, session_id)
    return session_id


@pytest.mark.asyncio
async def test_a_closed_target_archive_reaps_the_sessions_folder(
    closed_session: str,
    workspace: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its folder comes from ``meta.json``, as a closed local archive's does."""
    # Prepare
    reaped: list[str] = []

    async def scheduled(
        _host: object, _params: object, worktrees: Any, _trust: object
    ) -> None:
        reaped.extend(worktrees)

    monkeypatch.setattr(
        UnifiedHarnessBackendHostAdapter, "_schedule_archived_worktree", scheduled
    )

    # Do
    async with _another_client(process_services) as client:
        await client.request(
            "session/archive",
            SessionArchiveParams(session_id=closed_session, archived=True),
        )

    # Assert
    assert reaped == [str(workspace.resolve())]


@pytest.mark.asyncio
async def test_a_closed_target_session_is_previewed_without_an_api_key(
    closed_session: str,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preview calls no model, as a local one does not."""
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY")

    # Do
    async with _another_client(process_services) as client:
        read = await read_session(client, closed_session)

    # Assert
    assert _texts(read) == ["persist me", "Done"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "session/rename",
            lambda sid: SessionTitleUpdateParams(session_id=sid, title="new"),
            id="rename",
        ),
        pytest.param(
            "session/archive",
            lambda sid: SessionArchiveParams(session_id=sid, archived=True),
            id="archive",
        ),
    ],
)
async def test_a_closed_change_of_a_target_session_with_an_unreadable_record_conflicts(
    closed_session: str,
    session_folder: Path,
    process_services: ProcessServices,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    """A client error, as any other refusal of the target Session."""
    # Prepare
    journal = session_folder / TARGET_JOURNAL
    journal.with_name(f"{journal.stem}.record.json").write_text("{not json")

    # Do
    async with _another_client(process_services) as client:
        error = await refused(client.request(method, params(closed_session)))

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"harnessCode": "session_unreadable"}


@pytest.mark.asyncio
async def test_a_closed_change_keeps_what_an_open_still_binding_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, workspace: Path
) -> None:
    # Prepare
    root = str(tmp_path / "sessions")
    store = TargetSessionStore(TargetRuntimeHost(root), sessions_dir(root))
    opened_with = _RuntimeState(credentials=cast(Any, object()))
    store._runtime["s"] = opened_with
    monkeypatch.setattr(store, "_started_provider", lambda _session_id: "p")
    monkeypatch.setattr(store, "_build_credentials", lambda *_args: cast(Any, object()))
    context = SimpleNamespace(
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(providers=[SimpleNamespace(name="p")])
        )
    )

    async def closed() -> tuple[str, Any]:
        return str(workspace), context

    # Do
    try:
        async with store._catalog_manager("s", closed):
            pass
    finally:
        await store.close()

    # Assert
    assert store._runtime["s"] is opened_with
    assert "s" not in store._closed_calls


@pytest.mark.asyncio
async def test_a_closed_change_keeps_what_an_open_set_while_it_read_the_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, workspace: Path
) -> None:
    """A closed rename or archive then a resume of the same Session."""
    # Prepare
    root = str(tmp_path / "sessions")
    store = TargetSessionStore(TargetRuntimeHost(root), sessions_dir(root))
    opened_with = _RuntimeState(credentials=cast(Any, object()))

    def provider_read_while_an_open_lands(_session_id: str) -> str:
        store._runtime["s"] = opened_with
        return "p"

    monkeypatch.setattr(store, "_started_provider", provider_read_while_an_open_lands)
    monkeypatch.setattr(store, "_build_credentials", lambda *_args: cast(Any, object()))
    context = SimpleNamespace(
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(providers=[SimpleNamespace(name="p")])
        )
    )

    async def closed() -> tuple[str, Any]:
        return str(workspace), context

    # Do
    try:
        async with store._catalog_manager("s", closed):
            during = store._runtime.get("s")
    finally:
        await store.close()

    # Assert
    assert during is opened_with
    assert store._runtime.get("s") is opened_with


@pytest.mark.asyncio
async def test_a_closed_preview_ending_during_a_closed_change_keeps_what_it_binds_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, workspace: Path
) -> None:
    """A closed call keeps the Session's folder and credentials until the last one
    ends.
    """
    # Prepare
    root = str(tmp_path / "sessions")
    store = TargetSessionStore(TargetRuntimeHost(root), sessions_dir(root))
    monkeypatch.setattr(store, "_started_provider", lambda _session_id: "p")
    monkeypatch.setattr(store, "_build_credentials", lambda *_args: cast(Any, object()))
    context = SimpleNamespace(
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(providers=[SimpleNamespace(name="p")])
        )
    )

    async def closed() -> tuple[str, Any]:
        return str(workspace), context

    preview = store._catalog_manager("s", closed)
    change = store._catalog_manager("s", closed)

    # Do
    try:
        await preview.__aenter__()
        await change.__aenter__()
        credentials = store._runtime["s"]
        await preview.__aexit__(None, None, None)
        during = store._runtime.get("s")
        folder = store._closed_calls["s"].workspace
        await change.__aexit__(None, None, None)
    finally:
        await store.close()

    # Assert
    assert during is credentials
    assert folder == workspace
    assert "s" not in store._runtime
    assert "s" not in store._closed_calls


def _saved_turn_limit(session_folder: Path) -> object:
    saved = json.loads((session_folder / TARGET_JOURNAL).read_text())
    return saved["config"]["settings"]["turn"].get("max_iterations")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "session/rename",
            lambda sid: SessionTitleUpdateParams(session_id=sid, title="new"),
            id="rename",
        ),
        pytest.param(
            "session/archive",
            lambda sid: SessionArchiveParams(session_id=sid, archived=True),
            id="archive",
        ),
    ],
)
async def test_a_closed_change_keeps_the_saved_turn_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    folder = tmp_path / "sessions" / "unified" / session_id
    saved = _saved_turn_limit(folder)

    # Do
    async with _another_client(process_services) as client:
        await client.request(method, params(session_id))

    # Assert
    assert (saved, _saved_turn_limit(folder)) == (1, 1)


@pytest.mark.asyncio
async def test_a_target_session_gets_a_generated_title(
    config_dir: Path,
    tmp_path: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Written to the target runtime through its catalog."""
    # Prepare
    monkeypatch.delenv("VIBE_TEST_DISABLE_AUTO_TITLE", raising=False)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"]["generate_titles"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    monkeypatch.setattr(
        "vibe.app_server._session_titler.run_utility_completion",
        AsyncMock(return_value="Flaky login test"),
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    # Titles are for interactive clients only.
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
        client_info=ClientInfo(name="vibe-cli", version="0", entrypoint="cli"),
    )

    # Do
    try:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "fix the flaky login test")
        async with asyncio.timeout(10):
            while (await read_session(client, session_id)).state.session.title is None:
                await asyncio.sleep(0.05)
        read = await read_session(client, session_id)
    finally:
        await client.close()

    # Assert
    assert read.state.session.title == "Flaky login test"
    meta = json.loads(
        (tmp_path / "sessions" / "unified" / session_id / "meta.json").read_text()
    )
    assert meta["title_source"] == "auto"


def _configure_fake_mcp(
    config_dir: Path, tmp_path: Path, *, mode: str = "ok", disabled: bool = False
) -> str:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    script = fake_mcp_stdio_server.__file__
    entry: dict[str, Any] = {
        "name": "fake",
        "transport": "stdio",
        "command": [sys.executable, script, str(tmp_path / "mcp.log"), mode],
    }
    if disabled:
        entry["disabled"] = True
    config["mcp_servers"] = [entry]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    return script


@pytest.fixture
def mcp_server(config_dir: Path, tmp_path: Path, request: pytest.FixtureRequest) -> str:
    return _configure_fake_mcp(
        config_dir, tmp_path, mode=getattr(request, "param", "ok")
    )


@pytest.fixture
def no_mcp_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_mcp_discovery_service, "_RETRY_AFTER_S", 0)


def _echo_call(build: Callable[..., httpx.Response]) -> httpx.Response:
    return _tool_call(
        build,
        "run_typescript",
        {"code": "return await tools.mcp_fake.echo({value: 'po' + 'ng'});"},
    )


def _last_tool_result(target_model: respx.Route) -> str:
    sent = json.loads(target_model.calls.last.request.content)["messages"]
    return json.dumps([m for m in sent if m["role"] == "tool"][-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("reopened", [False, True])
async def test_the_model_calls_the_tools_of_the_users_mcp_servers(
    reopened: bool,
    mcp_server: str,
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    echo = _echo_call(backend_contract_mistral_response)
    done = backend_contract_mistral_response("Done")
    target_model.mock(side_effect=[done, echo, done] if reopened else [echo, done])
    if reopened:
        await _run_turn(vibe_client, session_id, "hi")
        await stop_session(vibe_client, session_id)

    async with (
        _another_client(process_services) if reopened else nullcontext(vibe_client)
    ) as client:
        if reopened:
            await _resume(client, session_id)
        await _run_answering(client, session_id, "echo pong", "approve")
        read = await read_session(client, session_id)

    assert "pong" in _last_tool_result(target_model)
    saved = (session_folder / "target").rglob("*.json")
    assert not any(mcp_server in path.read_text() for path in saved)
    assert _capabilities(read).supports_local_mcp_servers


async def _wait_for_mcp_enabled(
    client: AppServerClient, session_id: str, name: str = "fake"
) -> None:
    for _ in range(50):
        response = MCPReadResponse.model_validate(
            await client.request("mcp/read", MCPReadParams(session_id=session_id))
        )
        sources = [s for s in response.mcp.sources if s.name == name]
        if sources and sources[0].status == "enabled" and sources[0].tools:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"MCP server {name!r} did not become enabled")


@pytest.mark.asyncio
@pytest.mark.parametrize("mcp_server", ["fail-first"], indirect=True)
@pytest.mark.usefixtures("no_mcp_backoff", "mcp_server")
async def test_an_mcp_server_that_failed_is_connected_again_at_a_later_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    done = backend_contract_mistral_response("Done")
    echo = _echo_call(backend_contract_mistral_response)
    target_model.mock(side_effect=[done, echo, done])
    await _run_turn(vibe_client, session_id, "hi")
    await vibe_client.request("mcp/refresh", {"sessionId": session_id})
    await _run_answering(vibe_client, session_id, "echo pong", "approve")
    assert "pong" in _last_tool_result(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_mcp_backoff", "mcp_server")
async def test_an_mcp_server_waiting_for_sign_in_is_not_reported_to_the_model(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # As on a local Session: the model is told nothing about a server waiting
    # for sign-in, before or after it signs in and out, nor once the Session
    # reopens, and gets its tools once signed in. Sign-out first suspends the
    # server (`disabled`), and the runtime lists it in that state: kept as is.
    signed_in = False
    state = TargetSessionMCP._state  # pyright: ignore[reportPrivateUsage]

    def _state(self: TargetSessionMCP, name: str) -> MCPSourceState | None:
        found = state(self, name)
        if found is None or signed_in or found.status == "disabled":
            return found
        return MCPSourceState(name=name, status="needs_auth")

    async def _sign(service: MCPAuthenticationService, name: str, **kwargs: Any) -> str:
        nonlocal signed_in
        signed_in = "on_url" in kwargs
        return service.descriptor_revision(
            name, principal_scope=kwargs.get("principal_scope")
        )

    monkeypatch.setattr(TargetSessionMCP, "_state", _state)
    monkeypatch.setattr(MCPAuthenticationService, "login", _sign)
    monkeypatch.setattr(MCPAuthenticationService, "logout", _sign)
    done = backend_contract_mistral_response("Done")
    echo = _echo_call(backend_contract_mistral_response)
    target_model.mock(side_effect=[done, echo, done, done, done])
    await _run_turn(vibe_client, session_id, "hi")
    await vibe_client.request("mcp/login", {"sessionId": session_id, "name": "fake"})
    await _run_answering(vibe_client, session_id, "echo pong", "approve")
    assert "pong" in _last_tool_result(target_model)
    await vibe_client.request("mcp/logout", {"sessionId": session_id, "name": "fake"})
    await _run_turn(vibe_client, session_id, "hi again")
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "hi reopened")

    sent = [call.request.content.decode() for call in target_model.calls]
    assert not [
        s
        for s in sent
        if "sign-in" in s or "cannot reach" in s or "available again" in s
    ]


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_server")
async def test_mcp_read_reports_connected_server_and_tools_on_a_target_session(
    vibe_client: AppServerClient, session_id: str
) -> None:
    # Initial session open configures MCP with cached_only=True and runs
    # network discovery in the background; poll mcp/read until it settles.
    source = None
    for _ in range(50):
        response = MCPReadResponse.model_validate(
            await vibe_client.request("mcp/read", MCPReadParams(session_id=session_id))
        )
        [source] = [s for s in response.mcp.sources if s.name == "fake"]
        if source.status == "enabled":
            break
        await asyncio.sleep(0.05)
    assert source is not None
    assert source.status == "enabled"
    assert any(tool.name == "echo" for tool in source.tools)


@pytest.mark.asyncio
async def test_reopening_a_target_session_picks_up_a_newly_configured_mcp_server(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    done = backend_contract_mistral_response("Done")
    echo = _echo_call(backend_contract_mistral_response)
    target_model.mock(side_effect=[done, echo, done])
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)

    _configure_fake_mcp(config_dir, tmp_path)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _wait_for_mcp_enabled(client, session_id)
        await _run_answering(client, session_id, "echo pong", "approve")
    assert "pong" in _last_tool_result(target_model)


@pytest.mark.asyncio
async def test_live_mcp_toggle_updates_a_running_target_session(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    _configure_fake_mcp(config_dir, tmp_path, disabled=True)
    done = backend_contract_mistral_response("Done")
    echo = _echo_call(backend_contract_mistral_response)
    target_model.mock(side_effect=[done, echo, done])
    await _run_turn(vibe_client, session_id, "hi")

    await vibe_client.request(
        "mcp/toggle",
        MCPToggleParams(
            session_id=session_id, source="server", name="fake", disabled=False
        ),
    )
    reenabled = MCPReadResponse.model_validate(
        await vibe_client.request("mcp/read", MCPReadParams(session_id=session_id))
    )
    assert [s.status for s in reenabled.mcp.sources if s.name == "fake"] == ["enabled"]

    await _run_answering(vibe_client, session_id, "echo pong", "approve")
    assert "pong" in _last_tool_result(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_server")
async def test_live_per_tool_mcp_toggle_hides_disabled_tool_on_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    echo = _echo_call(backend_contract_mistral_response)
    done = backend_contract_mistral_response("Done")
    target_model.mock(side_effect=[echo, done, echo, done])
    await _wait_for_mcp_enabled(vibe_client, session_id)
    await _run_answering(vibe_client, session_id, "echo pong", "approve")
    assert "pong" in _last_tool_result(target_model)

    await vibe_client.request(
        "mcp/toggle",
        MCPToggleParams(
            session_id=session_id,
            source="server",
            name="fake",
            tool_name="echo",
            disabled=True,
        ),
    )
    await _run_turn(vibe_client, session_id, "echo again")
    assert "pong" not in _last_tool_result(target_model)
    assert "echo" in _last_tool_result(target_model)


@pytest.mark.asyncio
async def test_mid_turn_mcp_toggle_flushes_before_the_next_turn(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    tmp_path: Path,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    _configure_fake_mcp(config_dir, tmp_path, disabled=True)
    await vibe_client.request(
        "mcp/toggle",
        MCPToggleParams(
            session_id=session_id, source="server", name="fake", disabled=False
        ),
    )
    _, callback_id = waiting_turn
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "deny")
    )
    await until_idle(vibe_client, session_id)

    echo = _echo_call(backend_contract_mistral_response)
    done = backend_contract_mistral_response("Done")
    target_model.mock(side_effect=[echo, done])
    await _run_answering(vibe_client, session_id, "echo pong", "approve")
    assert "pong" in _last_tool_result(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("mcp_server")
async def test_per_tool_mcp_permission_allows_without_approval_on_a_target_session(
    vibe_client: AppServerClient,
    session_id: str,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.setdefault("tools", {})["fake_echo"] = {"permission": "always"}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    target_model.mock(
        side_effect=[
            _echo_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    await _run_turn(vibe_client, session_id, "echo pong")
    assert "pong" in _last_tool_result(target_model)


@pytest.fixture
def colliding_mcp_servers(
    config_dir: Path, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """``my-api`` and ``my_api``, whose tool groups both normalize to ``mcp_my_api``.

    Per-tool permissions allow ``my-api_echo`` and give ``my_api_echo`` the
    test's parameter.
    """
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["mcp_servers"] = [
        {
            "name": name,
            "transport": "stdio",
            "command": [
                sys.executable,
                fake_mcp_stdio_server.__file__,
                str(tmp_path / f"{name}.log"),
            ],
        }
        for name in ("my-api", "my_api")
    ]
    config.setdefault("tools", {}).update({
        "my-api_echo": {"permission": "always"},
        "my_api_echo": {"permission": request.param},
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("colliding_mcp_servers", ["always", "never"], indirect=True)
@pytest.mark.usefixtures("colliding_mcp_servers")
async def test_mcp_servers_whose_names_normalize_alike_each_keep_their_tools(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    request: pytest.FixtureRequest,
) -> None:
    # Prepare: the groups the local runtime gives these servers.
    code = """
    const out = [];
    for (const call of [
      () => tools.mcp_my_api_20a3b7ec.echo({value: 'from-' + 'dash'}),
      () => tools.mcp_my_api_161da328.echo({value: 'from-' + 'underscore'}),
    ]) {
      try { out.push(await call()); } catch (e) { out.push('refused: ' + e); }
    }
    return out;
    """
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "run_typescript", {"code": code}
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    prompts = await _run_answering(vibe_client, session_id, "echo both", "approve")

    # Assert: each tool runs on its own server, under its own permission.
    result = _last_tool_result(target_model)
    assert prompts == []
    assert "from-dash" in result
    allowed = request.node.callspec.params["colliding_mcp_servers"] == "always"
    assert ("from-underscore" in result) is allowed


_DEV_SERVER = "printf 'ready on :3000\\n'; sleep 30"


def _start_process_call(
    build: Callable[..., httpx.Response], command: str = _DEV_SERVER
) -> httpx.Response:
    """A model answer whose program starts ``command`` in the background."""
    return _tool_call(
        build,
        "run_typescript",
        {
            "code": f"return await tools.process.start({{command: {json.dumps(command)}}});"
        },
    )


async def _start_auto_approved(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=True)
            ),
        )
    )
    return started.state.session.id


@pytest_asyncio.fixture
async def process_session(
    vibe_client: AppServerClient, workspace: Path
) -> AsyncIterator[str]:
    """An auto-approved target Session, deleted afterwards: the delete stops its
    process server, which the test app server's close leaves running.
    """
    session_id = await _start_auto_approved(vibe_client, workspace)
    yield session_id
    await vibe_client.request(
        "session/delete", SessionDeleteParams(session_id=session_id)
    )


async def _process_output(
    client: AppServerClient,
    session_id: str,
    process_id: str,
    *,
    cursor: int = 0,
    from_end: bool = False,
) -> BackgroundProcessOutputAvailableResponse:
    return BackgroundProcessOutputAvailableResponse.model_validate(
        await client.request(
            "session/backgroundProcess/output",
            BackgroundProcessOutputParams(
                session_id=session_id,
                process_id=process_id,
                from_end=from_end,
                cursor=cursor,
                wait_ms=1_000,
                max_bytes=64_000,
            ),
        )
    )


@pytest.mark.asyncio
async def test_a_process_the_agent_starts_is_listed_followed_and_stopped(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    session_id = process_session
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Started"),
            backend_contract_mistral_response("Stopped"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start the dev server")

    # Do
    [listed] = (await read_session(vibe_client, session_id)).state.background_processes
    output = b""
    cursor = 0
    async with asyncio.timeout(10):
        while b"ready" not in output:
            page = await _process_output(
                vibe_client,
                session_id,
                listed.process_id,
                cursor=cursor,
                from_end=cursor == 0,
            )
            output += base64.b64decode(page.output_base64)
            cursor = page.next_cursor
    stopped = BackgroundProcessStopResponse.model_validate(
        await vibe_client.request(
            "session/backgroundProcess/stop",
            BackgroundProcessStopParams(
                session_id=session_id, process_id=listed.process_id
            ),
        )
    )
    # The runtime tells the agent the process ended; the Session goes on.
    await _run_turn(vibe_client, session_id, "is it stopped?")
    read = await read_session(vibe_client, session_id)

    # Assert
    assert (listed.command, listed.status) == (_DEV_SERVER, "running")
    assert output == b"ready on :3000\r\n"
    assert stopped.status == "stopped"
    assert [process.status for process in read.state.background_processes] == [
        "stopped"
    ]
    assert _texts(read)[-2:] == ["is it stopped?", "Stopped"]
    assert _capabilities(read).supports_background_processes


@pytest.mark.asyncio
async def test_a_read_from_the_end_gets_the_newest_output_and_a_read_how_far_behind_it_is(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """More output than a page: the newest page, as on a local Session, and a
    reader at the start sees more is waiting.

    It also pins what the app server assumes of the target runtime's output
    stream: a chunk cut at the page size, and a cursor that is a byte offset.
    With a smaller page, the read from the end stops at the oldest output and
    never sees ``END``; with another cursor, the byte cursors differ.
    """
    # Prepare
    session_id = process_session
    command = "head -c 200000 /dev/zero | tr '\\0' a; printf END; sleep 30"
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start it")
    [process] = (await read_session(vibe_client, session_id)).state.background_processes

    # Do
    async with asyncio.timeout(10):
        while not base64.b64decode(
            (
                latest := await _process_output(
                    vibe_client, session_id, process.process_id, from_end=True
                )
            ).output_base64
        ).endswith(b"END"):
            await asyncio.sleep(0.05)
    first = await _process_output(vibe_client, session_id, process.process_id)

    # Assert
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", process.created_at)
    assert (latest.next_cursor, latest.bytes_available) == (200_003, 200_003)
    assert latest.output_start_cursor == 0
    assert len(base64.b64decode(latest.output_base64)) == 64_000
    assert latest.has_more
    assert first.next_cursor == 64_000
    assert first.bytes_available > first.next_cursor
    assert first.has_more


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "method", ["session/backgroundProcess/output", "session/backgroundProcess/stop"]
)
async def test_a_process_call_for_a_session_this_one_does_not_own_is_not_found(
    vibe_client: AppServerClient, session_id: str, finished_turn: str, method: str
) -> None:
    """Another Session in the same store is not this Session's to reach."""
    # Prepare
    other = "no-such-session"
    params = (
        BackgroundProcessOutputParams(
            session_id=other,
            process_id="missing",
            from_end=False,
            cursor=0,
            wait_ms=0,
            max_bytes=64_000,
        )
        if method.endswith("output")
        else BackgroundProcessStopParams(session_id=other, process_id="missing")
    )

    # Do
    error = await refused(vibe_client.request(method, params))

    # Assert
    assert error.code is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
async def test_a_read_from_the_end_stopped_by_its_time_limit_shows_newer_output_waits(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Prepare
    session_id = process_session
    command = "head -c 200000 /dev/zero | tr '\\0' a; printf END; sleep 30"
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start it")
    [process] = (await read_session(vibe_client, session_id)).state.background_processes
    async with asyncio.timeout(10):
        while not base64.b64decode(
            (
                await _process_output(
                    vibe_client, session_id, process.process_id, from_end=True
                )
            ).output_base64
        ).endswith(b"END"):
            await asyncio.sleep(0.05)
    monkeypatch.setattr("vibe.app_server._session_api_processes._READ_LIMIT_S", 0.0)

    # Do
    cut = await _process_output(
        vibe_client, session_id, process.process_id, from_end=True
    )

    # Assert
    assert not base64.b64decode(cut.output_base64).endswith(b"END")
    assert cut.bytes_available > cut.next_cursor


@pytest.mark.asyncio
async def test_reads_of_a_process_that_writes_without_pause_return_at_once(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A read stops once it has the output written: new output keeps coming."""
    # Prepare
    session_id = process_session
    command = "while :; do echo tick; sleep 0.02; done"
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start it")
    [process] = (await read_session(vibe_client, session_id)).state.background_processes
    loop = asyncio.get_running_loop()

    # Do
    started = loop.time()
    latest = await _process_output(
        vibe_client, session_id, process.process_id, from_end=True
    )
    following = await _process_output(
        vibe_client, session_id, process.process_id, cursor=latest.next_cursor
    )
    took = loop.time() - started

    # Assert
    assert took < 2
    assert following.next_cursor > latest.next_cursor


@pytest.mark.asyncio
async def test_stopping_a_process_the_session_does_not_have_is_not_found(
    vibe_client: AppServerClient, session_id: str, finished_turn: str
) -> None:
    # Do
    error = await refused(
        vibe_client.request(
            "session/backgroundProcess/stop",
            BackgroundProcessStopParams(session_id=session_id, process_id="missing"),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("call", ["list({})", "stop({processId: 'p-1'})"])
async def test_a_session_started_without_bash_refuses_process_reads_and_stops(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    call: str,
) -> None:
    """``--disabled-tools bash`` leaves no shell, so the local runtime denies
    the whole process family: auto-approve does not lift it.
    """
    # Prepare
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace), auto_approve=True, disabled_tools=["bash"]
                )
            ),
        )
    )
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "run_typescript",
                {"code": f"return await tools.process.{call};"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(vibe_client, started.state.session.id, "list my processes")

    # Assert
    assert "is disabled" in _last_tool_result(target_model)


@pytest.mark.asyncio
async def test_background_processes_turned_off_in_vibe_start_none(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> None:
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["enable_background_processes"] = False
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "start the dev server")
        read = await read_session(client, session_id)

    # Assert
    assert read.state.background_processes == []


@pytest.mark.asyncio
async def test_a_session_saved_before_background_processes_reopens_without_them(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sessions started before background processes have programmatic tool
    calling off. Their reopen binds the process tools, and the runtime keeps
    them out of the Session.
    """
    # Prepare
    current = _target_session_store._agent_config

    def before_processes(*args: Any, **kwargs: Any) -> Any:
        agent, provider = current(*args, **kwargs)
        builtins = type(agent.builtins)(
            skills=False, subagents=False, programmatic_tool_calling=False
        )
        return (
            agent.model_copy(
                update={
                    "builtins": builtins,
                    "subagent_policy": None,
                    "subagents": {},
                    "skills": [],
                    "skill_catalog_fingerprint": None,
                }
            ),
            provider,
        )

    monkeypatch.setattr(_target_session_store, "_agent_config", before_processes)
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first"),
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Done"),
        ]
    )
    session_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, session_id, "hi")
    await stop_session(vibe_client, session_id)
    monkeypatch.setattr(_target_session_store, "_agent_config", current)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "start the dev server")
        read = await read_session(client, session_id)
        await client.request(
            "session/delete", SessionDeleteParams(session_id=session_id)
        )

    # Assert
    sent = json.loads(target_model.calls[1].request.content)
    tools = [tool["function"]["name"] for tool in sent.get("tools", [])]
    assert "run_typescript" not in tools
    assert read.state.background_processes == []


@pytest.mark.asyncio
async def test_the_target_history_shows_which_message_started_and_steered_the_turn(
    vibe_client: AppServerClient,
    session_id: str,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
) -> None:
    """*Prepare*: A target-runtime Session whose Turn waits for an approval.
    *Do*: Steer the Turn through Vibe with a client entry ID, approve, and
        read the Session's history once the Turn finishes.
    *Assert*: The public history shows the message that started the Turn as
        ``turn_start``, the steer with its client ID as ``turn_steer``, and
        the model's answers as ``harness``; the model call after the steer
        names the steer's message.
    """
    # Prepare
    turn_id, callback_id = waiting_turn

    # Do
    await vibe_client.request(
        "turn/steer",
        TurnSteerParams(
            session_id=session_id,
            expected_turn_id=turn_id,
            message=[TextContentBlock(text="also this")],
            client_user_message_id="steer-1",
        ),
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    await until_idle(vibe_client, session_id)
    read = await read_session(vibe_client, session_id)

    # Assert
    history = read.state.history or []
    users = [
        (entry.id, entry.text, entry.source)
        for entry in history
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]
    assert users[0][1:] == ("write it", "turn_start")
    assert users[1:] == [("steer-1", "also this", "turn_steer")]
    assert {
        entry.source
        for entry in history
        if isinstance(entry, PublicMessageEntry) and entry.role == "assistant"
    } == {"harness"}
    assert _sent_message_ids(target_model)[-1] == "steer-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_steered_turn_links_each_entry_to_its_message_on_both_runtimes(
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session of each runtime whose Turn runs a command that waits
        for approval.
    *Do*: Read the waiting approval, steer the Turn, read it again, approve,
        then read the Session, list its Turns, and read it again from a new
        app server.
    *Assert*: Both runtimes link the same entries: the approval and the
        command answer the Turn's message, also once steered while the model
        has not taken the steer; the next answer and the Turn then answer the
        steer; user messages answer none. Reopened, the Session shows the
        same links.
    """
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        incoming = client.incoming()
        try:
            turn_id = await _start_turn(client, session_id, "write it")
            request = await _next_message(incoming, ServerRequest, "callback/call")
            callback_id = CallbackCallParams.model_validate(
                request.params
            ).callback.callback_id
            await client.respond(
                request.id, CallbackCallResponse(callback_id=callback_id)
            )

            # Do
            waiting = await read_session(client, session_id)
            await client.request(
                "turn/steer",
                TurnSteerParams(
                    session_id=session_id,
                    expected_turn_id=turn_id,
                    message=[TextContentBlock(text="also this")],
                    client_user_message_id="steer-1",
                ),
            )
            steered = await read_session(client, session_id)
            await client.request(
                "callback/result", _approval(session_id, callback_id, "approve")
            )
            await until_idle(client, session_id)
        finally:
            await incoming.aclose()
        read = await read_session(client, session_id)
        listed = SessionTurnsListResponse.model_validate(
            await client.request(
                "session/turns/list", SessionTurnsListParams(session_id=session_id)
            )
        )
        await stop_session(client, session_id)
    async with _another_client(process_services) as reopened:
        await _resume(reopened, session_id)
        reread = await read_session(reopened, session_id)

    # Assert
    history = read.state.history or []
    start = next(
        entry.id
        for entry in history
        if isinstance(entry, PublicMessageEntry) and entry.source == "turn_start"
    )
    open_callback = next(
        entry
        for entry in waiting.state.history or []
        if isinstance(entry, PublicCallbackEntry)
    )
    assert open_callback.input_entry_id == start
    # The model has not taken the steer yet: the approval and the Turn still
    # answer the Turn's message.
    assert [
        entry.input_entry_id
        for entry in steered.state.history or []
        if isinstance(entry, PublicCallbackEntry)
    ] == [start]
    assert [turn.input_entry_id for turn in steered.state.turns or []] == [start]
    expected = [
        ("message", None),
        ("effect", start),
        ("message", None),
        ("message", "steer-1"),
    ]
    assert [(entry.type, entry.input_entry_id) for entry in history] == expected
    assert [
        (entry.type, entry.input_entry_id) for entry in reread.state.history or []
    ] == expected
    assert [turn.input_entry_id for turn in read.state.turns or []] == ["steer-1"]
    assert [turn.input_entry_id for turn in listed.items] == ["steer-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_retried_turn_answers_no_message_on_both_runtimes(
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session of each runtime whose Turn was cancelled at an
        approval.
    *Do*: Retry it, then read the Session and list its Turns.
    *Assert*: Both runtimes link the same entries: the retry, which Vibe's
        hidden prompt starts, and its answer name no message; a target read
        does not name the hidden prompt.
    """
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, "echo ran > note.txt"),
            backend_contract_mistral_response("recovered"),
        ]
    )
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        incoming = client.incoming()
        try:
            interrupted = await _start_turn(client, session_id, "write it")
            request = await _next_message(incoming, ServerRequest, "callback/call")
            callback_id = CallbackCallParams.model_validate(
                request.params
            ).callback.callback_id
            await client.respond(
                request.id, CallbackCallResponse(callback_id=callback_id)
            )
            await client.request(
                "callback/result", _approval(session_id, callback_id, "cancel_turn")
            )
            await until_idle(client, session_id)

            # Do
            retried = TurnRetryResponse.model_validate(
                await client.request(
                    "turn/retry",
                    TurnRetryParams(
                        session_id=session_id, expected_turn_id=interrupted
                    ),
                )
            )
            await until_idle(client, session_id)
        finally:
            await incoming.aclose()
        async with asyncio.timeout(10):
            while True:
                read = await read_session(client, session_id)
                if (
                    "recovered" in _texts(read)
                    and read.state.session.status.type == "idle"
                ):
                    break
                await asyncio.sleep(0.05)
        listed = SessionTurnsListResponse.model_validate(
            await client.request(
                "session/turns/list", SessionTurnsListParams(session_id=session_id)
            )
        )
        await stop_session(client, session_id)

    # Assert
    retry_id = retried.turn.id
    assert [
        (entry.type, entry.input_entry_id)
        for entry in read.state.history or []
        if entry.turn_id == retry_id
    ] == [("message", None)]
    assert [turn.input_entry_id for turn in listed.items if turn.id == retry_id] == [
        None
    ]
    if runtime == "target":
        # A local Session's read falls back to the Turn's first public entry,
        # its answer, as the runtime records no prompt for it.
        assert [
            turn.input_entry_id
            for turn in read.state.turns or []
            if turn.id == retry_id
        ] == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_turn_steered_while_the_model_writes_links_each_answer_to_its_message(
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session of each runtime whose model is writing its answer.
    *Do*: Steer the Turn, then let the model finish.
    *Assert*: On both runtimes the answer being written when the steer came
        answers the Turn's message, the next answer and the Turn answer the
        steer.
    """
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    writing, release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "Working on it.", started=writing, release=release
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        turn_id = await _start_turn(client, session_id, "start")
        await asyncio.wait_for(writing.wait(), timeout=10)

        # Do
        await client.request(
            "turn/steer",
            TurnSteerParams(
                session_id=session_id,
                expected_turn_id=turn_id,
                message=[TextContentBlock(text="also this")],
                client_user_message_id="steer-1",
            ),
        )
        release.set()
        await until_idle(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    messages = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry)
    ]
    start = next(entry.id for entry in messages if entry.text == "start")
    assert {entry.text: entry.input_entry_id for entry in messages} == {
        "start": None,
        "Working on it.": start,
        "also this": None,
        "Done": "steer-1",
    }
    assert [turn.input_entry_id for turn in read.state.turns or []] == ["steer-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_queued_prompts_turn_steered_answers_the_steer_on_both_runtimes(
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session of each runtime with a prompt queued behind a
        running Turn, whose model answer is then held.
    *Do*: Steer the queued prompt's Turn, then let the model finish.
    *Assert*: On both runtimes the Turn keeps its queued prompt and answers the
        steer; its first answer answers the queued prompt, the next the steer.
    """
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    first_writing, first_release = asyncio.Event(), asyncio.Event()
    queued_writing, queued_release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "First.", started=first_writing, release=first_release
            ),
            backend_contract_gated_mistral_response(
                "Queued answer.", started=queued_writing, release=queued_release
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _start_turn(client, session_id, "first")
        await asyncio.wait_for(first_writing.wait(), timeout=10)
        await _enqueue(client, session_id, "queued one", entry_id="queued-1")
        first_release.set()
        await asyncio.wait_for(queued_writing.wait(), timeout=10)
        running = await read_session(client, session_id)
        [turn] = running.state.turns or []

        # Do
        await client.request(
            "turn/steer",
            TurnSteerParams(
                session_id=session_id,
                expected_turn_id=turn.id,
                message=[TextContentBlock(text="also this")],
                client_user_message_id="steer-1",
            ),
        )
        queued_release.set()
        await until_idle(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    answers = {
        entry.text: entry.input_entry_id
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.turn_id == turn.id
    }
    assert answers == {
        "queued one": None,
        "Queued answer.": "queued-1",
        "also this": None,
        "Done": "steer-1",
    }
    [ended] = read.state.turns or []
    assert ended.queue_item_id is not None
    assert ended.input_entry_id == "steer-1"


async def _streamed_effect(incoming: AsyncIterator[object]) -> dict[str, Any]:
    """The first effect to complete, rebuilt from the stream as `--output streaming` does."""
    pending: dict[str, Any] = {}
    while True:
        message = await anext(incoming)
        if not isinstance(message, Notification):
            continue
        if message.method == "history/entryAdded":
            entry = message.params["entry"]
        elif message.method == "history/entryUpdated":
            update = HistoryEntryUpdatedParams.model_validate(message.params)
            if update.entry_id not in pending:
                continue
            entry = apply_json_patch(pending[update.entry_id], update.patch)
        else:
            continue
        assert isinstance(entry, dict)
        if entry["type"] == "effect" and entry["generationStatus"] == "completed":
            return entry
        pending[str(entry["id"])] = entry


@pytest.mark.parametrize(("exit_code", "success"), [(0, True), (3, False)])
@pytest.mark.asyncio
async def test_a_commands_output_reaches_the_history_list_and_the_stream(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    exit_code: int,
    success: bool,
) -> None:
    """Headless `--output json` prints the history list; `--output streaming`,
    the streamed entries. Both carry the command's output, as on the local
    runtime, even when the command fails: a call that completed, which its
    display marks unsuccessful.
    """
    # Prepare
    session_id = await _start_auto_approved(vibe_client, workspace)
    command = f"echo out; echo err >&2; exit {exit_code}"
    target_model.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command),
            backend_contract_mistral_response("Done"),
        ]
    )
    incoming = vibe_client.incoming()
    streaming = asyncio.create_task(_streamed_effect(incoming))

    # Do
    try:
        await _run_turn(vibe_client, session_id, "run it")
        streamed = await asyncio.wait_for(streaming, timeout=10)
    finally:
        streaming.cancel()
        await incoming.aclose()
    listed = await vibe_client.request(
        "session/history/list", SessionHistoryListParams(session_id=session_id)
    )

    # Assert
    assert isinstance(listed, dict)
    [effect] = [entry for entry in listed["items"] if entry["type"] == "effect"]
    for state in (effect["state"], streamed["state"]):
        assert (state["status"], state["outputText"]) == ("completed", "out\nerr\n")
        assert state["display"]["success"] is success
        assert state["output"]["stderr"] == "err\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.start_turn(object(), content_meta={"k": "v"}),
        lambda s: s.start_scheduled_turn(object(), "loop", content_meta={"k": "v"}),
        lambda s: s.steer_turn(object(), content_meta={"k": "v"}),
    ],
)
async def test_input_with_content_meta_is_refused_as_unsupported_on_a_target_session(
    call: Callable[[Any], Any], tmp_path: Path
) -> None:
    session = TargetRuntimeSession(
        cast(Any, object()),
        cwd=str(tmp_path),
        ephemeral=False,
        started_by_session_id=None,
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=cast(Any, object()),
        provider=None,
        pins=cast(Any, None),
        observations=cast(Any, object()),
        mcp=cast(Any, None),
        connectors=cast(Any, None),
    )

    with pytest.raises(SessionBackendError) as raised:
        await call(session)

    assert raised.value.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}


def _spawn_call(
    build: Callable[..., httpx.Response],
    *,
    name: str = "helper",
    message: str = "child task",
    extra: str = 'instructions:"You help."',
) -> httpx.Response:
    """A model answer whose program spawns a subagent and returns its handle."""
    return _tool_call(
        build,
        "run_typescript",
        {
            "code": "return await tools.agents.spawn("
            f"{{{extra},name:{json.dumps(name)},message:{json.dumps(message)}}});"
        },
    )


def _is_child_call(request: httpx.Request, message: str = "child task") -> bool:
    messages = json.loads(request.content)["messages"]
    return any(
        item.get("role") == "user" and message in str(item.get("content"))
        for item in messages
    )


def _user_texts(request: httpx.Request) -> list[str]:
    return [
        "".join(str(part.get("text", "")) for part in content)
        if isinstance(content := item["content"], list)
        else str(content)
        for item in json.loads(request.content)["messages"]
        if item.get("role") == "user"
    ]


def _root_calls(model: respx.Route) -> list[str]:
    return [
        call.request.content.decode()
        for call in model.calls
        if not _is_child_call(call.request)
    ]


def _has_tool_result(request: httpx.Request) -> bool:
    messages = json.loads(request.content)["messages"]
    return any(item.get("role") == "tool" for item in messages)


@pytest.mark.asyncio
async def test_a_plain_subagent_runs_and_the_client_follows_it(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    child_started, child_release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=child_release
            )
        if any("meanwhile" in text for text in _user_texts(request)):
            return backend_contract_mistral_response("root again")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    # The root is idle while its subagent runs a Turn: it takes context, then
    # another Turn.
    await vibe_client.request(
        "session/context/inject",
        ContextInjectParams(
            session_id=session_id, input=[TextContentBlock(text="the build is red")]
        ),
    )
    await _run_turn(vibe_client, session_id, "meanwhile")
    root_while_child_runs = await read_session(vibe_client, session_id)
    child_release.set()
    waited = await vibe_client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )
    statuses: list[str] = []
    async with asyncio.timeout(5):
        while "idle" not in statuses:
            message = await anext(incoming)
            if getattr(message, "method", None) == "session/childSessionUpdated":
                params = cast(Any, message).params
                statuses.append(params["childSession"]["status"]["type"])
    await incoming.aclose()

    # Assert
    assert _texts(root_while_child_runs)[-1] == "root again"
    assert "the build is red" in _root_calls(target_model)[-1]
    assert root_while_child_runs.state.session.status.type != "running"
    assert waited == {"settled": True, "running": []}
    assert statuses[0] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_subagents_result_answers_no_message_on_both_runtimes(
    runtime: str,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A Session of each runtime whose Turn delegates to a subagent
        that finishes once that Turn ended.
    *Do*: Let the subagent finish, then read the Session and list its Turns.
    *Assert*: Both runtimes link the same entries: the spawn and the answer
        name the Turn's message, the user message names none, and the result,
        which the idle root records outside any Turn, names none either.
    """
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    child_started, child_release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=child_release
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    async with _another_client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id

        # Do
        turn_id = await _run_turn(client, session_id, "delegate")
        await asyncio.wait_for(child_started.wait(), timeout=10)
        child_release.set()
        async with asyncio.timeout(10):
            while True:
                read = await read_session(client, session_id)
                if any(
                    entry.type == "agent_result" for entry in read.state.history or []
                ):
                    break
                await asyncio.sleep(0.05)
        listed = SessionTurnsListResponse.model_validate(
            await client.request(
                "session/turns/list", SessionTurnsListParams(session_id=session_id)
            )
        )
        await stop_session(client, session_id)

    # Assert
    history = read.state.history or []
    start = history[0].id
    assert [
        (entry.type, entry.turn_id == turn_id, entry.input_entry_id)
        for entry in history
    ] == [
        ("message", True, None),
        ("effect", True, start),
        ("message", True, start),
        ("agent_result", False, None),
    ]
    assert [(turn.id, turn.input_entry_id) for turn in read.state.turns or []] == [
        (turn_id, start)
    ]
    assert [(turn.id, turn.input_entry_id) for turn in listed.items] == [
        (turn_id, start)
    ]


@pytest.mark.asyncio
async def test_a_subagents_turn_is_tree_work_not_the_roots_turn(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root's Turn state comes from the root alone, and a subagent's Turn
    keeps the tree from being released while the root waits.
    """
    # Prepare
    opened = _record_opened_sessions(monkeypatch)
    child_started, child_release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=child_release
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    session_id = started.state.session.id
    [session] = opened

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    async with asyncio.timeout(5):
        while not session.has_subagent_turn_work:
            await asyncio.sleep(0.02)
    # A wait that times out reads the running subagent.
    timed_out = await vibe_client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 50}
    )
    while_child_runs = (session.active_turn_id, session.has_turn_work)
    child_release.set()
    await vibe_client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )
    async with asyncio.timeout(5):
        while session.has_subagent_turn_work:
            await asyncio.sleep(0.02)

    # Assert
    assert timed_out["settled"] is False
    assert while_child_runs == (None, False)
    assert session.active_turn_id is None


async def _settled(client: AppServerClient, session_id: str) -> None:
    waited = await client.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )
    assert waited == {"settled": True, "running": []}


@pytest.mark.asyncio
async def test_a_subagent_runs_under_its_roots_turn_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """``--max-turns 1`` stops the subagent's Turn on its second call too."""

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    child_calls = [call for call in target_model.calls if _is_child_call(call.request)]
    assert len(child_calls) == 1


@pytest.mark.asyncio
async def test_a_subagent_calls_the_model_with_its_roots_credential(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A key only Vibe reads, as one from the keyring, reaches the subagent's
    calls too: the target runtime never reads it from the environment.
    """
    # Prepare
    monkeypatch.delenv("MISTRAL_API_KEY")
    monkeypatch.setattr(
        keyring_reads,
        "get_api_key_from_keyring",
        lambda env_key, **_: "keyring-key" if env_key == "MISTRAL_API_KEY" else None,
    )

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    [child_call] = [call for call in target_model.calls if _is_child_call(call.request)]
    assert child_call.request.headers["authorization"] == "Bearer keyring-key"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider")
async def test_a_subagent_spawned_before_its_root_moves_provider_keeps_its_key(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """It still calls the endpoint it was spawned on, so it keeps that
    provider's key, not the one its root moved to.
    """
    # Prepare
    build = backend_contract_mistral_response

    def answer(request: httpx.Request) -> httpx.Response:
        last = json.loads(request.content)["messages"][-1]
        if _is_child_call(request):
            return build("child again" if "follow up" in str(last) else "child done")
        if last.get("role") == "tool":
            return build("done")
        if "ask again" in str(last.get("content")):
            return _tool_call(
                build,
                "run_typescript",
                {
                    "code": "return await tools.agents.send_message("
                    "{agent_path:'helper',message:'follow up'});"
                },
            )
        return _spawn_call(build)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    [spawned] = [call for call in target_model.calls if _is_child_call(call.request)]
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)

    # Do
    await _run_turn(vibe_client, session_id, "ask again")
    await _settled(vibe_client, session_id)

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    child_calls = [
        call.request
        for call in target_model.calls
        if _is_child_call(call.request) and "follow up" in call.request.content.decode()
    ]
    assert child_calls
    assert {request.headers["authorization"] for request in child_calls} == {
        spawned.request.headers["authorization"]
    }
    assert spawned.request.headers["authorization"] != "Bearer other-key"
    root_calls = [
        call.request
        for call in target_model.calls
        if not _is_child_call(call.request)
        and any(
            message.get("role") == "user" and "ask again" in str(message.get("content"))
            for message in json.loads(call.request.content)["messages"]
        )
    ]
    assert {request.headers["authorization"] for request in root_calls} == {
        "Bearer other-key"
    }


@pytest.fixture
def quick_idle_unload(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sessions leave the target's memory 0.1 s after they go idle, and load
    again at their next command.
    """
    reads = _target_tail_reads.TAIL_READS
    assert reads is not None
    policy = dataclasses.replace(reads.residency_policy, idle_timeout_seconds=0.1)
    monkeypatch.setattr(
        _target_tail_reads,
        "TAIL_READS",
        dataclasses.replace(reads, residency_policy=policy),
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider", "quick_idle_unload")
async def test_a_session_loaded_again_after_idle_moves_provider_with_its_key(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A root loaded again is no subagent: it runs on the credential it moves
    to, not the one it was loaded with.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    await _run_turn(vibe_client, session_id, "hi")
    await asyncio.sleep(1)

    # Do
    picked = await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "again")

    # Assert
    assert picked.status == RuntimeMutationStatus.APPLIED
    assert _sent_model(target_model) == "other-model"
    headers = target_model.calls.last.request.headers
    assert headers["authorization"] == "Bearer other-key"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_other_provider", "quick_idle_unload")
async def test_a_subagent_loaded_again_after_its_root_moved_keeps_its_key(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Loaded again after its root moved to another provider in the same
    folder, it still calls the endpoint it was spawned on, with that key.
    """
    # Prepare
    build = backend_contract_mistral_response

    def answer(request: httpx.Request) -> httpx.Response:
        last = json.loads(request.content)["messages"][-1]
        if _is_child_call(request):
            return build("child again" if "follow up" in str(last) else "child done")
        if last.get("role") == "tool":
            return build("done")
        if "ask again" in str(last.get("content")):
            return _tool_call(
                build,
                "run_typescript",
                {
                    "code": "return await tools.agents.send_message("
                    "{agent_path:'helper',message:'follow up'});"
                },
            )
        return _spawn_call(build)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    [spawned] = [call for call in target_model.calls if _is_child_call(call.request)]
    await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await asyncio.sleep(1)

    # Do
    await _run_turn(vibe_client, session_id, "ask again")
    await _settled(vibe_client, session_id)

    # Assert
    child_calls = [
        call.request
        for call in target_model.calls
        if _is_child_call(call.request) and "follow up" in call.request.content.decode()
    ]
    assert child_calls
    assert {request.headers["authorization"] for request in child_calls} == {
        spawned.request.headers["authorization"]
    }
    assert spawned.request.headers["authorization"] != "Bearer other-key"


def _offers_subagents(request: httpx.Request) -> bool:
    return "agents.list_configs" in request.content.decode()


@pytest.mark.asyncio
async def test_a_session_saved_before_subagents_reopens_without_them(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runtime keeps the Agent a Session started with: one saved with
    subagents off keeps them off, and a new one has them.
    """
    # Prepare
    current = _target_session_store._agent_config

    def before_subagents(*args: Any, **kwargs: Any) -> Any:
        agent, provider = current(*args, **kwargs)
        builtins = agent.builtins.model_copy(update={"subagents": False})
        return (
            agent.model_copy(
                update={"builtins": builtins, "subagent_policy": None, "subagents": {}}
            ),
            provider,
        )

    monkeypatch.setattr(_target_session_store, "_agent_config", before_subagents)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    saved_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, saved_id, "hi")
    await stop_session(vibe_client, saved_id)
    monkeypatch.setattr(_target_session_store, "_agent_config", current)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, saved_id)
        await _run_turn(client, saved_id, "again")
        reopened = target_model.calls.last.request
        new_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, new_id, "hi")
        new = target_model.calls.last.request

    # Assert
    assert not _offers_subagents(reopened)
    assert _offers_subagents(new)


@pytest.mark.parametrize(("choice", "ran"), [("approve", True), ("deny", False)])
@pytest.mark.asyncio
async def test_a_subagents_approval_prompts_the_client_and_its_answer_applies(
    vibe_client: AppServerClient,
    process_services: ProcessServices,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    choice: str,
    ran: bool,
) -> None:
    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > child.txt")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback = CallbackCallParams.model_validate(request.params).callback
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        await vibe_client.request(
            "callback/result",
            _approval(callback.session_id, callback.callback_id, choice),
        )
        await _settled(vibe_client, session_id)
    finally:
        await incoming.aclose()

    # Assert
    assert callback.session_id != session_id
    assert (workspace / "child.txt").exists() is ran

    # Subagent approval decision persists across reopen.
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened = (await read_session(client, callback.session_id)).state.history or []
    [child_effect] = [
        entry for entry in reopened if isinstance(entry, PublicEffectEntry)
    ]
    assert isinstance(
        child_effect.state, CompletedEffectState if ran else FailedEffectState
    )
    assert child_effect.state.decision == ("execute" if ran else "skip")
    assert child_effect.state.approval_type == "ask"
    assert child_effect.state.approval_source == "user"


@pytest.mark.asyncio
async def test_interrupting_the_subagents_stops_a_running_one(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As ``vibe -p`` stops them when its run stops."""
    # Prepare
    child_started, never = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=never
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)

    # Do
    interrupted = await vibe_client.request(
        "session/subagents/interrupt", {"sessionId": session_id, "reason": "stop"}
    )
    await _settled(vibe_client, session_id)
    read = await vibe_client.request(
        "session/subagents/read", {"sessionId": session_id}
    )

    # Assert
    [result] = interrupted["results"]
    assert result["name"] == "helper"
    assert result["outcome"] == "interrupted"
    assert [run["status"] for run in read["subagents"]] == ["interrupted"]


@pytest.mark.asyncio
async def test_a_reopened_tree_brings_its_subagents_back_and_its_delete_removes_them(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """A subagent's saved files are not a Session of the listing."""

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    [child] = (await read_session(vibe_client, session_id)).state.child_sessions
    sessions = tmp_path / "sessions" / "unified"
    assert (sessions / child.id / "target" / "session.json").is_file()
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        listed = await client.request("session/list", {})
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)
        await client.request(
            "session/delete", SessionDeleteParams(session_id=session_id)
        )

    # Assert
    assert child.id not in [item["id"] for item in listed["items"]]
    assert [(item.id, item.name) for item in reopened.state.child_sessions] == [
        (child.id, "helper")
    ]
    assert not (sessions / child.id).exists()


@pytest.mark.parametrize(
    "late", ["slow list", "failed list", "failed read", "failed adoption"]
)
@pytest.mark.asyncio
async def test_a_subagents_approval_reaches_the_client_when_it_is_followed_late(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    late: str,
) -> None:
    """The subagent asks before the app server follows it: its read, not its
    stream, holds the approval. A failed list, read or adoption is tried again
    at the next batch.
    """
    # Prepare
    listed, added = SessionApiStreams.unfollowed_children, SessionApiStreams.add_child
    adopted = SessionApiPath._adopt_child
    calls: list[None] = []
    reads: list[None] = []
    adoptions: list[None] = []

    async def late_list(streams: SessionApiStreams) -> list[str]:
        calls.append(None)
        if late == "failed list" and len(calls) == 1:
            raise RuntimeError("list failed")
        await asyncio.sleep(1.0 if late == "slow list" else 0)
        return await listed(streams)

    async def late_read(streams: SessionApiStreams, child_id: str, *args: Any) -> Any:
        reads.append(None)
        if late == "failed read" and len(reads) == 1:
            raise RuntimeError("read failed")
        return await added(streams, child_id, *args)

    async def late_adoption(path: SessionApiPath, child_id: str, *args: Any) -> None:
        adoptions.append(None)
        if late == "failed adoption" and len(adoptions) == 1:
            raise RuntimeError("adoption failed")
        await adopted(path, child_id, *args)

    monkeypatch.setattr(SessionApiStreams, "unfollowed_children", late_list)
    monkeypatch.setattr(SessionApiStreams, "add_child", late_read)
    monkeypatch.setattr(SessionApiPath, "_adopt_child", late_adoption)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > child.txt")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback = CallbackCallParams.model_validate(request.params).callback
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        await vibe_client.request(
            "callback/result",
            _approval(callback.session_id, callback.callback_id, "approve"),
        )
        await _settled(vibe_client, session_id)
    finally:
        await incoming.aclose()

    # Assert
    assert callback.session_id != session_id
    assert (workspace / "child.txt").exists()


@pytest.mark.asyncio
async def test_a_subagent_is_followed_while_its_root_waits_for_it_without_events(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The root's model waits for the subagent it just started, so the root
    sends no event while the subagent asks for an approval. Listing the
    subagents fails until then: the app server lists them again on its own.
    """
    # Prepare
    listed = SessionApiStreams.unfollowed_children
    waiting: list[float] = []

    async def failing_list(streams: SessionApiStreams) -> list[str]:
        loop = asyncio.get_running_loop()
        if not waiting or loop.time() < waiting[0] + 0.5:
            raise RuntimeError("list failed")
        return await listed(streams)

    monkeypatch.setattr(SessionApiStreams, "unfollowed_children", failing_list)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > child.txt")
        messages = json.loads(request.content)["messages"]
        results = sum(item.get("role") == "tool" for item in messages)
        if results == 0:
            return _spawn_call(backend_contract_mistral_response)
        if results == 1:
            waiting.append(asyncio.get_running_loop().time())
            return _tool_call(
                backend_contract_mistral_response, "wait", {"timeout_ms": 30_000}
            )
        return backend_contract_mistral_response("delegated")

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()

    # Do
    try:
        await _start_turn(vibe_client, session_id, "delegate")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback = CallbackCallParams.model_validate(request.params).callback
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        await vibe_client.request(
            "callback/result",
            _approval(callback.session_id, callback.callback_id, "approve"),
        )
        await until_idle(vibe_client, session_id)
        await _settled(vibe_client, session_id)
    finally:
        await incoming.aclose()

    # Assert
    assert callback.session_id != session_id
    assert (workspace / "child.txt").exists()
    state = await read_session(vibe_client, session_id)
    assert _texts(state)[-1] == "delegated"
    # Clients and the prompt queue know the wait by the local runtime's name.
    assert [
        entry.detail.tool_name
        for entry in state.state.history or []
        if isinstance(entry, PublicEffectEntry)
        and isinstance(entry.detail, GenericEffectDetail)
        and entry.detail.tool_name in {"wait", "self.wait"}
    ] == ["self.wait"]


def _program_call(build: Callable[..., httpx.Response], code: str) -> httpx.Response:
    return _tool_call(build, "run_typescript", {"code": code})


def _spawn_code(name: str) -> str:
    return (
        f'await tools.agents.spawn({{instructions:"You help.",name:"{name}",'
        'message:"child task"});'
    )


@pytest.mark.parametrize(
    ("program", "followed", "lists"),
    [
        pytest.param(
            _spawn_code("h1") + _spawn_code("h2") + 'return "ok";',
            2,
            2,
            id="two spawns",
        ),
        pytest.param(
            _spawn_code("h1")
            + "try {"
            + _spawn_code("h1")
            + '} catch (error) {} return "ok";',
            1,
            1,
            id="a failed spawn",
        ),
    ],
)
@pytest.mark.asyncio
async def test_each_spawn_of_a_program_is_followed_once_and_a_failed_one_lists_nothing(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    program: str,
    followed: int,
    lists: int,
) -> None:
    """Each successful spawn result lists the subagents; a spawn whose result
    is an error (the name is taken) lists nothing.
    """
    # Prepare
    listed, added = SessionApiStreams.unfollowed_children, SessionApiStreams.add_child
    list_calls: list[None] = []
    reads: list[str] = []

    async def counted_list(streams: SessionApiStreams) -> list[str]:
        list_calls.append(None)
        return await listed(streams)

    async def counted_read(
        streams: SessionApiStreams, child_id: str, *args: Any
    ) -> Any:
        read = await added(streams, child_id, *args)
        if read is not None:
            reads.append(child_id)
        return read

    monkeypatch.setattr(SessionApiStreams, "unfollowed_children", counted_list)
    monkeypatch.setattr(SessionApiStreams, "add_child", counted_read)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _program_call(backend_contract_mistral_response, program)

    target_model.mock(side_effect=answer)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    children = (await read_session(vibe_client, session_id)).state.child_sessions

    # Assert
    assert len(children) == followed
    assert sorted(reads) == sorted(child.id for child in children)
    assert len(list_calls) == lists


async def _leave_a_subagent_turn_running(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    build_gated: Callable[..., httpx.Response],
) -> None:
    """Stop the Session while its subagent runs a Turn and its root is idle."""
    child_started, child_release = asyncio.Event(), asyncio.Event()
    child_calls: list[None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            child_calls.append(None)
            if len(child_calls) == 1:
                return build_gated(
                    "child held", started=child_started, release=child_release
                )
            return build("child carried on")
        if _has_tool_result(request):
            return build("delegated")
        return _spawn_call(build)

    target_model.mock(side_effect=answer)
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        await asyncio.wait_for(child_started.wait(), timeout=10)
        assert (
            await read_session(vibe_client, session_id)
        ).state.session.status.type != "running"
        await stop_session(vibe_client, session_id)
    finally:
        child_release.set()


def _child_calls(model: respx.Route) -> int:
    return sum(1 for call in model.calls if _is_child_call(call.request))


@pytest.mark.asyncio
async def test_a_resume_that_interrupts_the_left_turn_ends_a_subagents_turn(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subagent's Turn a stopped process left, under an idle root, ends as
    interrupted instead of calling the model again.
    """
    # Prepare
    await _leave_a_subagent_turn_running(
        vibe_client,
        session_id,
        target_model,
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
    )
    calls = _child_calls(target_model)
    opened = _record_opened_sessions(monkeypatch)
    resume = SessionResumeParams(session_id=session_id, interrupt_left_turn=True)

    # Do
    async with _another_client(process_services) as client:
        await client.request("session/resume", resume)
        await _settled(client, session_id)
        [child] = (await read_session(client, session_id)).state.child_sessions
        [session] = opened
        # The app server does not read a target subagent yet: the runtime does.
        child_read = await session._transport._attachment.request(
            "app_server/session/read",
            target_procedures.SessionReadParams(
                session_id=child.id, turns=PageRequest(limit=1)
            ),
            target_procedures.SessionReadResponse,
        )

    # Assert
    child_turns = child_read.state.turns.items if child_read.state.turns else []
    assert [
        (turn.status, getattr(turn.termination, "reason", None)) for turn in child_turns
    ] == [("terminated", _target_session_store._LEFT_TURN_INTERRUPTED)]
    assert _child_calls(target_model) == calls
    assert [session.ended_left_turn for session in opened] == [True]


@pytest.mark.asyncio
async def test_a_closed_session_whose_subagent_left_a_turn_running_is_not_moved(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """As a Turn the root left refuses it: the reopen would carry the
    subagent's Turn on in a process no client follows.
    """
    # Prepare
    await _leave_a_subagent_turn_running(
        vibe_client,
        session_id,
        target_model,
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
    )
    calls = _child_calls(target_model)

    # Do
    async with _another_client(process_services) as client:
        error = await refused(_relocate(client, session_id, other_folder))
        await asyncio.sleep(0.5)

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert _child_calls(target_model) == calls
    assert _meta(session_folder)["environment"]["working_directory"] == str(workspace)


_REVIEWER = """\
agent_type = "subagent"
description = "Reviews code and reports findings"
instructions = "You review code for the declared reviewer."
active_model = "alternate"
{rules}
"""


def _declare_reviewer(config_dir: Path, rules: str = "") -> None:
    """The user's agent type ``reviewer``, on the ``alternate`` model."""
    agents = config_dir / "agents"
    agents.mkdir(exist_ok=True)
    (agents / "reviewer.toml").write_text(
        _REVIEWER.format(rules=rules), encoding="utf-8"
    )


def _system_text(request: httpx.Request) -> str:
    return " ".join(
        str(item.get("content"))
        for item in json.loads(request.content)["messages"]
        if item.get("role") == "system"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_declared_subagent_runs_on_its_profiles_model_and_instructions(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    _declare_reviewer(config_dir)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("reviewed")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(
            backend_contract_mistral_response, extra='config_name:"reviewer"'
        )

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    [child_call] = [
        call.request for call in target_model.calls if _is_child_call(call.request)
    ]
    [root_call, *_] = [
        call.request for call in target_model.calls if not _is_child_call(call.request)
    ]
    assert json.loads(child_call.content)["model"] == "alternate-model"
    assert "You review code for the declared reviewer." in _system_text(child_call)
    assert json.loads(root_call.content)["model"] == "mistral-vibe-cli-latest"


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "mcp_server")
async def test_a_declared_subagent_does_not_inherit_root_mcp_tools(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    _declare_reviewer(config_dir)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("reviewed")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(
            backend_contract_mistral_response, extra='config_name:"reviewer"'
        )

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)

    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    [child_call] = [
        call.request for call in target_model.calls if _is_child_call(call.request)
    ]
    child_tools = [
        t["function"]["name"] for t in json.loads(child_call.content).get("tools", [])
    ]
    assert not any("echo" in name for name in child_tools)


@pytest.mark.parametrize(
    ("rules", "offered"),
    [("", True), ('disabled_skills = ["code-review"]', False)],
    ids=["inherited", "disabled"],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_declared_subagent_is_offered_the_skills_its_profile_keeps(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    rules: str,
    offered: bool,
) -> None:
    """As a local declared child, it gets the root's skills less those its
    ``disabled_skills`` name.
    """
    # Prepare
    _write_user_skill(config_dir)
    _declare_reviewer(config_dir, rules)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("reviewed")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(
            backend_contract_mistral_response, extra='config_name:"reviewer"'
        )

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    [child_call] = [
        call.request for call in target_model.calls if _is_child_call(call.request)
    ]
    [root_call, *_] = [
        call.request for call in target_model.calls if not _is_child_call(call.request)
    ]
    assert "Review a diff for defects." in root_call.content.decode()
    assert ("Review a diff for defects." in child_call.content.decode()) is offered


def _write_user_skill(
    config_dir: Path,
    name: str = "code-review",
    description: str = "Review a diff for defects.",
) -> None:
    skill = config_dir / "skills" / name / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    skill.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\nRead the diff twice.\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_declared_subagent_gets_skills_added_after_session_start(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A skill written after the Session started reaches its subagents after reload."""
    # Prepare
    _write_user_skill(config_dir)
    _declare_reviewer(config_dir, 'disabled_skills = ["other"]')

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("reviewed")
        if not any("delegate" in text for text in _user_texts(request)):
            return backend_contract_mistral_response("Hello")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(
            backend_contract_mistral_response, extra='config_name:"reviewer"'
        )

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, session_id, "first")
    _write_user_skill(config_dir, "late-skill", "Written after the Session started.")
    await vibe_client.request(
        "config/reload", ConfigReloadParams(session_id=session_id)
    )

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    [child_call] = [
        call.request for call in target_model.calls if _is_child_call(call.request)
    ]
    sent = child_call.content.decode()
    assert "Review a diff for defects." in sent
    assert "Written after the Session started." in sent


@pytest.mark.parametrize("declared_in", ["the new folder", "the old folder only"])
@pytest.mark.asyncio
async def test_a_moved_session_offers_the_agent_types_of_its_new_folder(
    vibe_client: AppServerClient,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    declared_in: str,
) -> None:
    """After a move, the subagent of a type the new folder's agents folder
    declares runs under its rules there; a type only the old folder declared
    is no longer offered.
    """
    # Prepare
    folder = other_folder if declared_in == "the new folder" else workspace
    agents = folder / ".vibe" / "agents"
    agents.mkdir(parents=True)
    (agents / "reviewer.toml").write_text(
        'agent_type = "subagent"\n'
        'description = "Reviews code and reports findings"\n'
        'instructions = "You review code for the declared reviewer."\n'
        '[tools.bash]\npermission = "never"\n',
        encoding="utf-8",
    )
    trusted_folders_manager.trust_for_session(workspace)
    build = backend_contract_mistral_response

    def answer(request: httpx.Request) -> httpx.Response:
        results = _tool_results(request)
        if _is_child_call(request):
            if results:
                return build("child done")
            return _bash_call(build, "echo child > child.txt")
        if not any("delegate" in text for text in _user_texts(request)):
            return build("Hello")
        if not results:
            return _spawn_call(build, extra='config_name:"reviewer"')
        return build("done")

    target_model.mock(side_effect=answer)
    try:
        session_id = await _start_auto_approved(vibe_client, workspace)
        await _run_turn(vibe_client, session_id, "first")

        # Do
        await _relocate(vibe_client, session_id, other_folder)
        await _run_turn(vibe_client, session_id, "delegate")
        await _settled(vibe_client, session_id)
    finally:
        trusted_folders_manager.revoke_session_trust(workspace)

    # Assert
    assert not (other_folder / "child.txt").exists()
    if declared_in == "the new folder":
        [*_, last_child_call] = [
            call.request for call in target_model.calls if _is_child_call(call.request)
        ]
        assert "You review code for the declared reviewer." in _system_text(
            last_child_call
        )
        assert (
            "Tool 'file_system.bash' is not available to agent 'reviewer'"
            in _tool_results(last_child_call)[-1]
        )
    else:
        assert not any(_is_child_call(call.request) for call in target_model.calls)
        last = target_model.calls.last.request
        assert "No agent configuration named 'reviewer'" in _tool_results(last)[-1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_skill_added_or_turned_off_during_a_target_session_reaches_the_model(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A skill added or turned off mid-session appears and disappears on the next Turn."""
    # Prepare
    _declare_reviewer(config_dir, 'disabled_skills = ["other"]')
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    session_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, session_id, "first")
    first_sent = target_model.calls[-1].request.content.decode()

    # Do: add a skill and reload
    _write_user_skill(config_dir)
    await vibe_client.request(
        "config/reload", ConfigReloadParams(session_id=session_id)
    )
    second_ending = await _turn_ending(vibe_client, session_id, "second")
    second_sent = target_model.calls[-1].request.content.decode()

    # Do: turn the skill off
    await vibe_client.request(
        "skills/setEnabled",
        SkillsSetEnabledParams(
            session_id=session_id, name="code-review", enabled=False
        ),
    )
    third_ending = await _turn_ending(vibe_client, session_id, "third")
    third_sent = target_model.calls[-1].request.content.decode()

    # Assert
    assert second_ending == ("completed", None)
    assert third_ending == ("completed", None)
    assert "Review a diff for defects." not in first_sent
    assert "Review a diff for defects." in second_sent
    assert "Review a diff for defects." not in third_sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_resumed_target_session_picks_up_added_and_disabled_skills(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Resuming a target Session syncs skills added or disabled on disk."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    session_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, session_id, "first")
    first_sent = target_model.calls[-1].request.content.decode()

    # Do: add a skill and resume
    _write_user_skill(config_dir)
    await vibe_client.request(
        "session/resume", SessionResumeParams(session_id=session_id)
    )
    second_ending = await _turn_ending(vibe_client, session_id, "second")
    second_sent = target_model.calls[-1].request.content.decode()

    # Do: disable the skill in config.toml and resume
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["disabled_skills"] = ["code-review"]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    await vibe_client.request(
        "session/resume", SessionResumeParams(session_id=session_id)
    )
    third_ending = await _turn_ending(vibe_client, session_id, "third")
    third_sent = target_model.calls[-1].request.content.decode()

    # Assert
    assert second_ending == ("completed", None)
    assert third_ending == ("completed", None)
    assert "Review a diff for defects." not in first_sent
    assert "Review a diff for defects." in second_sent
    assert "Review a diff for defects." not in third_sent


def _write_user_plugin_skill(
    config_dir: Path, name: str, description: str, *, extra: str = ""
) -> None:
    plugin = config_dir / "plugins" / "acme"
    skill = plugin / "skills" / name / "SKILL.md"
    skill.parent.mkdir(parents=True, exist_ok=True)
    (plugin / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "acme",
            "version": "1.0.0",
            "description": "Acme plugin",
        }),
        encoding="utf-8",
    )
    skill.write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n\nGreet.\n",
        encoding="utf-8",
    )


def _write_claude_command_plugin(config_dir: Path) -> None:
    """A Claude-format plugin whose static command resolves to a skill at
    a ``SKILL.md`` the resolution writes, not at the command's file.
    """
    plugin = config_dir / "plugins" / "cmdplug"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / "commands").mkdir()
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "cmdplug", "version": "1.0.0", "description": "Commands"}),
        encoding="utf-8",
    )
    (plugin / "commands" / "explain.md").write_text(
        "---\ndescription: Explain the code the cmdplug way.\n---\n\nExplain it.\n",
        encoding="utf-8",
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_user_plugins_skills_reach_the_model_on_start_config_write_and_resume(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """As on a local Session, plugins' skills are in the model's skill catalog
    from the start, and a config write or a resume in another process keeps
    them; one its SKILL.md keeps from the model, or too large for the skill
    tool to load, is not offered.
    """
    # Prepare
    _write_user_plugin_skill(config_dir, "greet", "Greet the acme way.")
    _write_user_plugin_skill(
        config_dir,
        "hidden",
        "Only the user runs this.",
        extra="disable-model-invocation: true\n",
    )
    _write_user_plugin_skill(config_dir, "huge", "Too large to load.")
    huge = config_dir / "plugins" / "acme" / "skills" / "huge" / "SKILL.md"
    with huge.open("a", encoding="utf-8") as file:
        file.write("x" * (512 * 1024))
    _write_claude_command_plugin(config_dir)
    target_model.mock(return_value=backend_contract_mistral_response("Hello"))
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "first")
    started_sent = target_model.calls[-1].request.content.decode()
    written = ConfigWriteResponse.model_validate(
        await vibe_client.request(
            "config/write",
            ConfigWriteParams(
                session_id=session_id,
                ops=[
                    ConfigWriteOpWire(
                        op="set",
                        path="/keep_awake",
                        value=True,
                        target_layer="overrides",
                    )
                ],
            ),
        )
    )
    await _run_turn(vibe_client, session_id, "second")
    written_sent = target_model.calls[-1].request.content.decode()
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "third")
    resumed_sent = target_model.calls[-1].request.content.decode()

    # Assert
    assert written.status == RuntimeMutationStatus.APPLIED
    for sent in (started_sent, written_sent, resumed_sent):
        assert "acme:greet" in sent
        assert "Greet the acme way." in sent
        assert "Explain the code the cmdplug way." in sent
        assert "Only the user runs this." not in sent
        assert "Too large to load." not in sent


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_an_agent_type_on_settings_the_target_refuses_is_not_offered(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A model setting the target refuses takes that agent type out, not the
    Session: it starts, and a spawn of the type is an unknown configuration.
    """
    # Prepare
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][-1] |= {"temperature": 2.5}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    _declare_reviewer(config_dir)

    def answer(request: httpx.Request) -> httpx.Response:
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(
            backend_contract_mistral_response, extra='config_name:"reviewer"'
        )

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")

    # Assert
    assert not any(_is_child_call(call.request) for call in target_model.calls)
    last = target_model.calls.last.request
    assert "No agent configuration named 'reviewer'" in _tool_results(last)[-1]


def _tool_results(request: httpx.Request) -> list[str]:
    return [
        str(item.get("content"))
        for item in json.loads(request.content)["messages"]
        if item.get("role") == "tool"
    ]


@pytest.mark.parametrize(
    "rules",
    ['[tools.bash]\npermission = "never"', 'disabled_tools = ["bash"]'],
    ids=["never", "disabled"],
)
@pytest.mark.parametrize("auto_approve", [False, True], ids=["ask", "auto-approve"])
@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_declared_subagents_never_tool_is_refused_while_its_root_runs_it(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    auto_approve: bool,
    rules: str,
) -> None:
    """A profile can refuse what the Session allows, under auto-approve too."""
    # Prepare
    _declare_reviewer(config_dir, rules)
    build = backend_contract_mistral_response

    def answer(request: httpx.Request) -> httpx.Response:
        results = _tool_results(request)
        if _is_child_call(request):
            if results:
                return build("child done")
            return _bash_call(build, "echo child > child.txt")
        if not results:
            return _spawn_call(build, extra='config_name:"reviewer"')
        if len(results) == 1:
            return _bash_call(build, "echo root > root.txt")
        return build("done")

    target_model.mock(side_effect=answer)
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(cwd=str(workspace), auto_approve=auto_approve)
            ),
        )
    )
    session_id = started.state.session.id

    # Do
    await _run_answering(vibe_client, session_id, "delegate", "approve")
    await _settled(vibe_client, session_id)

    # Assert
    [*_, last_child_call] = [
        call.request for call in target_model.calls if _is_child_call(call.request)
    ]
    assert (workspace / "root.txt").exists()
    assert not (workspace / "child.txt").exists()
    assert (
        "Tool 'file_system.bash' is not available to agent 'reviewer'"
        in _tool_results(last_child_call)[-1]
    )


@pytest.mark.parametrize(
    ("declared", "refusal"),
    [
        pytest.param(
            "at start",
            "Tool 'file_system.bash' is not available to agent 'reviewer'",
            id="rules kept",
        ),
        pytest.param(
            "by a reload",
            "Agent type 'reviewer' is not declared by the agents folders",
            id="rules never read",
        ),
    ],
)
@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_subagent_keeps_its_profiles_rules_once_its_agent_file_is_deleted(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    declared: str,
    refusal: str,
) -> None:
    """A subagent running when a reload drops its agent type keeps the
    profile's rules, as a local child keeps its binding until it ends. One
    whose rules were never read, declared by a reload and dropped before its
    first checked call, is refused rather than run on the root's rules.
    """
    # Prepare
    if declared == "at start":
        _declare_reviewer(config_dir, '[tools.bash]\npermission = "never"')
    build = backend_contract_mistral_response
    child_started, release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        results = _tool_results(request)
        if _is_child_call(request):
            if results:
                return build("child done")
            # Its bash call comes once the agent file is gone.
            return _tool_call(
                partial(
                    backend_contract_gated_mistral_response,
                    started=child_started,
                    release=release,
                ),
                "bash",
                {"command": "echo child > child.txt"},
            )
        if not results:
            return _spawn_call(build, extra='config_name:"reviewer"')
        return build("done")

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)
    if declared == "by a reload":
        _declare_reviewer(config_dir, '[tools.bash]\npermission = "never"')
        await vibe_client.request(
            "config/reload", ConfigReloadParams(session_id=session_id)
        )

    # Do
    # The root's Turn ends with its subagent still running.
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    (config_dir / "agents" / "reviewer.toml").unlink()
    await vibe_client.request(
        "config/reload", ConfigReloadParams(session_id=session_id)
    )
    release.set()
    await _settled(vibe_client, session_id)

    # Assert
    [*_, last_child_call] = [
        call.request for call in target_model.calls if _is_child_call(call.request)
    ]
    assert not (workspace / "child.txt").exists()
    assert refusal in _tool_results(last_child_call)[-1]


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_a_declared_subagents_ask_tool_prompts_the_client(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A read the Session allows asks when the profile says so, and the
    answer settles it.
    """
    # Prepare
    _declare_reviewer(config_dir, '[tools.read_file]\npermission = "ask"')
    (workspace / "notes.txt").write_text("secret-notes", encoding="utf-8")
    build = backend_contract_mistral_response

    def answer(request: httpx.Request) -> httpx.Response:
        results = _tool_results(request)
        if _is_child_call(request):
            if results:
                return build("child done")
            return _tool_call(
                build, "read_file", {"path": str(workspace / "notes.txt")}
            )
        if not results:
            return _spawn_call(build, extra='config_name:"reviewer"')
        return build("delegated")

    target_model.mock(side_effect=answer)
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    session_id = started.state.session.id
    incoming = vibe_client.incoming()

    # Do
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        request = await _next_message(incoming, ServerRequest, "callback/call")
        callback = CallbackCallParams.model_validate(request.params).callback
        await vibe_client.respond(
            request.id, CallbackCallResponse(callback_id=callback.callback_id)
        )
        await vibe_client.request(
            "callback/result",
            _approval(callback.session_id, callback.callback_id, "approve"),
        )
        await _settled(vibe_client, session_id)
    finally:
        await incoming.aclose()

    # Assert
    [*_, last_child_call] = [
        call.request for call in target_model.calls if _is_child_call(call.request)
    ]
    assert callback.session_id != session_id
    assert "secret-notes" in _tool_results(last_child_call)[-1]


_OTHER_ENDPOINT = "https://other.example/v1"


@pytest.fixture
def other_endpoint(respx_mock: respx.MockRouter) -> respx.Route:
    """The completion route of ``_OTHER_ENDPOINT``; script it with ``mock``."""
    respx_mock.get(url__regex=rf"{_OTHER_ENDPOINT}/models/.*").mock(
        return_value=httpx.Response(
            200, json={"id": "model", "max_context_length": 128_000}
        )
    )
    return respx_mock.post(f"{_OTHER_ENDPOINT}/chat/completions")


def _alternate_compacting_early(config_dir: Path, provider: str) -> None:
    """The ``alternate`` model on ``provider``, compacting above 60,000 tokens."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"].append({
        "name": "alternate-model",
        "provider": provider,
        "alias": "alternate",
        "auto_compact_threshold": 60_000,
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def alternate_on_other_provider(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``alternate`` model on another Mistral provider, with its own key; set before the
    app server starts, which reads the models then.
    """
    monkeypatch.setenv("OTHER_API_KEY", "other-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "other",
        "api_base": "https://api.mistral.ai/v1",
        "api_key_env_var": "OTHER_API_KEY",
        "backend": "mistral",
    })
    config["models"].append({
        "name": "other-model",
        "provider": "other",
        "alias": "alternate",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture(
    params=[_OTHER_ENDPOINT, f"{MISTRAL_BASE_URL}/v1"],
    ids=["another endpoint", "the same endpoint"],
)
def compacting_alternate_on_other_provider(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> str:
    """The ``alternate`` model on another Mistral provider, with its own key, at
    the endpoint the parameter names; set before the app server starts, which
    reads the models then. Returns that endpoint.
    """
    monkeypatch.setenv("OTHER_API_KEY", "other-key")
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "other",
        "api_base": request.param,
        "api_key_env_var": "OTHER_API_KEY",
        "backend": "mistral",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    _alternate_compacting_early(config_dir, "other")
    return request.param


@pytest.fixture
def alternate_on_roots_provider(config_dir: Path) -> None:
    """The ``alternate`` model on the Session's provider; set before the app
    server starts.
    """
    _alternate_compacting_early(config_dir, "mistral")


def _is_compaction(request: httpx.Request) -> bool:
    *_, last = json.loads(request.content)["messages"]
    return "CONTEXT CHECKPOINT COMPACTION" in str(last.get("content"))


def _compacting_reviewer(
    build: Callable[..., httpx.Response], *, spawn: str = 'config_name:"reviewer"'
) -> Callable[[httpx.Request], httpx.Response]:
    """The model, on any endpoint: the root spawns a subagent with ``spawn``,
    the reviewer by default; the subagent's first call fills its context past
    its threshold, so its next call compacts first; a compaction answers a
    summary.
    """

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_compaction(request):
            return build("<summary>reviewing</summary>")
        if _is_child_call(request):
            if _has_tool_result(request):
                return build("reviewed")
            return build(
                "",
                tool_calls=[
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "run_typescript",
                            "arguments": json.dumps({"code": 'return "ok";'}),
                        },
                    }
                ],
                completion_tokens=65_000,
            )
        if _has_tool_result(request):
            return build("delegated")
        return _spawn_call(build, extra=spawn)

    return answer


@pytest.mark.asyncio
async def test_a_subagent_on_another_mistral_provider_compacts_there_with_its_key(
    compacting_alternate_on_other_provider: str,
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    other_endpoint: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: The agent type ``reviewer`` on a model of another Mistral
        provider, with its own key, at another endpoint or at the root's.
    *Do*: Spawn it, and let its context cross its threshold.
    *Assert*: It compacts once, on its own model, at its provider's endpoint,
        with its provider's key; the root calls with its own key.
    """
    # Prepare
    _declare_reviewer(config_dir)
    answer = _compacting_reviewer(backend_contract_mistral_response)
    target_model.mock(side_effect=answer)
    other_endpoint.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    calls = [call.request for call in [*target_model.calls, *other_endpoint.calls]]
    [compaction] = [call for call in calls if _is_compaction(call)]
    assert (
        str(compaction.url)
        == f"{compacting_alternate_on_other_provider}/chat/completions"
    )
    assert compaction.headers["authorization"] == "Bearer other-key"
    assert json.loads(compaction.content)["model"] == "alternate-model"
    # The subagent calls only its provider's endpoint, with its provider's key;
    # the root never does.
    assert all(_is_child_call(call.request) for call in other_endpoint.calls)
    assert {
        (str(call.url), call.headers["authorization"])
        for call in calls
        if _is_child_call(call)
    } == {
        (
            f"{compacting_alternate_on_other_provider}/chat/completions",
            "Bearer other-key",
        )
    }
    assert {
        call.headers["authorization"] for call in calls if not _is_child_call(call)
    } == {"Bearer mock"}


@pytest.fixture
def root_compacting_on_summary(config_dir: Path) -> None:
    """The root compacting on ``summary-model`` of its provider, apart from its
    own model; set before the app server starts.
    """
    _configure(
        config_dir,
        compaction_model={
            "name": "summary-model",
            "provider": "mistral",
            "alias": "summary",
        },
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_on_roots_provider", "root_compacting_on_summary")
async def test_a_subagent_on_its_roots_provider_compacts_on_its_own_model(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: The agent type ``reviewer`` on another model of the root's
        provider; the root compacts on a separate ``summary-model``.
    *Do*: Spawn it, and let its context cross its threshold.
    *Assert*: It compacts on its own model, not the root's compaction model.
    """
    # Prepare
    _declare_reviewer(config_dir)
    target_model.mock(
        side_effect=_compacting_reviewer(backend_contract_mistral_response)
    )
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    [compaction] = [
        call.request for call in target_model.calls if _is_compaction(call.request)
    ]
    assert _is_child_call(compaction)
    assert json.loads(compaction.content)["model"] == "alternate-model"


@pytest.fixture
def root_model_compacting_early(config_dir: Path) -> None:
    """The root's own model compacting above 60,000 tokens; set before the app
    server starts.
    """
    _configure(config_dir, {"auto_compact_threshold": 60_000})


@pytest.mark.asyncio
@pytest.mark.usefixtures("root_model_compacting_early", "root_compacting_on_summary")
async def test_a_subagent_on_no_model_of_its_own_compacts_on_its_roots_model(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A root compacting on a separate ``summary-model``.
    *Do*: Spawn a subagent naming no model, and let its context cross its
        threshold.
    *Assert*: It compacts once, on the model it runs on, the root's own, at the
        root's endpoint, not on the root's compaction model.
    """
    # Prepare
    target_model.mock(
        side_effect=_compacting_reviewer(
            backend_contract_mistral_response, spawn='instructions:"You help."'
        )
    )
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)

    # Assert
    [compaction] = [
        call.request for call in target_model.calls if _is_compaction(call.request)
    ]
    assert _is_child_call(compaction)
    assert str(compaction.url) == f"{MISTRAL_BASE_URL}/v1/chat/completions"
    assert json.loads(compaction.content)["model"] == "mistral-vibe-cli-latest"


@pytest.fixture
def priced_alternate_model(config_dir: Path) -> None:
    """The ``alternate`` model alone priced so one reply of the suite costs
    $0.0002; the Session's own model stays free.
    """
    add_alternate_model(config_dir)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"][0] |= {"input_price": 0.0, "output_price": 0.0}
    config["models"][-1] |= {"input_price": 1.0, "output_price": 2.0}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("priced_alternate_model")
async def test_a_declared_subagent_on_its_own_model_runs_under_a_price_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Its calls are priced at its model's price, as on a local Session: its
    one reply spends the limit, which the next Turn then stops at.
    """
    # Prepare
    _declare_reviewer(config_dir)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("reviewed")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(
            backend_contract_mistral_response, extra='config_name:"reviewer"'
        )

    target_model.mock(side_effect=answer)
    session_id = await _start_with_limits(vibe_client, workspace, {"max_price": 0.0002})

    # Do
    # The root may end its Turn before or after its subagent's reply is
    # counted; once the subagent settles, the limit is spent either way.
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    ending = await _turn_ending(vibe_client, session_id, "again")

    # Assert
    assert any(_is_child_call(call.request) for call in target_model.calls)
    assert ending == ("interrupted", "price_limit")
    assert "again" not in _prompts_sent(target_model)


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model")
async def test_an_agent_file_edited_between_turns_reaches_the_next_spawn(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    _declare_reviewer(config_dir)

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request) or _is_child_call(request, "second task"):
            return backend_contract_mistral_response("reviewed")
        if any("again" in text for text in _user_texts(request)):
            if len(_tool_results(request)) < 2:
                return _spawn_call(
                    backend_contract_mistral_response,
                    name="second",
                    message="second task",
                    extra='config_name:"reviewer"',
                )
            return backend_contract_mistral_response("delegated again")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(
            backend_contract_mistral_response, extra='config_name:"reviewer"'
        )

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    (config_dir / "agents" / "reviewer.toml").write_text(
        _REVIEWER.replace(
            "for the declared reviewer", "with the edited profile"
        ).format(rules=""),
        encoding="utf-8",
    )
    # As on a local Session, an edited agent file applies at the next reload.
    await vibe_client.request(
        "config/reload", ConfigReloadParams(session_id=session_id)
    )

    # Do
    await _run_turn(vibe_client, session_id, "again")
    await _settled(vibe_client, session_id)

    # Assert
    [second] = [
        call.request
        for call in target_model.calls
        if _is_child_call(call.request, "second task")
    ]
    assert "You review code with the edited profile." in _system_text(second)


@pytest.mark.asyncio
async def test_a_rejected_agent_file_is_an_unknown_configuration_at_spawn(
    vibe_client: AppServerClient,
    workspace: Path,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A known difference: the local runtime answers with the rejection's reason."""
    # Prepare
    _declare_reviewer(config_dir)  # names the ``alternate`` model, not configured
    build = backend_contract_mistral_response

    def answer(request: httpx.Request) -> httpx.Response:
        if _has_tool_result(request):
            return build("could not")
        return _spawn_call(build, extra='config_name:"reviewer"')

    target_model.mock(side_effect=answer)
    session_id = await _start_auto_approved(vibe_client, workspace)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")

    # Assert
    last = target_model.calls.last.request
    assert "No agent configuration named 'reviewer'" in _tool_results(last)[-1]


@asynccontextmanager
async def _mock_connector_gateway(
    on_request: Callable[[httpx.Request], httpx.Response | None] | None = None,
) -> AsyncIterator[respx.Route]:
    res = {"content": [{"type": "text", "text": "issue-42"}], "isError": False}
    ok = httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": res})
    url = f"{MISTRAL_BASE_URL}/v1/connectors-gateway/raw-linear/mcp"
    with respx.mock(using="httpcore", assert_all_called=False) as router:
        yield router.post(url).mock(
            side_effect=lambda r: (on_request(r) if on_request else None) or ok
        )


@pytest.mark.asyncio
async def test_target_session_reconfigure_connectors_deferred_and_calls_connector_tool(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._session_backend_port import (
        ResolvedConnector,
        ResolvedConnectorCatalog,
        ResolvedConnectorSelection,
        ResolvedConnectorTool,
    )

    captured: list[TargetRuntimeSession] = []
    orig_init = TargetRuntimeSession.__init__

    def _capture_init(self: TargetRuntimeSession, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        captured.append(self)

    monkeypatch.setattr(TargetRuntimeSession, "__init__", _capture_init)

    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    session_id = started.state.session.id

    done = backend_contract_mistral_response("Done")
    search = _tool_call(
        backend_contract_mistral_response,
        "run_typescript",
        {"code": "return await tools.connector_linear.search({});"},
    )
    target_model.mock(side_effect=[done, search, done])
    await _run_turn(vibe_client, session_id, "hi")

    catalog = ResolvedConnectorCatalog(
        provider_fingerprint="fp-1",
        revision="rev-1",
        connectors=(
            ResolvedConnector(
                raw_id="raw-linear",
                alias="linear",
                display_name="Linear",
                ready=True,
                auth_action="oauth",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="search",
                        description="Search issues",
                        input_schema={"type": "object", "properties": {}},
                    ),
                ),
            ),
        ),
    )
    selection = ResolvedConnectorSelection(
        selection_revision="sel-1",
        enable_connectors=True,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=(),
        disabled_tools=(),
    )
    await captured[0].reconfigure_connectors(catalog, selection, push_to_core=False)

    async with _mock_connector_gateway() as gateway:
        await _run_answering(vibe_client, session_id, "search linear", "approve")
    assert "issue-42" in _last_tool_result(target_model)
    assert gateway.call_count == 1
    assert json.loads(gateway.calls[0].request.content)["method"] == "tools/call"


@pytest.mark.asyncio
async def test_a_target_connector_call_sends_the_session_s_live_attribution(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target-runtime Session with one connector, and a gateway
        transport that records its request headers.
    *Do*: Run a Turn whose model calls the connector tool.
    *Assert*: The gateway request sends, in the metadata header, the
        attribution of the Session's live open without the keys of one model
        call (``call_type``, ``message_id``).
    """
    from vibe.app_server._session_backend_port import (
        ResolvedConnector,
        ResolvedConnectorCatalog,
        ResolvedConnectorSelection,
        ResolvedConnectorTool,
    )

    # Prepare
    sent: list[tuple[dict[str, str], dict[str, str]]] = []
    store: TargetSessionStore | None = None

    def _record(request: httpx.Request) -> None:
        assert store is not None
        sent.append((dict(request.headers), store._completion_metadata(session_id)))

    captured: list[TargetRuntimeSession] = []
    orig_init = TargetRuntimeSession.__init__

    def _capture_init(self: TargetRuntimeSession, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        captured.append(self)

    monkeypatch.setattr(TargetRuntimeSession, "__init__", _capture_init)
    session_id = await _start_auto_approved(vibe_client, workspace)
    store = process_services.target_runtimes.for_storage_root(
        str(tmp_path / "sessions")
    )._store
    catalog = ResolvedConnectorCatalog(
        provider_fingerprint="fp-1",
        revision="rev-1",
        connectors=(
            ResolvedConnector(
                raw_id="raw-linear",
                alias="linear",
                display_name="Linear",
                ready=True,
                auth_action="oauth",
                tools=(
                    ResolvedConnectorTool(
                        raw_name="search",
                        description="Search issues",
                        input_schema={"type": "object", "properties": {}},
                    ),
                ),
            ),
        ),
    )
    selection = ResolvedConnectorSelection(
        selection_revision="sel-1",
        enable_connectors=True,
        implicit_source_enabled=True,
        connector_settings=(),
        enabled_tools=(),
        disabled_tools=(),
    )
    await captured[0].reconfigure_connectors(catalog, selection, push_to_core=False)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "run_typescript",
                {"code": "return await tools.connector_linear.search({});"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    async with _mock_connector_gateway(_record):
        await _run_turn(vibe_client, session_id, "search linear")

    # Assert
    assert "issue-42" in _last_tool_result(target_model)
    [(headers, attribution)] = sent
    sent_metadata = json.loads(headers["x-metadata"])
    assert sent_metadata["call_source"] == "vibe_code"
    assert "call_type" not in sent_metadata
    assert "message_id" not in sent_metadata
    assert sent_metadata == {
        key: value
        for key, value in attribution.items()
        if key not in {"call_type", "message_id"}
    }


@pytest.mark.asyncio
async def test_target_connector_live_toggle_reopen_and_quarantine(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server import _session_backend_port as p

    adapters: list[UnifiedHarnessBackendAdapter] = []
    orig = UnifiedHarnessBackendAdapter.__init__
    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter,
        "__init__",
        lambda self, *a, **kw: (orig(self, *a, **kw), adapters.append(self))[0],
    )
    sc: dict[str, Any] = {"type": "object", "properties": {}}
    ts = tuple(p.ResolvedConnectorTool(n, n, sc) for n in ("search", "create"))
    conn = p.ResolvedConnector("raw-linear", "linear", "Linear", True, "oauth", ts)
    cat = p.ResolvedConnectorCatalog("fp-1", "rev-1", (conn,))
    both = p.ResolvedConnectorSelection("sel-1", True, True, (), (), ())
    s = (p.ResolvedConnectorSetting("linear", False, frozenset({"create"})),)
    only = p.ResolvedConnectorSelection("sel-2", True, True, s, (), ())
    resp = backend_contract_mistral_response
    p_code = (
        "return {s: typeof tools.connector_linear.search, "
        "c: typeof tools.connector_linear.create, "
        "out: await tools.connector_linear.search({})};"
    )
    probe = _tool_call(resp, "run_typescript", {"code": p_code})
    ns = _tool_call(
        resp,
        "run_typescript",
        {"code": "return {linear: typeof tools.connector_linear};"},
    )
    done = resp("Done")
    target_model.mock(side_effect=[probe, done] * 4 + [ns, done])
    hdr = {"Proxy-Status": 'mistral; details="connector_connection_unavailable"'}
    reject, unauth = [False], httpx.Response(401, headers=hdr)

    def _out() -> Any:
        return json.loads(json.loads(_last_tool_result(target_model))["content"])

    async with _mock_connector_gateway(lambda _: unauth if reject[0] else None) as gw:
        sid = await _start_auto_approved(vibe_client, workspace)
        await adapters[0].reconfigure_connectors(cat, both, force=True)
        await _run_turn(vibe_client, sid, "t1")
        assert _out() == {"s": "function", "c": "function", "out": "issue-42"}
        await adapters[0].reconfigure_connectors(cat, only, force=True)
        await _run_turn(vibe_client, sid, "t2")
        assert _out() == {"s": "function", "c": "undefined", "out": "issue-42"}
        await stop_session(vibe_client, sid)
        async with _another_client(process_services) as client:
            await _resume(client, sid)
            await adapters[-1].reconfigure_connectors(cat, only, force=True)
            await _run_turn(client, sid, "t3")
            assert _out() == {"s": "function", "c": "undefined", "out": "issue-42"}
            reject[0] = True
            await _run_turn(client, sid, "t4")
            assert "Connector authorization is required" in _last_tool_result(
                target_model
            )
            await _run_turn(client, sid, "t5")
            assert _out() == {"linear": "undefined"}
    assert gw.call_count == 4


@pytest.mark.asyncio
async def test_target_auth_required_signals_deliver_immediately_while_idle(
    vibe_client: AppServerClient, workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MCP and connector auth-required signals deliver immediately on an idle target Session."""
    from mistralai_vibe_local_harness.vibe._mcp_models import (
        MCPAuthorizationRequiredSignal,
    )
    from vibe.app_server._session_backend_port import SessionBackendEvent
    from vibe.app_server._target_connectors import TargetConnectorAuthSignal
    from vibe.app_server.events import (
        ConnectorAuthorizationRequiredEvent,
        MCPAuthorizationRequiredEvent,
    )
    from vibe.app_server.server import AppServer

    captured: list[TargetRuntimeSession] = []
    orig_init = TargetRuntimeSession.__init__

    def _capture_init(self: TargetRuntimeSession, *args: Any, **kwargs: Any) -> None:
        orig_init(self, *args, **kwargs)
        captured.append(self)

    received: list[SessionBackendEvent] = []
    both_received = asyncio.Event()
    orig_forward = AppServer._forward_backend_event

    async def _capture_forward(self: AppServer, envelope: SessionBackendEvent) -> None:
        if envelope.method in {
            "mcp_catalog/authRequired",
            "connector_catalog/authRequired",
        }:
            received.append(envelope)
            if len(received) == 2:
                both_received.set()
            return
        await orig_forward(self, envelope)

    monkeypatch.setattr(TargetRuntimeSession, "__init__", _capture_init)
    monkeypatch.setattr(AppServer, "_forward_backend_event", _capture_forward)

    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    session_id = started.state.session.id
    session = captured[0]

    assert not hasattr(session._transport, "_pending_signals")
    assert not hasattr(session._transport, "queue_signal")

    # Emit both signals while the target Session is completely idle (no Turn).
    session.mcp._on_runtime_event(
        MCPAuthorizationRequiredSignal(
            server_name="demo-mcp",
            reason="rejected",
            descriptor_revision="desc-1",
            observed_connection_revision="conn-1",
        )
    )
    assert session.connectors.on_auth_required is not None
    session.connectors.on_auth_required(
        TargetConnectorAuthSignal(
            raw_connector_id="raw-linear",
            alias="linear",
            accepted_catalog_revision="cat-1",
            action="oauth",
            reason="needs_auth",
        )
    )

    await asyncio.wait_for(both_received.wait(), timeout=2.0)

    by_method = {envelope.method: envelope for envelope in received}
    assert set(by_method) == {
        "mcp_catalog/authRequired",
        "connector_catalog/authRequired",
    }

    mcp_envelope = by_method["mcp_catalog/authRequired"]
    assert mcp_envelope.session_id == session_id
    assert isinstance(mcp_envelope.event, MCPAuthorizationRequiredEvent)
    assert mcp_envelope.event.params.session_id == session_id
    assert mcp_envelope.event.params.name == "demo-mcp"
    assert mcp_envelope.event.params.descriptor_revision == "desc-1"
    assert mcp_envelope.event.params.observed_connection_revision == "conn-1"

    conn_envelope = by_method["connector_catalog/authRequired"]
    assert conn_envelope.session_id == session_id
    assert isinstance(conn_envelope.event, ConnectorAuthorizationRequiredEvent)
    assert conn_envelope.event.params.session_id == session_id
    assert conn_envelope.event.params.alias == "linear"
    assert conn_envelope.event.params.accepted_catalog_revision == "cat-1"
    assert conn_envelope.event.params.reason == "needs_auth"
    assert conn_envelope.event.raw_connector_id == "raw-linear"
    assert conn_envelope.event.action == "oauth"


@pytest.mark.asyncio
@pytest.mark.parametrize("filter_key", ["cwd", "cwds"])
async def test_a_moved_target_session_is_listed_in_the_folder_it_started_in(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    other_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    filter_key: str,
) -> None:
    """As a moved local Session is."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "persist me")
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        await _relocate(client, session_id, other_folder)
        listed = {
            str(folder): [
                row.id
                for row in SessionListResponse.model_validate(
                    await client.request(
                        "session/list",
                        SessionListParams.model_validate({
                            filter_key: str(folder)
                            if filter_key == "cwd"
                            else [str(folder)]
                        }),
                    )
                ).items
            ]
            for folder in (workspace, other_folder)
        }

    # Assert
    assert listed == {str(workspace): [session_id], str(other_folder): [session_id]}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "params"),
    [
        pytest.param(
            "session/rename",
            lambda sid: SessionTitleUpdateParams(session_id=sid, title="new"),
            id="rename",
        ),
        pytest.param(
            "session/archive",
            lambda sid: SessionArchiveParams(session_id=sid, archived=True),
            id="archive",
        ),
    ],
)
async def test_a_closed_session_whose_subagent_left_a_turn_running_is_changed_without_reopening(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    """Catalog metadata updates under the file lock without carrying the subagent's Turn on."""
    # Prepare
    await _leave_a_subagent_turn_running(
        vibe_client,
        session_id,
        target_model,
        backend_contract_mistral_response,
        backend_contract_gated_mistral_response,
    )
    calls = _child_calls(target_model)

    # Do
    async with _another_client(process_services) as client:
        await client.request(method, params(session_id))
        await asyncio.sleep(0.5)
        read = await read_session(client, session_id)

    # Assert
    if method == "session/rename":
        assert read.state.session.title == "new"
    else:
        assert read.state.session.archived_at is not None
    assert _child_calls(target_model) == calls


def _write_hooks_toml(workspace: Path, hooks: list[dict[str, Any]]) -> None:
    hooks_dir = workspace / ".vibe"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "hooks.toml").write_text(
        tomli_w.dumps({"hooks": hooks}), encoding="utf-8"
    )
    trusted_folders_manager.trust_for_session(workspace)


def _py_hook(code: str) -> str:
    import shlex

    return shlex.join([sys.executable, "-c", code])


@pytest.mark.asyncio
async def test_target_pre_tool_blocks_and_post_tool_runs_with_hook_notices(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    bash_marker = tmp_path / "bash-ran.txt"
    post_marker = tmp_path / "post-ran.txt"
    (workspace / "sample.txt").write_text("sample content", encoding="utf-8")
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "block-bash",
                "type": "pre_tool",
                "match": "bash",
                "command": _py_hook(
                    'import json; print(json.dumps({"decision": "deny", "reason": "blocked by policy"}))'
                ),
            },
            {
                "name": "record-post",
                "type": "post_tool",
                "match": "read_file",
                "command": _py_hook(
                    f'import json; from pathlib import Path; Path({str(post_marker)!r}).write_text("ok"); print(json.dumps({{}}))'
                ),
            },
            {
                "name": "broken-post",
                "type": "post_tool",
                "match": "read_file",
                "command": _py_hook("import sys; sys.exit(1)"),
            },
        ],
    )
    target_model.side_effect = [
        _tool_call(
            backend_contract_mistral_response,
            "bash",
            {"command": f"echo ran > {bash_marker}"},
        ),
        _tool_call(
            backend_contract_mistral_response,
            "read_file",
            {"path": str(workspace / "sample.txt")},
        ),
        backend_contract_mistral_response("Done"),
    ]

    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    sid = started.state.session.id
    notices: list[dict[str, Any]] = []
    incoming = vibe_client.incoming()

    async def collect_notices() -> None:
        async for msg in incoming:
            if isinstance(msg, Notification) and msg.method == "warning":
                warning = (msg.params or {}).get("warning", {})
                if isinstance(warning, dict):
                    notices.append(warning)

    collector = asyncio.create_task(collect_notices())
    try:
        turn_id = await _run_turn(vibe_client, sid, "run tools")
        read = await read_session(vibe_client, sid)
    finally:
        collector.cancel()
        with suppress(asyncio.CancelledError):
            await collector

    assert not bash_marker.exists()
    assert post_marker.read_text(encoding="utf-8") == "ok"
    hook_notices = [
        (
            entry.detail.kind,
            entry.detail.scope,
            entry.detail.hook_name,
            entry.detail.tool_call_id,
            entry.level,
        )
        for entry in read.state.history or []
        if entry.turn_id == turn_id
        and isinstance(entry, PublicNoticeEntry)
        and isinstance(entry.detail, HookNoticeDetail)
        and entry.detail.scope in {"pre_tool", "post_tool"}
    ]
    call_ids = {
        entry.title: entry.tool_call_id
        for entry in read.state.history or []
        if entry.turn_id == turn_id and isinstance(entry, PublicEffectEntry)
    }
    bash_id = call_ids["file_system.bash"]
    read_id = call_ids["file_system.read_file"]
    assert bash_id and read_id and bash_id != read_id
    assert hook_notices == [
        ("hook_run_started", "pre_tool", None, bash_id, "info"),
        ("hook_completed", "pre_tool", "block-bash", bash_id, "error"),
        ("hook_run_completed", "pre_tool", None, bash_id, "info"),
        ("hook_run_started", "post_tool", None, read_id, "info"),
        ("hook_run_completed", "post_tool", None, read_id, "info"),
        ("hook_run_started", "post_tool", None, read_id, "info"),
        ("hook_completed", "post_tool", "broken-post", read_id, "warning"),
        ("hook_run_completed", "post_tool", None, read_id, "info"),
    ]
    assert not [
        n
        for n in notices
        if isinstance(n.get("details"), dict) and "hookName" in n["details"]
    ]
    assert _capabilities(started).supports_user_hooks


def _hook_notices_and_prompts(
    read: SessionReadResponse, turn_id: str
) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    for entry in read.state.history or []:
        if entry.turn_id != turn_id:
            continue
        if isinstance(entry, PublicNoticeEntry) and isinstance(
            entry.detail, HookNoticeDetail
        ):
            rows.append((
                entry.detail.kind,
                entry.detail.scope,
                entry.detail.hook_name or "",
                entry.detail.content or "",
                entry.level,
                entry.message,
            ))
        elif isinstance(entry, PublicMessageEntry) and entry.role == "user":
            rows.append(("user", entry.text))
    return rows


@pytest.mark.asyncio
async def test_a_pre_agent_hook_notice_is_saved_with_its_prompt_and_kept_on_resume(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session with a ``pre_agent`` hook that returns a
        ``system_message``.
    *Do*: Run a Turn, then resume the Session in another app server.
    *Assert*: The hook's notices are in the Turn's history once, after its
        prompt, before and after the resume, and no client gets them as a
        ``warning``.
    """
    # Prepare
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "note",
                "type": "pre_agent",
                "command": _py_hook(
                    'import json; print(json.dumps({"system_message": "NOTE"}))'
                ),
            }
        ],
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    sid = started.state.session.id
    warnings: list[dict[str, Any]] = []
    incoming = vibe_client.incoming()

    async def collect_warnings() -> None:
        async for msg in incoming:
            if isinstance(msg, Notification) and msg.method == "warning":
                warning = (msg.params or {}).get("warning", {})
                if isinstance(warning, dict):
                    warnings.append(warning)

    collector = asyncio.create_task(collect_warnings())

    # Do
    try:
        turn_id = await _run_turn(vibe_client, sid, "hello")
        live = await read_session(vibe_client, sid)
    finally:
        collector.cancel()
        with suppress(asyncio.CancelledError):
            await collector
    await stop_session(vibe_client, sid)
    async with _another_client(process_services) as client:
        await _resume(client, sid)
        resumed = await read_session(client, sid)

    # Assert
    expected = [
        ("user", "hello"),
        ("hook_run_started", "pre_agent", "", "", "info", "Running hooks"),
        ("hook_completed", "pre_agent", "note", "NOTE", "info", "NOTE"),
        ("hook_run_completed", "pre_agent", "", "", "info", "Hooks completed"),
    ]
    assert _hook_notices_and_prompts(live, turn_id) == expected
    assert _hook_notices_and_prompts(resumed, turn_id) == expected
    for read in (live, resumed):
        assert [
            entry.source
            for entry in read.state.history or []
            if isinstance(entry, PublicMessageEntry) and entry.role == "user"
        ] == ["turn_start"]
    assert not [
        w
        for w in warnings
        if isinstance(w.get("details"), dict) and "hookName" in w["details"]
    ]


def _hook_warnings(warnings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        w
        for w in warnings
        if isinstance(w.get("details"), dict) and "hookName" in w["details"]
    ]


async def _start_in(client: AppServerClient, workspace: Path) -> str:
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    return started.state.session.id


@pytest.mark.asyncio
async def test_two_pre_agent_hooks_each_save_their_own_notices_with_the_prompt(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session with two ``pre_agent`` hooks, each returning
        its own ``system_message``.
    *Do*: Run a Turn, then resume the Session in another app server.
    *Assert*: Each hook's run is saved as its own started, completed and
        run completed notices, in the hooks' order after the prompt,
        before and after the resume.
    """
    # Prepare
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "pa-one",
                "type": "pre_agent",
                "command": _py_hook(
                    'import json; print(json.dumps({"system_message": "ONE"}))'
                ),
            },
            {
                "name": "pa-two",
                "type": "pre_agent",
                "command": _py_hook(
                    'import json; print(json.dumps({"system_message": "TWO"}))'
                ),
            },
        ],
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    sid = await _start_in(vibe_client, workspace)

    # Do
    turn_id = await _run_turn(vibe_client, sid, "hello")
    live = await read_session(vibe_client, sid)
    await stop_session(vibe_client, sid)
    async with _another_client(process_services) as client:
        await _resume(client, sid)
        resumed = await read_session(client, sid)

    # Assert
    expected = [
        ("user", "hello"),
        ("hook_run_started", "pre_agent", "", "", "info", "Running hooks"),
        ("hook_completed", "pre_agent", "pa-one", "ONE", "info", "ONE"),
        ("hook_run_completed", "pre_agent", "", "", "info", "Hooks completed"),
        ("hook_run_started", "pre_agent", "", "", "info", "Running hooks"),
        ("hook_completed", "pre_agent", "pa-two", "TWO", "info", "TWO"),
        ("hook_run_completed", "pre_agent", "", "", "info", "Hooks completed"),
    ]
    assert _hook_notices_and_prompts(live, turn_id) == expected
    assert _hook_notices_and_prompts(resumed, turn_id) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["pre_llm", "post_llm", "post_agent"])
async def test_a_turn_hook_notice_is_saved_in_its_turn_and_kept_on_resume(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    point: str,
) -> None:
    """*Prepare*: A target Session with one hook at ``point`` that returns a
        ``system_message``.
    *Do*: Run a Turn, then resume the Session in another app server.
    *Assert*: The hook's run is saved in the Turn as its started, completed
        and run completed notices, before and after the resume.
    """
    # Prepare
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "note",
                "type": point,
                "command": _py_hook(
                    'import json; print(json.dumps({"system_message": "NOTE"}))'
                ),
            }
        ],
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    sid = await _start_in(vibe_client, workspace)

    # Do
    turn_id = await _run_turn(vibe_client, sid, "hello")
    live = await read_session(vibe_client, sid)
    await stop_session(vibe_client, sid)
    async with _another_client(process_services) as client:
        await _resume(client, sid)
        resumed = await read_session(client, sid)

    # Assert
    expected = [
        ("hook_run_started", point, "", "", "info", "Running hooks"),
        ("hook_completed", point, "note", "NOTE", "info", "NOTE"),
        ("hook_run_completed", point, "", "", "info", "Hooks completed"),
    ]
    for read in (live, resumed):
        rows = _hook_notices_and_prompts(read, turn_id)
        assert [row for row in rows if row[0] != "user"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["target", "local"])
async def test_a_pre_tool_hook_that_blocks_stops_the_later_hooks_and_the_tool(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """*Prepare*: A Session on the local or the target runtime with two
        ``pre_tool`` hooks on ``bash``: the first denies the call, the second
        writes a marker.
    *Do*: Run a Turn whose model calls ``bash``.
    *Assert*: Neither the tool nor the second hook runs, and the Turn saves
        one closed run of notices for the blocking hook only.
    """
    # Prepare
    _use_runtime(monkeypatch, runtime)
    bash_marker = tmp_path / "bash-ran.txt"
    hook_marker = tmp_path / "after-block-ran.txt"
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "block-bash",
                "type": "pre_tool",
                "match": "bash",
                "command": _py_hook(
                    'import json; print(json.dumps({"decision": "deny", '
                    '"reason": "blocked", "system_message": "BLOCKED"}))'
                ),
            },
            {
                "name": "after-block",
                "type": "pre_tool",
                "match": "bash",
                "command": _py_hook(
                    "import json; from pathlib import Path; "
                    f'Path({str(hook_marker)!r}).write_text("ran"); '
                    'print(json.dumps({"system_message": "AFTER"}))'
                ),
            },
        ],
    )
    target_model.side_effect = [
        _bash_call(backend_contract_mistral_response, f"echo ran > {bash_marker}"),
        backend_contract_mistral_response("Done"),
    ]
    async with _another_client(process_services) as client:
        sid = await _start_in(client, workspace)

        # Do
        turn_id = await _run_turn(client, sid, "run bash")
        read = await read_session(client, sid)

    # Assert
    assert not bash_marker.exists()
    assert not hook_marker.exists()
    pre_tool = [
        row for row in _hook_notices_and_prompts(read, turn_id) if row[1] == "pre_tool"
    ]
    assert pre_tool == [
        ("hook_run_started", "pre_tool", "", "", "info", "Running hooks"),
        (
            "hook_completed",
            "pre_tool",
            "block-bash",
            "Denied tool 'bash'",
            "error",
            "Denied tool 'bash'",
        ),
        ("hook_run_completed", "pre_tool", "", "", "info", "Hooks completed"),
    ]


@pytest.mark.asyncio
async def test_hook_notices_carry_their_turns_id_and_a_session_start_hook_saves_none(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A target Session with a ``session_start`` hook and a
        ``pre_agent`` hook, each returning a ``system_message``.
    *Do*: Run two Turns, then resume the Session in another app server.
    *Assert*: Every hook notice in the whole history carries the ID of the
        Turn that ran it, none lacks one, and the ``session_start`` hook runs
        outside a Turn and saves none, before and after the resume.
    """
    # Prepare
    start_marker = tmp_path / "on-start-ran.txt"
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "on-start",
                "type": "session_start",
                "command": _py_hook(
                    "import json; from pathlib import Path; "
                    f'Path({str(start_marker)!r}).write_text("ran"); '
                    'print(json.dumps({"system_message": "STARTED"}))'
                ),
            },
            {
                "name": "note",
                "type": "pre_agent",
                "command": _py_hook(
                    'import json; print(json.dumps({"system_message": "NOTE"}))'
                ),
            },
        ],
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    warnings: list[dict[str, Any]] = []
    incoming = vibe_client.incoming()

    async def collect_warnings() -> None:
        async for msg in incoming:
            if isinstance(msg, Notification) and msg.method == "warning":
                warning = (msg.params or {}).get("warning", {})
                if isinstance(warning, dict):
                    warnings.append(warning)

    collector = asyncio.create_task(collect_warnings())
    try:
        sid = await _start_in(vibe_client, workspace)

        # Do
        first = await _run_turn(vibe_client, sid, "one")
        second = await _run_turn(vibe_client, sid, "two")
        live = await read_session(vibe_client, sid)
    finally:
        collector.cancel()
        with suppress(asyncio.CancelledError):
            await collector
    await stop_session(vibe_client, sid)
    async with _another_client(process_services) as client:
        await _resume(client, sid)
        resumed = await read_session(client, sid)

    # Assert
    def hook_notices(read: SessionReadResponse) -> list[tuple[str | None, ...]]:
        return [
            (
                entry.turn_id,
                entry.detail.kind,
                entry.detail.hook_name,
                entry.detail.content,
            )
            for entry in read.state.history or []
            if isinstance(entry, PublicNoticeEntry)
            and isinstance(entry.detail, HookNoticeDetail)
        ]

    expected = [
        (turn_id, kind, name, content)
        for turn_id in (first, second)
        for kind, name, content in [
            ("hook_run_started", None, None),
            ("hook_completed", "note", "NOTE"),
            ("hook_run_completed", None, None),
        ]
    ]
    assert start_marker.read_text(encoding="utf-8") == "ran"
    assert hook_notices(live) == expected
    assert hook_notices(resumed) == expected
    # Only the session_start hook's message reaches clients as a live warning.
    assert [w["details"]["hookName"] for w in _hook_warnings(warnings)] == ["on-start"]


@pytest.mark.asyncio
async def test_a_client_hook_notice_is_saved_on_a_target_session(
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    workspace: Path,
) -> None:
    """*Prepare*: A client that declares a ``pre_agent`` client hook and answers
        it with a ``systemMessage``.
    *Do*: Start a target Session with that client and run a Turn.
    *Assert*: The hook's notices are saved in the Turn's history after its
        prompt, and the client gets none of them as a ``warning``.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(
            callback_kinds=["approval"],
            client_hooks=["hooks/invoke"],
            client_hook_definitions=[
                ClientHookDefinitionParams(id="gate", type="pre_agent")
            ],
        ),
        process_services=process_services,
    )
    invoked: list[ServerRequest] = []
    warnings: list[dict[str, Any]] = []
    incoming = client.incoming()

    async def answer() -> None:
        async for message in incoming:
            if isinstance(message, ServerRequest) and message.method == "hooks/invoke":
                invoked.append(message)
                await client.respond(
                    message.id, {"decision": "allow", "systemMessage": "CLIENT-NOTE"}
                )
            elif isinstance(message, Notification) and message.method == "warning":
                warning = (message.params or {}).get("warning", {})
                if isinstance(warning, dict):
                    warnings.append(warning)

    answering = asyncio.create_task(answer())
    try:
        sid = await _start_in(client, workspace)

        # Do
        turn_id = await _run_turn(client, sid, "hello")
        read = await read_session(client, sid)
    finally:
        answering.cancel()
        with suppress(asyncio.CancelledError):
            await answering
        await incoming.aclose()
        await client.close()

    # Assert
    assert len(invoked) == 1
    assert _hook_notices_and_prompts(read, turn_id) == [
        ("user", "hello"),
        ("hook_run_started", "pre_agent", "", "", "info", "Running hooks"),
        ("hook_completed", "pre_agent", "gate", "CLIENT-NOTE", "info", "CLIENT-NOTE"),
        ("hook_run_completed", "pre_agent", "", "", "info", "Hooks completed"),
    ]
    assert not _hook_warnings(warnings)


@pytest.mark.asyncio
async def test_a_notice_the_app_server_publishes_reaches_the_client_as_a_warning(
    vibe_client: AppServerClient,
    session_id: str,
    finished_turn: str,
    opened_backends: list[Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A target Session after a Turn, with a client subscribed.
    *Do*: Publish a notice on the Session, as a refused model catalog does.
    *Assert*: The client gets it as a ``warning``, with its message and code,
        as from a local Session, and the app server logs it too.
    """
    # Prepare
    (adapter,) = opened_backends
    incoming = vibe_client.incoming()
    try:
        # Do
        adapter._session.publish_notice(
            "Model 'old' is no longer in the model list", level="error", code="retired"
        )

        # Assert
        notice = await _next_message(incoming, Notification, "warning")
    finally:
        await incoming.aclose()
    warning = ServerWarningParams.model_validate(notice.params).warning
    assert warning.message == "Model 'old' is no longer in the model list"
    assert warning.code == "retired"
    assert "Model 'old' is no longer in the model list" in caplog.text


@pytest.mark.asyncio
async def test_target_lifecycle_and_prompt_hooks(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    notif_marker = tmp_path / "notif.txt"
    end_marker = tmp_path / "end.txt"
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "start-ctx",
                "type": "session_start",
                "command": _py_hook(
                    'import json; print(json.dumps({"hook_specific_output": {"additional_context": "from-session-start"}}))'
                ),
            },
            {
                "name": "rewrite-user",
                "type": "pre_agent",
                "command": _py_hook(
                    'import json; print(json.dumps({"hook_specific_output": {"prompt": "rewritten-for-model"}}))'
                ),
            },
            {
                "name": "on-notify",
                "type": "notification",
                "command": _py_hook(
                    f'from pathlib import Path; Path({str(notif_marker)!r}).write_text("notified")'
                ),
            },
            {
                "name": "on-end",
                "type": "session_end",
                "command": _py_hook(
                    f'from pathlib import Path; Path({str(end_marker)!r}).write_text("ended")'
                ),
            },
        ],
    )
    target_model.mock(return_value=backend_contract_mistral_response("Ack"))

    started = SessionStartResponse.model_validate(
        await vibe_client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
        )
    )
    sid = started.state.session.id
    await _run_turn(vibe_client, sid, "original user prompt")

    sent_body = target_model.calls[0].request.content.decode("utf-8")
    assert "rewritten-for-model" in sent_body
    assert "from-session-start" in sent_body
    assert _texts(await read_session(vibe_client, sid)) == [
        "original user prompt",
        "Ack",
    ]

    await stop_session(vibe_client, sid)
    for _ in range(50):
        if notif_marker.exists() and end_marker.exists():
            break
        await asyncio.sleep(0.1)

    assert notif_marker.read_text(encoding="utf-8") == "notified"
    assert end_marker.read_text(encoding="utf-8") == "ended"


def _child_updates(messages: Sequence[object]) -> list[dict[str, Any]]:
    return [
        cast(Any, message).params["childSession"]
        for message in messages
        if getattr(message, "method", None) == "session/childSessionUpdated"
    ]


@pytest.mark.asyncio
async def test_a_subagent_shows_under_its_name_with_its_spawn_card(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The subagent panel names a subagent as its spawn did, and the spawn is a
    subagent card the client attaches the subagent's result to by that name, as
    on a local Session.
    """

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    incoming = vibe_client.incoming()
    messages: list[object] = []

    async def collect() -> None:
        async for message in incoming:
            messages.append(message)

    collecting = asyncio.create_task(collect())

    # Do
    try:
        await _run_turn(vibe_client, session_id, "delegate")
        await _settled(vibe_client, session_id)
        read = await read_session(vibe_client, session_id)
    finally:
        collecting.cancel()
        with suppress(asyncio.CancelledError):
            await collecting
        await incoming.aclose()

    # Assert
    [child] = read.state.child_sessions
    assert (child.name, child.agent_type, child.agent_path) == (
        "helper",
        "generic",
        "/root/helper",
    )
    updates = _child_updates(messages)
    assert updates
    assert {update["name"] for update in updates} == {"helper"}
    [spawn] = [
        entry.model_dump(by_alias=True, mode="json")
        for entry in read.state.history or []
        if getattr(getattr(entry, "detail", None), "tool_name", None) == "agents.spawn"
    ]
    assert spawn["detail"]["kind"] == "subagent"
    assert spawn["detail"]["agentName"] == "helper"
    assert spawn["detail"]["input"] == {"task": "child task", "agent": "generic"}
    assert spawn["state"]["display"]["message"] == "helper"


@pytest.mark.asyncio
async def test_reading_the_subagents_reports_each_ones_status_spawn_usage_and_steps(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """``session/subagents/read``, the subagents ``vibe -p`` exports, lists a
    target Session's subagents as it lists a local Session's.
    """
    # Prepare
    child_started, child_release = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=child_release
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)

    # Do
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    while_running = await vibe_client.request(
        "session/subagents/read", {"sessionId": session_id}
    )
    child_release.set()
    await _settled(vibe_client, session_id)
    read = await vibe_client.request(
        "session/subagents/read", {"sessionId": session_id}
    )

    # Assert
    assert [run["status"] for run in while_running["subagents"]] == ["running"]
    [run] = read["subagents"]
    [child] = (await read_session(vibe_client, session_id)).state.child_sessions
    assert run["sessionId"] == child.id
    assert run["parentSessionId"] == run["rootSessionId"] == session_id
    assert run["name"] == "helper"
    assert run.get("agentType") is None
    assert run["status"] == "idle"
    # The spawn ran in the root's program, as on a local Session.
    assert run["spawnCallId"].startswith("typescript:")
    assert run["spawnActionId"]
    assert run["sessionDir"] == str(tmp_path / "sessions" / "unified" / child.id)
    assert run["usage"] == {
        "inputTokens": 100,
        "outputTokens": 50,
        "cachedInputTokens": 0,
        "totalTokens": 150,
    }
    assert run["steps"] == 1
    assert run["model"] == "mistral-vibe-cli-latest"
    assert run["costUsd"] is not None


@pytest.mark.asyncio
async def test_a_subagents_transcript_reads_by_its_session_id(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Opening a subagent in the CLI reads its Session by its ID: its root's
    adapter answers, as on a local Session.
    """

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    [child] = (await read_session(vibe_client, session_id)).state.child_sessions

    # Do
    read = SessionReadResponse.model_validate(
        await vibe_client.request(
            "session/read",
            {
                "sessionId": child.id,
                "history": {"cursor": None, "limit": 50, "direction": "backward"},
                "turns": None,
            },
        )
    )

    # Assert
    assert read.state.session.id == child.id
    assert "child done" in _texts(read)


@pytest.mark.asyncio
async def test_a_running_subagent_is_interrupted_by_its_session_id(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """Vibe Desktop stops a subagent with ``turn/interrupt`` under its own ID."""
    # Prepare
    child_started, never = asyncio.Event(), asyncio.Event()

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_gated_mistral_response(
                "child done", started=child_started, release=never
            )
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await asyncio.wait_for(child_started.wait(), timeout=10)
    [child] = (await read_session(vibe_client, session_id)).state.child_sessions
    status = (await read_session(vibe_client, child.id)).state.session.status
    assert status.type == "running"

    # Do
    interrupted = await vibe_client.request(
        "turn/interrupt",
        TurnInterruptParams(
            session_id=child.id, expected_turn_id=status.active_turn_id
        ),
    )
    await _settled(vibe_client, session_id)
    read = await vibe_client.request(
        "session/subagents/read", {"sessionId": session_id}
    )

    # Assert
    assert interrupted["accepted"] is True
    assert [run["status"] for run in read["subagents"]] == ["interrupted"]


@pytest.mark.asyncio
async def test_a_resumed_subagent_refuses_a_turn_as_its_roots_to_run(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    """After a resume, a subagent is still its root's: as on a local Session,
    a client's Turn on it is forbidden, not a Session that is not found.
    """

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            return backend_contract_mistral_response("child done")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    [child] = (await read_session(vibe_client, session_id)).state.child_sessions
    await stop_session(vibe_client, session_id)

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        transcript = await read_session(client, child.id)
        with pytest.raises(AppServerResponseError) as refused:
            await client.request(
                "turn/start",
                TurnStartParams(
                    session_id=child.id, message=[TextContentBlock(text="hi")]
                ),
            )

    # Assert
    assert "child done" in _texts(transcript)
    assert refused.value.error.code == ProtocolErrorCode.FORBIDDEN
    assert refused.value.error.data == {
        "reason": "child_model_owned",
        "sessionId": child.id,
    }


@pytest.mark.asyncio
async def test_a_subagents_approval_a_client_cannot_show_is_denied(
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
    workspace: Path,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A client without approval prompts gets none: the subagent's call is
    denied and it ends, rather than waiting on a prompt nobody sees.
    """

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child done")
            return _bash_call(backend_contract_mistral_response, "echo ran > child.txt")
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(callback_kinds=[]),
        process_services=process_services,
    )

    # Do
    try:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "delegate")
        await _settled(client, session_id)
    finally:
        await client.close()

    # Assert
    assert not (workspace / "child.txt").exists()


def _user_messages(read: SessionReadResponse) -> list[PublicMessageEntry]:
    return [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicMessageEntry) and entry.role == "user"
    ]


def _last_sent_user_content(model: respx.Route) -> str:
    sent = json.loads(model.calls.last.request.content)["messages"]
    return next(m["content"] for m in reversed(sent) if m["role"] == "user")


@pytest.mark.asyncio
async def test_a_desktop_message_with_an_attachment_keeps_its_display_parts(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Seen"))
    notes = workspace / "notes.txt"
    notes.write_text("notes", encoding="utf-8")
    attachment: dict[str, JsonValue] = {
        "type": "attachment",
        "fileId": "file-1",
        "name": "notes.txt",
        "mimeType": "text/plain",
        "size": 5,
        "attachmentMessageIdempotencyKey": "key-1",
    }
    params = TurnStartParams.model_validate({
        "sessionId": session_id,
        "message": [
            {"type": "text", "text": "read this"},
            {
                "type": "resource",
                "resource": {
                    "kind": "link",
                    "uri": notes.as_uri(),
                    "name": "notes.txt",
                    "mediaType": "text/plain",
                    "size": 5,
                },
            },
        ],
        "userDisplayContent": {
            "version": "1",
            "host": "code-local",
            "content": [{"type": "text", "text": "read this"}, attachment],
        },
    })

    # Do
    await vibe_client.request("turn/start", params)
    await until_idle(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    [message] = _user_messages(read)
    assert message.user_display_content is not None
    assert message.user_display_content.content == [
        {"type": "text", "text": "read this"},
        attachment,
    ]


@pytest.mark.asyncio
async def test_a_queued_prompt_keeps_its_collapsed_paste_and_plugin_chip(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The CLI enqueues its prompts; its paste and chip read back as sent."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("ok"))
    paste: dict[str, JsonValue] = {
        "type": "vibe.collapsed_paste",
        "start": 6,
        "chars": 5,
        "hash": "abc",
        "pasted": 1,
    }
    mention: dict[str, JsonValue] = {"type": "vibe.plugin_mention", "name": "absent"}
    entry_id = str(uuid.uuid4())

    # Do
    await vibe_client.request(
        "session/turn/enqueue",
        TurnEnqueueParams.model_validate({
            "sessionId": session_id,
            "idempotencyKey": entry_id,
            "entries": [
                {
                    "role": "user",
                    "entryId": entry_id,
                    "content": [{"type": "text", "text": "@absent hello"}],
                    "annotations": {
                        "vibe.userDisplayContent": {
                            "version": "1",
                            "host": "vibe",
                            "content": [paste, mention],
                        }
                    },
                }
            ],
        }),
    )
    await until_idle(vibe_client, session_id)

    # Assert
    [message] = _user_messages(await read_session(vibe_client, session_id))
    assert message.user_display_content is not None
    assert message.user_display_content.content == [paste, mention]


@pytest.mark.asyncio
async def test_a_loop_a_client_creates_shows_its_row_after_a_reopen(
    vibe_client: AppServerClient,
    session_id: str,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As a local Session keeps it in its history: the "Scheduled loop" row."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")

    # Do
    created = await vibe_client.request(
        "loops/create",
        LoopsCreateParams(session_id=session_id, interval="30s", prompt="check CI"),
    )
    live = await read_session(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    loop_id = LoopsCreateResponse.model_validate(created).loop.id
    for read in (live, reopened):
        effects = [
            entry.id
            for entry in read.state.history or []
            if isinstance(entry, PublicEffectEntry)
        ]
        assert effects == [f"loop-created-{loop_id}"]


@pytest.mark.asyncio
async def test_a_due_loop_fires_on_a_target_session_as_its_prompt_and_rewinds(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    created = await vibe_client.request(
        "loops/create",
        LoopsCreateParams(session_id=session_id, interval="30s", prompt="check CI"),
    )
    loop_id = LoopsCreateResponse.model_validate(created).loop.id
    await stop_session(vibe_client, session_id)
    loops = session_folder / "scheduled-loops.json"
    saved = json.loads(loops.read_text(encoding="utf-8"))
    saved["loops"][0]["next_fire_at"] = time.time() - 1
    loops.write_text(json.dumps(saved), encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        async with asyncio.timeout(5):
            while (
                len(_user_messages(read := await read_session(client, session_id))) < 2
            ):
                await asyncio.sleep(0.02)
        await until_idle(client, session_id)
        fired = _user_messages(read)[-1]
        rewound = SessionRewindResponse.model_validate(
            await client.request(
                "session/rewind",
                SessionRewindParams(
                    session_id=session_id,
                    entry_id=fired.id,
                    inplace=True,
                    restore_files=False,
                ),
            )
        )

    # Assert
    assert [b.text for b in fired.content if isinstance(b, TextContentBlock)] == [
        "check CI"
    ]
    assert fired.source == "turn_start"
    assert fired.user_display_content is not None
    [marker] = fired.user_display_content.content
    assert (marker["type"], marker["loopId"]) == ("vibe.scheduled_loop", loop_id)
    assert _last_sent_user_content(target_model) == "check CI"
    assert rewound.message == "check CI"
    assert [
        entry.text
        for entry in rewound.state.history or []
        if isinstance(entry, PublicMessageEntry)
    ] == ["hi", "Done"]


@pytest.mark.asyncio
async def test_creating_a_loop_on_an_ephemeral_target_session_promotes_and_schedules_it(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Do
    created = LoopsCreateResponse.model_validate(
        await vibe_client.request(
            "loops/create",
            LoopsCreateParams(session_id=session_id, interval="5m", prompt="check CI"),
        )
    )
    listed = LoopsListResponse.model_validate(
        await vibe_client.request("loops/list", LoopsListParams(session_id=session_id))
    )
    await stop_session(vibe_client, session_id)
    loops = session_folder / "scheduled-loops.json"
    saved = json.loads(loops.read_text(encoding="utf-8"))
    saved["loops"][0]["next_fire_at"] = time.time() - 1
    loops.write_text(json.dumps(saved), encoding="utf-8")

    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened_loops = LoopsListResponse.model_validate(
            await client.request("loops/list", LoopsListParams(session_id=session_id))
        )
        async with asyncio.timeout(5):
            while (
                len(_user_messages(read := await read_session(client, session_id))) < 1
            ):
                await asyncio.sleep(0.02)
        await until_idle(client, session_id)

    # Assert
    assert [loop.id for loop in listed.loops] == [created.loop.id]
    assert [loop.id for loop in reopened_loops.loops] == [created.loop.id]
    assert _last_sent_user_content(target_model) == "check CI"
    assert [
        b.text
        for b in _user_messages(read)[0].content
        if isinstance(b, TextContentBlock)
    ] == ["check CI"]


@pytest.mark.asyncio
async def test_the_cron_tool_is_exposed_and_schedules_a_loop_on_a_target_session(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "cron",
                {"action": "schedule", "interval_seconds": 300, "prompt": "check CI"},
            ),
            backend_contract_mistral_response("Scheduled"),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(vibe_client, session_id, "/loop 5m check CI")
    listed = LoopsListResponse.model_validate(
        await vibe_client.request("loops/list", LoopsListParams(session_id=session_id))
    )
    await stop_session(vibe_client, session_id)
    loops = session_folder / "scheduled-loops.json"
    saved = json.loads(loops.read_text(encoding="utf-8"))
    saved["loops"][0]["next_fire_at"] = time.time() - 1
    loops.write_text(json.dumps(saved), encoding="utf-8")

    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        async with asyncio.timeout(5):
            while (
                len(_user_messages(read := await read_session(client, session_id))) < 2
            ):
                await asyncio.sleep(0.02)
        await until_idle(client, session_id)

    # Assert
    first_request = json.loads(target_model.calls[0].request.content)
    tool_names = [
        tool["function"]["name"]
        for tool in first_request.get("tools", [])
        if tool.get("type") == "function"
    ]
    assert "cron" in tool_names
    assert len(listed.loops) == 1
    assert listed.loops[0].prompt == "check CI"
    assert listed.loops[0].interval_seconds == 300
    assert _last_sent_user_content(target_model) == "check CI"
    assert [
        b.text
        for b in _user_messages(read)[-1].content
        if isinstance(b, TextContentBlock)
    ] == ["check CI"]


# A valid 1x1 PNG.
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)
_IMAGE_PART: dict[str, JsonValue] = {
    "type": "attachment",
    "fileId": "file-2",
    "name": "shot.png",
    "mimeType": "image/png",
    "size": len(_PNG),
    "attachmentMessageIdempotencyKey": "key-2",
}


def _desktop_image_turn(session_id: str, image: Path) -> TurnStartParams:
    """A Desktop message with an image it names by its file path."""
    return TurnStartParams.model_validate({
        "sessionId": session_id,
        "message": [
            {"type": "text", "text": "what is this?"},
            {
                "type": "image",
                "attachment": {
                    "source": {"kind": "file", "path": str(image)},
                    "alias": "shot.png",
                    "mimeType": "image/png",
                },
            },
        ],
        "userDisplayContent": {
            "version": "1",
            "host": "code-local",
            "content": [{"type": "text", "text": "what is this?"}, _IMAGE_PART],
        },
    })


def _image_url(value: str | dict[str, str]) -> str:
    return value if isinstance(value, str) else value["url"]


def _sent_images(model: respx.Route) -> list[str]:
    """The image URLs of the user messages the model last received."""
    sent = json.loads(model.calls.last.request.content)["messages"]
    return [
        _image_url(part["image_url"])
        for message in sent
        if message["role"] == "user" and isinstance(message["content"], list)
        for part in message["content"]
        if part["type"] == "image_url"
    ]


_PNG_DATA_URL = "data:image/png;base64," + base64.b64encode(_PNG).decode("ascii")


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_desktop_image_named_by_its_path_reaches_the_model_and_survives_a_reopen(
    monkeypatch: pytest.MonkeyPatch,
    seeing_model: None,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """A Desktop image named by its path reaches the model and reads back after a reopen."""
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    target_model.mock(return_value=backend_contract_mistral_response("A dot"))
    image = workspace / "shot.png"
    image.write_bytes(_PNG)

    # Do
    async with _another_client(process_services) as client:
        session_id = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        ).state.session.id
        await client.request("turn/start", _desktop_image_turn(session_id, image))
        await until_idle(client, session_id)
        await stop_session(client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    assert _sent_images(target_model) == [_PNG_DATA_URL]
    [message] = _user_messages(read)
    assert message.user_display_content is not None
    assert message.user_display_content.content == [
        {"type": "text", "text": "what is this?"},
        _IMAGE_PART,
    ]
    [stored] = [b for b in message.content if isinstance(b, ImageContentBlock)]
    if runtime == "target":
        assert stored.attachment.source == InlineImageSource(
            data=base64.b64encode(_PNG).decode("ascii")
        )


@pytest.mark.asyncio
async def test_a_queued_image_named_by_its_path_reaches_the_model(
    seeing_model: None,
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A queued prompt that names its image by path sends the image's pixels."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("A dot"))
    image = workspace / "shot.png"
    image.write_bytes(_PNG)

    # Do
    await vibe_client.request(
        "session/turn/enqueue",
        TurnEnqueueParams.model_validate({
            "sessionId": session_id,
            "entries": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "what is this?"},
                        {
                            "type": "image",
                            "uri": image.as_uri(),
                            "mediaType": "image/png",
                        },
                    ],
                }
            ],
        }),
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert _sent_images(target_model) == [_PNG_DATA_URL]


async def _send_image_from_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
    *,
    access_root: bool,
) -> Exception | None:
    """Send a message that names a PNG in a folder beside the workspace, which
    is an access root of the Session if ``access_root``; the error it is
    refused with, if any.
    """
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    target_model.mock(return_value=backend_contract_mistral_response("A dot"))
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    image = folder / "shot.png"
    image.write_bytes(_PNG)
    async with _another_client(process_services) as client:
        session_id = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(
                        cwd=str(workspace),
                        access_roots=[str(folder)] if access_root else [],
                    )
                ),
            )
        ).state.session.id
        try:
            await client.request("turn/start", _desktop_image_turn(session_id, image))
        except AppServerResponseError as exc:
            return exc
        await until_idle(client, session_id)
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_an_image_file_outside_the_workspace_roots_is_refused_as_on_the_local_runtime(
    monkeypatch: pytest.MonkeyPatch,
    seeing_model: None,
    tmp_path: Path,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """An image outside the Session's roots is refused before the model is called."""
    # Do
    error = await _send_image_from_elsewhere(
        monkeypatch,
        tmp_path,
        workspace,
        process_services,
        target_model,
        backend_contract_mistral_response,
        runtime,
        access_root=False,
    )

    # Assert
    assert isinstance(error, AppServerResponseError)
    assert error.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert "outside the workspace" in error.error.message
    assert not target_model.called


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_an_image_file_in_an_access_root_reaches_the_model(
    monkeypatch: pytest.MonkeyPatch,
    seeing_model: None,
    tmp_path: Path,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """An image in an access root of the Session reaches the model."""
    # Do
    error = await _send_image_from_elsewhere(
        monkeypatch,
        tmp_path,
        workspace,
        process_services,
        target_model,
        backend_contract_mistral_response,
        runtime,
        access_root=True,
    )

    # Assert
    assert error is None
    assert _sent_images(target_model) == [_PNG_DATA_URL]


@pytest.mark.asyncio
async def test_a_queued_image_file_outside_the_workspace_roots_is_refused_at_enqueue(
    seeing_model: None,
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    target_model: respx.Route,
) -> None:
    """A queued image outside the Session's roots is refused at enqueue."""
    # Prepare
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    image = folder / "shot.png"
    image.write_bytes(_PNG)

    # Do
    error = await refused(
        vibe_client.request(
            "session/turn/enqueue", _image_enqueue(session_id, str(image), "image/png")
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert "outside the workspace" in error.message
    assert not (await read_session(vibe_client, session_id)).state.turn_queue.items
    assert not target_model.called


@pytest.mark.asyncio
async def test_an_image_file_that_cannot_be_read_is_refused_before_the_model_is_called(
    seeing_model: None,
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
) -> None:
    """A Desktop image whose file is missing is refused, naming the file."""
    # Do
    error = await refused(
        vibe_client.request(
            "turn/start", _desktop_image_turn(session_id, workspace / "gone.png")
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert "gone.png" in error.message
    assert not target_model.called


def _image_enqueue(
    session_id: str, uri: str, media_type: str | None
) -> TurnEnqueueParams:
    return TurnEnqueueParams.model_validate({
        "sessionId": session_id,
        "entries": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "what is this?"},
                    {"type": "image", "uri": uri, "mediaType": media_type},
                ],
            }
        ],
    })


@pytest.mark.asyncio
async def test_a_prompt_queued_behind_a_turn_reads_its_image_file_when_its_turn_starts(
    seeing_model: None,
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    waiting_turn: tuple[str, str],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A prompt queued behind a running Turn sends its image's pixels when its Turn starts."""
    # Prepare
    _, callback_id = waiting_turn
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("Done"),
            backend_contract_mistral_response("A dot"),
        ]
    )
    image = workspace / "shot.png"
    image.write_bytes(_PNG)

    # Do
    queued = TurnEnqueueResponse.model_validate(
        await vibe_client.request(
            "session/turn/enqueue", _image_enqueue(session_id, str(image), "image/png")
        )
    )
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "approve")
    )
    # The first Turn's two requests (``waiting_turn`` makes the first), then the
    # queued Turn's: between the Turns the Session reads as idle, with the first
    # Turn last.
    async with asyncio.timeout(10):
        while len(target_model.calls) < 3:
            await asyncio.sleep(0.02)
    await until_idle(vibe_client, session_id)

    # Assert
    assert queued.waits is True
    assert _sent_images(target_model) == [_PNG_DATA_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "content", "media_type"),
    [
        pytest.param("gone.png", None, "image/png", id="missing"),
        pytest.param("notes.txt", b"notes", "text/plain", id="not-an-image"),
        pytest.param("huge.png", b"x" * (MAX_IMAGE_BYTES + 1), "image/png", id="huge"),
    ],
)
async def test_a_queued_image_file_that_cannot_be_sent_is_refused_at_enqueue(
    seeing_model: None,
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    name: str,
    content: bytes | None,
    media_type: str,
) -> None:
    """A queued image file that is missing, not an image or too big is refused at enqueue."""
    # Prepare
    path = workspace / name
    if content is not None:
        path.write_bytes(content)

    # Do
    error = await refused(
        vibe_client.request(
            "session/turn/enqueue", _image_enqueue(session_id, str(path), media_type)
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    queue = (await read_session(vibe_client, session_id)).state.turn_queue
    assert not queue.items
    assert not queue.paused
    assert not target_model.called


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("uri", "media_type", "message"),
    [
        pytest.param(
            "https://example.com/shot.png", "image/png", "is not local", id="url"
        ),
        pytest.param(
            "ftp://example.com/shot.png", "image/png", "is not local", id="scheme"
        ),
        pytest.param("shot:v2.png", "image/png", "is not local", id="colon-name"),
        pytest.param("/tmp/shot.png", None, "no media type", id="no-media-type"),
        pytest.param("data:image/png,raw", "image/png", "not base64", id="not-base64"),
    ],
)
async def test_a_queued_image_the_prompt_queue_cannot_start_is_refused_at_enqueue(
    seeing_model: None,
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    uri: str,
    media_type: str | None,
    message: str,
) -> None:
    """A queued image the app server's queue cannot promote to a Turn is refused at enqueue."""
    # Do
    error = await refused(
        vibe_client.request(
            "session/turn/enqueue", _image_enqueue(session_id, uri, media_type)
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert message in error.message
    queue = (await read_session(vibe_client, session_id)).state.turn_queue
    assert not queue.items
    assert not queue.paused
    assert not target_model.called


@pytest.mark.asyncio
async def test_a_queued_image_in_the_home_folder_is_read_when_its_turn_starts(
    seeing_model: None,
    monkeypatch: pytest.MonkeyPatch,
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A path that starts with ``~/`` is accepted at enqueue and read at the start."""
    # Prepare
    home = workspace / "home"
    home.mkdir()
    (home / "shot.png").write_bytes(_PNG)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    target_model.mock(return_value=backend_contract_mistral_response("A dot"))

    # Do
    await vibe_client.request(
        "session/turn/enqueue", _image_enqueue(session_id, "~/shot.png", "image/png")
    )
    await until_idle(vibe_client, session_id)

    # Assert
    assert _sent_images(target_model) == [_PNG_DATA_URL]


def _set_image_models(config_dir: Path, *, active_sees: bool) -> None:
    """Two models on one provider; the active one reads images if ``active_sees``."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"] = [
        {
            "name": "mistral-vibe-cli-latest",
            "provider": "mistral",
            "alias": "blind",
            "supports_images": active_sees,
        },
        {
            "name": "mistral-medium-latest",
            "provider": "mistral",
            "alias": "sees",
            "supports_images": True,
        },
    ]
    config["active_model"] = "blind"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture
def seeing_model(config_dir: Path) -> None:
    _set_image_models(config_dir, active_sees=True)


@pytest.fixture
def blind_model(config_dir: Path) -> None:
    """The active model reads no images; a vision model describes them."""
    _set_image_models(config_dir, active_sees=False)


@pytest.mark.asyncio
async def test_a_described_desktop_image_keeps_its_attachment_and_hides_the_description(
    blind_model: None,
    monkeypatch: pytest.MonkeyPatch,
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    async def describe(**_: object) -> UtilityReply:
        return utility_reply("a red dot")

    monkeypatch.setattr(_vision, "complete_vision", describe)
    target_model.mock(return_value=backend_contract_mistral_response("A dot"))
    image = workspace / "shot.png"
    image.write_bytes(_PNG)

    # Do
    await vibe_client.request("turn/start", _desktop_image_turn(session_id, image))
    await until_idle(vibe_client, session_id)
    await stop_session(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    assert "a red dot" in _last_sent_user_content(target_model)
    [message] = _user_messages(read)
    assert message.user_display_content is not None
    assert message.user_display_content.content == [
        {"type": "text", "text": "what is this?"},
        _IMAGE_PART,
    ]


def _desktop_turn(
    session_id: str, text: str, notes: Path | None
) -> tuple[TurnStartParams, dict[str, Any]]:
    """A Desktop message, its file linked when ``notes`` is given, and the
    display content Desktop sends with it.
    """
    message: list[dict[str, Any]] = [{"type": "text", "text": text}]
    parts: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if notes is not None:
        message.append({
            "type": "resource",
            "resource": {
                "kind": "link",
                "uri": notes.as_uri(),
                "name": notes.name,
                "mediaType": "text/plain",
                "size": 5,
            },
        })
        parts.append({
            "type": "attachment",
            "fileId": "file-1",
            "name": notes.name,
            "mimeType": "text/plain",
            "size": 5,
            "attachmentMessageIdempotencyKey": "key-1",
        })
    display: dict[str, Any] = {"version": "1", "host": "code-local", "content": parts}
    params = TurnStartParams.model_validate({
        "sessionId": session_id,
        "message": message,
        "userDisplayContent": display,
    })
    return params, display


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", ["local", "target"])
async def test_a_reopened_desktop_message_reads_back_as_sent(
    monkeypatch: pytest.MonkeyPatch,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_persistent_config: None,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    runtime: str,
) -> None:
    """*Prepare*: A Session on the local or the target runtime.
    *Do*: Send a Desktop message with an attachment; reopen it in another app
        server.
    *Assert*: Its display content reads back exactly as Desktop sent it.
    """
    # Prepare
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if runtime == "target" else "false"
    )
    target_model.mock(return_value=backend_contract_mistral_response("Seen"))
    notes = workspace / "notes.txt"
    notes.write_text("notes", encoding="utf-8")

    # Do
    async with _another_client(process_services) as client:
        session_id = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        ).state.session.id
        params, display = _desktop_turn(session_id, "read this", notes)
        await client.request("turn/start", params)
        await until_idle(client, session_id)
        await stop_session(client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        read = await read_session(client, session_id)

    # Assert
    [message] = _user_messages(read)
    assert message.user_display_content is not None
    assert message.user_display_content.model_dump() == display


@pytest.mark.asyncio
async def test_a_subagents_process_is_listed_followed_and_stopped_by_its_session_id(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The CLI shows and stops a subagent's background process through the
    subagent's Session ID, as on a local Session.
    """
    # Prepare
    session_id = process_session

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child started it")
            return _start_process_call(backend_contract_mistral_response)
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, session_id, "delegate")
    await _settled(vibe_client, session_id)
    [child] = (await read_session(vibe_client, session_id)).state.child_sessions

    # Do
    [listed] = (await read_session(vibe_client, child.id)).state.background_processes
    output = b""
    cursor = 0
    async with asyncio.timeout(10):
        while b"ready" not in output:
            page = await _process_output(
                vibe_client,
                child.id,
                listed.process_id,
                cursor=cursor,
                from_end=cursor == 0,
            )
            output += base64.b64decode(page.output_base64)
            cursor = page.next_cursor
    stopped = BackgroundProcessStopResponse.model_validate(
        await vibe_client.request(
            "session/backgroundProcess/stop",
            BackgroundProcessStopParams(
                session_id=child.id, process_id=listed.process_id
            ),
        )
    )
    async with asyncio.timeout(5):
        while (
            after := (await read_session(vibe_client, child.id)).state
        ).background_processes[0].status == "running":
            await asyncio.sleep(0.05)

    # Assert
    assert (listed.command, listed.status) == (_DEV_SERVER, "running")
    assert output == b"ready on :3000\r\n"
    assert stopped.status == "stopped"
    assert [process.status for process in after.background_processes] == ["stopped"]


@pytest.mark.asyncio
async def test_another_roots_subagent_process_is_not_found(
    vibe_client: AppServerClient,
    process_session: str,
    process_services: ProcessServices,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A Session reaches only its own subagents' processes, not those of
    another root in the same store.
    """

    # Prepare
    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            if _has_tool_result(request):
                return backend_contract_mistral_response("child started it")
            return _start_process_call(backend_contract_mistral_response)
        if _has_tool_result(request):
            return backend_contract_mistral_response("delegated")
        return _spawn_call(backend_contract_mistral_response)

    target_model.mock(side_effect=answer)
    await _run_turn(vibe_client, process_session, "delegate")
    await _settled(vibe_client, process_session)
    async with _another_client(process_services) as other:
        other_root = await _start_auto_approved(other, workspace)
        try:
            await _run_turn(other, other_root, "delegate")
            await _settled(other, other_root)
            [child] = (await read_session(other, other_root)).state.child_sessions
            [process] = (await read_session(other, child.id)).state.background_processes

            # Do
            output = await refused(
                vibe_client.request(
                    "session/backgroundProcess/output",
                    BackgroundProcessOutputParams(
                        session_id=child.id,
                        process_id=process.process_id,
                        from_end=True,
                        cursor=0,
                        wait_ms=0,
                        max_bytes=64_000,
                    ),
                )
            )
            stop = await refused(
                vibe_client.request(
                    "session/backgroundProcess/stop",
                    BackgroundProcessStopParams(
                        session_id=child.id, process_id=process.process_id
                    ),
                )
            )
            [after] = (await read_session(other, child.id)).state.background_processes
        finally:
            await other.request(
                "session/delete", SessionDeleteParams(session_id=other_root)
            )

    # Assert
    assert (output.code, stop.code) == (
        ProtocolErrorCode.NOT_FOUND,
        ProtocolErrorCode.NOT_FOUND,
    )
    assert after.status == "running"


@pytest.mark.asyncio
async def test_in_place_rewind_on_a_target_session_truncates_history_and_keeps_session_id(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first reply"),
            backend_contract_mistral_response("second reply"),
            backend_contract_mistral_response("revised reply"),
        ]
    )
    await _run_turn(vibe_client, session_id, "first prompt")
    await _run_turn(vibe_client, session_id, "second prompt")
    history = (await read_session(vibe_client, session_id)).state.history or []
    second_user = next(
        entry
        for entry in history
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and entry.text == "second prompt"
    )

    # Do
    preview = SessionRewindReadResponse.model_validate(
        await vibe_client.request(
            "session/rewind/read",
            SessionRewindReadParams(session_id=session_id, entry_id=second_user.id),
        )
    )
    rewound = SessionRewindResponse.model_validate(
        await vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=second_user.id,
                inplace=True,
                restore_files=False,
            ),
        )
    )
    await _run_turn(vibe_client, session_id, "revised prompt")
    after = await read_session(vibe_client, session_id)

    # Assert
    assert preview.has_file_changes is False
    assert preview.paths == []
    assert rewound.message == "second prompt"
    assert rewound.state.session.id == session_id
    rewound_texts = [
        entry.text
        for entry in (rewound.state.history or [])
        if isinstance(entry, PublicMessageEntry)
    ]
    assert rewound_texts == ["first prompt", "first reply"]
    after_texts = [
        entry.text
        for entry in (after.state.history or [])
        if isinstance(entry, PublicMessageEntry)
    ]
    assert after_texts == [
        "first prompt",
        "first reply",
        "revised prompt",
        "revised reply",
    ]


@pytest.mark.asyncio
async def test_a_rewind_into_a_new_session_leaves_the_target_source_whole(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session ran two Turns.
    *Do*: Rewind it into a new Session at the second prompt, then run a Turn in
    the new Session and one in the source.
    *Assert*: The new target Session holds the first Turn only and takes PR
    auto-fix over, the source keeps both Turns, and each continues on its own
    history.
    """
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first reply"),
            backend_contract_mistral_response("second reply"),
            backend_contract_mistral_response("revised reply"),
            backend_contract_mistral_response("third reply"),
        ]
    )
    await _run_turn(vibe_client, session_id, "first prompt")
    await _run_turn(vibe_client, session_id, "second prompt")
    second = _user_entry_id(
        await read_session(vibe_client, session_id), "second prompt"
    )
    index = subscription_index()
    await index.claim(session_id, "github.com/o/r/pull/1")

    # Do
    rewound = SessionRewindResponse.model_validate(
        await vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=second,
                inplace=False,
                restore_files=False,
            ),
        )
    )
    fork_id = rewound.state.session.id
    owners = await index.owners()
    await _run_turn(vibe_client, fork_id, "revised prompt")
    fork = await read_session(vibe_client, fork_id)
    await _resume(vibe_client, session_id)
    await _run_turn(vibe_client, session_id, "third prompt")
    source = await read_session(vibe_client, session_id)

    # Assert
    assert rewound.message == "second prompt"
    assert fork_id != session_id
    assert _texts(SessionReadResponse(state=rewound.state)) == [
        "first prompt",
        "first reply",
    ]
    assert _meta(tmp_path / "sessions" / "unified" / fork_id)["runtime"] == "target"
    assert owners == {"github.com/o/r/pull/1": fork_id}
    assert _texts(fork) == [
        "first prompt",
        "first reply",
        "revised prompt",
        "revised reply",
    ]
    assert _texts(source) == [
        "first prompt",
        "first reply",
        "second prompt",
        "second reply",
        "third prompt",
        "third reply",
    ]


@pytest.mark.asyncio
async def test_a_refused_rewind_into_a_new_session_leaves_no_target_fork(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session compacted after its first Turn.
    *Do*: Rewind it into a new Session at its first prompt.
    *Assert*: Refused as an in-place rewind would be, and no new Session is
    left: the source keeps its pull requests' auto-fix.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    await vibe_client.request(
        "session/compact", SessionCompactParams(session_id=session_id)
    )
    await _run_turn(vibe_client, session_id, "third")
    first = _user_entry_id(await read_session(vibe_client, session_id), "first")
    index = subscription_index()
    await index.claim(session_id, "github.com/o/r/pull/1")

    # Do
    error = await refused(
        vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=first,
                inplace=False,
                restore_files=False,
            ),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {
        "harnessCode": "rewind_rejected",
        "reason": "before_compaction",
    }
    assert [
        folder.name
        for folder in (tmp_path / "sessions" / "unified").iterdir()
        if folder.is_dir()
    ] == [session_id]
    assert await index.owners() == {"github.com/o/r/pull/1": session_id}
    assert _texts(await read_session(vibe_client, session_id))[-2:] == ["third", "Done"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inplace", [True, False], ids=["in place", "into a new session"]
)
async def test_rewind_on_a_target_session_restores_written_files(
    vibe_client: AppServerClient,
    process_session: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    inplace: bool,
) -> None:
    # Prepare
    session_id = process_session
    note = workspace / "note.txt"
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_write_v1",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({
                                "path": str(note),
                                "content": "v1\n",
                            }),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("Created note.txt."),
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": "call_write_v2",
                        "type": "function",
                        "function": {
                            "name": "write_file",
                            "arguments": json.dumps({
                                "path": str(note),
                                "content": "v2\n",
                            }),
                        },
                    }
                ],
            ),
            backend_contract_mistral_response("Updated note.txt."),
        ]
    )
    await _run_turn(vibe_client, session_id, "create note.txt")
    assert note.read_text(encoding="utf-8") == "v1\n"
    await _run_turn(vibe_client, session_id, "update note.txt")
    assert note.read_text(encoding="utf-8") == "v2\n"
    history = (await read_session(vibe_client, session_id)).state.history or []
    second_user = next(
        entry
        for entry in history
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and entry.text == "update note.txt"
    )

    # Do
    preview = SessionRewindReadResponse.model_validate(
        await vibe_client.request(
            "session/rewind/read",
            SessionRewindReadParams(session_id=session_id, entry_id=second_user.id),
        )
    )
    rewound = SessionRewindResponse.model_validate(
        await vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=second_user.id,
                inplace=inplace,
                restore_files=True,
            ),
        )
    )

    # Assert
    assert preview.has_file_changes is True
    assert preview.paths == [str(note.resolve())]
    assert rewound.restore_errors == []
    assert rewound.restored_paths == [str(note.resolve())]
    assert note.read_text(encoding="utf-8") == "v1\n"


_ORIGINAL_NOTE = "alpha\nbeta\n"


def _first_touch_edit(path: Path) -> tuple[str, dict[str, Any], str]:
    return (
        "edit",
        {"file_path": str(path), "old_string": "beta", "new_string": "gamma"},
        "alpha\ngamma\n",
    )


def _first_touch_overwrite(path: Path) -> tuple[str, dict[str, Any], str]:
    return ("write_file", {"path": str(path), "content": "rewritten\n"}, "rewritten\n")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_touch",
    [_first_touch_edit, _first_touch_overwrite],
    ids=["edit", "write_file overwrite"],
)
@pytest.mark.parametrize(
    "inplace", [True, False], ids=["in place", "into a new session"]
)
async def test_rewind_on_a_target_session_restores_a_file_the_turn_changed_first(
    vibe_client: AppServerClient,
    process_session: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    first_touch: Callable[[Path], tuple[str, dict[str, Any], str]],
    inplace: bool,
) -> None:
    """A pre-existing file's first change in a Turn is rewound to its original text."""
    # Prepare
    session_id = process_session
    note = workspace / "note.txt"
    note.write_text(_ORIGINAL_NOTE, encoding="utf-8")
    tool_name, arguments, changed = first_touch(note)
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, tool_name, arguments),
            backend_contract_mistral_response("Changed note.txt."),
        ]
    )
    await _run_turn(vibe_client, session_id, "change note.txt")
    assert note.read_text(encoding="utf-8") == changed
    user_entry_id = _user_entry_id(
        await read_session(vibe_client, session_id), "change note.txt"
    )

    # Do
    preview = SessionRewindReadResponse.model_validate(
        await vibe_client.request(
            "session/rewind/read",
            SessionRewindReadParams(session_id=session_id, entry_id=user_entry_id),
        )
    )
    rewound = SessionRewindResponse.model_validate(
        await vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=user_entry_id,
                inplace=inplace,
                restore_files=True,
            ),
        )
    )

    # Assert
    assert preview.has_file_changes is True
    assert preview.paths == [str(note.resolve())]
    assert rewound.restore_errors == []
    assert rewound.restored_paths == [str(note.resolve())]
    assert note.read_text(encoding="utf-8") == _ORIGINAL_NOTE


@pytest.mark.asyncio
async def test_an_edit_on_a_target_session_shows_its_diff(
    vibe_client: AppServerClient,
    process_session: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """A target ``edit`` reads back as a file edit with its replaced text."""
    # Prepare
    session_id = process_session
    note = workspace / "note.txt"
    note.write_text(_ORIGINAL_NOTE, encoding="utf-8")
    tool_name, arguments, _ = _first_touch_edit(note)
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, tool_name, arguments),
            backend_contract_mistral_response("Edited note.txt."),
        ]
    )
    await _run_turn(vibe_client, session_id, "edit note.txt")

    # Do
    read = await read_session(vibe_client, session_id)

    # Assert
    effect = next(
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicEffectEntry)
    )
    assert isinstance(effect.detail, FileEditEffectDetail)
    assert isinstance(effect.state, CompletedEffectState)
    output = FileEditEffectOutput.model_validate(effect.state.output)
    assert [
        (occurrence.old_text, occurrence.new_text) for occurrence in output.occurrences
    ] == [("beta\n", "gamma\n")]
    assert output.previous_content == _ORIGINAL_NOTE


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inplace", [True, False], ids=["in place", "into a new session"]
)
async def test_rewind_on_a_target_session_restores_nothing_for_a_failed_edit(
    vibe_client: AppServerClient,
    process_session: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    inplace: bool,
) -> None:
    """A Turn whose only ``edit`` failed offers no file to restore."""
    # Prepare
    session_id = process_session
    note = workspace / "note.txt"
    note.write_text(_ORIGINAL_NOTE, encoding="utf-8")
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "edit",
                {"file_path": str(note), "old_string": "delta", "new_string": "gamma"},
            ),
            backend_contract_mistral_response("delta is not in note.txt."),
        ]
    )
    await _run_turn(vibe_client, session_id, "edit note.txt")
    read = await read_session(vibe_client, session_id)
    effect = next(
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicEffectEntry)
    )
    assert isinstance(effect.state, FailedEffectState)
    user_entry_id = _user_entry_id(read, "edit note.txt")

    # Do
    preview = SessionRewindReadResponse.model_validate(
        await vibe_client.request(
            "session/rewind/read",
            SessionRewindReadParams(session_id=session_id, entry_id=user_entry_id),
        )
    )
    rewound = SessionRewindResponse.model_validate(
        await vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=user_entry_id,
                inplace=inplace,
                restore_files=True,
            ),
        )
    )

    # Assert
    assert preview.has_file_changes is False
    assert preview.paths == []
    assert rewound.restore_errors == []
    assert rewound.restored_paths == []
    assert note.read_text(encoding="utf-8") == _ORIGINAL_NOTE


_SECOND_DEV_SERVER = "printf 'ready on :4000\\n'; sleep 31"


async def _listed_session_ids(client: AppServerClient) -> set[str]:
    return {row["id"] for row in (await client.request("session/list", {}))["items"]}


def _running_process_refusal(
    snapshot: Any,
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    running = [
        {"process_id": p.process_id, "command": p.command}
        for p in snapshot.state.background_processes
        if p.status == "running"
    ]
    return running, {
        "harnessCode": "background_processes_running",
        "reason": "background_processes_running",
        "details": {"reason": "background_processes_running", "processes": running},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inplace", [True, False], ids=["in place", "into a new session"]
)
async def test_rewind_on_a_target_session_refuses_or_stops_background_processes(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    inplace: bool,
) -> None:
    # Prepare
    session_id = process_session
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response, _DEV_SERVER),
            backend_contract_mistral_response("Started first"),
            _start_process_call(backend_contract_mistral_response, _SECOND_DEV_SERVER),
            backend_contract_mistral_response("Started second"),
            backend_contract_mistral_response("Third reply"),
        ]
    )
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    before = await read_session(vibe_client, session_id)
    running, expected_refusal = _running_process_refusal(before)
    by_command = {p["command"]: p["process_id"] for p in running}
    first_pid, second_pid = by_command[_DEV_SERVER], by_command[_SECOND_DEV_SERVER]
    second_user_id = _user_entry_id(before, "second")
    source_history_before = [entry.id for entry in (before.state.history or ())]
    sessions_before = await _listed_session_ids(vibe_client)

    # Do
    error = await refused(
        vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=second_user_id,
                inplace=inplace,
                restore_files=False,
            ),
        )
    )
    after_refusal = await read_session(vibe_client, session_id)
    sessions_after_refusal = await _listed_session_ids(vibe_client)
    rewound = SessionRewindResponse.model_validate(
        await vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=second_user_id,
                inplace=inplace,
                restore_files=False,
                stop_background_processes=True,
            ),
        )
    )
    target_session_id = rewound.state.session.id
    try:
        source_after = await read_session(vibe_client, session_id)
        await _run_turn(vibe_client, target_session_id, "third")
        next_prompt = _sent_conversation(target_model)
    finally:
        if target_session_id != session_id:
            await vibe_client.request(
                "session/delete", SessionDeleteParams(session_id=target_session_id)
            )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == expected_refusal
    assert all(p.status == "running" for p in after_refusal.state.background_processes)
    assert sessions_after_refusal == sessions_before
    assert rewound.message == "second"
    assert not any(p.status == "running" for p in rewound.state.background_processes)
    assert not any(
        p.status == "running" for p in source_after.state.background_processes
    )
    assert not any(
        isinstance(entry, PublicNoticeEntry)
        for entry in (source_after.state.history or ())
    )
    assert (target_session_id == session_id) is inplace
    if not inplace:
        assert [
            entry.id for entry in (source_after.state.history or ())
        ] == source_history_before
    assert (
        f"Background process {first_pid} was stopped when the conversation was "
        "rewound. Start it again if you still need it."
    ) in next_prompt
    assert second_pid not in next_prompt


@pytest.mark.asyncio
async def test_fork_rewind_stopping_background_processes_on_refused_anchor_leaves_source_running(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    session_id = process_session
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first reply"),
            backend_contract_mistral_response("compacted summary"),
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "first prompt")
    first_user_id = _user_entry_id(
        await read_session(vibe_client, session_id), "first prompt"
    )
    await vibe_client.request(
        "session/compact", SessionCompactParams(session_id=session_id)
    )
    await _run_turn(vibe_client, session_id, "start server")
    before = await read_session(vibe_client, session_id)
    running_id = before.state.background_processes[0].process_id
    sessions_before = await _listed_session_ids(vibe_client)

    # Do
    error = await refused(
        vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=first_user_id,
                inplace=False,
                restore_files=False,
                stop_background_processes=True,
            ),
        )
    )
    after = await read_session(vibe_client, session_id)

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert any(
        p.process_id == running_id and p.status == "running"
        for p in after.state.background_processes
    )
    assert await _listed_session_ids(vibe_client) == sessions_before


@pytest.mark.asyncio
async def test_fork_rewind_rolls_back_fork_when_stopping_source_processes_fails(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai.vibe.harness.runtime.session.runtime import SessionRuntime

    # Prepare
    session_id = process_session
    target_model.mock(
        side_effect=[
            _start_process_call(backend_contract_mistral_response),
            backend_contract_mistral_response("Started"),
        ]
    )
    await _run_turn(vibe_client, session_id, "start server")
    user_entry_id = _user_entry_id(
        await read_session(vibe_client, session_id), "start server"
    )
    sessions_before = await _listed_session_ids(vibe_client)

    # Do
    monkeypatch.setattr(
        SessionRuntime, "stop_background_processes", AsyncMock(return_value=None)
    )
    error = await refused(
        vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=user_entry_id,
                inplace=False,
                restore_files=False,
                stop_background_processes=True,
            ),
        )
    )

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == {"harnessCode": "session_busy"}
    assert await _listed_session_ids(vibe_client) == sessions_before


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["from_here", "up_to_here"])
async def test_summarize_on_a_target_session_refuses_or_stops_background_processes(
    vibe_client: AppServerClient,
    process_session: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    scope: Literal["from_here", "up_to_here"],
) -> None:
    # Prepare
    session_id = process_session
    summary_requests: list[httpx.Request] = []
    turn_replies = iter([
        _start_process_call(backend_contract_mistral_response, _DEV_SERVER),
        backend_contract_mistral_response("Started first"),
        _start_process_call(backend_contract_mistral_response, _SECOND_DEV_SERVER),
        backend_contract_mistral_response("Started second"),
        backend_contract_mistral_response("Third reply"),
        backend_contract_mistral_response("Fourth reply"),
    ])

    def respond(request: httpx.Request) -> httpx.Response:
        if b"conversation_transcript" in request.content:
            summary_requests.append(request)
            return backend_contract_mistral_response(
                "<summary>Second was explored.</summary>"
            )
        return next(turn_replies)

    target_model.mock(side_effect=respond)
    await _run_turn(vibe_client, session_id, "first")
    await _run_turn(vibe_client, session_id, "second")
    await _run_turn(vibe_client, session_id, "third")
    before = await read_session(vibe_client, session_id)
    running, expected_refusal = _running_process_refusal(before)
    second_user_id = _user_entry_id(before, "second")
    history_before = [entry.id for entry in (before.state.history or ())]

    # Do
    error = await refused(
        vibe_client.request(
            "session/rewind/summarize",
            SessionRewindSummarizeParams(
                session_id=session_id, entry_id=second_user_id, scope=scope
            ),
        )
    )
    after_refusal = await read_session(vibe_client, session_id)
    summary_calls_after_refusal = len(summary_requests)
    summarized = SessionRewindSummarizeResponse.model_validate(
        await vibe_client.request(
            "session/rewind/summarize",
            SessionRewindSummarizeParams(
                session_id=session_id,
                entry_id=second_user_id,
                scope=scope,
                stop_background_processes=True,
            ),
        )
    )
    await _run_turn(vibe_client, session_id, "fourth")
    next_prompt = _sent_conversation(target_model)

    # Assert
    assert error.code is ProtocolErrorCode.CONFLICT
    assert error.data == expected_refusal
    assert summary_calls_after_refusal == 0
    assert [e.id for e in (after_refusal.state.history or ())] == history_before
    assert all(p.status == "running" for p in after_refusal.state.background_processes)
    assert summarized.summary == "Second was explored."
    assert len(summary_requests) == 1
    assert not any(p.status == "running" for p in summarized.state.background_processes)
    history = summarized.state.history or ()
    assert any(
        isinstance(e, PublicCheckpointEntry) and e.kind == "summary" for e in history
    )
    assert not any(isinstance(e, PublicNoticeEntry) for e in history)
    assert "Second was explored." in next_prompt
    for proc in running:
        assert (
            f"Background process {proc['process_id']} was stopped by the runtime. "
            "Start it again if you still need it."
        ) in next_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "inplace", [True, False], ids=["in place", "into a new session"]
)
async def test_rewind_on_a_target_session_translates_goal_set_notice_anchor(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    inplace: bool,
) -> None:
    # Prepare
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("first reply"),
            backend_contract_mistral_response("goal continuation reply"),
        ]
    )
    await _run_turn(vibe_client, session_id, "first prompt")
    await vibe_client.request(
        "goal/set", GoalSetParams(session_id=session_id, objective="Ship the fix")
    )
    async with asyncio.timeout(10):
        while True:
            snapshot = await read_session(vibe_client, session_id)
            history = snapshot.state.history or []
            goal_set = next(
                (
                    entry
                    for entry in history
                    if isinstance(entry, PublicNoticeEntry)
                    and isinstance(entry.detail, GoalNoticeDetail)
                    and entry.detail.event == "set"
                ),
                None,
            )
            latest_turn = snapshot.state.latest_turn
            if (
                goal_set is not None
                and latest_turn is not None
                and latest_turn.status is not PublicTurnStatus.IN_PROGRESS
                and any(
                    isinstance(entry, PublicMessageEntry)
                    and entry.text == "goal continuation reply"
                    for entry in history
                )
            ):
                break
            await asyncio.sleep(0.02)

    # Do
    rewound = SessionRewindResponse.model_validate(
        await vibe_client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=goal_set.id,
                inplace=inplace,
                restore_files=False,
            ),
        )
    )

    # Assert
    assert rewound.message == "/goal Ship the fix"
    assert (rewound.state.session.id == session_id) is inplace
    rewound_texts = [
        entry.text
        for entry in (rewound.state.history or [])
        if isinstance(entry, PublicMessageEntry)
    ]
    assert rewound_texts == ["first prompt", "first reply"]


@pytest.mark.asyncio
async def test_a_target_turn_that_reaches_the_goal_budget_is_asked_to_wrap_up(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A goal whose budget is smaller than one model call, and a
    model that keeps calling a tool until it reads the wrap-up note.
    *Do*: Let the goal run until the budget stops it mid-turn.
    *Assert*: A later model call of that same turn carries the hidden wrap-up
    note.
    """
    # Prepare
    note = "Wrap up this turn soon"
    count = 0

    def reply(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        if count == 1:
            return backend_contract_mistral_response("first reply")
        if note in request.content.decode() or count > 200:
            return backend_contract_mistral_response("Wrapped up.")
        return _tool_call(backend_contract_mistral_response, "get_goal", {})

    target_model.mock(side_effect=reply)
    await _run_turn(vibe_client, session_id, "first prompt")

    # Do
    await vibe_client.request(
        "goal/set",
        GoalSetParams(session_id=session_id, objective="Big work", token_budget=10),
    )
    async with asyncio.timeout(20):
        while not any(
            note in call.request.content.decode() for call in target_model.calls
        ):
            await asyncio.sleep(0.02)

    # Assert
    goal = (await read_session(vibe_client, session_id)).state.session.goal
    assert goal is not None
    assert goal.status is GoalStatus.BUDGET_LIMITED
    requests = [call.request.content.decode() for call in target_model.calls[1:]]
    assert note not in requests[0]
    assert "reached its token budget" in requests[-1]
    assert count < 200


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["loop", "goal"])
async def test_vibes_own_prompt_due_during_a_turn_runs_after_it_ends(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    prompt: str,
) -> None:
    """*Prepare*: A target Session's Turn is running.
    *Do*: A loop falls due, or a goal is set, before the Turn ends.
    *Assert*: Nothing reaches the model while the Turn runs, and the loop or
        the goal's continuation runs once it has ended: it was not lost as
        fired or joined to the running Turn.
    """
    # Prepare
    started, release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            ),
            *(backend_contract_mistral_response("done") for _ in range(8)),
        ]
    )
    try:
        held = await _start_turn(vibe_client, session_id, "hi")
        await asyncio.wait_for(started.wait(), timeout=10)

        # Do
        if prompt == "loop":
            created = await vibe_client.request(
                "loops/create",
                LoopsCreateParams(
                    session_id=session_id, interval="30s", prompt="check CI"
                ),
            )
            loop_id = LoopsCreateResponse.model_validate(created).loop.id
            await vibe_client.request(
                "loops/run", LoopsRunParams(session_id=session_id, loop_id=loop_id)
            )
        else:
            await vibe_client.request(
                "goal/set",
                GoalSetParams(session_id=session_id, objective="Ship the fix"),
            )
        await asyncio.sleep(0.5)
        calls_while_running = len(target_model.calls)
    finally:
        release.set()

    # Assert
    assert calls_while_running == 1
    async with asyncio.timeout(10):
        while len(target_model.calls) < 2:
            await asyncio.sleep(0.02)
    expected = "check CI" if prompt == "loop" else "Ship the fix"
    assert expected in _last_sent_user_content(target_model)
    # In a Turn of its own, not the one that was running.
    latest = (await read_session(vibe_client, session_id)).state.latest_turn
    assert latest is not None
    assert latest.id != held


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["turn_start", "enqueue"])
@pytest.mark.parametrize("with_display", [False, True], ids=["cli", "desktop"])
async def test_invoked_skill_sent_as_context_shows_live_and_after_reopen(
    vibe_client: AppServerClient,
    config_dir: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    mode: str,
    with_display: bool,
) -> None:
    skill_file = config_dir / "skills" / "demo" / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text(
        "---\nname: demo\ndescription: Demo skill\n---\nFollow demo instructions.\n",
        encoding="utf-8",
    )
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    started = SessionStartResponse.model_validate(
        await vibe_client.request("session/start", SessionStartParams())
    )
    sid = started.state.session.id
    desktop_display = (
        UserDisplayContent(
            version="1", host="vibe", content=[{"type": "text", "text": "/demo run"}]
        )
        if with_display
        else None
    )

    if mode == "turn_start":
        await vibe_client.request(
            "turn/start",
            TurnStartParams(
                session_id=sid,
                message=[TextContentBlock(text="/demo run")],
                user_display_content=desktop_display,
            ),
        )
    else:
        await vibe_client.request(
            "session/turn/enqueue",
            TurnEnqueueParams(
                session_id=sid,
                entries=[
                    TurnUserInputEntry(
                        content=[SessionTextContentBlock(text="/demo run")],
                        annotations=MessageAnnotations().model_copy(
                            update={"vibe_user_display_content": desktop_display}
                        ),
                    )
                ],
            ),
        )
        async with asyncio.timeout(10):
            while not any(
                isinstance(e, PublicMessageEntry) and e.role == "assistant"
                for e in ((await read_session(vibe_client, sid)).state.history or ())
            ):
                await asyncio.sleep(0.02)
    await _settled(vibe_client, sid)

    assert len(target_model.calls) >= 1
    assert b"Follow demo instructions." in target_model.calls[0].request.content

    def _assert_transcript(entries: list[PublicHistoryEntry] | None) -> None:
        assert entries is not None
        user_messages = [
            e for e in entries if isinstance(e, PublicMessageEntry) and e.role == "user"
        ]
        assert len(user_messages) == 1
        assert user_messages[0].text == "/demo run"
        assert user_messages[0].user_display_content == desktop_display

        skill_effects = [
            e
            for e in entries
            if isinstance(e, PublicEffectEntry)
            and isinstance(e.detail, SkillEffectDetail)
        ]
        assert len(skill_effects) == 1
        detail = skill_effects[0].detail
        assert isinstance(detail, SkillEffectDetail)
        assert detail.input is not None
        assert detail.input.name == "demo"
        assert isinstance(skill_effects[0].state, CompletedEffectState)
        assert "Follow demo instructions." in skill_effects[0].state.output_text

    # Live
    live = await read_session(vibe_client, sid)
    _assert_transcript(live.state.history)

    # Reopen
    await _resume(vibe_client, sid)
    reopened = await read_session(vibe_client, sid)
    _assert_transcript(reopened.state.history)


async def _clear(
    client: AppServerClient, session_id: str
) -> SessionHistoryClearResponse:
    return SessionHistoryClearResponse.model_validate(
        await client.request(
            "session/history/clear", SessionHistoryClearParams(session_id=session_id)
        )
    )


def _sent_conversation(model: respx.Route) -> str:
    """The last model call's messages, the system prompt left out."""
    messages = json.loads(model.calls.last.request.content)["messages"]
    return json.dumps([m for m in messages if m["role"] != "system"])


def _sent_tools(model: respx.Route) -> list[str]:
    sent = json.loads(model.calls.last.request.content)
    return sorted(tool["function"]["name"] for tool in sent.get("tools") or [])


@pytest.mark.asyncio
async def test_a_cleared_target_session_continues_in_a_new_target_session(
    vibe_client: AppServerClient,
    session_id: str,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The new Session runs the source's model and tools, without its messages."""
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hi there"))
    await _run_turn(vibe_client, session_id, "Hello")
    source_model = _sent_model(target_model)
    source_tools = _sent_tools(target_model)

    # Do
    cleared = await _clear(vibe_client, session_id)
    cleared_id = cleared.state.session.id
    await _run_turn(vibe_client, cleared_id, "after clear")

    # Assert
    assert cleared_id != session_id
    *_, checkpoint = cleared.state.history or []
    assert isinstance(checkpoint, PublicCheckpointEntry)
    assert checkpoint.kind == "clear"
    assert checkpoint.message == "New conversation started"
    assert _meta(tmp_path / "sessions" / "unified" / cleared_id)["runtime"] == "target"
    assert _sent_model(target_model) == source_model
    assert _sent_tools(target_model) == source_tools
    conversation = _sent_conversation(target_model)
    assert "after clear" in conversation
    assert "Hello" not in conversation
    assert "Hi there" not in conversation


@pytest.mark.asyncio
async def test_a_cleared_target_session_is_kept_and_points_to_its_new_session(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hi there"))
    await _run_turn(vibe_client, session_id, "Hello")

    # Do
    cleared = await _clear(vibe_client, session_id)
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        reopened = await read_session(client, session_id)

    # Assert
    assert _meta(session_folder)["cleared_into"] == cleared.state.session.id
    assert _texts(reopened) == ["Hello", "Hi there"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("alternate_model", "finished_turn")
async def test_a_cleared_target_session_drops_its_model_pin(
    vibe_client: AppServerClient, session_id: str, target_model: respx.Route
) -> None:
    # Prepare
    default_model = _sent_model(target_model)
    await _pick_model(vibe_client, session_id, "alternate", session_only=True)
    await _run_turn(vibe_client, session_id, "picked")
    picked_model = _sent_model(target_model)

    # Do
    cleared = await _clear(vibe_client, session_id)
    await _run_turn(vibe_client, cleared.state.session.id, "after clear")

    # Assert
    assert picked_model == "alternate-model"
    assert _sent_model(target_model) == default_model != picked_model


@pytest.mark.asyncio
async def test_a_cleared_target_session_keeps_its_turn_limit(
    vibe_client: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """``--max-turns 1`` still stops the new Session after one model call."""
    # Prepare
    session_id = await _start_with_turn_limit(vibe_client, workspace, 1)
    target_model.mock(return_value=backend_contract_mistral_response("Hi there"))
    await _run_turn(vibe_client, session_id, "Hello")
    _two_calls(target_model, backend_contract_mistral_response)
    before = target_model.call_count

    # Do
    cleared_id = (await _clear(vibe_client, session_id)).state.session.id
    await _run_turn(vibe_client, cleared_id, "run it")

    # Assert
    assert target_model.call_count - before == 1
    assert await _last_turn_stop(vibe_client, cleared_id) == (
        "completed",
        PublicTurnStopReason.LIMIT,
    )


@pytest.mark.asyncio
async def test_a_cleared_target_session_resumes_in_the_app_server_that_cleared_it(
    vibe_client: AppServerClient,
    session_id: str,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Hi there"))
    await _run_turn(vibe_client, session_id, "Hello")
    cleared_id = (await _clear(vibe_client, session_id)).state.session.id
    await _run_turn(vibe_client, cleared_id, "after clear")

    # Do
    await _resume(vibe_client, cleared_id)

    # Assert
    read = await read_session(vibe_client, cleared_id)
    assert read.state.session.id == cleared_id


@pytest.mark.asyncio
async def test_a_cleared_target_session_runs_the_session_hooks(
    vibe_client: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """The source ends with ``clear`` and the new Session starts with ``clear``."""
    # Prepare
    ran = tmp_path / "hooks.txt"
    record = (
        "import json, sys; event = json.load(sys.stdin); "
        f"open({str(ran)!r}, 'a').write("
        "event['hook_event_name'] + ':' + (event.get('source') or event.get('reason') or '') + '\\n')"
    )
    _write_hooks_toml(
        workspace,
        [
            {
                "name": "on-start",
                "type": "session_start",
                "command": _py_hook(
                    record + "; print(json.dumps({'hook_specific_output': "
                    "{'additional_context': 'started-by-' + event['source']}}))"
                ),
            },
            {"name": "on-end", "type": "session_end", "command": _py_hook(record)},
        ],
    )
    target_model.mock(return_value=backend_contract_mistral_response("Ack"))
    session_id = (
        SessionStartResponse.model_validate(
            await vibe_client.request(
                "session/start",
                SessionStartParams(agent_config=AgentConfig(cwd=str(workspace))),
            )
        )
    ).state.session.id
    await _run_turn(vibe_client, session_id, "Hello")

    # Do
    cleared_id = (await _clear(vibe_client, session_id)).state.session.id
    await _run_turn(vibe_client, cleared_id, "after clear")
    for _ in range(50):
        if "session_end:clear" in ran.read_text(encoding="utf-8"):
            break
        await asyncio.sleep(0.1)

    # Assert
    lines = ran.read_text(encoding="utf-8").splitlines()
    assert lines.count("session_start:clear") == 1
    assert "session_end:clear" in lines
    assert "started-by-clear" in target_model.calls.last.request.content.decode()


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_cleared_target_session_leaves_its_loops_behind(
    vibe_client: AppServerClient, session_id: str, process_services: ProcessServices
) -> None:
    # Prepare
    created = LoopsCreateResponse.model_validate(
        await vibe_client.request(
            "loops/create",
            LoopsCreateParams(session_id=session_id, interval="30s", prompt="check CI"),
        )
    )

    # Do
    cleared = await _clear(vibe_client, session_id)
    carried = LoopsListResponse.model_validate(
        await vibe_client.request(
            "loops/list", LoopsListParams(session_id=cleared.state.session.id)
        )
    )
    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        kept = LoopsListResponse.model_validate(
            await client.request("loops/list", LoopsListParams(session_id=session_id))
        )

    # Assert
    assert carried.loops == []
    assert [loop.id for loop in kept.loops] == [created.loop.id]


@pytest.mark.asyncio
@pytest.mark.usefixtures("finished_turn")
async def test_a_cleared_target_session_reports_a_clear_and_a_new_session(
    vibe_client: AppServerClient, session_id: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prepare
    events: list[tuple[str, dict[str, object]]] = []
    closed = asyncio.Event()

    def record(
        _client: TelemetryClient,
        name: str,
        properties: dict[str, object],
        **_kwargs: object,
    ) -> None:
        events.append((name, properties))
        if name == "vibe.session_closed":
            closed.set()

    monkeypatch.setattr(TelemetryClient, "send_telemetry_event", record)

    # Do
    await _clear(vibe_client, session_id)
    await asyncio.wait_for(closed.wait(), timeout=10)

    # Assert
    names = [name for name, _ in events]
    assert "vibe.new_session" in names
    assert ("vibe.session_closed", {"reason": "clear"}) in events


@pytest.mark.asyncio
async def test_a_target_session_is_not_cleared_while_a_turn_runs(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    waiting_turn: tuple[str, str],
) -> None:
    """Refused as a local Session refuses it, and the Session is kept as it is."""
    # Do
    error = await refused(_clear(vibe_client, session_id))

    # Assert
    read = await read_session(vibe_client, session_id)
    assert error.code is ProtocolErrorCode.CONFLICT
    assert read.state.session.id == session_id
    assert _meta(session_folder)["cleared_into"] is None


@pytest.fixture
def text_only_models(config_dir: Path) -> None:
    path = config_dir / "config.toml"
    cfg = tomllib.loads(path.read_text(encoding="utf-8"))
    models = [
        {"name": "vision-model", "alias": "vision", "supports_images": True},
        {"name": "custom-text-model", "alias": "custom-text", "supports_images": False},
        {"name": "zai-glm-5", "alias": "known-text"},
    ]
    cfg["models"] = [{"provider": "mistral", **m} for m in models]
    cfg["active_model"] = "vision"
    path.write_text(tomli_w.dumps(cfg), encoding="utf-8")


@asynccontextmanager
async def _image_warnings(client: AppServerClient) -> AsyncIterator[list[str]]:
    codes, inc = [], client.incoming()

    async def pump() -> None:
        async for m in inc:
            if isinstance(m, Notification) and m.method == "warning":
                w = (m.params or {}).get("warning")
                if isinstance(w, dict) and w.get("code") == "images_replaced":
                    codes.append("images_replaced")

    task = asyncio.create_task(pump())
    try:
        yield codes
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await inc.aclose()


@pytest.mark.asyncio
@pytest.mark.usefixtures("text_only_models")
@pytest.mark.parametrize("retain", [True, False], ids=["retained", "dropped"])
async def test_text_only_model_image_warning_across_compaction(
    vibe_client: AppServerClient,
    session_id: str,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    retain: bool,
) -> None:
    shot, res = workspace / "shot.png", backend_contract_mistral_response
    shot.write_bytes(_PNG)
    if retain:
        target_model.mock(return_value=res("Summary."))
    else:
        call = _tool_call(res, "read_file", {"path": str(shot)})
        target_model.mock(side_effect=[call, *(res("ok") for _ in range(4))])

    async def compact() -> None:
        req = SessionCompactParams(session_id=session_id)
        await vibe_client.request("session/compact", req)
        await until_idle(vibe_client, session_id)

    async def wait_n(items: list[str], n: int) -> None:
        async with asyncio.timeout(5.0):
            while len(items) < n:
                await asyncio.sleep(0.01)

    async with _image_warnings(vibe_client) as warnings:
        if retain:
            req = _desktop_image_turn(session_id, shot)
            await vibe_client.request("turn/start", req)
            await until_idle(vibe_client, session_id)
        else:
            await _run_turn(vibe_client, session_id, "read shot.png")
            await _run_turn(vibe_client, session_id, "text only")
            await _pick_model(vibe_client, session_id, "custom-text", session_only=True)
            await wait_n(warnings, 1)
            await _pick_model(vibe_client, session_id, "vision", session_only=True)
        await compact()
        assert len(warnings) == (0 if retain else 1)
        plan = (
            [(1, "custom-text"), (2, "custom-text"), (3, "known-text")]
            if retain
            else [(1, "custom-text")]
        )
        for n, alias in plan:
            if n > 1:
                await _pick_model(vibe_client, session_id, "vision", session_only=True)
            await _pick_model(vibe_client, session_id, alias, session_only=True)
            await wait_n(warnings, n)
            await asyncio.sleep(0.05)
            assert len(warnings) == n
        if retain:
            await _run_turn(vibe_client, session_id, "keep going")
            await compact()
            await _run_turn(vibe_client, session_id, "after compact")

    await stop_session(vibe_client, session_id)
    reopens = [(1, True, "vision"), (0, False, None)] if retain else [(0, True, None)]
    for expect, turn, next_model in reopens:
        async with _another_client(process_services) as c:
            async with _image_warnings(c) as rw:
                await _resume(c, session_id)
                if expect:
                    await wait_n(rw, expect)
                if turn:
                    await _run_turn(c, session_id, "follow up")
                await asyncio.sleep(0.05)
                assert len(rw) == expect
            if next_model:
                await _pick_model(c, session_id, next_model, session_only=True)
            await stop_session(c, session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("member", ["root", "subagent"])
async def test_target_crash_recovery_cap(
    member: str,
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    build = backend_contract_mistral_response
    gated = backend_contract_gated_mistral_response
    root, target = session_folder.parent, session_folder / "target"
    owner: dict[str, Any] = {"entrypoint": "desktop", "user": "u-1"}
    host = process_services.target_runtimes.for_storage_root(str(root.parent))
    resume = {"sessionId": session_id, "interruptUnrecoverableLeftTurn": True}

    async def _listed() -> list[str]:
        items = await host.list_sessions(interrupted=True, owner=owner)
        return [i.session.id for i in items]

    @asynccontextmanager
    async def _hold() -> AsyncIterator[asyncio.Event]:
        s, r = asyncio.Event(), asyncio.Event()
        target_model.mock(side_effect=[gated("held", started=s, release=r)])
        try:
            yield s
        finally:
            r.set()

    turn_id: str | None = None
    if member == "root":
        async with _hold() as s:
            turn_id = await _start_turn(vibe_client, session_id, "hi")
            await asyncio.wait_for(s.wait(), timeout=10)
            await stop_session(vibe_client, session_id)
        assert session_id not in await _listed()
        write_owner(session_folder, {**owner, "user": "u-2"})
        assert session_id not in await _listed()
        write_owner(session_folder, owner)
        with SessionLease(root.parent, session_id):
            assert session_id not in await _listed()
        async with _another_client(process_services) as c:
            assert not (await c.request("session/list", {"interrupted": True}))["items"]
            lock = local_store.FileSessionLock(session_folder / TARGET_JOURNAL)
            assert lock.acquire()
            try:
                await refused(c.request("session/resume", resume))
            finally:
                lock.release()
        assert ra.recovery_attempts(target, turn_id) == 0
    else:
        await _leave_a_subagent_turn_running(
            vibe_client, session_id, target_model, build, gated
        )
        write_owner(session_folder, owner)
    for attempt in range(1, ra.MAX_RECOVERY_ATTEMPTS + 1):
        assert session_id in await _listed()
        snap = tmp_path / f"s{attempt}"
        async with _hold() as s, _another_client(process_services) as c:
            await c.request("session/resume", resume)
            await asyncio.wait_for(s.wait(), timeout=10)
            if turn_id is not None:
                assert ra.recovery_attempts(target, turn_id) == attempt
                if attempt == ra.MAX_RECOVERY_ATTEMPTS:
                    await c.request("session/resume", resume)
                    st = (await read_session(c, session_id)).state.session.status
                    assert st.type == "running"
            assert session_id not in await _listed()
            shutil.copytree(root, snap, ignore=shutil.ignore_patterns("*.tmp"))
            await stop_session(c, session_id)
        shutil.rmtree(root)
        shutil.copytree(snap, root)
    assert session_id not in await _listed()
    calls = target_model.call_count
    target_model.mock(return_value=build("unexpected"))
    async with _another_client(process_services) as c:
        await c.request("session/resume", resume)
        await (until_idle if turn_id is not None else _settled)(c, session_id)
        if turn_id is not None:
            turns = (await read_session(c, session_id)).state.turns or []
            assert (turns[-1].id, turns[-1].status.value) == (turn_id, "interrupted")
        assert target_model.call_count == calls
        assert not list(root.rglob("recovery-attempts.json"))
    assert session_id not in await _listed()


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_via", ["stop", "shutdown", "complete"])
async def test_target_recovery_count_resets(
    reset_via: str,
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    waiting_turn: tuple[str, str],
    process_services: ProcessServices,
) -> None:
    turn_id, cb = waiting_turn
    await stop_session(vibe_client, session_id)
    sidecar = session_folder / "target" / "recovery-attempts.json"
    resume = {"sessionId": session_id, "interruptUnrecoverableLeftTurn": True}
    teardown = False
    try:
        async with _another_client(process_services) as c:
            await c.request("session/resume", resume)
            assert ra.recovery_attempts(sidecar.parent, turn_id) == 1
            if reset_via == "stop":
                await stop_session(c, session_id)
            elif reset_via == "shutdown":
                await process_services.target_runtimes.close()
            else:
                await c.request("callback/result", _approval(session_id, cb, "approve"))
                await until_idle(c, session_id)
                for _ in range(100):
                    if not sidecar.exists():
                        break
                    await asyncio.sleep(0.02)
            assert not sidecar.exists()
            teardown = reset_via == "shutdown"
    except RuntimeError:
        assert teardown


@pytest.mark.asyncio
async def test_saved_left_turns_walks_unsettled_idle_child(
    vibe_client: AppServerClient,
    session_id: str,
    session_folder: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    b, g = backend_contract_mistral_response, backend_contract_gated_mistral_response
    await _leave_a_subagent_turn_running(vibe_client, session_id, target_model, b, g)
    j = session_folder / TARGET_JOURNAL
    d = json.loads(j.read_text(encoding="utf-8"))
    name, c = next(iter(d["children"].items()))
    c["type"] = "idle"
    j.write_text(json.dumps(d), encoding="utf-8")
    t = _target_recovery.TargetRecoveryTracker(session_folder.parent, local_live=set)
    assert await t.saved_left_turns(session_id) == []
    call = {"name": "agents.send_message"}
    act = {"action_id": "a", "turn_id": "t", "call_id": "c", "call": call}
    msg = {
        "action_id": "a",
        "child_name": name,
        "observed_turn_id": c["turn_id"],
        "proposed_turn_id": "p",
    }
    d["abandonment_outbox"] = [{"pending": {"action": act}}]
    d["pending_child_messages"] = {"a": msg}
    d["pending_agent_mutations"] = {"a": "send_command"}
    j.write_text(json.dumps(d), encoding="utf-8")
    assert await t.saved_left_turns(session_id) == [(c["session_id"], c["turn_id"])]


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_default", "backend_contract_persistent_config")
async def test_live_widen_updates_subagent_approvals_forks_and_isolates_rewind_fork(
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai.vibe.harness.sandbox_helpers import path_policy

    from tests.app_server import test_parked_sessions as pm
    from vibe.app_server._serving import serve_with
    from vibe.app_server.transport import memory_transport_pair
    from vibe.core.git.worktree import ManagedWorktree

    fake_tmp = tmp_path / "sandbox-tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(path_policy, "_TEMPORARY_PATH", fake_tmp)
    ok = '{"safe":true,"risk_level":"low","user_authorization":"high","reason":"ok"}'
    ask = '{"safe":false,"risk_level":"high","user_authorization":"high","reason":"no"}'
    _repository_with_instructions(workspace)
    sub = (workspace / "sub").resolve()
    w, nar, fr = [(tmp_path / n).resolve() for n in ("widened", "narrow", "froot")]
    for d in (sub, w, nar, fr):
        d.mkdir()
    (sub / "s.txt").write_text("checkout-secret\n")
    (w / "w.txt").write_text("live-widened\n")
    (fr / "f.txt").write_text("fork-secret\n")

    r, g = backend_contract_mistral_response, backend_contract_gated_mistral_response
    c_go, c_rel, r_go, r_rel, cmp_go, cmp_rel = (asyncio.Event() for _ in range(6))
    # The child's answer and the parent's bash call are held, so the child's result reaches
    # the parent between two model calls of the "write widened" Turn.
    answer_go, answer_rel, sh_go, sh_rel = (asyncio.Event() for _ in range(4))
    fn = {"name": "read_file", "arguments": json.dumps({"path": str(w / "w.txt")})}
    tc = [{"id": "c", "type": "function", "function": fn}]
    c_it = iter([
        g("", started=c_go, release=c_rel, tool_calls=tc),
        g("c-ok", started=answer_go, release=answer_rel),
    ])
    wr = _tool_call(r, "write_file", {"path": str(w / "a.txt"), "content": "ok\n"})
    held_sh = partial(g, started=sh_go, release=sh_rel)
    sh = _bash_call(held_sh, f"sh -c 'echo sh > {w / 'sh.txt'}'")
    wt, wf = _tool_call(r, "enter_worktree", {"name": "wt"}), (w / "w.txt",)
    mid = [
        *_rd_turns(r, wf),
        g("sum", started=cmp_go, release=cmp_rel),
        *_rd_turns(r, wf, wf, wf),
    ]
    tail = _rd_turns(r, (w / "w.txt", sub / "s.txt"), wf, (fr / "f.txt",))
    r_seq = [_spawn_call(r), g("s", started=r_go, release=r_rel), wr, sh, r("w")]
    r_it = iter([*r_seq, *mid, wt, r("wt"), *tail])
    smart_approve_requests: list[dict[str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if (body.get("metadata") or {}).get("call_type") == "smart_approve":
            smart_approve_requests.append(body)
            # Outside-scope reads reach Smart Approve; decline them so fork
            # root isolation is asserted via the approval callback denial.
            return r(ask if "Tool: read_file" in str(body) else ok)
        return next(c_it if _is_child_call(request) else r_it)

    target_model.mock(side_effect=respond)
    cwd, (peer, transport) = str(workspace), memory_transport_pair()
    kw: dict[str, Any] = {
        "multiplex": True,
        "additional_builtin_plugin_roots": (),
        "agent_socket": None,
    }
    srv = asyncio.create_task(serve_with(transport, process_services, **kw))
    mux = pm._Multiplex(peer, srv)
    rpc = lambda ch, m, **p: mux.request(ch, m, p)
    acfg = lambda *rs: {"cwd": cwd, "workspaceRoots": [cwd, *(str(p) for p in rs)]}

    async def init(ch: str, user: str | None = None) -> None:
        info = {"name": "t", "version": "1", "entrypoint": "cli"}
        p: dict[str, Any] = {
            "clientInfo": info,
            "capabilities": {"agentWorktrees": True},
        }
        if user:
            p["account"] = {"organizationId": "o", "workspaceId": "w", "userId": user}
        await mux.request(ch, "initialize", p)
        inited = {"jsonrpc": "2.0", "method": "initialized", "params": {}}
        await peer.send({"channelId": ch, "message": inited})

    async def run(
        ch: str, sid: str, text: str | None = None, tid: str | None = None
    ) -> str:
        if text is not None:
            m = [{"type": "text", "text": text}]
            tid = (await rpc(ch, "turn/start", sessionId=sid, message=m))["turn"]["id"]
        for _ in range(500):
            ts = (await rpc(ch, "session/read", sessionId=sid))["state"].get(
                "turns"
            ) or []
            if any(t["id"] == tid and t["status"] == "completed" for t in ts):
                return _last_turn(target_model)[1]
            await asyncio.sleep(0.02)
        raise AssertionError(f"turn {tid} never completed")

    async def fork(
        ch: str, src: str, cfg: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        p: dict[str, Any] = {"sourceSessionId": src, "attach": True}
        if cfg:
            p["agentConfig"] = cfg
        return (await mux.request(ch, "session/fork", p))["state"]["session"]

    try:
        # Park mid-turn with a running subagent so channel 2 runs live widen_for_client.
        await init("1", "u-1")
        s_cfg = {"cwd": cwd, "approvalPolicy": "smart-approve"}
        sid = (await rpc("1", "session/start", agentConfig=s_cfg))["state"]["session"][
            "id"
        ]
        m0 = [{"type": "text", "text": "spawn"}]
        t1 = (await rpc("1", "turn/start", sessionId=sid, message=m0))["turn"]["id"]
        await asyncio.wait_for(asyncio.gather(c_go.wait(), r_go.wait()), timeout=10)
        await pm._close(mux, "1")

        await init("2", "u-1")
        await rpc("2", "session/resume", sessionId=sid, agentConfig=acfg(w, sub))
        c_rel.set()
        r_rel.set()
        await run("2", sid, tid=t1)
        await answer_go.wait()
        assert any(
            _is_child_call(c.request) and b"live-widened" in c.request.content
            for c in target_model.calls
        )

        m1 = [{"type": "text", "text": f"write widened @{w / 'w.txt'}"}]
        t2 = (await rpc("2", "turn/start", sessionId=sid, message=m1))["turn"]["id"]
        await sh_go.wait()
        answer_rel.set()
        await rpc("2", "session/subagents/wait", sessionId=sid, timeoutMs=10_000)
        while not any(
            e["type"] == "agent_result"
            for e in (await rpc("2", "session/read", sessionId=sid))["state"]["history"]
        ):
            await asyncio.sleep(0.02)
        sh_rel.set()
        await run("2", sid, tid=t2)
        assert (w / "a.txt").read_text() == "ok\n"
        assert (w / "sh.txt").read_text().strip() == "sh"
        assert any(f"- {w}" in str(req) for req in smart_approve_requests)
        assert "live-widened" in _user_message_with(target_model, "write widened")

        # Same-owner bare fork inherits widened roots; cross-owner and anonymous forks do not.
        bare = (await fork("2", sid))["id"]
        assert "live-widened" in await run("2", bare, "bare")
        # Live cross-owner source: u-2 widens sid via compaction reattach while owner.json stays u-1.
        await init("4", "u-2")
        await rpc("4", "session/resume", sessionId=sid)
        cmp = asyncio.create_task(rpc("4", "session/compact", sessionId=sid))
        await asyncio.wait_for(cmp_go.wait(), timeout=10)
        await rpc("4", "session/resume", sessionId=sid, agentConfig=acfg(w))
        cmp_rel.set()
        await cmp
        denied = "Tool execution denied by approval callback"
        wt_out = await run("4", (await fork("4", sid))["id"], "fork-4")
        assert denied in wt_out and "live-widened" not in wt_out
        await init("3", None)
        wt_out = await run("3", (await fork("3", sid))["id"], "fork-3")
        assert denied in wt_out and "live-widened" not in wt_out

        hist = (await rpc("2", "session/read", sessionId=bare))["state"]["history"]
        eid = next(e["id"] for e in hist if "write widened" in str(e))
        rwp = {
            "sessionId": bare,
            "entryId": eid,
            "inplace": False,
            "restoreFiles": False,
        }
        rw = (await mux.request("2", "session/rewind", rwp))["state"]["session"]["id"]
        assert "live-widened" in await run("2", rw, "rewind")

        await run("2", rw, "enter-wt")
        wt_s = await fork("2", rw)
        assert ManagedWorktree.at(Path(wt_s["cwd"])) is not None
        wt_out = await run("2", wt_s["id"], "wt-fork")
        assert (
            "live-widened" in wt_out
            and denied in wt_out
            and "checkout-secret" not in wt_out
        )

        ncfg = {"cwd": str(nar), "workspaceRoots": [str(nar)]}
        wt_out = await run("2", (await fork("2", wt_s["id"], ncfg))["id"], "n")
        assert denied in wt_out and "live-widened" not in wt_out
        await rpc("2", "session/resume", sessionId=rw, agentConfig=acfg(fr))
        await rpc("3", "session/resume", sessionId=bare)
        wt_out = await run("3", bare, "source-isolated")
        assert denied in wt_out and "fork-secret" not in wt_out
    finally:
        for held in (c_rel, r_rel, cmp_rel, answer_rel, sh_rel):
            held.set()
        await mux.aclose()
        await srv


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_target_open_options_auto_resume_context_inject_and_closed_fork(
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
) -> None:
    from tests.app_server import (
        test_interrupted_session_listing as lm,
        test_server_resumes_left_turns as rm,
    )

    owner = {**lm.DESKTOP, "entrypoint": "cli"}
    ex, ac = (tmp_path / "extra").resolve(), (tmp_path / "access").resolve()
    ex.mkdir()
    ac.mkdir()
    (ex / "w.txt").write_text("restored-ws\n")
    (ac / "a.txt").write_text("restored-acc\n")
    ev, rel = asyncio.Event(), asyncio.Event()
    r, g = backend_contract_mistral_response, backend_contract_gated_mistral_response
    grp = (ex / "w.txt", ac / "a.txt")
    seq = [g("held", started=ev, release=rel), *_rd_turns(r, grp, grp)]
    target_model.mock(side_effect=seq)
    udir, srvs = tmp_path / "sessions" / "unified", []
    try:
        s1 = lm._Multiplexed(process_services)
        srvs.append(s1)
        await s1.open("1", **owner)
        cfg = {"agentConfig": _roots_cfg(workspace, ex, ac, trust=True)}
        sid = (await s1.rpc("1", "session/start", cfg))["state"]["session"]["id"]
        inj = {"sessionId": sid, "input": [{"type": "text", "text": "seed"}]}
        await s1.rpc("1", "session/context/inject", inj)
        assert (udir / sid / "open_options.json").is_file()
        assert (udir / sid / "owner.json").is_file()
        await s1.turn("1", sid, "carry on")
        await asyncio.wait_for(ev.wait(), timeout=10)
        await s1.rpc("1", "session/stop", {"sessionId": sid})
        rel.set()
        await srvs.pop().close()

        s2 = rm._Resuming(process_services)
        srvs.append(s2)
        await rm._open_resuming(s2, "1", owner)
        items = (await s2.rpc("1", "session/list", {"interrupted": True}))["items"]
        assert any(i["id"] == sid for i in items)
        await asyncio.wait_for(s2.resuming.wait(), timeout=5)
        await rm._until_completed(s2, "1", sid)
        out = _last_turn(target_model)[1]
        assert "restored-ws" in out and "restored-acc" in out
        await srvs.pop().close()

        s3 = lm._Multiplexed(process_services)
        srvs.append(s3)
        await s3.open("1", **owner)
        fp = {"sourceSessionId": sid, "attach": True}
        fid = (await s3.rpc("1", "session/fork", fp))["state"]["session"]["id"]
        await s3.turn("1", fid, "check closed fork")
        await rm._until_completed(s3, "1", fid)
        out = _last_turn(target_model)[1]
        assert "restored-ws" in out and "restored-acc" in out
        saved = json.loads((udir / fid / "open_options.json").read_text())
        assert saved["options"]["trust_workspace"] is True
    finally:
        rel.set()
        for s in srvs:
            await s.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("colliding_mcp_servers", ["always"], indirect=True)
@pytest.mark.parametrize(
    "lagging_snapshot", [False, True], ids=["current-snapshot", "lagging-snapshot"]
)
@pytest.mark.usefixtures("colliding_mcp_servers")
async def test_restores_saved_mcp_namespaces_and_verification_before_exposing_resumed_host(
    config_dir: Path,
    session_id: str,
    session_folder: Path,
    vibe_client: AppServerClient,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    lagging_snapshot: bool,
) -> None:
    """Cold resume keeps the MCP host unexposed until reopen binds authoritative committed config."""
    done = backend_contract_mistral_response("Done")
    target_model.mock(side_effect=[done, done])
    await _run_turn(vibe_client, session_id, "hi")
    pins_path = session_folder / "target" / "pins.json"
    pinned_ns = json.loads(pins_path.read_text(encoding="utf-8"))["mcp_namespaces"][
        "my-api"
    ]
    assert pinned_ns != "mcp_my_api"
    await stop_session(vibe_client, session_id)

    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["mcp_servers"][1]["disabled"] = True
    config["mcp_servers"].append({**config["mcp_servers"][0], "name": "extra"})
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    pins_path.write_text("{corrupt", encoding="utf-8")
    if lagging_snapshot:
        record_path = session_folder / "target" / "session.record.json"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record["agentConfig"]["mcps"] = {}
        record_path.write_text(json.dumps(record), encoding="utf-8")

    store = process_services.target_runtimes.for_storage_root(
        str(session_folder.parent.parent)
    )._store
    assert store is not None
    mcp_before_bind: list[object] = []
    observed: list[tuple[str | None, bool, bool]] = []
    real_bind = store._manager._contextual_binding_factory
    assert real_bind is not None

    async def spy_bind(definition: Any, root: Any, binding_context: Any) -> Any:
        if definition.session_id == session_id and root is None:
            before = store._runtime.get(session_id)
            mcp_before_bind.append(None if before is None else before.mcp)
        binding = await real_bind(definition, root, binding_context)
        if definition.session_id == session_id and root is None:
            state = store._runtime.get(session_id)
            assert state is not None and state.mcp is not None
            observed.append((
                state.mcp.assigned_namespaces().get("my-api"),
                state.mcp.is_namespace_verified("my-api"),
                state.mcp.is_namespace_verified("extra"),
            ))
        return binding

    monkeypatch.setattr(store._manager, "_contextual_binding_factory", spy_bind)

    async with _another_client(process_services) as client:
        await _resume(client, session_id)
        await _run_turn(client, session_id, "follow up")
        await wait_for_background_integrations()
        await stop_session(client, session_id)

    assert mcp_before_bind == [None]
    assert observed == [(pinned_ns, True, False)]


@pytest.mark.asyncio
@pytest.mark.parametrize("colliding_mcp_servers", ["always"], indirect=True)
@pytest.mark.usefixtures("colliding_mcp_servers")
async def test_preserves_prior_live_mcp_host_until_reopened_host_is_restored(
    config_dir: Path,
    session_id: str,
    session_folder: Path,
    vibe_client: AppServerClient,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same-owner reopen keeps the prior live MCP host active while loading pins and restoring saved namespaces."""
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(vibe_client, session_id, "hi")
    pinned_ns = json.loads(
        (session_folder / "target" / "pins.json").read_text(encoding="utf-8")
    )["mcp_namespaces"]["my-api"]
    assert pinned_ns != "mcp_my_api"
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    next(s for s in config["mcp_servers"] if s["name"] == "my_api")["disabled"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    store = process_services.target_runtimes.for_storage_root(
        str(session_folder.parent.parent)
    )._store
    assert store is not None
    prior_runtime = store._runtime[session_id]

    runtime_during_load: list[_RuntimeState | None] = []
    real_load = _target_session_pins.TargetSessionPins.load

    async def spy_load(
        cls: type[_target_session_pins.TargetSessionPins],
        session_dir: Path,
        *,
        create: bool,
    ) -> _target_session_pins.TargetSessionPins:
        if not create and session_dir.name == session_id:
            runtime_during_load.append(store._runtime.get(session_id))
        return await real_load(session_dir, create=create)

    monkeypatch.setattr(
        _target_session_pins.TargetSessionPins, "load", classmethod(spy_load)
    )

    await _resume(vibe_client, session_id)

    assert runtime_during_load == [prior_runtime]
    reopened_mcp = store._runtime[session_id].mcp
    assert reopened_mcp is not None
    assert reopened_mcp.assigned_namespaces()["my-api"] == pinned_ns


@pytest.mark.asyncio
async def test_preserves_live_only_mcp_namespace_on_resident_reopen_during_pin_write_failure(
    tmp_path: Path,
    session_id: str,
    session_folder: Path,
    vibe_client: AppServerClient,
    waiting_turn: tuple[str, str],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resident reopen carries verified live namespaces when pin writes fail, keeping disk precedence and fail-closed."""
    _, callback_id = waiting_turn
    pins_path = session_folder / "target" / "pins.json"
    real_replace = _target_session_pins.atomic_replace
    fail_writes = True

    async def maybe_fail_replace(path: Path, content: str) -> None:
        if fail_writes and path == pins_path:
            raise OSError("disk full")
        await real_replace(path, content)

    monkeypatch.setattr(_target_session_pins, "atomic_replace", maybe_fail_replace)

    store = process_services.target_runtimes.for_storage_root(
        str(session_folder.parent.parent)
    )._store
    assert store is not None

    for name in ("my_api", "my-api"):
        await vibe_client.request(
            "mcp/add",
            MCPAddParams(
                session_id=session_id,
                name=name,
                transport="stdio",
                command=sys.executable,
                args=[fake_mcp_stdio_server.__file__, str(tmp_path / f"{name}.log")],
            ),
        )
    live_mcp = store._runtime[session_id].mcp
    assert live_mcp is not None
    pinned_ns = live_mcp.assigned_namespaces()["my-api"]
    assert pinned_ns != "mcp_my_api"

    await vibe_client.request(
        "mcp/toggle",
        MCPToggleParams(
            session_id=session_id, source="server", name="my_api", disabled=True
        ),
    )

    original_pins = pins_path.read_text(encoding="utf-8")
    assert "my-api" not in json.loads(original_pins).get("mcp_namespaces", {})
    live_record = store._manager._sessions.records[session_id]
    assert not getattr(live_record.agent_config, "mcps", {})

    await _resume(vibe_client, session_id)
    reopened_mcp = store._runtime[session_id].mcp
    assert reopened_mcp is not None
    assert reopened_mcp.is_namespace_verified("my-api")
    assert reopened_mcp.assigned_namespaces()["my-api"] == pinned_ns

    # Disk pin retains precedence over verified live-host carryover.
    pins_with_override = json.loads(original_pins)
    pins_with_override["mcp_namespaces"] = {"my-api": "mcp_my_api_disk"}
    pins_path.write_text(json.dumps(pins_with_override), encoding="utf-8")
    await _resume(vibe_client, session_id)
    disk_mcp = store._runtime[session_id].mcp
    assert disk_mcp is not None
    assert disk_mcp.is_namespace_verified("my-api")
    assert disk_mcp.assigned_namespaces()["my-api"] == "mcp_my_api_disk"

    # Unreadable pins.json stays fail-closed even when the prior live host was verified.
    pins_path.write_text("{corrupt", encoding="utf-8")
    await _resume(vibe_client, session_id)
    corrupt_mcp = store._runtime[session_id].mcp
    assert corrupt_mcp is not None
    assert not corrupt_mcp.is_namespace_verified("my-api")
    assert "my-api" not in corrupt_mcp.assigned_namespaces()

    pins_path.write_text(original_pins, encoding="utf-8")
    fail_writes = False
    await vibe_client.request(
        "callback/result", _approval(session_id, callback_id, "cancel_turn")
    )
    await until_idle(vibe_client, session_id)


@asynccontextmanager
async def _resident_resume(
    process_services: ProcessServices,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    build: Callable[..., httpx.Response],
    answer: Callable[[httpx.Request], httpx.Response],
    *,
    client_a_prompt: str,
    between_clients: Callable[[], None],
    active_turn: bool = True,
    after_setup_a: Callable[[AppServerClient, str], Any] | None = None,
    env_a: ConnectionEnvironment | None = None,
    env_b: ConnectionEnvironment | None = None,
) -> AsyncIterator[tuple[AppServerClient, str]]:
    hold_entered, release_hold = asyncio.Event(), asyncio.Event()

    async def routed(request: httpx.Request) -> httpx.Response:
        last = json.loads(request.content)["messages"][-1]
        if (
            active_turn
            and not _is_child_call(request)
            and "hold-turn" in str(last.get("content"))
        ):
            hold_entered.set()
            await release_hold.wait()
            return build("held done")
        return answer(request)

    target_model.mock(side_effect=routed)
    async with AsyncExitStack() as follow_stack:
        follow_stack.callback(release_hold.set)
        async with _another_client(process_services, environment=env_a) as client_a:
            sid = await _start_auto_approved(client_a, workspace)
            await _run_turn(client_a, sid, client_a_prompt)
            await _settled(client_a, sid)
            if after_setup_a is not None:
                await after_setup_a(client_a, sid)
            store = process_services.target_runtimes.for_storage_root(
                str(tmp_path / "sessions")
            )._store
            assert store is not None
            record_before = store._manager._sessions.records[sid]
            await follow_stack.enter_async_context(store._manager.following(sid))
            if active_turn:
                await _start_turn(client_a, sid, "hold-turn")
                await asyncio.wait_for(hold_entered.wait(), timeout=5.0)
            await stop_session(client_a, sid)

        assert store._manager._sessions.records[sid] is record_before
        between_clients()
        async with _another_client(process_services, environment=env_b) as client_b:
            await _resume(client_b, sid)
            assert store._manager._sessions.records[sid] is record_before
            await follow_stack.aclose()
            if active_turn:
                await until_idle(client_b, sid)
            yield client_b, sid


def _write_read_file_hooks(
    workspace: Path, log_path: Path, entries: Sequence[tuple[str, str]]
) -> None:
    hooks = []
    for name, tag in entries:
        prefix = f"{tag}:" if tag else ""
        hooks.append({
            "name": name,
            "type": "pre_tool",
            "match": "read_file",
            "command": _py_hook(
                "import json, os, sys; from pathlib import Path; "
                "d = json.loads(sys.stdin.read() or '{}'); "
                "who = 'child' if d.get('parent_session_id') else 'main'; "
                "owner = os.environ.get('HOOK_OWNER', ''); "
                f"Path({str(log_path)!r}).open('a', encoding='utf-8').write("
                f"f'{prefix}{{owner}}:{{who}}\\n'); print('{{}}')"
            ),
        })
    _write_hooks_toml(workspace, hooks)


def _root_and_child_read_answer(
    build: Callable[..., httpx.Response], sample: Path
) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        last = json.loads(request.content)["messages"][-1]
        if last.get("role") == "tool":
            return build("done")
        text = str(last.get("content"))
        if _is_child_call(request):
            return (
                _tool_call(build, "read_file", {"path": str(sample)})
                if "read sample" in text
                else build("ready")
            )
        if "spawn" in text:
            return _spawn_call(build)
        if "root-read" in text:
            return _tool_call(build, "read_file", {"path": str(sample)})
        return _program_call(
            build,
            "return await tools.agents.send_message({agent_path:'helper',message:'read sample'});",
        )

    return answer


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config")
@pytest.mark.parametrize("active_turn", [False, True], ids=["idle", "active_turn"])
async def test_resident_resume_applies_new_client_hooks(
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    active_turn: bool,
) -> None:
    build = backend_contract_mistral_response
    log_path, sample = tmp_path / "hook-events.log", workspace / "sample.txt"
    sample.write_text("hello", encoding="utf-8")

    def write_client_hooks(owner: str, entries: list[tuple[str, str]]) -> None:
        monkeypatch.setenv("HOOK_OWNER", owner)
        _write_read_file_hooks(workspace, log_path, entries)

    write_client_hooks("A", [("probe", "probe-a"), ("only-a", "only-a")])

    async with _resident_resume(
        process_services,
        workspace,
        tmp_path,
        target_model,
        build,
        _root_and_child_read_answer(build, sample),
        client_a_prompt="spawn",
        active_turn=active_turn,
        between_clients=lambda: write_client_hooks(
            "B", [("probe", "probe-b"), ("added-b", "added-b")]
        ),
    ) as (client_b, sid):
        log_path.write_text("", encoding="utf-8")
        await _run_turn(client_b, sid, "root-read")
        await _run_turn(client_b, sid, "child-read")
        await _settled(client_b, sid)

    events = log_path.read_text(encoding="utf-8").splitlines()
    assert {"probe-b:B:main", "added-b:B:main", "probe-b:B:child"} <= set(events)
    assert not any(e.startswith(("probe-a", "only-a")) or ":A:" in e for e in events)


@pytest.mark.asyncio
@pytest.mark.usefixtures(
    "backend_contract_persistent_config", "alternate_on_other_provider"
)
@pytest.mark.parametrize(
    "mode", ["same_provider_after_root_move", "alternate_mistral_provider"]
)
async def test_resident_resume_applies_new_client_subagent_credentials(
    workspace: Path,
    config_dir: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    mode: str,
) -> None:
    build = backend_contract_mistral_response
    alt = mode == "alternate_mistral_provider"
    _edit_providers(config_dir, ("mistral", "other"), extra_headers={"x-client": "a"})
    if alt:
        _declare_reviewer(config_dir)
    child_name = "reviewer" if alt else "helper"
    spawn_extra = 'config_name:"reviewer"' if alt else 'instructions:"You help."'

    def answer(request: httpx.Request) -> httpx.Response:
        last = json.loads(request.content)["messages"][-1]
        if last.get("role") == "tool" or _is_child_call(request):
            return build("done")
        if "ask again" in str(last.get("content")):
            return _program_call(
                build,
                f"return await tools.agents.send_message({{agent_path:{child_name!r},message:'follow up'}});",
            )
        return _spawn_call(build, name=child_name, extra=spawn_extra)

    async def move_root(client_a: AppServerClient, sid: str) -> None:
        picked = await _pick_model(client_a, sid, "alternate", session_only=True)
        assert picked.status == RuntimeMutationStatus.APPLIED

    async with _resident_resume(
        process_services,
        workspace,
        tmp_path,
        target_model,
        build,
        answer,
        client_a_prompt="delegate",
        after_setup_a=None if alt else move_root,
        between_clients=partial(
            _edit_providers,
            config_dir,
            ("mistral", "other"),
            extra_headers={"x-client": "b"},
        ),
    ) as (client_b, sid):
        await _run_turn(client_b, sid, "ask again")
        await _settled(client_b, sid)

    child_followups = [
        call.request
        for call in target_model.calls
        if _is_child_call(call.request) and "follow up" in call.request.content.decode()
    ]
    assert child_followups
    assert {req.headers["x-client"] for req in child_followups} == {"b"}
    assert {req.headers["authorization"] for req in child_followups} == {
        "Bearer other-key" if alt else "Bearer mock"
    }


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config")
async def test_resident_resume_with_client_environments_applies_new_client_hooks_and_credentials(
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOOK_OWNER", "process")
    monkeypatch.setenv("MISTRAL_API_KEY", "process-key")
    build = backend_contract_mistral_response
    log_path, sample = tmp_path / "hook-events.log", workspace / "sample.txt"
    sample.write_text("hello", encoding="utf-8")
    _write_read_file_hooks(workspace, log_path, [("probe", "")])
    calls_before_b = 0

    async with _resident_resume(
        process_services,
        workspace,
        tmp_path,
        target_model,
        build,
        _root_and_child_read_answer(build, sample),
        client_a_prompt="spawn",
        active_turn=False,
        between_clients=lambda: None,
        env_a=_client_environment(
            workspace,
            key="key-a",
            HOOK_OWNER="A",
            VIBE_EXPERIMENTAL_TARGET_RUNTIME="true",
        ),
        env_b=_client_environment(
            workspace,
            key="key-b",
            HOOK_OWNER="B",
            VIBE_EXPERIMENTAL_TARGET_RUNTIME="true",
        ),
    ) as (client_b, sid):
        log_path.write_text("", encoding="utf-8")
        calls_before_b = len(target_model.calls)
        await _run_turn(client_b, sid, "root-read")
        await _run_turn(client_b, sid, "child-read")
        await _settled(client_b, sid)

    assert set(log_path.read_text(encoding="utf-8").splitlines()) == {
        "B:main",
        "B:child",
    }
    after_b = [call.request for call in target_model.calls[calls_before_b:]]
    assert after_b
    assert any(_is_child_call(req) for req in after_b)
    assert {req.headers["authorization"] for req in after_b} == {"Bearer key-b"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("backend_contract_persistent_config", "other_provider_model")
async def test_target_max_images_lifecycle_and_local_unchanged(
    config_dir: Path,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def configure(default: int | None, sub: int | None, compact: int | None) -> None:
        def entry(
            name: str, alias: str, limit: int | None = None, provider: str = "mistral"
        ) -> dict[str, Any]:
            extra = {} if limit is None else {"max_images": limit}
            return {"name": name, "provider": provider, "alias": alias, **extra}

        _configure(
            config_dir,
            active_model="default",
            compaction_model=entry("summary-model", "summary", compact),
            models=[
                entry("mistral-medium-latest", "default", default),
                entry("mistral-medium-latest", "dup", 9),
                entry("mistral-large-latest", "alternate"),
                entry("mistral-small-latest", "sub-model", sub),
                entry("other-vision-model", "other-vision", 5, provider="other"),
            ],
        )

    def limits(cfg: TargetAgentConfig) -> tuple[object, ...]:
        comp, sub = cfg.compaction_completion, cfg.subagents["reviewer"].completion
        assert comp is not None and sub is not None
        assert cfg.subagents["helper"].completion is None
        return tuple(c.get("max_images", ...) for c in (cfg.completion, comp, sub))

    (agents := config_dir / "agents").mkdir(exist_ok=True)
    for name, extra in (("reviewer", 'active_model = "sub-model"'), ("helper", "")):
        (agents / f"{name}.toml").write_text(
            f'agent_type = "subagent"\ndescription = "{name}"\n'
            f'instructions = "{name}."\n{extra}\n',
            encoding="utf-8",
        )
    configure(3, 4, 2)
    recorded: list[TargetAgentConfig] = []
    original = LocalManagerAttachment.request

    async def spy(self: Any, method: str, params: Any, response_type: Any) -> Any:
        result = await original(self, method, params, response_type)
        if method in {"app_server/session/start", "app_server/session/config/write"}:
            recorded.append(getattr(params, "agent_config", None) or params.config)
        return result

    monkeypatch.setattr(LocalManagerAttachment, "request", spy)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))

    # Start + duplicate-alias, unset same-provider, and cross-provider switches
    async with _another_client(process_services) as client:
        session_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, session_id, "hello")
        assert limits(recorded[0]) == (3, 2, 4)
        for alias, expected in (
            ("dup", (9, 2, 4)),
            ("alternate", (..., 2, 4)),
            ("other-vision", (5, 5, 4)),
        ):
            recorded.clear()
            await _pick_model(client, session_id, alias, session_only=True)
            assert limits(recorded[-1]) == expected
        await _pick_model(client, session_id, "default", session_only=True)
        await stop_session(client, session_id)

    # Resume: update main & subagent while unsetting compaction, then unset all
    for default, sub, compact, expected in (
        (6, 7, None, (6, ..., 7)),
        (None, None, None, (..., ..., ...)),
    ):
        configure(default, sub, compact)
        recorded.clear()
        async with _another_client(process_services) as client:
            await _resume(client, session_id)
            assert limits(recorded[-1]) == expected
            await stop_session(client, session_id)

    # Local Session unchanged with the same config and subagents
    recorded.clear()
    _use_runtime(monkeypatch, "local")
    async with _another_client(process_services) as client:
        local_id = await _start_auto_approved(client, workspace)
        await _run_turn(client, local_id, "hello")
        assert recorded == []
        await stop_session(client, local_id)
