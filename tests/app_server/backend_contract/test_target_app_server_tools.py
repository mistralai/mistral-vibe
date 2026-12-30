"""Vibe's own tools on a target runtime Session (the opt-in is on).

The app server declares them in ``AgentConfig.tools`` and answers their
``client_tool`` callbacks, as on a local Session on the Session API path, so the
model gets the same tools and reads the same results.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
import json
from pathlib import Path
from typing import Any, cast

from git import Repo
import httpx
from mistralai.vibe.harness.app_server.session.transport import (
    SessionTurnActiveError as TargetSessionTurnActiveError,
)
import pytest
import pytest_asyncio
import respx

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    AgentHarnessState as ApiAgentHarnessState,
    ToolDefinition as ApiToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionTurnConflictError as ApiSessionTurnConflictError,
)
from tests.app_server.backend_contract.conftest import (
    connect_backend_contract_client,
    read_session,
    stop_session,
    until_idle,
)
from vibe.app_server import _target_session_store
from vibe.app_server._config_writer import SessionConfigWriter
from vibe.app_server._local_projects import LocalProjectStore
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._provided_tools import USER_QUESTION, VIBE_PROVIDED_TOOL_NAMES
from vibe.app_server._session_api_commands import SessionApiCommands
from vibe.app_server._target_runtime_session import TargetRuntimeSession
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server._unified_scratchpad import SCRATCHPAD_TOOL_NAME
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import (
    CompletedEffectState,
    PublicCheckpointEntry,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicSessionProject,
    TextContentBlock,
    UserAnswer,
    UserInputCallbackOutput,
    UserQuestionResult,
)
from vibe.app_server.protocol import (
    SESSION_SPAWN_METHOD,
    AgentConfig,
    CallbackCallParams,
    CallbackCallResponse,
    CallbackResult,
    CallbackResultParams,
    ClientCapabilities,
    ServerRequest,
    SessionOptions,
    SessionReadResponse,
    SessionResumeParams,
    SessionSpawnParams,
    SessionSpawnResponse,
    SessionStartParams,
    SessionStartResponse,
    TurnInterruptParams,
    TurnStartParams,
    TurnStartResponse,
)

pytestmark = pytest.mark.one_path

_DESKTOP = ClientCapabilities(
    callback_kinds=["approval", "user_input"],
    session_spawn=True,
    session_peers=True,
    agent_worktrees=True,
    agent_projects=True,
)
"""What Vibe Desktop declares: it starts sessions, and lets agents move theirs."""

_VIBE_TOOLS = {
    *VIBE_PROVIDED_TOOL_NAMES.values(),
    SCRATCHPAD_TOOL_NAME,
    USER_QUESTION.partition(".")[2],
}
"""The tools the app server serves; the runtimes' own built-ins differ."""


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


@pytest_asyncio.fixture
async def desktop(
    target_model: respx.Route,
    process_services: ProcessServices,
    backend_contract_persistent_config: None,
) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=_DESKTOP,
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


async def _start(
    client: AppServerClient,
    workspace: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    target: bool = True,
    approval_policy: str = "auto-approve",
) -> str:
    """A new Session, on the runtime ``target`` picks."""
    monkeypatch.setenv(
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true" if target else "false"
    )
    started = SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(
                agent_config=AgentConfig(
                    cwd=str(workspace), approval_policy=approval_policy
                )
            ),
        )
    )
    return started.state.session.id


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text=text)]),
    )
    await until_idle(client, session_id)


def _tool_call(
    build: Callable[..., httpx.Response],
    name: str,
    arguments: dict[str, Any],
    *,
    call_id: str = "call_1",
) -> httpx.Response:
    return build(
        "",
        tool_calls=[
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ],
    )


def _offered(request: httpx.Request) -> set[str]:
    """The tools the model may call directly in ``request``."""
    body = json.loads(request.content)
    return {tool["function"]["name"] for tool in body.get("tools") or []}


def _tool_results(request: httpx.Request) -> list[str]:
    body = json.loads(request.content)
    return [m["content"] for m in body["messages"] if m["role"] == "tool"]


async def _only_effect(client: AppServerClient, session_id: str) -> PublicEffectEntry:
    read = await read_session(client, session_id)
    [effect] = [
        entry
        for entry in read.state.history or []
        if isinstance(entry, PublicEffectEntry)
    ]
    return effect


@pytest.mark.asyncio
async def test_a_target_session_offers_the_vibe_tools_a_local_session_offers(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A client that starts sessions, and lets agents move theirs.
    *Do*: Run a Turn on a local Session, then on a target Session.
    *Assert*: The target's model is offered every tool the local one is.
    """
    # Prepare
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    local = await _start(desktop, workspace, monkeypatch, target=False)
    await _run_turn(desktop, local, "hi")
    on_local = _offered(target_model.calls[-1].request) & _VIBE_TOOLS

    # Do
    target = await _start(desktop, workspace, monkeypatch)
    await _run_turn(desktop, target, "hi")

    # Assert
    on_target = _offered(target_model.calls[-1].request) & _VIBE_TOOLS
    assert {
        "todo",
        "start_session",
        "list_sessions",
        "ask_user_question",
        "cron",
        "enter_worktree",
    } <= on_target
    assert on_local <= on_target


@pytest.mark.asyncio
async def test_a_vibe_tool_runs_on_a_target_session_and_reads_as_on_local(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session whose model writes its todo list.
    *Do*: Run the Turn.
    *Assert*: The todo tool runs: the model reads its JSON result and the
    history records the completed call, as on a local Session.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    todos = {
        "action": "write",
        "todos": [{"id": "1", "content": "Ship it", "status": "pending"}],
    }
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "todo", todos),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "plan it")

    # Assert
    # The exact text the local Session's model reads (test_app_server_tools.py).
    assert _tool_results(target_model.calls[-1].request) == [
        json.dumps({
            "verb": "Updated",
            "todos": [
                {
                    "id": "1",
                    "content": "Ship it",
                    "status": "pending",
                    "priority": "medium",
                }
            ],
            "total_count": 1,
            "message": "Updated 1 todos",
        })
    ]
    effect = await _only_effect(desktop, session_id)
    assert isinstance(effect.state, CompletedEffectState)
    assert effect.state.output == {
        "todos": [
            {"id": "1", "content": "Ship it", "status": "pending", "priority": "medium"}
        ]
    }


async def _read_until(
    client: AppServerClient,
    session_id: str,
    done: Callable[[SessionReadResponse], bool],
) -> SessionReadResponse:
    async with asyncio.timeout(10):
        while not done(read := await read_session(client, session_id)):
            await asyncio.sleep(0.05)
    return read


@pytest.mark.asyncio
async def test_the_agent_moves_a_target_session_to_a_project_when_its_turn_ends(
    desktop: AppServerClient,
    workspace: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session, and a project in another folder.
    *Do*: Its model moves the Session to the project and ends its Turn, then
    the next Turn reads a file of the project by a relative path.
    *Assert*: The Session runs in the project's folder, stamped with the
    project, as a local Session moves.
    """
    # Prepare
    folder = (tmp_path / "repo").resolve()
    folder.mkdir()
    (folder / "only-here.txt").write_text("found it")
    project = LocalProjectStore().create(name="repo", root_path=folder)
    session_id = await _start(desktop, workspace, monkeypatch)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "move_to_project",
                {"project_id": project.id},
            ),
            backend_contract_mistral_response("Moving"),
            _tool_call(
                backend_contract_mistral_response,
                "read_file",
                {"path": "only-here.txt"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "work on my repo")
    moved = await _read_until(
        desktop, session_id, lambda read: read.state.session.project is not None
    )
    await _run_turn(desktop, session_id, "read it")

    # Assert
    assert moved.state.session.cwd == str(folder)
    assert moved.state.session.project == PublicSessionProject(
        kind="local", id=project.id
    )
    assert "found it" in json.dumps(_tool_results(target_model.calls[-1].request))


@pytest.mark.asyncio
async def test_the_agent_compacts_a_target_sessions_context_when_its_turn_ends(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session whose model asks to compact its context.
    *Do*: Run the Turn.
    *Assert*: Once the Turn ends, the Session compacts with the model's
    instructions, as a local Session does.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "compact_context",
                {"extra_instructions": "Keep the file list"},
            ),
            backend_contract_mistral_response("Compacting"),
            backend_contract_mistral_response("The summary"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "compact the context")

    # Assert: the compaction's entry shows as soon as its summary is asked
    # for, and completes once the summary is in
    await _read_until(
        desktop,
        session_id,
        lambda read: any(
            isinstance(entry, PublicCheckpointEntry)
            and entry.kind == "compaction"
            and entry.generation_status is PublicEntryGenerationStatus.COMPLETED
            for entry in read.state.history or []
        ),
    )
    assert len(target_model.calls) == 3
    assert "Keep the file list" in target_model.calls[-1].request.content.decode()


@pytest.mark.asyncio
async def test_start_session_on_a_target_session_asks_the_client_to_start_it(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session whose model starts a worker in a new worktree.
    *Do*: Run the Turn, the client starting the session it is asked for.
    *Assert*: The client is asked with the model's arguments, and the model
    reads the session the client started.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "start_session",
                {
                    "prompt": "Fix the flaky test",
                    "placement": "new_worktree",
                    "link": "attached",
                },
            ),
            backend_contract_mistral_response("Started"),
        ]
    )
    asked: list[SessionSpawnParams] = []
    incoming = desktop.incoming()

    async def answer() -> None:
        async for message in incoming:
            if isinstance(message, ServerRequest) and (
                message.method == SESSION_SPAWN_METHOD
            ):
                asked.append(SessionSpawnParams.model_validate(message.params))
                await desktop.respond(
                    message.id,
                    SessionSpawnResponse(session_id="worker-1", title="Flaky test"),
                )

    answering = asyncio.create_task(answer())

    # Do
    try:
        await _run_turn(desktop, session_id, "split it")
    finally:
        answering.cancel()
        with suppress(asyncio.CancelledError):
            await answering
        await incoming.aclose()

    # Assert
    [spawn] = asked
    assert spawn.parent_session_id == session_id
    assert spawn.prompt == "Fix the flaky test"
    assert spawn.checkout.kind == "new_worktree"
    [result] = _tool_results(target_model.calls[-1].request)
    assert "worker-1" in result
    effect = await _only_effect(desktop, session_id)
    assert isinstance(effect.state, CompletedEffectState)


def _git_checkout(folder: Path) -> None:
    repo = Repo.init(folder, initial_branch="main")
    repo.config_writer().set_value("user", "name", "Tester").release()
    repo.config_writer().set_value("user", "email", "t@example.com").release()
    (folder / "file.txt").write_text("hello\n")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_the_step_after_enter_worktree_edits_the_worktree_on_both_runtimes(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    target: bool,
) -> None:
    """*Prepare*: A Session in a git checkout whose model enters a worktree,
    then, at its next step, writes ``note.txt`` by a relative path.
    *Do*: Run the Turn.
    *Assert*: The Session runs in the worktree, the note is written there and
    not in the user's checkout, the model read where it moved, and history
    shows no move row, on a target Session as on a local one.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=target)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "enter_worktree", {"name": "note"}
            ),
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "in the worktree\n"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "write a note in a worktree")

    # Assert
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.resolve() != workspace.resolve()
    assert (cwd / "note.txt").read_text() == "in the worktree\n"
    assert not (workspace / "note.txt").exists()
    [entered, _written] = _tool_results(target_model.calls[-1].request)
    assert f"From your next step, commands and relative paths run in {cwd}" in entered
    history = (await read_session(desktop, session_id)).state.history or []
    assert not [entry for entry in history if isinstance(entry, PublicCheckpointEntry)]


@pytest.mark.asyncio
async def test_a_target_session_saved_without_its_folder_enters_a_worktree(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session in a git checkout, saved in the runtime
    without its folder, whose model enters a worktree and then, at its next
    step, writes ``note.txt`` by a relative path.
    *Do*: Run the Turn, then reopen the Session and read the note back.
    *Assert*: The Session moves into the worktree and runs there, as a Session
    saved with its folder does, and the move survives the reopen.
    """
    # Prepare
    _git_checkout(workspace)
    started_with = _target_session_store._agent_config

    def without_folder(*args: Any, **kwargs: Any) -> Any:
        agent_config, provider = started_with(*args, **kwargs)
        return agent_config.model_copy(update={"workdir": None}), provider

    monkeypatch.setattr(_target_session_store, "_agent_config", without_folder)
    session_id = await _start(desktop, workspace, monkeypatch)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "enter_worktree", {"name": "note"}
            ),
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "in the worktree\n"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "write a note in a worktree")

    # Assert
    [entered, _written] = _tool_results(target_model.calls[-1].request)
    assert "From your next step" in entered
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.resolve() != workspace.resolve()
    assert (cwd / "note.txt").read_text() == "in the worktree\n"
    assert not (workspace / "note.txt").exists()

    # The move lands in the runtime's saved configuration, from no folder, and
    # survives a reopen: the Session still runs in the worktree.
    await stop_session(desktop, session_id)
    monkeypatch.setattr(_target_session_store, "_agent_config", started_with)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "read_file", {"path": "note.txt"}
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    reopened = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=_DESKTOP,
        process_services=process_services,
    )
    try:
        await reopened.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
        await _run_turn(reopened, session_id, "read the note")
        reread = await read_session(reopened, session_id)
    finally:
        await reopened.close()

    assert Path(reread.state.session.cwd or "").resolve() == cwd.resolve()
    read = _tool_results(target_model.calls[-1].request)[-1]
    assert "in the worktree" in read


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_a_second_enter_worktree_in_one_step_is_refused_on_both_runtimes(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    target: bool,
) -> None:
    """*Prepare*: A Session in a git checkout whose model enters two worktrees
    in one step.
    *Do*: Run the Turn.
    *Assert*: The second call is refused and the Session runs in the first
    worktree, on a target Session as on a local one.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=target)
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response(
                "",
                tool_calls=[
                    {
                        "id": f"call_{name}",
                        "index": index,
                        "type": "function",
                        "function": {
                            "name": "enter_worktree",
                            "arguments": json.dumps({"name": name}),
                        },
                    }
                    for index, name in enumerate(("first", "second"))
                ],
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "enter two worktrees")

    # Assert
    [first, second] = _tool_results(target_model.calls[-1].request)
    assert "From your next step" in first
    assert "already moving into a worktree" in second
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.name.endswith("first")


@pytest.mark.asyncio
async def test_a_target_move_interrupted_while_announced_stays_whole(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session in a git checkout whose model enters a
    worktree; the user interrupts the Turn while the app server announces the
    move.
    *Do*: Run a next Turn whose model writes ``note.txt``.
    *Assert*: The Session stays in the worktree, where the app server already
    followed it: the note is written there without asking, not in the
    user's checkout.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=True)
    announcing = asyncio.Event()

    async def announce_forever(*_args: object, **_kwargs: object) -> None:
        announcing.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_landed_in_worktree", announce_forever
    )
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "enter_worktree", {"name": "cut"}
            ),
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "in the worktree\n"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    started = TurnStartResponse.model_validate(
        await desktop.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="enter a worktree")],
            ),
        )
    )
    async with asyncio.timeout(60):
        await announcing.wait()
    await desktop.request(
        "turn/interrupt",
        TurnInterruptParams(session_id=session_id, expected_turn_id=started.turn.id),
    )
    await until_idle(desktop, session_id)

    # Do
    await _run_turn(desktop, session_id, "write a note")

    # Assert
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.resolve() != workspace.resolve()
    assert (cwd / "note.txt").read_text() == "in the worktree\n"
    assert not (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_a_target_move_the_runtime_keeps_stays_held(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session in a git checkout whose model enters a
    worktree; following the move fails in the app server, and the runtime
    refuses the move back.
    *Do*: Run the Turn.
    *Assert*: The call fails, and the Session stays recorded in the worktree
    the runtime keeps it in, which stays on disk.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=True)
    enter_folder = SessionApiCommands.enter_folder
    writes: list[str] = []

    async def refuse_the_move_back(self: SessionApiCommands, workdir: str) -> None:
        writes.append(workdir)
        if len(writes) > 1:
            raise RuntimeError("the runtime refused the move back")
        await enter_folder(self, workdir)

    async def fail(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("following the move failed")

    monkeypatch.setattr(SessionApiCommands, "enter_folder", refuse_the_move_back)
    monkeypatch.setattr(UnifiedHarnessBackendAdapter, "_landed_in_worktree", fail)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "enter_worktree", {"name": "kept"}
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "enter a worktree")

    # Assert
    [failed] = _tool_results(target_model.calls[-1].request)
    assert "following the move failed" in failed
    assert "moving the session back failed" in failed
    [entered, _back] = writes
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd == Path(entered)
    assert cwd.is_dir()


@pytest.mark.asyncio
async def test_a_target_move_that_committed_then_failed_is_followed(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session in a git checkout whose model enters a
    worktree, then writes ``note.txt``; the runtime commits the move, then
    fails the write, as when only saving its read model fails.
    *Do*: Run the Turn.
    *Assert*: The call succeeds and the Session runs in the worktree the
    runtime moved it to: the note is written there, not in the checkout.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=True)
    update = SessionConfigWriter.update
    failed: list[str] = []

    async def committed_then_failed(
        self: SessionConfigWriter, change: Any, **kwargs: Any
    ) -> Any:
        written = await update(self, change, **kwargs)
        if (
            not failed
            and written.workdir is not None
            and Path(written.workdir).name == "late"
        ):
            failed.append(written.workdir)
            raise RuntimeError("saving the read model failed")
        return written

    monkeypatch.setattr(SessionConfigWriter, "update", committed_then_failed)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "enter_worktree", {"name": "late"}
            ),
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "in the worktree\n"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "write a note in a worktree")

    # Assert
    assert failed
    [entered, _written] = _tool_results(target_model.calls[-1].request)
    assert "From your next step" in entered
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.name == "late"
    assert (cwd / "note.txt").read_text() == "in the worktree\n"
    assert not (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_a_target_move_interrupted_after_it_committed_is_followed(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session in a git checkout whose model enters a
    worktree; the runtime commits the move, and the user interrupts the Turn
    before the write returns.
    *Do*: Run a next Turn whose model writes ``note.txt``.
    *Assert*: The Session follows the move the runtime made: it runs in the
    worktree, which stays on disk, and the note is written there.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=True)
    update = SessionConfigWriter.update
    committed = asyncio.Event()

    async def committed_then_stuck(
        self: SessionConfigWriter, change: Any, **kwargs: Any
    ) -> Any:
        written = await update(self, change, **kwargs)
        if (
            not committed.is_set()
            and written.workdir is not None
            and Path(written.workdir).name == "cut"
        ):
            committed.set()
            await asyncio.Event().wait()
        return written

    monkeypatch.setattr(SessionConfigWriter, "update", committed_then_stuck)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response, "enter_worktree", {"name": "cut"}
            ),
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "in the worktree\n"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )
    started = TurnStartResponse.model_validate(
        await desktop.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id,
                message=[TextContentBlock(text="enter a worktree")],
            ),
        )
    )
    async with asyncio.timeout(60):
        await committed.wait()
    await desktop.request(
        "turn/interrupt",
        TurnInterruptParams(session_id=session_id, expected_turn_id=started.turn.id),
    )
    await until_idle(desktop, session_id)

    # Do
    await _run_turn(desktop, session_id, "write a note")

    # Assert
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.name == "cut"
    assert cwd.is_dir()
    assert (cwd / "note.txt").read_text() == "in the worktree\n"
    assert not (workspace / "note.txt").exists()


@pytest.mark.asyncio
async def test_a_target_session_refused_a_move_stays_where_it_is(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session in a git checkout whose model starts a
    background process, enters a worktree, then writes ``note.txt``.
    *Do*: Run the Turn.
    *Assert*: The target runtime refuses the move while the process runs: the
    call fails, and the Session and its next step stay in the user's checkout.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=True)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "run_typescript",
                {"code": "return await tools.process.start({command: 'sleep 30'});"},
            ),
            _tool_call(
                backend_contract_mistral_response, "enter_worktree", {"name": "busy"}
            ),
            _tool_call(
                backend_contract_mistral_response,
                "write_file",
                {"path": "note.txt", "content": "in the checkout\n"},
            ),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "start a process, then write a note")

    # Assert
    [_started, refused, _written] = _tool_results(target_model.calls[-1].request)
    assert "The session could not move into" in refused
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.resolve() == workspace.resolve()
    assert (workspace / "note.txt").read_text() == "in the checkout\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_a_subagent_cannot_enter_a_worktree_on_both_runtimes(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    target: bool,
) -> None:
    """*Prepare*: A Session in a git checkout whose subagent tries to enter a
    worktree.
    *Do*: Run the Turn and wait for the subagent.
    *Assert*: The subagent's call is refused, and the Session stays in the
    user's checkout, on a target Session as on a local one.
    """
    # Prepare
    _git_checkout(workspace)
    session_id = await _start(desktop, workspace, monkeypatch, target=target)
    child_steps = iter([
        _tool_call(
            backend_contract_mistral_response, "enter_worktree", {"name": "mine"}
        ),
        backend_contract_mistral_response("child done"),
    ])
    root_steps = iter([
        _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": "const h = await tools.agents.spawn("
                '{instructions:"You help.",name:"helper",message:"child task"});'
                "return await tools.agents.wait({handles:[h]});"
            },
        ),
        backend_contract_mistral_response("delegated"),
    ])
    child_calls: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            child_calls.append(request)
            return next(child_steps)
        return next(root_steps)

    target_model.mock(side_effect=answer)

    # Do
    await _run_turn(desktop, session_id, "delegate")
    await desktop.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )

    # Assert
    [refused] = _tool_results(child_calls[-1])
    assert "Only a top-level session can move into a worktree" in refused
    cwd = Path((await read_session(desktop, session_id)).state.session.cwd or "")
    assert cwd.resolve() == workspace.resolve()


def _is_child_call(request: httpx.Request) -> bool:
    messages = json.loads(request.content)["messages"]
    return any(
        item.get("role") == "user" and "child task" in str(item.get("content"))
        for item in messages
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_a_subagent_cannot_start_a_session_on_both_runtimes(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
    target: bool,
) -> None:
    """*Prepare*: A Session whose subagent calls ``start_session``.
    *Do*: Run the Turn and wait for the subagent.
    *Assert*: The subagent's call is refused with the ``session_depth`` reason
    and the client is never asked to start a session, on a target Session as on
    a local one.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch, target=target)
    child_steps = iter([
        _tool_call(
            backend_contract_mistral_response,
            "start_session",
            {
                "title": "nested",
                "placement": "current_checkout",
                "link": "attached",
                "prompt": "Reply with the single word OK.",
            },
            call_id="child_call_1",
        ),
        backend_contract_mistral_response("child done"),
    ])
    root_steps = iter([
        _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": "const h = await tools.agents.spawn("
                '{instructions:"You help.",name:"helper",message:"child task"});'
                "return await tools.agents.wait({handles:[h]});"
            },
            call_id="root_call_1",
        ),
        backend_contract_mistral_response("delegated"),
    ])
    child_calls: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            child_calls.append(request)
            return next(child_steps)
        return next(root_steps)

    target_model.mock(side_effect=answer)
    asked: list[SessionSpawnParams] = []
    incoming = desktop.incoming()

    async def answer_spawn() -> None:
        async for message in incoming:
            if (
                isinstance(message, ServerRequest)
                and message.method == SESSION_SPAWN_METHOD
            ):
                asked.append(SessionSpawnParams.model_validate(message.params))
                await desktop.respond(
                    message.id,
                    SessionSpawnResponse(session_id="worker-1", title="nested"),
                )

    # Do
    spawning = asyncio.create_task(answer_spawn())
    try:
        await _run_turn(desktop, session_id, "delegate")
        await desktop.request(
            "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
        )
    finally:
        spawning.cancel()
        with suppress(asyncio.CancelledError):
            await spawning
        await incoming.aclose()

    # Assert
    [refused] = _tool_results(child_calls[-1])
    assert "A subagent cannot start sessions" in refused
    assert "session_depth" in refused
    assert asked == []


@pytest.mark.asyncio
async def test_a_subagent_of_a_target_session_runs_vibe_tools_but_not_root_only_ones(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session whose subagent writes its todo list, then
    tries to set its root's goal.
    *Do*: Run the Turn and wait for the subagent.
    *Assert*: The subagent's todo runs, and the goal tool is refused to it, as
    on a local Session: only the main agent may call it.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    todos = {
        "action": "write",
        "todos": [{"id": "1", "content": "Look", "status": "pending"}],
    }
    child_steps = iter([
        _tool_call(backend_contract_mistral_response, "todo", todos),
        _tool_call(
            backend_contract_mistral_response, "create_goal", {"objective": "Mine"}
        ),
        backend_contract_mistral_response("child done"),
    ])
    root_steps = iter([
        _tool_call(
            backend_contract_mistral_response,
            "run_typescript",
            {
                "code": "const h = await tools.agents.spawn("
                '{instructions:"You help.",name:"helper",message:"child task"});'
                "return await tools.agents.wait({handles:[h]});"
            },
        ),
        backend_contract_mistral_response("delegated"),
    ])
    child_calls: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if _is_child_call(request):
            child_calls.append(request)
            return next(child_steps)
        return next(root_steps)

    target_model.mock(side_effect=answer)

    # Do
    await _run_turn(desktop, session_id, "delegate")
    await desktop.request(
        "session/subagents/wait", {"sessionId": session_id, "timeoutMs": 10_000}
    )

    # Assert
    results = _tool_results(child_calls[-1])
    assert json.loads(results[0])["message"] == "Updated 1 todos"
    assert "Only the main agent can call vibe.create_goal" in results[1]


@pytest.mark.asyncio
async def test_a_target_sessions_question_reaches_the_user_and_the_model_reads_the_answer(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session whose model asks the user a question.
    *Do*: Run the Turn, the user answering the question the client shows.
    *Assert*: The client is asked, and the model reads the user's answer.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    target_model.mock(
        side_effect=[
            _tool_call(
                backend_contract_mistral_response,
                "ask_user_question",
                {
                    "questions": [
                        {
                            "question": "Ship it?",
                            "options": [{"label": "Yes"}, {"label": "No"}],
                        }
                    ]
                },
            ),
            backend_contract_mistral_response("Shipping"),
        ]
    )
    answer = UserInputCallbackOutput(
        result=UserQuestionResult(
            answers=[UserAnswer(question="Ship it?", answer="Yes")]
        )
    )
    asked: list[str] = []
    incoming = desktop.incoming()

    async def answer_question() -> None:
        async for message in incoming:
            if not (
                isinstance(message, ServerRequest) and message.method == "callback/call"
            ):
                continue
            callback = CallbackCallParams.model_validate(message.params).callback
            await desktop.respond(
                message.id, CallbackCallResponse(callback_id=callback.callback_id)
            )
            asked.append(callback.detail.kind)
            await desktop.request(
                "callback/result",
                CallbackResultParams(
                    session_id=session_id,
                    result=CallbackResult(
                        callback_id=callback.callback_id,
                        output=answer.model_dump(mode="json", by_alias=True),
                    ),
                ),
            )

    answering = asyncio.create_task(answer_question())

    # Do
    try:
        await _run_turn(desktop, session_id, "ask me")
    finally:
        answering.cancel()
        with suppress(asyncio.CancelledError):
            await answering
        await incoming.aclose()

    # Assert
    assert asked == ["user_input"]
    [result] = _tool_results(target_model.calls[-1].request)
    assert json.loads(result) == answer.result.model_dump(mode="json", by_alias=True)


@pytest.mark.asyncio
async def test_a_tool_declared_after_a_target_session_started_runs(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session that starts without ``todo``, and is given it
    while it starts, once the runtime bound its tools.
    *Do*: Run its first Turn, whose model writes its todo list.
    *Assert*: The Turn's model is offered ``todo``, and the call runs.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    start = _target_session_store.TargetSessionStore._start
    finish_start = _target_session_store.TargetSessionStore._finish_start
    declared: list[Any] = []

    async def without_todo(
        store: _target_session_store.TargetSessionStore,
        attachment: Any,
        session: TargetRuntimeSession,
        transport: Any,
        **kwargs: Any,
    ) -> str:
        declared.extend(transport.declared_tools)
        transport.declared_tools = tuple(
            tool for tool in declared if tool.name != "todo"
        )
        return await start(store, attachment, session, transport, **kwargs)

    async def redeclared(
        store: _target_session_store.TargetSessionStore,
        attachment: Any,
        session: TargetRuntimeSession,
        *args: Any,
    ) -> None:
        # What `SessionApiCommands.write_tools` records while the Session is
        # not started yet: here, the app server's tools again.
        session._transport.declared_tools = tuple(declared)
        await finish_start(store, attachment, session, *args)

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_start", without_todo
    )
    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_finish_start", redeclared
    )
    todos = {
        "action": "write",
        "todos": [{"id": "1", "content": "Ship it", "status": "pending"}],
    }
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "todo", todos),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "plan it")

    # Assert
    assert "todo" in _offered(target_model.calls[0].request)
    [result] = _tool_results(target_model.calls[-1].request)
    assert json.loads(result)["message"] == "Updated 1 todos"


@pytest.mark.asyncio
async def test_tools_a_target_session_could_not_write_at_its_start_are_written_after_its_turn(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session that starts without ``todo``, is given it
    while it starts, and whose start fails to write it.
    *Do*: Run two Turns; the second one's model writes its todo list.
    *Assert*: The first Turn's model is not offered ``todo``; the second one's
    is, and the call runs.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    start = _target_session_store.TargetSessionStore._start
    finish_start = _target_session_store.TargetSessionStore._finish_start
    declared: list[Any] = []

    async def without_todo(
        store: _target_session_store.TargetSessionStore,
        attachment: Any,
        session: TargetRuntimeSession,
        transport: Any,
        **kwargs: Any,
    ) -> str:
        declared.extend(transport.declared_tools)
        transport.declared_tools = tuple(
            tool for tool in declared if tool.name != "todo"
        )
        return await start(store, attachment, session, transport, **kwargs)

    async def redeclared(
        store: _target_session_store.TargetSessionStore,
        attachment: Any,
        session: TargetRuntimeSession,
        *args: Any,
    ) -> None:
        session._transport.declared_tools = tuple(declared)
        await finish_start(store, attachment, session, *args)

    async def refused(*args: Any) -> None:
        raise RuntimeError("config/write refused")

    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_start", without_todo
    )
    monkeypatch.setattr(
        _target_session_store.TargetSessionStore, "_finish_start", redeclared
    )
    monkeypatch.setattr(_target_session_store, "_write_tools_during_start", refused)
    todos = {
        "action": "write",
        "todos": [{"id": "1", "content": "Ship it", "status": "pending"}],
    }
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("Hello"),
            _tool_call(backend_contract_mistral_response, "todo", todos),
            backend_contract_mistral_response("Done"),
        ]
    )

    # Do
    await _run_turn(desktop, session_id, "hi")
    await _run_turn(desktop, session_id, "plan it")

    # Assert
    assert "todo" not in _offered(target_model.calls[0].request)
    assert "todo" in _offered(target_model.calls[1].request)
    [result] = _tool_results(target_model.calls[-1].request)
    assert json.loads(result)["message"] == "Updated 1 todos"


@pytest.mark.asyncio
async def test_a_reopened_target_session_runs_vibe_tools(
    desktop: AppServerClient,
    workspace: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A target Session that ran a Turn and stopped.
    *Do*: Reopen it from another app server, and run a Turn whose model
    writes its todo list.
    *Assert*: The model is offered ``todo`` and reads its result.
    """
    # Prepare
    session_id = await _start(desktop, workspace, monkeypatch)
    target_model.mock(return_value=backend_contract_mistral_response("Done"))
    await _run_turn(desktop, session_id, "hi")
    await stop_session(desktop, session_id)
    todos = {
        "action": "write",
        "todos": [{"id": "1", "content": "Again", "status": "pending"}],
    }
    target_model.mock(
        side_effect=[
            _tool_call(backend_contract_mistral_response, "todo", todos),
            backend_contract_mistral_response("Done"),
        ]
    )
    reopened = await connect_backend_contract_client(
        session_options=SessionOptions(),
        capabilities=_DESKTOP,
        process_services=process_services,
    )

    # Do
    try:
        await reopened.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
        await _run_turn(reopened, session_id, "plan it")
    finally:
        await reopened.close()

    # Assert
    assert "todo" in _offered(target_model.calls[-2].request)
    [result] = _tool_results(target_model.calls[-1].request)
    assert json.loads(result)["message"] == "Updated 1 todos"


class _BusyTargetTransport:
    """A started target Session whose Turn runs: ``idle_admission`` refuses."""

    session_id = "s-target"
    started = True
    active_turn_id = "left-turn"

    def __init__(self) -> None:
        self.writes = 0

    async def open(self) -> None:
        return None

    @asynccontextmanager
    async def idle_admission(self) -> AsyncIterator[None]:
        raise TargetSessionTurnActiveError("A Turn runs", active_turn_id="left-turn")
        yield

    async def request(self, method: str, params: Any, result_type: Any) -> Any:
        if method == "app_server/session/config/read":
            return result_type(config=ApiAgentHarnessState())
        self.writes += 1
        return result_type(config=ApiAgentHarnessState(), last_event_id="e1")


@pytest.mark.asyncio
async def test_tools_written_to_a_busy_target_session_wait_for_its_turn_end(
    tmp_path: Path,
) -> None:
    """*Prepare*: A target Session running a Turn, as one a stopped process left.
    *Do*: Write the app server's tools.
    *Assert*: Nothing is written, and the write is refused as the Turn
    conflict on which the tool bridge keeps the tools pending.
    """
    # Prepare
    transport = _BusyTargetTransport()
    session = TargetRuntimeSession(
        cast(Any, transport),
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
    commands = SessionApiCommands.for_target(
        session, cast(Any, transport), cast(Any, object()), lambda _: None
    )

    # Do / Assert
    with pytest.raises(ApiSessionTurnConflictError):
        await commands.write_tools([ApiToolDefinition(namespace="vibe", name="todo")])
    assert transport.writes == 0
