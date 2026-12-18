"""Listing, resuming and continuing Sessions of both runtimes after a restart.

Each Session is saved by its own app server, and each check runs in a new one,
as a new Vibe process would.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
import contextvars
from dataclasses import replace
import json
from pathlib import Path
from typing import Any

from git import Repo
import httpx
from mistralai.vibe.harness.app_server.session.models import Session as CatalogSession
import pytest
import respx

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    PageRequest,
)
from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionTurnsListParams,
    SessionTurnsListResponse,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessSessionNotFoundError,
    UnifiedHarnessSessionBackendHost,
)
from tests.app_server.backend_contract.conftest import (
    add_alternate_model,
    connect_backend_contract_client,
    read_session,
    refused,
    stop_session,
    until_idle,
)
from vibe.app_server import (
    _target_runtime_session as target_session,
    _unified_harness_backend_adapter as adapter,
)
from vibe.app_server._model import ProtocolModel
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime_host_port import sessions_dir
from vibe.app_server._target_runtime import TargetRuntimeHost
from vibe.app_server._target_session_store import TargetSessionStore
from vibe.app_server._time import iso_from_time_ms
from vibe.app_server.client import AppServerClient
from vibe.app_server.models import PublicMessageEntry, TextContentBlock
from vibe.app_server.protocol import (
    AgentConfig,
    ClientCapabilities,
    ModelConfigWriteParams,
    Notification,
    ProtocolErrorCode,
    SessionArchiveParams,
    SessionArchiveResponse,
    SessionContinueParams,
    SessionContinueResponse,
    SessionHistoryListParams,
    SessionHistoryListResponse,
    SessionListParams,
    SessionListResponse,
    SessionMarkAsSeenParams,
    SessionMarkAsUnseenParams,
    SessionOptions,
    SessionPeerArchiveParams,
    SessionPeerListParams,
    SessionPeerRenameParams,
    SessionPeerRestoreParams,
    SessionPinParams,
    SessionPinResponse,
    SessionReadParams,
    SessionRelocateParams,
    SessionRelocateResponse,
    SessionResumeParams,
    SessionResumeResponse,
    SessionRewindParams,
    SessionRewindResponse,
    SessionStartParams,
    SessionStartResponse,
    SessionTitleUpdateParams,
    TurnCompletedParams,
    TurnInterruptParams,
    TurnStartParams,
    TurnStartResponse,
)
from vibe.core.trusted_folders import trusted_folders_manager

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config", "model"),
]

_OPT_IN = "VIBE_EXPERIMENTAL_TARGET_RUNTIME"


@pytest.fixture
def model(
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
) -> None:
    target_model.mock(
        side_effect=lambda _request: backend_contract_mistral_response("Done")
    )


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    return project


@asynccontextmanager
async def _client(
    process_services: ProcessServices, *, enabled_tools: list[str] | None = None
) -> AsyncIterator[AppServerClient]:
    client = await connect_backend_contract_client(
        session_options=SessionOptions(enabled_tools=enabled_tools),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        yield client
    finally:
        await client.close()


async def _run_turn(client: AppServerClient, session_id: str, text: str) -> None:
    await client.request(
        "turn/start",
        TurnStartParams(session_id=session_id, message=[TextContentBlock(text=text)]),
    )
    await until_idle(client, session_id)


async def _saved(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    *,
    target: bool,
    terminal_key: str | None = None,
) -> str:
    """A Session one app server saved on the local or the target runtime."""
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(cwd), terminal_key=terminal_key)
                ),
            )
        )
        session_id = started.state.session.id
        await _run_turn(client, session_id, "persist me")
        await stop_session(client, session_id)
    monkeypatch.delenv(_OPT_IN, raising=False)
    return session_id


async def _started(
    client: AppServerClient, cwd: Path, title: str
) -> SessionStartResponse:
    return SessionStartResponse.model_validate(
        await client.request(
            "session/start",
            SessionStartParams(agent_config=AgentConfig(cwd=str(cwd)), title=title),
        )
    )


async def _listing(client: AppServerClient, **params: object) -> SessionListResponse:
    return SessionListResponse.model_validate(
        await client.request("session/list", SessionListParams.model_validate(params))
    )


async def _listed(client: AppServerClient, **params: object) -> list[str]:
    return [session.id for session in (await _listing(client, **params)).items]


async def _continued(
    client: AppServerClient, cwd: Path, *, terminal_key: str | None = None
) -> str:
    continued = SessionContinueResponse.model_validate(
        await client.request(
            "session/continue",
            SessionContinueParams(
                agent_config=AgentConfig(cwd=str(cwd), terminal_key=terminal_key)
            ),
        )
    )
    return continued.state.session.id


async def _resumed(client: AppServerClient, session_id: str) -> SessionResumeResponse:
    return SessionResumeResponse.model_validate(
        await client.request(
            "session/resume", SessionResumeParams(session_id=session_id)
        )
    )


async def _archive(
    client: AppServerClient, session_id: str, archived: bool = True
) -> SessionArchiveResponse:
    return SessionArchiveResponse.model_validate(
        await client.request(
            "session/archive",
            SessionArchiveParams(session_id=session_id, archived=archived),
        )
    )


async def _texts(client: AppServerClient, session_id: str) -> list[str]:
    read = await read_session(client, session_id)
    return [
        block.text
        for entry in read.state.history or []
        for block in getattr(entry, "content", None) or []
        if isinstance(block, TextContentBlock)
    ]


def _meta(tmp_path: Path, session_id: str) -> dict[str, Any]:
    return json.loads(
        (tmp_path / "sessions" / "unified" / session_id / "meta.json").read_text()
    )


async def _target_catalog(tmp_path: Path) -> list[CatalogSession]:
    """The target runtime's own catalog, archived Sessions too."""
    root = str(tmp_path / "sessions")
    store = TargetSessionStore(TargetRuntimeHost(root), sessions_dir(root))
    try:
        return await store.catalog()
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_a_target_session_is_listed_previewed_and_resumed_with_its_history(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    """The picker's flow, in an app server that did not create the Session."""
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as client:
        listing = await _listing(client, include_archived=True)
        previewed = await _texts(client, target)
        resumed = await _resumed(client, target)
        await _run_turn(client, target, "again")
        continued_history = await _texts(client, target)

    # Assert
    assert [session.id for session in listing.items] == [target, local]
    row = listing.items[0]
    assert (row.cwd, row.harness, row.status.type) == (
        str(cwd.resolve()),
        "unified",
        "idle",
    )
    assert previewed == ["persist me", "Done"]
    assert resumed.state.session.id == target
    assert continued_history == ["persist me", "Done", "again", "Done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_an_untitled_session_shows_its_first_prompt_as_its_preview(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    """*Prepare*: A Session saved after one Turn: ``persist me``, answered ``Done``.
    *Do*: List it, read it closed, and resume it, in another app server.
    *Assert*: Its preview is its first prompt on both runtimes, not its last reply.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)

    # Do
    async with _client(process_services) as client:
        [row] = (await _listing(client)).items
        closed = await read_session(client, session_id)
        resumed = await _resumed(client, session_id)
        await _run_turn(client, session_id, "again")
        later = (await _listing(client)).items[0]

    # Assert
    assert row.preview == "persist me"
    assert closed.state.session.preview == "persist me"
    assert resumed.state.session.preview == "persist me"
    assert later.preview == "persist me"


@pytest.mark.asyncio
async def test_a_failed_lookup_in_the_turn_end_save_does_not_clear_a_recorded_first_prompt(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
    opened_backends: list[Any],
) -> None:
    """*Prepare*: A target Session whose first prompt is not read while its
        first Turn runs, so the save made at the end of that Turn looks it up;
        that lookup waits, then fails.
    *Do*: Let the Turn end, and save the Session (a rename) while the lookup
        waits.
    *Assert*: The first prompt the rename recorded stays in the metadata and on
        the row.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")
    read_first_prompt = target_session.TargetRuntimeSession.first_prompt_preview
    in_turn_end_save = contextvars.ContextVar("in_turn_end_save", default=False)
    looking_up, renamed = asyncio.Event(), asyncio.Event()

    async def first_prompt_preview(
        self: target_session.TargetRuntimeSession,
    ) -> str | None:
        if in_turn_end_save.get():
            looking_up.set()
            await renamed.wait()
            raise RuntimeError("history is down")
        turns = await self._transport.request(
            "app_server/session/turns/list",
            SessionTurnsListParams(
                session_id=self.session_id, page=PageRequest(limit=1)
            ),
            SessionTurnsListResponse,
        )
        if any(turn.status == "running" for turn in turns.page.items):
            return None
        return await read_first_prompt(self)

    save = adapter._UnifiedSessionMetadataAdapter._save_metadata_to_the_end

    async def marked_save(self: Any) -> None:
        in_turn_end_save.set(True)
        await save(self)

    monkeypatch.setattr(
        target_session.TargetRuntimeSession,
        "first_prompt_preview",
        first_prompt_preview,
    )
    monkeypatch.setattr(
        adapter._UnifiedSessionMetadataAdapter, "_save_metadata_to_the_end", marked_save
    )
    async with _client(process_services) as client:
        session_id = (await _started(client, cwd, "titled")).state.session.id

        # Do
        await _run_turn(client, session_id, "persist me")
        await asyncio.wait_for(looking_up.wait(), timeout=5)
        await client.request(
            "session/rename",
            SessionTitleUpdateParams(session_id=session_id, title="Renamed"),
        )
        renamed.set()
        await _background_work_done(opened_backends)

        # Assert
        assert _meta(tmp_path, session_id)["first_prompt_preview"] == "persist me"
        assert (await _listing(client)).items[0].preview == "persist me"


@pytest.mark.asyncio
async def test_a_target_session_records_its_first_prompt_when_its_first_turn_ends(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
) -> None:
    """*Prepare*: A target Session whose first prompt is not in its history
    yet when the Turn it starts is saved.
    *Do*: Let the Turn end, then read it: no stop, no later Turn.
    *Assert*: The read and the saved metadata name the first prompt, not the
    last reply.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")
    read_first_prompt = target_session.TargetRuntimeSession.first_prompt_preview

    async def first_prompt_preview(
        self: target_session.TargetRuntimeSession,
    ) -> str | None:
        turns = await self._transport.request(
            "app_server/session/turns/list",
            SessionTurnsListParams(
                session_id=self.session_id, page=PageRequest(limit=1)
            ),
            SessionTurnsListResponse,
        )
        if any(turn.status == "running" for turn in turns.page.items):
            return None
        return await read_first_prompt(self)

    monkeypatch.setattr(
        target_session.TargetRuntimeSession,
        "first_prompt_preview",
        first_prompt_preview,
    )
    async with _client(process_services) as client:
        updates: list[Any] = []

        async def collect() -> None:
            async for message in client.incoming():
                if getattr(message, "method", None) == "session/updated":
                    updates.append(message)

        collector = asyncio.create_task(collect())
        session_id = (await _started(client, cwd, "titled")).state.session.id
        await _run_turn(client, session_id, "persist me")

        # Do
        preview: str | None = None
        for _ in range(20):
            preview = (await read_session(client, session_id)).state.session.preview
            if preview == "persist me":
                break
            await asyncio.sleep(0.1)

        await asyncio.sleep(0.3)
        collector.cancel()

        # Assert
        assert preview == "persist me"
        assert _meta(tmp_path, session_id)["first_prompt_preview"] == "persist me"
        assert any(
            operation["path"] == "/preview" and operation["value"] == "persist me"
            for update in updates
            for operation in update.params["patch"]
        )


@pytest.mark.asyncio
async def test_a_target_session_saved_before_its_first_prompt_was_kept_lists_the_runtime_s_preview(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
) -> None:
    """*Prepare*: A target Session whose ``meta.json`` has no first prompt.
    *Do*: List it; then resume it and run a Turn.
    *Assert*: It lists the runtime's own preview, which is the first prompt
        too, and a Turn of its own records the first prompt again.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=True)
    meta_file = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    meta = json.loads(meta_file.read_text())
    assert meta.pop("first_prompt_preview") == "persist me"
    meta_file.write_text(json.dumps(meta))

    # Do
    async with _client(process_services) as client:
        before = (await _listing(client)).items[0].preview
        await _resumed(client, session_id)
        await _run_turn(client, session_id, "again")
        after = (await _listing(client)).items[0].preview

    # Assert
    assert before == "persist me"
    assert after == "persist me"


@pytest.mark.asyncio
async def test_a_target_session_records_its_first_prompt_not_a_later_one(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: A target Session saved without a first prompt, whose history
        holds a later Turn that called a tool.
    *Do*: Resume it.
    *Assert*: It records its first prompt, not a later one, however long the
        history is.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=True)
    todos = {
        "action": "write",
        "todos": [{"id": "1", "content": "Ship it", "status": "pending"}],
    }
    call = {"id": "call-1", "index": 0}
    call["function"] = {"name": "todo", "arguments": json.dumps(todos)}
    target_model.mock(
        side_effect=[
            backend_contract_mistral_response("", tool_calls=[call]),
            backend_contract_mistral_response("Done"),
        ]
    )
    async with _client(process_services, enabled_tools=["todo"]) as client:
        await _resumed(client, session_id)
        await _run_turn(client, session_id, "plan it")
        await stop_session(client, session_id)
    meta_file = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    meta = json.loads(meta_file.read_text())
    del meta["first_prompt_preview"]
    meta_file.write_text(json.dumps(meta))

    # Do
    async with _client(process_services) as client:
        await _resumed(client, session_id)
        preview = (await _listing(client)).items[0].preview

    # Assert
    assert json.loads(meta_file.read_text())["first_prompt_preview"] == "persist me"
    assert preview == "persist me"


@pytest.mark.asyncio
async def test_a_failed_first_prompt_lookup_does_not_fail_a_save_and_is_retried(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
) -> None:
    """*Prepare*: A target Session saved without a first prompt preview, in an
        app server whose lookup of it fails.
    *Do*: Resume it and run a Turn.
    *Assert*: Saves still work and list the runtime's own preview, the first
        prompt; each save tries again.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=True)
    meta_file = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    meta = json.loads(meta_file.read_text())
    del meta["first_prompt_preview"]
    meta_file.write_text(json.dumps(meta))
    lookups = 0

    async def first_prompt_preview(_self: object) -> str:
        nonlocal lookups
        lookups += 1
        raise RuntimeError("history/list is down")

    monkeypatch.setattr(
        target_session.TargetRuntimeSession,
        "first_prompt_preview",
        first_prompt_preview,
    )

    # Do
    async with _client(process_services) as client:
        await _resumed(client, session_id)
        await _run_turn(client, session_id, "again")
        preview = (await _listing(client)).items[0].preview

    # Assert
    assert preview == "persist me"
    assert lookups > 1


@pytest.mark.asyncio
async def test_a_target_session_rewound_to_its_first_prompt_lists_the_one_sent_instead(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    """*Prepare*: A target Session saved after one Turn, ``persist me``.
    *Do*: Rewind it to that message, send ``other`` instead, and list it.
    *Assert*: The row shows ``other``: the prompt it recorded is gone.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as client:
        await _resumed(client, session_id)
        first = next(
            entry
            for entry in (await read_session(client, session_id)).state.history or []
            if isinstance(entry, PublicMessageEntry) and entry.text == "persist me"
        )
        await client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=first.id,
                inplace=True,
                restore_files=False,
            ),
        )
        await _run_turn(client, session_id, "other")
        preview = (await _listing(client)).items[0].preview

    # Assert
    assert preview == "other"


@pytest.mark.asyncio
async def test_a_target_session_rewound_after_its_first_prompt_keeps_listing_it(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    """*Prepare*: A target Session saved after two Turns: ``persist me``, ``second``.
    *Do*: Rewind it to ``second``, and list it.
    *Assert*: The rewind's own answer and the row still show ``persist me``.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as client:
        await _resumed(client, session_id)
        await _run_turn(client, session_id, "second")
        second = next(
            entry
            for entry in (await read_session(client, session_id)).state.history or []
            if isinstance(entry, PublicMessageEntry) and entry.text == "second"
        )
        rewound = SessionRewindResponse.model_validate(
            await client.request(
                "session/rewind",
                SessionRewindParams(
                    session_id=session_id,
                    entry_id=second.id,
                    inplace=True,
                    restore_files=False,
                ),
            )
        )
        preview = (await _listing(client)).items[0].preview

    # Assert
    assert rewound.state.session.preview == "persist me"
    assert preview == "persist me"


@pytest.mark.asyncio
async def test_a_rewind_whose_first_prompt_lookup_fails_clears_it_until_the_next_save(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    """*Prepare*: A target Session open in a client, which was told its first
        prompt, and an app server whose lookup of it fails during a rewind only.
    *Do*: Rewind it to its second message, list it, then run a Turn and list it.
    *Assert*: The rewind goes through; the client is told no new preview and
        the row shows the runtime's own, the first prompt it kept, until the
        next save reads the recorded one again.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")
    original = target_session.TargetRuntimeSession.first_prompt_preview

    async def first_prompt_preview(_self: object) -> str | None:
        raise RuntimeError("history/list is down")

    def previews(updates: list[Any]) -> list[Any]:
        return [
            operation["value"]
            for update in updates
            for operation in update.params["patch"]
            if operation["path"] == "/preview"
        ]

    # Do
    async with _client(process_services) as client:
        updates: list[Any] = []

        async def collect() -> None:
            async for message in client.incoming():
                if getattr(message, "method", None) == "session/updated":
                    updates.append(message)

        collector = asyncio.create_task(collect())
        session_id = (await _started(client, cwd, "titled")).state.session.id
        await _run_turn(client, session_id, "persist me")
        await _run_turn(client, session_id, "second")
        second = next(
            entry
            for entry in (await read_session(client, session_id)).state.history or []
            if isinstance(entry, PublicMessageEntry) and entry.text == "second"
        )
        told = previews(updates)
        monkeypatch.setattr(
            target_session.TargetRuntimeSession,
            "first_prompt_preview",
            first_prompt_preview,
        )
        await client.request(
            "session/rewind",
            SessionRewindParams(
                session_id=session_id,
                entry_id=second.id,
                inplace=True,
                restore_files=False,
            ),
        )
        monkeypatch.setattr(
            target_session.TargetRuntimeSession, "first_prompt_preview", original
        )
        await asyncio.sleep(0.3)
        collector.cancel()
        cleared = (await _listing(client)).items[0].preview
        await _run_turn(client, session_id, "again")
        reread = (await _listing(client)).items[0].preview

    # Assert
    assert told[-1:] == ["persist me"]
    assert previews(updates)[len(told) :] == []
    assert cleared == "persist me"
    assert reread == "persist me"


@pytest.mark.asyncio
async def test_a_long_first_prompt_is_cut_as_on_a_local_session(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    # Prepare
    long = "word " * 120
    previews = {}
    for target in (False, True):
        if target:
            monkeypatch.setenv(_OPT_IN, "true")
        async with _client(process_services) as client:
            started = SessionStartResponse.model_validate(
                await client.request(
                    "session/start",
                    SessionStartParams(agent_config=AgentConfig(cwd=str(cwd))),
                )
            )
            await _run_turn(client, started.state.session.id, long)
            await stop_session(client, started.state.session.id)
        monkeypatch.delenv(_OPT_IN, raising=False)
        async with _client(process_services) as client:
            previews[target] = {
                row.id: row.preview for row in (await _listing(client)).items
            }[started.state.session.id]

    # Assert
    assert previews[True] == previews[False]
    assert previews[True].startswith("word word")


@pytest.mark.asyncio
async def test_a_local_sessions_metadata_records_no_first_prompt(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
) -> None:
    """The field is a target Session's: a local Session's ``meta.json`` leaves it
    null, as it does every optional field it does not use.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=False)

    # Assert
    assert _meta(tmp_path, session_id).get("first_prompt_preview") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_a_closed_session_is_previewed_when_its_folder_config_is_broken(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    """A preview reads the saved history only: the folder's config, which a
    resume loads, does not matter to it, on either runtime.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)
    (cwd / ".vibe").mkdir()
    (cwd / ".vibe" / "config.toml").write_text("not = [valid toml\n")
    trusted_folders_manager.trust_for_session(cwd)

    # Do
    try:
        async with _client(process_services) as client:
            previewed = await _texts(client, session_id)
    finally:
        trusted_folders_manager.revoke_session_trust(cwd)

    # Assert
    assert previewed == ["persist me", "Done"]


async def _saved_started(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    *,
    target: bool,
) -> tuple[str, str]:
    """A Session saved by the one that started it, and the starter's id."""
    starter = await _saved(monkeypatch, process_services, cwd, target=target)
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(cwd)),
                    started_by_session_id=starter,
                ),
            )
        )
        child = started.state.session.id
        await _run_turn(client, child, "do the task")
        await stop_session(client, child)
    monkeypatch.delenv(_OPT_IN, raising=False)
    return starter, child


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_stored_session_keeps_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    """Read and listed from an app server that did not open it, as after the
    session was released: a client nests it under its starter by this link.
    """
    # Prepare
    starter, child = await _saved_started(
        monkeypatch, process_services, cwd, target=target
    )

    # Do
    async with _client(process_services) as client:
        read = await read_session(client, child)
        listed = {
            session.id: session.started_by_session_id
            for session in (await _listing(client)).items
        }

    # Assert
    assert read.state.session.started_by_session_id == starter
    assert listed[child] == starter


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_resumed_session_keeps_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    # Prepare
    starter, child = await _saved_started(
        monkeypatch, process_services, cwd, target=target
    )
    if target:
        monkeypatch.setenv(_OPT_IN, "true")

    # Do
    async with _client(process_services) as client:
        resumed = await _resumed(client, child)

    # Assert
    assert resumed.state.session.started_by_session_id == starter


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_closed_session_moved_to_another_folder_keeps_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
    target: bool,
) -> None:
    # Prepare
    starter, child = await _saved_started(
        monkeypatch, process_services, cwd, target=target
    )
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    # Do
    async with _client(process_services) as client:
        moved = SessionRelocateResponse.model_validate(
            await client.request(
                "session/relocate",
                SessionRelocateParams(session_id=child, cwd=str(elsewhere)),
            )
        )

    # Assert
    assert moved.state.session.started_by_session_id == starter


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_closed_session_moved_to_another_folder_answers_as_a_read_does(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    tmp_path: Path,
    target: bool,
) -> None:
    """The move's answer previews the Session by its first prompt and names the
    repository it moved into, as the next read does, on either runtime.
    """
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    Repo.init(elsewhere)

    # Do
    async with _client(process_services) as client:
        moved = SessionRelocateResponse.model_validate(
            await client.request(
                "session/relocate",
                SessionRelocateParams(session_id=session_id, cwd=str(elsewhere)),
            )
        )
        read = await read_session(client, session_id)

    # Assert
    assert moved.state.session.preview == "persist me"
    assert read.state.session.repository_root is not None
    assert moved.state.session.repository_root == read.state.session.repository_root


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_a_detached_start_is_not_nested_under_the_session_that_started_it(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target: bool,
) -> None:
    # Prepare
    starter = await _saved(monkeypatch, process_services, cwd, target=target)
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = SessionStartResponse.model_validate(
            await client.request(
                "session/start",
                SessionStartParams(
                    agent_config=AgentConfig(cwd=str(cwd)),
                    spawned_by_session_id=starter,
                ),
            )
        )
        child = started.state.session.id
        await _run_turn(client, child, "do the task")
        await stop_session(client, child)
    monkeypatch.delenv(_OPT_IN, raising=False)

    # Do
    async with _client(process_services) as client:
        read = await read_session(client, child)
        listed = {
            session.id: session.started_by_session_id
            for session in (await _listing(client)).items
        }

    # Assert
    assert read.state.session.spawned_by_session_id == starter
    assert read.state.session.started_by_session_id is None
    assert listed[child] is None


@pytest.mark.asyncio
async def test_a_target_session_running_a_turn_here_is_listed_running(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
) -> None:
    """As a local one is, though the target's catalog has no Turn state."""
    # Prepare
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    started, release = asyncio.Event(), asyncio.Event()
    target_model.mock(
        side_effect=[
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            )
        ]
    )
    monkeypatch.setenv(_OPT_IN, "true")

    # Do
    async with _client(process_services) as client:
        await _resumed(client, target)
        await client.request(
            "turn/start",
            TurnStartParams(session_id=target, message=[TextContentBlock(text="run")]),
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=10)
            (running,) = (await _listing(client)).items
        finally:
            release.set()
        await until_idle(client, target)
        (idle,) = (await _listing(client)).items

    # Assert
    assert (running.status.type, idle.status.type) == ("running", "idle")


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [None, "tty-a"], ids=["newer", "terminals"])
async def test_continue_opens_the_target_session(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    terminal: str | None,
) -> None:
    """The newer one, or the terminal's own over a newer local one."""
    # Prepare
    if terminal is None:
        await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(
        monkeypatch, process_services, cwd, target=True, terminal_key=terminal
    )
    if terminal is not None:
        await _saved(
            monkeypatch, process_services, cwd, target=False, terminal_key="tty-b"
        )

    # Do
    async with _client(process_services) as client:
        continued = await _continued(client, cwd, terminal_key=terminal)

    # Assert
    assert continued == target


@pytest.mark.asyncio
async def test_the_folder_filter_keeps_sessions_of_both_runtimes_in_that_folder(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    # Prepare
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    other_target = await _saved(monkeypatch, process_services, elsewhere, target=True)

    # Do
    async with _client(process_services) as client:
        in_cwd = await _listed(client, cwd=str(cwd))
        in_both = await _listed(client, cwds=[str(cwd), str(elsewhere)])
        in_elsewhere = await _listed(client, cwd=str(elsewhere))

    # Assert
    assert in_cwd == [target, local]
    assert in_both == [other_target, target, local]
    assert in_elsewhere == [other_target]


@pytest.mark.asyncio
async def test_the_local_runtimes_own_listing_leaves_target_sessions_out(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """As a build without target Sessions: not listed, not resumed, not touched."""
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    folder = tmp_path / "sessions" / "unified" / target
    before = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    host = UnifiedHarnessSessionBackendHost(tmp_path / "sessions")

    # Do
    try:
        listing = await host.list(limit=50)
        with pytest.raises(HarnessSessionNotFoundError):
            await host.resume(target, history_limit=1)
    finally:
        await host.shutdown()

    # Assert
    assert [item.session.id for item in listing.items] == [local]
    after = {path: path.read_bytes() for path in folder.rglob("*") if path.is_file()}
    assert after == before


@pytest.mark.asyncio
async def test_a_session_both_runtimes_list_is_listed_once(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    """A build before 3.1.4 may open a target Session on the local runtime,
    which then lists it too.
    """
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    list_sessions = TargetRuntimeHost.list_sessions

    async def also_local(host: TargetRuntimeHost, **kwargs: Any) -> list[Any]:
        listed = await list_sessions(host, **kwargs)
        copies = [
            replace(item, session=item.session.model_copy(update={"id": local}))
            for item in listed
        ]
        return [*listed, *copies]

    monkeypatch.setattr(TargetRuntimeHost, "list_sessions", also_local)

    # Do
    async with _client(process_services) as client:
        listed = await _listed(client)

    # Assert
    assert listed == [target, local]


@pytest.mark.asyncio
async def test_a_listed_target_session_is_renamed_and_archived_in_its_catalog(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    # Prepare
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    target = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as client:
        assert target in await _listed(client)
        await client.request(
            "session/rename",
            SessionTitleUpdateParams(session_id=target, title=" Renamed "),
        )
        await _archive(client, target)
    async with _client(process_services) as client:
        unarchived = await _listed(client)
    (catalog,) = await _target_catalog(tmp_path)

    # Assert
    assert (catalog.id, catalog.title) == (target, "Renamed")
    assert catalog.archived_at is not None
    assert unarchived == [local]
    assert _meta(tmp_path, target)["title_source"] == "manual"


_CLOSED_CHANGES = [
    pytest.param(
        "session/rename",
        lambda sid: SessionTitleUpdateParams(session_id=sid, title="Renamed"),
        id="rename",
    ),
    pytest.param(
        "session/archive",
        lambda sid: SessionArchiveParams(session_id=sid, archived=True),
        id="archive",
    ),
    pytest.param(
        "session/read", lambda sid: SessionReadParams(session_id=sid), id="read"
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "params"), _CLOSED_CHANGES)
async def test_another_app_server_resumes_a_target_session_changed_closed_at_once(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    cwd: Path,
    method: str,
    params: Callable[[str], ProtocolModel],
) -> None:
    """The first app server must not keep the Session it loaded for the change."""
    # Prepare
    target = await _saved(monkeypatch, process_services, cwd, target=True)

    # Do
    async with _client(process_services) as first:
        await first.request(method, params(target))
        async with _client(process_services) as second:
            resumed = await _resumed(second, target)

    # Assert
    assert resumed.state.session.id == target


@pytest.mark.asyncio
async def test_a_new_target_session_titled_and_archived_before_its_first_turn(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """Desktop's new chat: the runtime has no Session before the first Turn,
    so its catalog gets the title and the archive with that Turn.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")

    # Do
    async with _client(process_services) as client:
        started = await _started(client, cwd, "Chosen")
        session_id = started.state.session.id
        archived = await _archive(client, session_id)
        await _run_turn(client, session_id, "persist me")
        await stop_session(client, session_id)
    monkeypatch.delenv(_OPT_IN)
    async with _client(process_services) as client:
        unarchived = await _listed(client)
        listing = await _listing(client, include_archived=True)
    (catalog,) = await _target_catalog(tmp_path)

    # Assert
    assert started.state.session.title == "Chosen"
    assert archived.archived_at is not None
    assert unarchived == []
    assert [
        (row.id, row.title, row.archived_at is not None) for row in listing.items
    ] == [(session_id, "Chosen", True)]
    assert (catalog.title, catalog.archived_at is not None) == ("Chosen", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [True, False], ids=["target", "local"])
async def test_a_session_resumes_from_the_short_id_the_cli_prints(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    target: bool,
) -> None:
    """`vibe --resume <last 8 characters>`, the ID the exit and /clear hints print."""
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)
    folder = tmp_path / "sessions" / "unified" / session_id

    # Do
    async with _client(process_services) as client:
        resumed = await _resumed(client, session_id[-8:])
        await _run_turn(client, session_id, "again")
        history = await _texts(client, session_id)

    # Assert
    assert resumed.state.session.id == session_id
    assert history == ["persist me", "Done", "again", "Done"]
    assert _meta(tmp_path, session_id)["runtime"] == ("target" if target else "local")
    if target:
        assert not (folder / "CURRENT").exists()
        assert "again" in (folder / "target" / "session.json").read_text()


@pytest.mark.asyncio
async def test_a_short_id_of_a_local_and_a_target_session_is_refused_as_ambiguous(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """As one of two local Sessions is: neither runtime is picked over the other."""
    # Prepare
    target = await _saved(monkeypatch, process_services, cwd, target=True)
    local = await _saved(monkeypatch, process_services, cwd, target=False)
    unified = tmp_path / "sessions" / "unified"
    # A local Session whose ID ends as the target's does.
    (unified / local).rename(unified / f"{local[:-8]}{target[-8:]}")

    # Do
    async with _client(process_services) as client:
        error = await refused(_resumed(client, target[-8:]))

    # Assert
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.message == (
        f"Session ID is ambiguous: {target[-8:]}. Use the full session ID."
    )


@pytest.mark.asyncio
async def test_a_short_id_resolves_in_the_store_of_the_resumed_folder(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    """A project whose config names its own store resumes from it, even when
    a Session of the default store ends with the same 8 characters.
    """
    # Prepare
    project_store = tmp_path / "project-sessions"
    (cwd / ".vibe").mkdir()
    (cwd / ".vibe" / "config.toml").write_text(
        f'[session_logging]\nenabled = true\nsave_dir = "{project_store}"\n'
    )
    other = tmp_path / "other"
    other.mkdir()
    trusted_folders_manager.trust_for_session(cwd)
    try:
        session_id = await _saved(monkeypatch, process_services, cwd, target=True)
        default = await _saved(monkeypatch, process_services, other, target=False)
        unified = tmp_path / "sessions" / "unified"
        # A default-store Session whose ID ends as the project's does.
        (unified / default).rename(unified / f"{default[:-8]}{session_id[-8:]}")

        # Do
        async with _client(process_services) as client:
            resumed = SessionResumeResponse.model_validate(
                await client.request(
                    "session/resume",
                    SessionResumeParams(
                        session_id=session_id[-8:],
                        agent_config=AgentConfig(cwd=str(cwd)),
                    ),
                )
            )
    finally:
        trusted_folders_manager.revoke_session_trust(cwd)

    # Assert
    assert (project_store / "unified" / session_id).is_dir()
    assert resumed.state.session.id == session_id


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_closed_session_history_and_mark_as_seen_match_across_runtimes(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    target: bool,
) -> None:
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)

    # Do
    async with _client(process_services) as client:
        history = SessionHistoryListResponse.model_validate(
            await client.request(
                "session/history/list", SessionHistoryListParams(session_id=session_id)
            )
        )
        await client.request(
            "session/markAsSeen", SessionMarkAsSeenParams(session_id=session_id)
        )

    # Assert
    texts = [
        block.text
        for entry in history.items
        if hasattr(entry, "content")
        for block in getattr(entry, "content", [])
        if isinstance(block, TextContentBlock)
    ]
    assert texts == ["persist me", "Done"]
    assert _meta(tmp_path, session_id).get("seen_at") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_closed_session_pin_rebuilds_missing_metadata_across_runtimes(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    cwd: Path,
    target: bool,
) -> None:
    # Prepare
    session_id = await _saved(monkeypatch, process_services, cwd, target=target)
    if target:
        add_alternate_model(config_dir)
        async with _client(process_services) as client:
            await _resumed(client, session_id)
            await client.request(
                "config/model/write",
                ModelConfigWriteParams(
                    session_id=session_id, model_alias="alternate", session_only=True
                ),
            )
            await stop_session(client, session_id)
    meta_path = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    meta_path.unlink()

    # Do
    async with _client(process_services) as client:
        pinned = SessionPinResponse.model_validate(
            await client.request(
                "session/pin", SessionPinParams(session_id=session_id, pinned=True)
            )
        )

    # Assert
    assert pinned.pinned_at is not None
    metadata = _meta(tmp_path, session_id)
    assert metadata.get("pinned_at") is not None
    if target:
        assert metadata.get("context_usage") is None
        assert metadata["runtime"] == "target"
        async with _client(process_services) as client:
            (listed,) = (await _listing(client)).items
        assert listed.context_usage is None
        async with _client(process_services) as client:
            resumed = await _resumed(client, session_id)
            assert resumed.state.session.model == "alternate"
            await stop_session(client, session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("target", [False, True], ids=["local", "target"])
async def test_saved_listing_keeps_the_actual_model_and_measured_usage(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    config_dir: Path,
    cwd: Path,
    target: bool,
) -> None:
    add_alternate_model(config_dir)
    if target:
        monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = await _started(client, cwd, "Measured")
        session_id = started.state.session.id
        await client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, model_alias="alternate", session_only=True
            ),
        )
        await _run_turn(client, session_id, "first")
        first = (await read_session(client, session_id)).state.session
        await _run_turn(client, session_id, "second")
        second = (await read_session(client, session_id)).state.session
        await stop_session(client, session_id)
    monkeypatch.delenv(_OPT_IN, raising=False)

    async with _client(process_services) as client:
        (listed,) = (await _listing(client)).items
        # Change the default in a different Session, not the saved one's model.
        other = await _started(client, cwd, "Default")
        await client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=other.state.session.id, model_alias="devstral-latest"
            ),
        )
        again = next(
            row for row in (await _listing(client)).items if row.id == session_id
        )

    assert listed.model == second.model == "alternate"
    assert again.model == listed.model
    assert first.token_usage is not None
    assert second.token_usage is not None
    assert second.token_usage.total_tokens > first.token_usage.total_tokens
    assert listed.token_usage == second.token_usage
    assert again.token_usage == second.token_usage
    if target:
        assert listed.context_usage == second.context_usage
        assert again.context_usage == second.context_usage
    else:
        # The local catalog retains its measured split; Session API reads use
        # the whole context size as input (see _harness_usage).
        assert listed.context_usage is not None
        assert second.context_usage is not None
        assert listed.context_usage.total_tokens == second.context_usage.total_tokens
        assert again.context_usage == listed.context_usage


async def _turn_start(client: AppServerClient, session_id: str, text: str) -> str:
    started = TurnStartResponse.model_validate(
        await client.request(
            "turn/start",
            TurnStartParams(
                session_id=session_id, message=[TextContentBlock(text=text)]
            ),
        )
    )
    return started.turn.id


async def _turn_completed(events: AsyncIterator[object], turn_id: str) -> None:
    """Wait for ``turn_id``'s ``turn/completed``; ``events`` also replays the
    notifications received before it was opened.
    """
    async with asyncio.timeout(10):
        async for message in events:
            if (
                isinstance(message, Notification)
                and message.method == "turn/completed"
                and TurnCompletedParams.model_validate(message.params).turn.id
                == turn_id
            ):
                return
    pytest.fail(f"The notifications ended before turn {turn_id} completed")


async def _background_work_done(backends: list[Any]) -> None:
    """Wait for what the open Sessions run in the background, such as the save
    a Turn's end starts: it is scheduled before ``turn/completed`` is sent.
    """
    async with asyncio.timeout(10):
        for backend in backends:
            await asyncio.gather(
                *backend._background_announcements, return_exceptions=True
            )


async def _run_turn_to_its_end(
    client: AppServerClient, backends: list[Any], session_id: str, text: str
) -> None:
    """Run a Turn, then wait for the work its end started in the background."""
    events = client.incoming()
    try:
        turn_id = await _turn_start(client, session_id, text)
        await _turn_completed(events, turn_id)
    finally:
        await events.aclose()
    await _background_work_done(backends)


# The target tests run on the Session API path only: a target Session always
# has Session API commands, whatever the local runtime's switch says.
@pytest.mark.asyncio
@pytest.mark.parametrize("earlier", ["cancelled", "completed"])
async def test_an_open_target_session_saves_the_usage_of_the_turn_that_ended(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    opened_backends: list[Any],
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
    earlier: str,
) -> None:
    """*Prepare*: An open target Session whose first Turn was cancelled, or
        completed.
    *Do*: Complete a second Turn, then read ``meta.json`` before the Session
        closes or starts another Turn.
    *Assert*: It holds the second Turn's usage, context size and end time, as
        the close then saves them, and marks the Session unseen.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")
    started, release = asyncio.Event(), asyncio.Event()
    replies = iter(
        [
            backend_contract_gated_mistral_response(
                "held", started=started, release=release
            )
        ]
        if earlier == "cancelled"
        else []
    )
    target_model.mock(
        side_effect=lambda _request: (
            next(replies, None) or backend_contract_mistral_response("Done")
        )
    )
    async with _client(process_services) as client:
        session_id = (await _started(client, cwd, "Usage")).state.session.id
        first = await _turn_start(client, session_id, "first")
        if earlier == "cancelled":
            await asyncio.wait_for(started.wait(), timeout=10)
            await client.request(
                "turn/interrupt",
                TurnInterruptParams(session_id=session_id, expected_turn_id=first),
            )
        await until_idle(client, session_id)
        first_turns = (await read_session(client, session_id)).state.turns or []

        # Do
        await _run_turn_to_its_end(client, opened_backends, session_id, "second")
        saved = _meta(tmp_path, session_id)
        read = await read_session(client, session_id)
        await stop_session(client, session_id)
    closed = _meta(tmp_path, session_id)

    # Assert
    session = read.state.session
    assert session.token_usage is not None
    assert session.context_usage is not None
    assert first_turns[-1].status.value == (
        "interrupted" if earlier == "cancelled" else "completed"
    )
    assert (read.state.turns or [])[-1].status.value == "completed"
    usage = session.token_usage.model_dump(by_alias=False)
    assert {name: saved["token_usage"].get(name) for name in usage} == usage
    assert saved["context_tokens"] == session.context_usage.total_tokens
    assert saved["context_tokens_position"] is not None
    assert saved["context_tokens_position"] == closed["context_tokens_position"]
    assert saved["end_time"] == iso_from_time_ms(session.updated_at)
    assert saved.get("unseen_at") is not None


@pytest.mark.asyncio
async def test_an_open_target_session_saves_the_end_of_a_failed_turn(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    opened_backends: list[Any],
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: An open target Session whose first Turn completed.
    *Do*: Start a second Turn the provider refuses, then read ``meta.json``
        before the Session closes or starts another Turn.
    *Assert*: It holds the end time and usage of the failed Turn, and marks the
        Session unseen.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")
    replies = iter([backend_contract_mistral_response("Done")])
    target_model.mock(
        side_effect=lambda _request: (
            next(replies, None)
            or httpx.Response(400, json={"message": "provider rejected it"})
        )
    )
    async with _client(process_services) as client:
        session_id = (await _started(client, cwd, "Failed")).state.session.id
        await _run_turn(client, session_id, "first")

        # Do
        await _run_turn_to_its_end(client, opened_backends, session_id, "second")
        saved = _meta(tmp_path, session_id)
        read = await read_session(client, session_id)
        await stop_session(client, session_id)

    # Assert
    session = read.state.session
    assert (read.state.turns or [])[-1].status.value == "failed"
    assert session.token_usage is not None
    usage = session.token_usage.model_dump(by_alias=False)
    assert {name: saved["token_usage"].get(name) for name in usage} == usage
    # The refused request adds no usage: only the end time tells the save after
    # the failed Turn from the one made as it started.
    assert saved["end_time"] == iso_from_time_ms(session.updated_at)
    assert saved.get("unseen_at") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("seen", [True, False], ids=["seen", "unseen"])
async def test_marking_an_open_target_session_keeps_the_usage_its_turn_saved(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    opened_backends: list[Any],
    seen: bool,
) -> None:
    """*Prepare*: An open target Session whose second Turn ended and was saved.
    *Do*: Mark it seen, or unseen.
    *Assert*: ``meta.json`` keeps that Turn's usage, context size and end time.
    """
    # Prepare
    monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        session_id = (await _started(client, cwd, "Marked")).state.session.id
        await _run_turn(client, session_id, "first")
        await _run_turn_to_its_end(client, opened_backends, session_id, "second")
        token_usage = (await read_session(client, session_id)).state.session.token_usage
        saved = _meta(tmp_path, session_id)

        # Do
        if seen:
            await client.request(
                "session/markAsSeen", SessionMarkAsSeenParams(session_id=session_id)
            )
        else:
            await client.request(
                "session/markAsUnseen", SessionMarkAsUnseenParams(session_id=session_id)
            )
        marked = _meta(tmp_path, session_id)
        await stop_session(client, session_id)

    # Assert
    assert token_usage is not None
    usage = token_usage.model_dump(by_alias=False)
    assert {name: saved["token_usage"].get(name) for name in usage} == usage
    for name in ("token_usage", "context_tokens", "context_tokens_position"):
        assert marked[name] == saved[name]
    assert marked["end_time"] == saved["end_time"]
    changed = "seen_at" if seen else "unseen_at"
    assert marked.get(changed) != saved.get(changed)


@pytest.mark.asyncio
@pytest.mark.both_paths
async def test_an_open_local_session_does_not_take_the_target_turn_end_save(
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    opened_backends: list[Any],
    target_model: respx.Route,
    backend_contract_gated_mistral_response: Callable[..., httpx.Response],
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    """*Prepare*: An open local Session whose second Turn waits for the model.
    *Do*: Let the Turn complete, wait for the work its end started, and list
        the Session from another app server.
    *Assert*: The target save did not run: ``meta.json`` changed only in the
        time the Session was marked unseen. The listing still shows the Turn's
        usage, which it reads from the local runtime, not from ``meta.json``.
    """
    # Prepare
    started, release = asyncio.Event(), asyncio.Event()
    replies = iter([
        backend_contract_mistral_response("Done"),
        backend_contract_gated_mistral_response(
            "held", started=started, release=release
        ),
    ])
    target_model.mock(
        side_effect=lambda _request: (
            next(replies, None) or backend_contract_mistral_response("Done")
        )
    )
    async with _client(process_services) as client:
        session_id = (await _started(client, cwd, "Local")).state.session.id
        await _run_turn(client, session_id, "first")
        events = client.incoming()
        try:
            second = await _turn_start(client, session_id, "second")
            await asyncio.wait_for(started.wait(), timeout=10)
            at_start = _meta(tmp_path, session_id)

            # Do
            release.set()
            await _turn_completed(events, second)
        finally:
            await events.aclose()
        await _background_work_done(opened_backends)
        ended = _meta(tmp_path, session_id)
        token_usage = (await read_session(client, session_id)).state.session.token_usage
        async with _client(process_services) as other:
            (listed,) = (await _listing(other)).items
        await stop_session(client, session_id)

    # Assert
    assert at_start["runtime"] == "local"
    assert token_usage is not None
    assert at_start["token_usage"]["total_tokens"] < token_usage.total_tokens
    changed = {
        name
        for name in at_start.keys() | ended.keys()
        if at_start.get(name) != ended.get(name)
    }
    assert changed == {"unseen_at"}
    assert listed.token_usage == token_usage


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "compact", [False, True], ids=["kept-reading", "compaction-zero"]
)
async def test_listing_saves_the_followed_context_when_the_raw_read_has_no_measurement(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    cwd: Path,
    compact: bool,
) -> None:
    import tomllib

    import tomli_w

    from vibe.app_server.protocol import SessionCompactParams

    add_alternate_model(config_dir)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text())
    config["models"][-1]["auto_compact_threshold"] = 1000
    config_file.write_text(tomli_w.dumps(config))
    monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = await _started(client, cwd, "Context")
        session_id = started.state.session.id
        await _run_turn(client, session_id, "measure")
        if compact:
            await client.request(
                "session/compact", SessionCompactParams(session_id=session_id)
            )
        await client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, model_alias="alternate", session_only=True
            ),
        )
        before = (await read_session(client, session_id)).state.session
        assert before.context_usage is not None
        assert before.context_usage.total_tokens == (0 if compact else 150)
        await stop_session(client, session_id)
    monkeypatch.delenv(_OPT_IN)
    async with _client(process_services) as client:
        (listed,) = (await _listing(client)).items
    assert listed.context_usage == before.context_usage

    folder = tmp_path / "sessions" / "unified" / session_id
    metadata = _meta(tmp_path, session_id)
    future = {"nested": [1, {"kept": True}]}
    for name in ("token_usage", "context_usage"):
        metadata[name]["future"] = future
    (folder / "meta.json").write_text(json.dumps(metadata))
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    # read_snapshot in _target_runtime_session builds a fresh ApiSessionState;
    # _harness_usage synthesizes zero when the model switch removes context.
    async with _client(process_services) as client:
        moved = SessionRelocateResponse.model_validate(
            await client.request(
                "session/relocate",
                SessionRelocateParams(session_id=session_id, cwd=str(elsewhere)),
            )
        )
    async with _client(process_services) as client:
        (relocated,) = (await _listing(client)).items
    assert moved.state.session.id == session_id
    assert relocated.cwd == str(elsewhere.resolve())
    assert relocated.model == "alternate"
    assert relocated.token_usage == before.token_usage
    assert relocated.context_usage == before.context_usage
    saved = _meta(tmp_path, session_id)
    assert saved["runtime"] == "target"
    for name in ("token_usage", "context_usage"):
        assert saved[name] == metadata[name]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pin", "saved_model", "expected"),
    [
        (None, "saved-provider-model", "saved-provider-model"),
        ("future-model", "conflicting-model", "future-model"),
        ("", "saved-provider-model", "saved-provider-model"),
        (None, "", None),
        (None, None, None),
        (None, 42, None),
    ],
    ids=[
        "original-repro",
        "pin-wins-unknown",
        "empty-pin",
        "empty-saved",
        "absent",
        "invalid-saved",
    ],
)
async def test_target_listing_uses_saved_model_not_the_configured_default(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
    pin: str | None,
    saved_model: str | int | None,
    expected: str | None,
) -> None:
    session_id = await _saved(monkeypatch, process_services, cwd, target=True)
    folder = tmp_path / "sessions" / "unified" / session_id
    metadata = _meta(tmp_path, session_id)
    config: dict[str, str | int] = {"active_model": "not-a-saved-provider-model"}
    metadata["config"] = config
    if saved_model is not None:
        config["model_name"] = saved_model
    metadata.pop("token_usage", None)
    metadata.pop("context_usage", None)
    (folder / "meta.json").write_text(json.dumps(metadata))
    # TargetSessionPins._write persists raw pin values, and read_target_pins
    # retains strings without resolving them through today's model catalogue.
    pins = {} if pin is None else {"active_model": pin}
    pins["reasoning_effort"] = "future-effort"
    (folder / "target" / "pins.json").write_text(json.dumps(pins))

    async with _client(process_services) as client:
        (listed,) = (await _listing(client)).items
    assert listed.model == expected
    assert listed.reasoning_effort == "future-effort"
    assert listed.token_usage is None
    assert listed.context_usage is None


@pytest.mark.asyncio
async def test_target_listing_refreshes_pins_and_measurements_without_loading_sessions(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    import vibe.app_server._target_runtime as target_runtime
    from vibe.app_server._target_runtime_session import TargetRuntimeSession

    session_id = await _saved(monkeypatch, process_services, cwd, target=True)
    folder = tmp_path / "sessions" / "unified" / session_id
    meta_path = folder / "meta.json"
    metadata = _meta(tmp_path, session_id)
    metadata["token_usage"] = {
        "input_tokens": 20,
        "output_tokens": 4,
        "total_tokens": 24,
        "cached_input_tokens": 7,
        "future": {"kept": True},
    }
    metadata["context_usage"] = {
        "input_tokens": 10,
        "output_tokens": 3,
        "total_tokens": 13,
        "cached_input_tokens": 2,
        "future": [1],
    }
    meta_path.write_text(json.dumps(metadata))
    pins_path = folder / "target" / "pins.json"
    pins_path.write_text(
        json.dumps({"active_model": "first-model", "reasoning_effort": "high"})
    )
    reads: list[Path] = []
    read_record = target_runtime._read_record

    def counted(folder: Path) -> Any:
        reads.append(folder)
        return read_record(folder)

    def no_session_load(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("listing loaded or read an individual target Session")

    read_bytes, read_text = Path.read_bytes, Path.read_text

    def no_journal_bytes(path: Path) -> bytes:
        assert path != folder / "target" / "session.json"
        return read_bytes(path)

    def no_journal_text(path: Path, *args: Any, **kwargs: Any) -> str:
        assert path != folder / "target" / "session.json"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(target_runtime, "_read_record", counted)
    monkeypatch.setattr(TargetRuntimeSession, "read", no_session_load)
    monkeypatch.setattr(TargetSessionStore, "open", no_session_load)
    monkeypatch.setattr(TargetSessionStore, "running_model", no_session_load)
    monkeypatch.setattr(Path, "read_bytes", no_journal_bytes)
    monkeypatch.setattr(Path, "read_text", no_journal_text)
    async with _client(process_services) as client:
        (first,) = (await _listing(client)).items
        (cached,) = (await _listing(client)).items
        assert first == cached
        assert len(reads) == 1
        unchanged = meta_path.stat().st_mtime_ns
        pins_path.write_text(
            json.dumps({"active_model": "second-model", "reasoning_effort": ""})
        )
        (picked,) = (await _listing(client)).items
        assert meta_path.stat().st_mtime_ns == unchanged
        assert len(reads) == 1
        assert picked.model == "second-model"
        assert picked.reasoning_effort is None
        metadata["token_usage"]["output_tokens"] = 9
        metadata["token_usage"]["total_tokens"] = 29
        meta_path.write_text(json.dumps(metadata))
        (updated,) = (await _listing(client)).items
        assert len(reads) == 2
        assert updated.token_usage is not None
        assert updated.token_usage.output_tokens == 9
        assert updated.token_usage.total_tokens == 29

    assert first.model == "first-model"
    assert first.reasoning_effort == "high"
    assert first.token_usage is not None
    assert first.token_usage.model_dump(by_alias=False) == {
        "input_tokens": 20,
        "output_tokens": 4,
        "total_tokens": 24,
        "cached_input_tokens": 7,
    }
    assert first.context_usage is not None
    assert first.context_usage.model_dump(by_alias=False) == {
        "input_tokens": 10,
        "output_tokens": 3,
        "total_tokens": 13,
        "cached_input_tokens": 2,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_context", ["measured", "zero", "unknown"])
async def test_marking_a_closed_target_session_seen_keeps_measured_context(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    cwd: Path,
    saved_context: str,
) -> None:
    add_alternate_model(config_dir)
    monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = await _started(client, cwd, "Measured context")
        session_id = started.state.session.id
        await _run_turn(client, session_id, "measure")
        measured = (await read_session(client, session_id)).state.session.context_usage
        assert measured is not None
        assert measured.total_tokens == 150
        await client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, model_alias="alternate", session_only=True
            ),
        )
        await stop_session(client, session_id)
    metadata = _meta(tmp_path, session_id)
    assert metadata["context_usage"]["total_tokens"] == 150
    if saved_context != "measured":
        measured = (
            measured.model_copy(update={"input_tokens": 0, "total_tokens": 0})
            if saved_context == "zero"
            else None
        )
        metadata["context_usage"] = (
            measured.model_dump(by_alias=False) if measured is not None else None
        )
        path = tmp_path / "sessions" / "unified" / session_id / "meta.json"
        path.write_text(json.dumps(metadata))

    async with _client(process_services) as client:
        await client.request(
            "session/markAsSeen", SessionMarkAsSeenParams(session_id=session_id)
        )
    async with _client(process_services) as client:
        (listed,) = (await _listing(client)).items
    assert _meta(tmp_path, session_id).get("seen_at") is not None
    assert listed.context_usage == measured


@pytest.mark.asyncio
async def test_without_a_followed_reading_metadata_keeps_the_saved_context(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    tmp_path: Path,
    cwd: Path,
) -> None:
    from vibe.app_server._session_api_path import SessionApiPath

    monkeypatch.setenv(_OPT_IN, "true")
    async with _client(process_services) as client:
        started = await _started(client, cwd, "Saved context")
        session_id = started.state.session.id
        assert started.state.session.token_usage is None
        assert started.state.session.context_usage is None
        await _run_turn(client, session_id, "measure")
        before = (await read_session(client, session_id)).state.session
        # Save while the gauge is followed, before exercising a save without it.
        await client.request(
            "session/rename",
            SessionTitleUpdateParams(session_id=session_id, title="Saved"),
        )
        assert _meta(tmp_path, session_id)["context_usage"]["total_tokens"] == 150
        monkeypatch.setattr(SessionApiPath, "shown_context", lambda _self: None)
        await stop_session(client, session_id)
    monkeypatch.delenv(_OPT_IN)
    async with _client(process_services) as client:
        (listed,) = (await _listing(client)).items
    assert listed.context_usage == before.context_usage


@pytest.mark.asyncio
async def test_repeated_large_target_listing_keeps_pin_reads_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sessions = tmp_path / "unified"
    catalog = []
    for index in range(128):
        session_id = f"session-{index}"
        folder = sessions / session_id / "target"
        folder.mkdir(parents=True)
        (folder / "pins.json").write_text(
            json.dumps({"active_model": f"model-{index}"})
        )
        catalog.append(
            CatalogSession(
                id=session_id,
                root_session_id=session_id,
                status="running",
                created_at=index,
                updated_at=index,
            )
        )
    reads = []
    read_text = Path.read_text

    def counted(path: Path, *args: Any, **kwargs: Any) -> str:
        if path.name == "pins.json":
            reads.append(path)
        return read_text(path, *args, **kwargs)

    async def listed(_self: TargetSessionStore) -> list[CatalogSession]:
        return catalog

    monkeypatch.setattr(Path, "read_text", counted)
    monkeypatch.setattr(TargetSessionStore, "catalog", listed)
    host = TargetRuntimeHost(str(tmp_path))
    host._loaded()
    try:
        first = await host.list_sessions()
        assert len(reads) == 128
        reads.clear()
        assert await host.list_sessions() == first
        assert reads == []
        path = sessions / "session-64" / "target" / "pins.json"
        path.write_text(json.dumps({"active_model": "changed-model"}))
        changed = await host.list_sessions()
        assert changed[64].active_model == "changed-model"
        assert reads == [path]
        reads.clear()
        path.write_text(json.dumps({"active_model": "after-retry"}))
        failed = False

        def temporarily_unreadable(file: Path, *args: Any, **kwargs: Any) -> str:
            nonlocal failed
            if file == path and not failed:
                failed = True
                raise PermissionError("temporarily locked")
            return counted(file, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", temporarily_unreadable)
        unavailable = await host.list_sessions()
        assert unavailable[64].active_model is None
        retried = await host.list_sessions()
        assert retried[64].active_model == "after-retry"
        assert reads == [path]
        path.unlink()
        missing = await host.list_sessions()
        assert missing[64].active_model is None
        path.write_text(json.dumps({"active_model": "recreated"}))
        recreated = await host.list_sessions()
        assert recreated[64].active_model == "recreated"
        catalog.pop(64)
        assert len(await host.list_sessions()) == 127
        assert path not in host._pins
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_project_stamp_rebuild_keeps_target_owner_and_unknown_context(
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    config_dir: Path,
    tmp_path: Path,
    cwd: Path,
) -> None:
    from vibe.app_server._local_projects import LocalProjectStore

    add_alternate_model(config_dir)
    session_id = await _saved(monkeypatch, process_services, cwd, target=True)
    async with _client(process_services) as client:
        await _resumed(client, session_id)
        await client.request(
            "config/model/write",
            ModelConfigWriteParams(
                session_id=session_id, model_alias="alternate", session_only=True
            ),
        )
        await stop_session(client, session_id)
    meta_path = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    broken = _meta(tmp_path, session_id)
    del broken["username"]
    meta_path.write_text(json.dumps(broken))
    project = LocalProjectStore().create(name="Project", root_path=cwd.resolve())

    async with _client(process_services) as client:
        await _listing(client)
        host = next(
            host
            for host in process_services.open_sessions._hosts
            if isinstance(host, adapter.UnifiedHarnessBackendHostAdapter)
        )
        await host._write_closed_stamp(
            str(tmp_path / "sessions"),
            session_id,
            adapter.SessionProject(kind="local", id=project.id),
        )

    rebuilt = _meta(tmp_path, session_id)
    assert rebuilt["project"] == {"kind": "local", "id": project.id}
    assert rebuilt["runtime"] == "target"
    assert rebuilt.get("context_usage") is None
    async with _client(process_services) as client:
        resumed = await _resumed(client, session_id)
        assert resumed.state.session.model == "alternate"
        await stop_session(client, session_id)


@pytest.mark.asyncio
async def test_closed_target_session_and_peers_archive_restore_rename(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, cwd: Path
) -> None:
    from vibe.app_server._served_session_peers import ServedSessionPeers
    from vibe.app_server._session_peer_routing import ChannelPeerRouting
    from vibe.app_server._session_peers import SessionPeerError

    sid = await _saved(monkeypatch, process_services, cwd, target=True)
    async with _client(process_services) as client:

        async def _req(method: str, params: Any) -> dict[str, Any]:
            res = await client.request(method, params)
            assert isinstance(res, dict)
            return res

        async def _list(p: SessionListParams) -> SessionListResponse:
            return SessionListResponse.model_validate(await _req("session/list", p))

        async def _none(*_: Any) -> None:
            return None

        r = await _req("session/rename", {"sessionId": sid, "title": "  Renamed  "})
        assert r["title"] == "Renamed"
        assert (await read_session(client, sid)).state.session.title == "Renamed"
        p_arch = SessionArchiveParams(session_id=sid, archived=True, require_idle=True)
        arch_at = (await _req("session/archive", p_arch))["archivedAt"]
        assert arch_at is not None and await _listed(client) == []
        all_s = (await _listing(client, include_archived=True)).items
        assert [(s.id, s.archived_at) for s in all_s] == [(sid, arch_at)]
        assert (await read_session(client, sid)).state.session.archived_at == arch_at
        rest = await _req("session/archive", {"sessionId": sid, "archived": False})
        assert rest["archivedAt"] is None and await _listed(client) == [sid]
        for method, params in (
            ("session/archive", {"sessionId": "missing", "archived": True}),
            ("session/rename", {"sessionId": "missing", "title": "No"}),
        ):
            err = await refused(client.request(method, params))
            assert err.code is ProtocolErrorCode.NOT_FOUND

        peers = ServedSessionPeers(
            ChannelPeerRouting(
                "caller", None, _list, _none, _req, None, None, None, None
            )
        )

        async def _rows(**kw: Any) -> list[tuple[str, str | None, str]]:
            page = await peers.list(SessionPeerListParams(limit=20, **kw))
            return [(s.session_id, s.title, s.status) for s in page.sessions]

        title = "Peer target"
        ren = await peers.rename(SessionPeerRenameParams(session_id=sid, title=title))
        assert ren.title == title
        with pytest.raises(SessionPeerError, match="missing"):
            await peers.rename(SessionPeerRenameParams(session_id="missing", title="x"))
        pa = await peers.archive(SessionPeerArchiveParams(session_ids=[sid, "missing"]))
        assert [i.session_id for i in pa.archived] == [sid]
        assert [f.session_id for f in pa.failed] == ["missing"]
        assert await _rows() == []
        assert await _rows(statuses=["archived"]) == [(sid, title, "archived")]
        pr = await peers.restore(SessionPeerRestoreParams(session_ids=[sid, "missing"]))
        assert [i.session_id for i in pr.restored] == [sid]
        assert [f.session_id for f in pr.failed] == ["missing"]
        assert await _rows() == [(sid, title, "idle")]
