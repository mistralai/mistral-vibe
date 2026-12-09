"""A root resumed on a new Host lists a subagent it left running, with the status of its own Session."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustTextContentBlock,
)
from mistralai_vibe_local_harness.vibe import _local_actions
from tests.app_server._session_api_harness import api_host, model_answer
from tests.stubs.subagent_programs import spawn_and_wait, spawn_only
from vibe.app_server._event_id_ceilings import CEILING_FILENAME
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
    UnifiedHarnessBackendHostAdapter,
    _stored_child_summaries,
)
from vibe.app_server.events import HistoryEntryUpdated, TurnCompleted
from vibe.app_server.models import (
    IdleSessionStatus,
    PublicChildSession,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    PageRequest,
    SessionOptions,
    SessionReadParams,
    SessionResumeParams,
    SessionStartParams,
    TurnStartParams,
)

SUBAGENT = "researcher"
AGENT_TYPE = "reviewer"
REVIEWER = """\
description = "Reviews a diff and reports what it found"
agent_type = "subagent"
enabled_tools = ["read_file"]
"""


class _Model:
    """The root spawns subagent "researcher" of type "reviewer", whose Turn
    never ends.
    """

    def __init__(self) -> None:
        self.root_completions = 0
        self.never = asyncio.Event()
        self.child_blocked = asyncio.Event()
        # The subagent's tool calls before it waits on its model.
        self.child_tools = 0

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            child = await self.child_call(action)
            if child is not None:
                return child
            self.child_blocked.set()
            await self.never.wait()
        self.root_completions += 1
        if self.root_completions > 1:
            return model_answer(action, [RustTextContentBlock(text="done")])
        # The program helper has no agent type argument, and a named agent type
        # brings its own instructions, so the spawn gives none.
        typed = spawn_only(SUBAGENT, "Look").replace(
            'instructions: "Follow the message.", message:',
            f"config_name: {json.dumps(AGENT_TYPE)}, message:",
            1,
        )
        spawn = RustCompletionResultToolCallPart(
            id="program-1",
            name="run_typescript",
            arguments_json=json.dumps({"code": typed}),
        )
        return model_answer(action, [spawn], finish_reason="tool_call")

    async def child_call(self, action: Any) -> RustCompletionSucceededEvent | None:
        """The subagent's answer before it waits on its model; None waits."""
        return None


def _options(tmp_path: Path) -> SessionOptions:
    return SessionOptions(cwd=str(tmp_path), auto_approve=True, trust_workspace=True)


async def _host(
    tmp_path: Path, process_services: ProcessServices
) -> UnifiedHarnessBackendHostAdapter:
    """``api_host``, loading project files, so the "reviewer" type binds."""
    agents = tmp_path / ".vibe" / "agents"
    agents.mkdir(parents=True, exist_ok=True)
    (agents / f"{AGENT_TYPE}.toml").write_text(REVIEWER, encoding="utf-8")
    return await api_host(
        tmp_path,
        _options(tmp_path),
        process_services=process_services,
        sources=("project",),
    )


@dataclass
class _Stored:
    root_id: str
    child_id: str
    child_state: str
    # The highest event IDs the root's subscriber saw, of the root and of the
    # subagent.
    root_event_id: int
    child_event_id: int


async def _store_root_with_subagent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    model: _Model | None = None,
) -> _Stored:
    """Run a root Turn that spawns the subagent until the root's Turn ends and
    the subagent waits on its model, then shut the Host down.
    """
    model = model or _Model()
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    host = await _host(tmp_path, process_services)
    try:
        started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
        adapter = cast(UnifiedHarnessBackendAdapter, started.backend)
        root_id = adapter.session_id
        subscription = await adapter.subscribe(
            SessionReadParams(session_id=root_id, history=PageRequest(limit=100))
        )
        await adapter.start_turn(
            TurnStartParams(
                session_id=root_id, message=[TextContentBlock(text="Delegate")]
            )
        )
        events = cast(AsyncIterator[Any], subscription.events)
        root_event_ids = [0]
        child_event_ids = [0]
        root_done = asyncio.Event()
        child_seen = asyncio.Event()
        tools_done = 0

        async def follow() -> None:
            nonlocal tools_done
            async for backend_event in events:
                if backend_event.child_session:
                    child_event_ids.append(backend_event.event_id)
                    if isinstance(backend_event.event, HistoryEntryUpdated):
                        tools_done += 1
                    if tools_done >= model.child_tools:
                        child_seen.set()
                    continue
                if backend_event.event_id is not None:
                    root_event_ids.append(backend_event.event_id)
                if isinstance(backend_event.event, TurnCompleted):
                    root_done.set()

        following = asyncio.create_task(follow())
        async with asyncio.timeout(15):
            await root_done.wait()
            await model.child_blocked.wait()
            await child_seen.wait()
        following.cancel()
        await asyncio.gather(following, return_exceptions=True)
        child_event_id = max(child_event_ids)
        [record] = host._host.child_session_records(root_id)
        return _Stored(
            root_id,
            record.child_session_id,
            record.state.type,
            max(root_event_ids),
            child_event_id,
        )
    finally:
        await host.shutdown()


@asynccontextmanager
async def _resumed(
    tmp_path: Path, root_id: str, process_services: ProcessServices
) -> AsyncIterator[UnifiedHarnessBackendAdapter]:
    """Resume the root on a new Host over the same storage."""
    host = await _host(tmp_path, process_services)
    try:
        resumed = await host.resume(
            SessionResumeParams(session_id=root_id, agent_config=_options(tmp_path))
        )
        yield cast(UnifiedHarnessBackendAdapter, resumed.backend)
    finally:
        await host.shutdown()


def _root_read(adapter: UnifiedHarnessBackendAdapter) -> SessionReadParams:
    return SessionReadParams(
        session_id=adapter.session_id, history=PageRequest(limit=100)
    )


async def _listed(
    adapter: UnifiedHarnessBackendAdapter, *, settled_status: str | None = None
) -> tuple[list[PublicChildSession], list[PublicChildSession]]:
    """The subagents a root read lists, then those a subscription lists.

    With ``settled_status``, list again until every listed subagent has that
    status. A resumed subagent recovers in the background, and a read shows
    only the state it has announced so far.
    """
    async with asyncio.timeout(5):
        while True:
            read = await adapter.read(_root_read(adapter))
            subscription = await adapter.subscribe(_root_read(adapter))
            await cast(Any, subscription.events).aclose()
            listed = (
                read.state.child_sessions,
                subscription.snapshot.state.child_sessions,
            )
            if settled_status is None or all(
                child.status.type == settled_status
                for children in listed
                for child in children
            ):
                return listed
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_resumed_root_lists_a_subagent_it_left_running(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A stored root whose subagent "researcher" of type "reviewer" was
        still waiting on its model when the first Host shut down.
    *Do*: Resume the root on a new Host, read it, then subscribe to it.
    *Assert*: The read and the subscription list the subagent with its name,
        its type and the running status of its own Session, which carries its
        Turn on, and the root references it.
    """
    # Prepare
    stored = await _store_root_with_subagent(tmp_path, monkeypatch, process_services)
    assert stored.child_state == "running"

    async with _resumed(tmp_path, stored.root_id, process_services) as adapter:
        # Do
        read, subscribed = await _listed(adapter, settled_status="running")

        # Assert
        for listed in (read, subscribed):
            assert [
                (child.id, child.name, child.agent_type, child.status.type)
                for child in listed
            ] == [(stored.child_id, SUBAGENT, AGENT_TYPE, "running")]
        assert adapter.references_child(stored.child_id)


class _ChildFinishes:
    """The resumed subagent answers once ``release`` is set."""

    def __init__(self) -> None:
        self.release = asyncio.Event()

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            await self.release.wait()
            return model_answer(action, [RustTextContentBlock(text="found it")])
        return model_answer(action, [RustTextContentBlock(text="done")])


@pytest.mark.asyncio
async def test_a_resumed_subagent_numbers_its_events_after_those_a_client_saw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A client that followed a root and its subagent, mid-turn,
        before the Host shut down.
    *Do*: Resume the root on a new Host, follow it, and let the subagent's
        carried-on Turn complete.
    *Assert*: The subagent's turn end reaches the client with a higher event
        ID than any it saw before the restart, so a client holding the
        subagent's stored state applies it instead of keeping the older one.
    """
    # Prepare
    stored = await _store_root_with_subagent(tmp_path, monkeypatch, process_services)
    model = _ChildFinishes()
    monkeypatch.setattr(_local_actions, "execute_completion", model)

    async with _resumed(tmp_path, stored.root_id, process_services) as adapter:
        # Do
        subscription = await adapter.subscribe(_root_read(adapter))
        model.release.set()
        events = cast(AsyncIterator[Any], subscription.events)
        ended = None
        async with asyncio.timeout(10):
            async for backend_event in events:
                if backend_event.child_session and isinstance(
                    backend_event.event, TurnCompleted
                ):
                    ended = backend_event
                    break
        await cast(Any, events).aclose()

    # Assert
    assert stored.child_event_id > 0
    assert ended is not None
    assert ended.session_id == stored.child_id
    assert ended.event_id > stored.child_event_id


@pytest.mark.asyncio
async def test_a_root_whose_subagent_cannot_be_read_directly_still_subscribes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A stored root whose subagent was mid-turn, and a Host whose
        direct read of that subagent fails.
    *Do*: Resume the root on a new Host and subscribe to it.
    *Assert*: The subscription opens and lists the subagent.
    """
    # Prepare
    stored = await _store_root_with_subagent(tmp_path, monkeypatch, process_services)
    monkeypatch.setattr(_local_actions, "execute_completion", _ChildFinishes())

    async with _resumed(tmp_path, stored.root_id, process_services) as adapter:
        host = adapter._host
        assert host is not None
        read = host.read

        async def failing_read(params: Any) -> Any:
            if params.session_id == stored.child_id:
                raise RuntimeError("unreadable child store")
            return await read(params)

        monkeypatch.setattr(host, "read", failing_read)

        # Do
        subscription = await asyncio.wait_for(
            adapter.subscribe(_root_read(adapter)), timeout=10
        )
        await cast(Any, subscription.events).aclose()

    # Assert
    assert [child.id for child in subscription.snapshot.state.child_sessions] == [
        stored.child_id
    ]


class _BusyChildModel(_Model):
    """The subagent runs several tools before it waits on its model, so its
    client events outnumber its Runtime updates.
    """

    def __init__(self) -> None:
        super().__init__()
        self.child_calls = 0
        self.child_tools = 4

    async def child_call(self, action: Any) -> RustCompletionSucceededEvent | None:
        self.child_calls += 1
        if self.child_calls > self.child_tools:
            return None
        call = RustCompletionResultToolCallPart(
            id=f"read-{self.child_calls}",
            name="read_file",
            arguments_json=json.dumps({"path": f"missing-{self.child_calls}.txt"}),
        )
        return model_answer(action, [call], finish_reason="tool_call")


@pytest.mark.asyncio
async def test_a_busy_resumed_subagent_numbers_its_events_after_those_a_client_saw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A client that followed a root and its subagent through several
        of the subagent's tool calls, mid-turn, before the Host shut down.
    *Do*: Resume the root on a new Host, follow it, and let the subagent's
        carried-on Turn complete.
    *Assert*: The root's reads and the subagent's turn end carry event IDs
        at or above any the client saw before the restart.
    """
    # Prepare
    stored = await _store_root_with_subagent(
        tmp_path, monkeypatch, process_services, _BusyChildModel()
    )
    model = _ChildFinishes()
    monkeypatch.setattr(_local_actions, "execute_completion", model)

    async with _resumed(tmp_path, stored.root_id, process_services) as adapter:
        # Do
        read = await adapter.read(_root_read(adapter))
        subscription = await adapter.subscribe(_root_read(adapter))
        model.release.set()
        events = cast(AsyncIterator[Any], subscription.events)
        ended = None
        async with asyncio.timeout(10):
            async for backend_event in events:
                if backend_event.child_session and isinstance(
                    backend_event.event, TurnCompleted
                ):
                    ended = backend_event
                    break
        await cast(Any, events).aclose()

    # Assert
    assert stored.root_event_id > 0
    assert read.last_event_id >= stored.root_event_id
    assert subscription.snapshot.last_event_id >= stored.root_event_id
    assert ended is not None
    assert ended.event_id > stored.child_event_id


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [False, True], ids=["session_api", "direct"])
async def test_a_resumed_root_numbers_its_events_from_the_recorded_ceiling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    direct: bool,
) -> None:
    """*Prepare*: A stored root whose recorded client event ID ceiling is
        above its Runtime watermark, as after a busy earlier attachment.
    *Do*: Resume it on a new Host, read it, then subscribe to it.
    *Assert*: The read and the subscription carry event IDs at or above the
        ceiling, on both the Session API and the direct path.
    """
    # Prepare
    stored = await _store_root_with_subagent(tmp_path, monkeypatch, process_services)
    session_dir = tmp_path / "sessions" / "unified" / stored.root_id
    (session_dir / CEILING_FILENAME).write_text(json.dumps({"ceiling": 5000}))
    if direct:
        monkeypatch.setenv("VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API", "false")

    async with _resumed(tmp_path, stored.root_id, process_services) as adapter:
        assert (adapter._api_path is None) == direct
        # Do
        read = await adapter.read(_root_read(adapter))
        subscription = await adapter.subscribe(_root_read(adapter))
        await cast(Any, subscription.events).aclose()

    # Assert
    assert read.last_event_id >= 5000
    assert subscription.snapshot.last_event_id >= 5000


class _IdleChildModel(_Model):
    """The subagent answers at once, so the root leaves it idle."""

    async def child_call(self, action: Any) -> RustCompletionSucceededEvent | None:
        self.child_blocked.set()
        return model_answer(action, [RustTextContentBlock(text="child done")])


@pytest.mark.asyncio
async def test_a_resumed_root_lists_its_idle_subagents_without_reading_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A stored root whose subagent "researcher" finished its Turn.
    *Do*: Resume the root on a new Host and read it, then read the subagent.
    *Assert*: Until the subagent is read, no store of it is loaded, and the root
        lists it with its name, type and idle status; reading it loads it.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore

    stored = await _store_root_with_subagent(
        tmp_path, monkeypatch, process_services, _IdleChildModel()
    )
    assert stored.child_state == "idle"
    loaded: list[str] = []
    for name in ("_load_current", "read_projection_tail"):
        original = getattr(UnifiedSessionStore, name)

        def counting(self: Any, *args: Any, _original: Any = original) -> Any:
            loaded.append(self.session_id)
            return _original(self, *args)

        monkeypatch.setattr(UnifiedSessionStore, name, counting)

    async with _resumed(tmp_path, stored.root_id, process_services) as adapter:
        # Do
        read = await adapter.read(_root_read(adapter))
        loaded_before_child_read = list(loaded)
        child = await adapter.read(
            SessionReadParams(session_id=stored.child_id, history=PageRequest(limit=20))
        )

    # Assert
    assert stored.child_id not in loaded_before_child_read
    assert [
        (child.id, child.name, child.agent_type, child.status.type)
        for child in read.state.child_sessions
    ] == [(stored.child_id, SUBAGENT, AGENT_TYPE, "idle")]
    assert stored.child_id in loaded
    assert child.state.session.id == stored.child_id


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [True, False], ids=["finished", "left-running"])
async def test_a_stored_root_read_without_resuming_it_lists_its_subagent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    finished: bool,
) -> None:
    """*Prepare*: A stored root whose subagent "researcher" of type "reviewer"
        finished its Turn, or was waiting on its model when the first Host
        shut down.
    *Do*: Read the root on a new Host, without resuming it.
    *Assert*: The read lists the subagent with its name, type, agent path and
        status, as an open root does, so a client keeps it after the session
        is closed. Nothing runs in a closed root, so none reads as running.
    """
    # Prepare
    stored = await _store_root_with_subagent(
        tmp_path, monkeypatch, process_services, _IdleChildModel() if finished else None
    )
    host = await _host(tmp_path, process_services)

    # Do
    try:
        read = await host.read(
            SessionReadParams(session_id=stored.root_id, history=PageRequest(limit=100))
        )
    finally:
        await host.shutdown()

    # Assert
    assert [
        (child.id, child.name, child.agent_type, child.agent_path, child.status.type)
        for child in read.state.child_sessions
    ] == [(stored.child_id, SUBAGENT, AGENT_TYPE, f"/root/{SUBAGENT}", "idle")]


def test_a_retired_subagent_of_a_stored_root_lists_as_archived_and_a_lost_one_not_at_all() -> (
    None
):
    # Prepare
    def record(child_id: str, state: Any) -> Any:
        return SimpleNamespace(
            child_session_id=child_id,
            agent_name=f"agent-{child_id}",
            agent_type=None,
            state=state,
        )

    def saved(child_id: str, created_at: int) -> Any:
        return SimpleNamespace(
            id=child_id,
            status=IdleSessionStatus(),
            token_usage=None,
            context_usage=None,
            created_at=created_at,
            updated_at=created_at,
        )

    records = [
        record("live", SimpleNamespace(type="idle")),
        record("retired", SimpleNamespace(type="tombstone")),
        record("lost", SimpleNamespace(type="idle")),
    ]

    # Do
    children = _stored_child_summaries(records, [saved("retired", 1), saved("live", 2)])

    # Assert
    assert [(child.id, child.status.type, child.agent_type) for child in children] == [
        ("retired", "archived", "subagent"),
        ("live", "idle", "subagent"),
    ]


def test_a_subagent_whose_turn_failed_stays_listed_as_it_is_open_or_stored() -> None:
    """*Prepare*: A root whose subagent's last Turn failed, one the subagent
        cannot recover from, and its saved Session, still there.
    *Do*: List its subagents as an open root and as a stored root.
    *Assert*: Neither says archived: only a retired subagent does.
    """
    # Prepare
    failed: Any = SimpleNamespace(
        child_session_id="failed",
        agent_name="agent-failed",
        agent_type=None,
        state=SimpleNamespace(type="turn_failed", reusable=False),
    )
    saved: Any = SimpleNamespace(
        id="failed",
        status=IdleSessionStatus(),
        token_usage=None,
        context_usage=None,
        created_at=1,
        updated_at=1,
    )
    open_root = cast(
        Any,
        SimpleNamespace(
            _host=SimpleNamespace(child_session_records=lambda _root_id: [failed]),
            _child_states={"failed": object()},
            _child_listings={},
            session_id="root",
        ),
    )

    # Do
    open_gone = UnifiedHarnessBackendAdapter._gone_child_ids(open_root)
    stored = _stored_child_summaries([failed], [saved])

    # Assert
    assert open_gone == frozenset()
    assert [(child.id, child.status.type) for child in stored] == [("failed", "idle")]


@pytest.mark.asyncio
async def test_a_stored_root_whose_subagent_records_cannot_be_read_still_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A stored root with a subagent, whose subagent records this
        build cannot read (as when a newer build wrote a field it does not
        know).
    *Do*: Read the root on a new Host, without resuming it.
    *Assert*: The read succeeds, lists no subagent, and says why in the log.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe._subagents import SubagentRuntimeState

    stored = await _store_root_with_subagent(
        tmp_path, monkeypatch, process_services, _IdleChildModel()
    )

    def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("a field this build does not know")

    monkeypatch.setattr(SubagentRuntimeState, "model_validate", unreadable)
    host = await _host(tmp_path, process_services)

    # Do
    try:
        with caplog.at_level("WARNING"):
            read = await host.read(
                SessionReadParams(
                    session_id=stored.root_id, history=PageRequest(limit=100)
                )
            )
    finally:
        await host.shutdown()

    # Assert
    assert read.state.session.id == stored.root_id
    assert read.state.child_sessions == []
    assert "Subagent records left out of a stored read" in caplog.text


class _EvictingModel:
    """Turn 1 spawns "first" and waits for it; turn 2 spawns "second", which
    evicts "first" once the root may keep one subagent. Subagents answer at once.
    """

    def __init__(self) -> None:
        self.root_completions = 0

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            return model_answer(action, [RustTextContentBlock(text="child done")])
        self.root_completions += 1
        program = {1: spawn_and_wait("first", "Look"), 3: spawn_only("second", "Look")}
        if self.root_completions in program:
            call = RustCompletionResultToolCallPart(
                id=f"program-{self.root_completions}",
                name="run_typescript",
                arguments_json=json.dumps({"code": program[self.root_completions]}),
            )
            return model_answer(action, [call], finish_reason="tool_call")
        return model_answer(action, [RustTextContentBlock(text="done")])


@pytest.mark.asyncio
async def test_a_stored_root_lists_a_subagent_its_spawn_retired_as_archived(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """*Prepare*: A root that may keep one subagent: it spawned "first", then
        "second", which retired "first" (its store stays on disk).
    *Do*: Read the root on a new Host, without resuming it.
    *Assert*: The read lists "first" as archived, which clients skip, and
        "second" as the live one.
    """
    # Prepare
    from mistralai_vibe_local_harness.vibe._subagents import _configuration
    from mistralai_vibe_local_harness.vibe._subagents._models import SubagentLimits

    monkeypatch.setattr(
        _configuration,
        "_adapter_limits",
        lambda _adapter: SubagentLimits(max_children=1),
    )
    monkeypatch.setattr(_local_actions, "execute_completion", _EvictingModel())
    host = await _host(tmp_path, process_services)
    try:
        started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
        adapter = cast(UnifiedHarnessBackendAdapter, started.backend)
        root_id = adapter.session_id
        for text in ("Delegate", "Delegate again"):
            subscription = await adapter.subscribe(
                SessionReadParams(session_id=root_id, history=PageRequest(limit=100))
            )
            await adapter.start_turn(
                TurnStartParams(
                    session_id=root_id, message=[TextContentBlock(text=text)]
                )
            )
            events = cast(AsyncIterator[Any], subscription.events)
            async with asyncio.timeout(15):
                async for backend_event in events:
                    if not backend_event.child_session and isinstance(
                        backend_event.event, TurnCompleted
                    ):
                        break
            await cast(Any, events).aclose()
        children = {
            record.agent_name: record.child_session_id
            for record in host._host.child_session_records(root_id)
        }
    finally:
        await host.shutdown()
    reader = await _host(tmp_path, process_services)

    # Do
    try:
        read = await reader.read(
            SessionReadParams(session_id=root_id, history=PageRequest(limit=100))
        )
    finally:
        await reader.shutdown()

    # Assert
    assert set(children) == {"first", "second"}
    assert {child.id: child.status.type for child in read.state.child_sessions} == {
        children["first"]: "archived",
        children["second"]: "idle",
    }
