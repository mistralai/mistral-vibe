from __future__ import annotations

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from mistralai_vibe_local_harness.vibe import MCPRouteSnapshot
from mistralai_vibe_local_harness.vibe._mcp_models import (
    MCPAuthorizationRef,
    MCPRemoteToolDescriptor,
    ResolvedMCPServerConfig,
)
from mistralai_vibe_local_harness.vibe._mcp_naming import build_route_snapshot
from vibe.app_server._plugin_owners import (
    PLUGIN_NAME_FIELD,
    SessionPluginOwners,
    recorded_owners,
)
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server._session_projection import StoredToolCalls
from vibe.app_server.events import unchanged_prefix
from vibe.app_server.models import (
    EffectCallDisplay,
    GenericEffectDetail,
    IdleSessionStatus,
    PublicEffectEntry,
    PublicEntryGenerationStatus,
    PublicHistoryEntry,
    PublicMessageEntry,
    PublicSession,
    PublicSessionState,
    RunningEffectState,
    SkillEffectDetail,
    SkillEffectInput,
    TextContentBlock,
)
from vibe.core.plugins import (
    PluginPathRef,
    PluginSkillSnapshot,
    PluginToolRouteSnapshot,
    ResolvedPluginSnapshot,
    ToolGroupIdentity,
    resolve_tool_group_names,
)

_DISPLAY = EffectCallDisplay(
    summary="call", verb="Running", message="call", status_text="call"
)


_OPENED_AT = 1_000
"""When the session opened here: a call created since is one it saw made."""
_LIVE = _OPENED_AT + 5
_EARLIER = _OPENED_AT - 5


def _tool_call(
    entry_id: str, tool_name: str, *, created_at: int = _LIVE
) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=entry_id,
        session_id="session-1",
        created_at=created_at,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title=tool_name,
        detail=GenericEffectDetail(tool_name=tool_name, display=_DISPLAY),
        state=RunningEffectState(),
    )


def _skill_load(
    entry_id: str, skill: str, *, created_at: int = _LIVE
) -> PublicEffectEntry:
    return PublicEffectEntry(
        id=entry_id,
        session_id="session-1",
        created_at=created_at,
        updated_at=1,
        generation_status=PublicEntryGenerationStatus.IN_PROGRESS,
        title="skill",
        detail=SkillEffectDetail(
            tool_name="skill", input=SkillEffectInput(name=skill), display=_DISPLAY
        ),
        state=RunningEffectState(),
    )


def _owner(owners: SessionPluginOwners, entry: PublicEffectEntry) -> str | None:
    [shown] = owners.apply([entry])
    assert isinstance(shown, PublicEffectEntry)
    assert isinstance(shown.detail, GenericEffectDetail | SkillEffectDetail)
    return shown.detail.plugin_name


def _routes(*servers: str) -> MCPRouteSnapshot:
    return build_route_snapshot(
        catalog_revision="catalog-1",
        resolved=[
            (
                ResolvedMCPServerConfig(
                    name=server,
                    transport="stdio",
                    command="srv",
                    authorization=MCPAuthorizationRef(server, "f", "none", "rev-1"),
                ),
                (MCPRemoteToolDescriptor("lookup"),),
            )
            for server in servers
        ],
        sources=(),
    )


def _route_name(snapshot: MCPRouteSnapshot, server: str) -> str:
    """The tool name a call to ``server``'s ``lookup`` carries in its effect."""
    [tool] = [
        tool
        for group in snapshot.groups
        for tool in group.tools
        if tool.server_name == server
    ]
    return f"{tool.group_name}.{tool.programmatic_name}"


def _skill(plugin: str, name: str) -> PluginSkillSnapshot:
    return PluginSkillSnapshot(
        plugin_name=plugin,
        name=name,
        description="A skill.",
        path=PluginPathRef(plugin=plugin, path="skills/SKILL.md"),
    )


def _catalogue(
    skills: Sequence[PluginSkillSnapshot] = (),
    routes: Sequence[PluginToolRouteSnapshot] = (),
) -> ResolvedPluginSnapshot:
    return ResolvedPluginSnapshot(skills=tuple(skills), tool_routes=tuple(routes))


def _owners(
    catalogue: ResolvedPluginSnapshot | None = None,
    *,
    recorded: dict[str, str] | None = None,
    written: list[tuple[str, str, str | None]] | None = None,
) -> SessionPluginOwners:
    """A session's owners, with ``catalogue`` as the plugin catalogue it runs."""
    bound = catalogue if catalogue is not None else _catalogue()

    async def record(session_id: str, tool_call_id: str, plugin: str | None) -> None:
        if written is not None:
            written.append((session_id, tool_call_id, plugin))

    owners = SessionPluginOwners(lambda: bound, opened_at=_OPENED_AT, record=record)
    owners.restore(recorded or {})
    return owners


def _program_call(
    tool_call_id: str, tool_name: str, *, created_at: int = _LIVE
) -> PublicEffectEntry:
    """A call a ``run_typescript`` program made, as the runtime IDs it."""
    return _tool_call(
        f"effect-{tool_call_id}-entry", tool_name, created_at=created_at
    ).model_copy(update={"tool_call_id": tool_call_id})


def test_calls_to_clashing_plugin_servers_each_name_their_own_plugin() -> None:
    """*Prepare*: Two plugins that both ship an MCP server named ``records``, so
      the catalog suffixes each name with a digest, and a config server.
    *Do*: Publish the routes, then show a call to each server's tool, as a
      direct call and as a call from a ``run_typescript`` program both carry
      the route's ``group.tool`` name.
    *Assert*: Each plugin's call names its own plugin, read off whose server it
      is; the config server's call names none.
    """
    # Prepare
    identities = {
        plugin: ToolGroupIdentity(
            plugin_name=plugin, base_name="records", source_id="records"
        )
        for plugin in ("productivity", "toolkit")
    }
    names = resolve_tool_group_names(identities.values(), claimed=())
    servers = {names[identity]: plugin for plugin, identity in identities.items()}
    assert len(servers) == 2
    assert "records" not in servers
    snapshot = _routes(*servers, "github")
    owners = _owners()

    # Do
    owners.update_mcp_routes(snapshot, servers.get)
    shown = {
        plugin: _owner(owners, _tool_call(f"call-{plugin}", _route_name(snapshot, s)))
        for s, plugin in servers.items()
    }
    config = _owner(owners, _tool_call("call-config", _route_name(snapshot, "github")))

    # Assert
    assert shown == {"productivity": "productivity", "toolkit": "toolkit"}
    assert config is None


def test_a_plugin_connector_built_in_tool_or_client_tool_names_no_plugin() -> None:
    """*Prepare*: A session whose plugin catalogue routes a connector the
      ``toolkit`` plugin declares, and a plugin MCP server's routes.
    *Do*: Show a call to the plugin's connector, a built-in tool and a client
      tool group (``browser.echo``).
    *Assert*: None names a plugin: a plugin's connector shows as a connector.
    """
    # Prepare
    connector_route = PluginToolRouteSnapshot(
        plugin_name="toolkit",
        group_name="connector_records",
        function_name="lookup",
        source_kind="connector",
        source_id="records",
        source_tool_name="lookup",
        execution_name="toolkit/connector/records/lookup",
        schema_fingerprint="fingerprint",
    )
    owners = _owners(_catalogue(routes=[connector_route]))
    owners.update_mcp_routes(_routes("records"), {"records": "toolkit"}.get)

    # Do
    shown = [
        _owner(owners, _tool_call(f"call-{index}", name))
        for index, name in enumerate((
            "connector_records.lookup",
            "connector_records_lookup",
            "bash",
            "browser.echo",
        ))
    ]

    # Assert
    assert shown == [None, None, None, None]


def test_a_skill_load_names_the_plugin_that_provides_the_skill() -> None:
    """*Prepare*: A catalogue where ``productivity`` ships ``reports:prepare``
      under a namespace that is not its name.
    *Do*: Show a load of that skill and of a user skill.
    *Assert*: The plugin's skill names its plugin by manifest name; the
      user's skill names none.
    """
    # Prepare
    owners = _owners(_catalogue(skills=[_skill("productivity", "reports:prepare")]))

    # Do
    plugin = _owner(owners, _skill_load("load-1", "reports:prepare"))
    user = _owner(owners, _skill_load("load-2", "my-notes"))

    # Assert
    assert (plugin, user) == ("productivity", None)


def test_a_call_keeps_the_plugin_it_was_shown_with() -> None:
    """*Prepare*: A session whose server name moves to another plugin.
    *Do*: Show a call before and after the move, then the first one again.
    *Assert*: The first call keeps its plugin; a new call names the new one.
      A route the session stops running keeps its plugin for a call made
      just before.
    """
    # Prepare
    snapshot = _routes("records")
    name = _route_name(snapshot, "records")
    owners = _owners()
    owners.update_mcp_routes(snapshot, {"records": "productivity"}.get)

    # Do
    first = _owner(owners, _tool_call("call-1", name))
    owners.update_mcp_routes(snapshot, {"records": "toolkit"}.get)
    second = _owner(owners, _tool_call("call-2", name))
    again = _owner(owners, _tool_call("call-1", name))
    owners.update_mcp_routes(_routes(), {}.get)
    after_removal = _owner(owners, _tool_call("call-3", name))

    # Assert
    assert (first, second, again) == ("productivity", "toolkit", "productivity")
    assert after_removal == "toolkit"


def test_an_unchanged_entry_keeps_its_shown_object_across_updates() -> None:
    """*Prepare*: A session showing a plugin's call and a running call.
    *Do*: Show the history again with only the running call replaced.
    *Assert*: The plugin's call is the same object as before, so the update
      costs only what changed; the replaced call is shown afresh.
    """
    # Prepare
    snapshot = _routes("records")
    name = _route_name(snapshot, "records")
    owners = _owners()
    owners.update_mcp_routes(snapshot, {"records": "productivity"}.get)
    owned = _tool_call("call-1", name)
    before = owners.apply([owned, _tool_call("call-2", name)])

    # Do
    after = owners.apply([owned, _tool_call("call-2", name)])

    # Assert
    assert unchanged_prefix(before, after) == 1
    assert after[1] is not before[1]


def test_a_route_a_config_server_takes_names_no_plugin() -> None:
    """*Prepare*: A session running a plugin's ``records`` server.
    *Do*: Publish routes where ``records`` is now a config server's (the
      user added one, and the plugin's moved to a suffixed name), then show
      a call to it.
    *Assert*: The call names no plugin and records nothing: the route no
      longer reaches the plugin's server.
    """
    # Prepare
    written: list[tuple[str, str, str | None]] = []
    snapshot = _routes("records")
    name = _route_name(snapshot, "records")
    owners = _owners(written=written)
    owners.update_mcp_routes(snapshot, {"records": "toolkit"}.get)
    before = _owner(owners, _tool_call("effect-call-before", name))

    # Do
    owners.update_mcp_routes(snapshot, lambda _server: None)
    after = _owner(owners, _tool_call("effect-call-after", name))
    again = _owner(owners, _tool_call("effect-call-before", name))

    # Assert
    assert (before, after, again) == ("toolkit", None, "toolkit")
    assert [call_id for _session, call_id, _plugin in written] == []


def test_the_plugin_name_goes_on_the_wire_as_plugin_name_and_only_when_set() -> None:
    # Prepare
    owners = _owners(
        _catalogue(skills=[_skill("productivity", "productivity:prepare")])
    )

    # Do
    [plugin, user] = owners.apply([
        _skill_load("load-1", "productivity:prepare"),
        _skill_load("load-2", "notes"),
    ])

    # Assert
    assert isinstance(plugin, PublicEffectEntry)
    assert isinstance(user, PublicEffectEntry)
    assert plugin.model_dump(mode="json", by_alias=True)["detail"]["pluginName"] == (
        "productivity"
    )
    assert "pluginName" not in user.model_dump(mode="json", by_alias=True)["detail"]


def test_an_earlier_call_names_only_the_plugin_it_recorded() -> None:
    """*Prepare*: A reopened session that runs a plugin's server and skill
      now, with a record for one earlier tool call and one earlier skill load.
    *Do*: Show those, and an earlier call and load with no record (made
      before plugins were recorded, or whose server name another plugin took
      since).
    *Assert*: The recorded ones name their plugin, even one the session no
      longer runs; the others name none, however the session's routes and
      catalogue read now.
    """
    # Prepare
    snapshot = _routes("records")
    tool = _route_name(snapshot, "records")
    owners = _owners(
        _catalogue(skills=[_skill("toolkit", "toolkit:prepare")]),
        recorded={"call-1": "productivity", "call-2": "notes"},
    )
    owners.update_mcp_routes(snapshot, {"records": "toolkit"}.get)

    # Do
    shown = [
        _owner(owners, _program_call("call-1", tool, created_at=_EARLIER)),
        _owner(owners, _program_call("call-2", "skill", created_at=_EARLIER)),
        _owner(owners, _tool_call("effect-call-3", tool, created_at=_EARLIER)),
        _owner(
            owners, _skill_load("effect-call-4", "toolkit:prepare", created_at=_EARLIER)
        ),
    ]

    # Assert
    assert shown == ["productivity", "notes", None, None]


@pytest.mark.asyncio
async def test_an_earlier_call_with_no_record_records_nothing() -> None:
    # Prepare
    written: list[tuple[str, str, str | None]] = []
    snapshot = _routes("records")
    owners = _owners(
        _catalogue(skills=[_skill("toolkit", "toolkit:prepare")]), written=written
    )
    owners.update_mcp_routes(snapshot, {"records": "toolkit"}.get)

    # Do
    owners.apply([
        _tool_call(
            "effect-call-1", _route_name(snapshot, "records"), created_at=_EARLIER
        ),
        _skill_load("effect-call-2", "toolkit:prepare", created_at=_EARLIER),
    ])
    await owners.flush()

    # Assert
    assert written == []


@pytest.mark.asyncio
async def test_a_call_made_now_is_recorded_once_by_its_tool_call_id() -> None:
    """*Prepare*: A session running a plugin's server and skill and a config
      server.
    *Do*: Show a program's call and a direct call to the plugin's tool, a
      skill load, and a call to the config server, each twice.
    *Assert*: The plugin's tool calls and skill load are recorded, once each,
      keyed by the call's ``tool_call_id`` (else its entry ID without
      ``effect-``), as a fork copies records; the config call is not.
    """
    # Prepare
    written: list[tuple[str, str, str | None]] = []
    owners = _owners(
        _catalogue(skills=[_skill("notes", "notes:prepare")]), written=written
    )
    snapshot = _routes("records", "github")
    owners.update_mcp_routes(snapshot, {"records": "productivity"}.get)
    plugin_tool = _route_name(snapshot, "records")
    history = [
        _program_call("typescript:5:call-1:0:tool:0", plugin_tool),
        _tool_call("effect-call-2", plugin_tool),
        _skill_load("effect-call-3", "notes:prepare"),
        _tool_call("effect-call-4", _route_name(snapshot, "github")),
    ]

    # Do
    owners.apply(history)
    owners.apply(history)
    await owners.flush()

    # Assert
    assert written == [
        ("session-1", "typescript:5:call-1:0:tool:0", "productivity"),
        ("session-1", "call-2", "productivity"),
        ("session-1", "call-3", "notes"),
    ]


@pytest.mark.asyncio
async def test_a_call_made_now_reads_no_stale_record_of_its_id() -> None:
    """*Prepare*: A session whose record names a plugin for ``call-1``, from
      a call an in-place rewind dropped.
    *Do*: Show a new call under that ID to a config server, and one to a
      plugin server under an ID another plugin recorded.
    *Assert*: The first names no plugin and clears the record; the second
      names the plugin running now and records it.
    """
    # Prepare
    written: list[tuple[str, str, str | None]] = []
    owners = _owners(
        recorded={"call-1": "productivity", "call-2": "productivity"}, written=written
    )
    snapshot = _routes("records", "github")
    owners.update_mcp_routes(snapshot, {"records": "toolkit"}.get)

    # Do
    config = _owner(
        owners, _tool_call("effect-call-1", _route_name(snapshot, "github"))
    )
    plugin = _owner(
        owners, _tool_call("effect-call-2", _route_name(snapshot, "records"))
    )
    await owners.flush()

    # Assert
    assert (config, plugin) == (None, "toolkit")
    assert written == [
        ("session-1", "call-1", None),
        ("session-1", "call-2", "toolkit"),
    ]


def test_an_entry_a_rewind_reissued_under_its_id_is_a_new_call() -> None:
    """*Prepare*: A call shown with its plugin, then the server name moved.
    *Do*: Show an entry with the same ID created later, as a rewind that
      reissues the ID would.
    *Assert*: It takes the plugin running now, not the first entry's.
    """
    # Prepare
    snapshot = _routes("records")
    name = _route_name(snapshot, "records")
    owners = _owners()
    owners.update_mcp_routes(snapshot, {"records": "productivity"}.get)
    first = _owner(owners, _tool_call("effect-call-1", name))
    owners.update_mcp_routes(snapshot, {"records": "toolkit"}.get)

    # Do
    reissued = _owner(owners, _tool_call("effect-call-1", name, created_at=_LIVE + 1))

    # Assert
    assert (first, reissued) == ("productivity", "toolkit")


def test_a_record_made_without_a_running_loop_is_written_by_flush() -> None:
    # Prepare
    written: list[tuple[str, str, str | None]] = []
    owners = _owners(written=written)
    snapshot = _routes("records")
    owners.update_mcp_routes(snapshot, {"records": "productivity"}.get)

    # Do
    owners.apply([_tool_call("effect-call-1", _route_name(snapshot, "records"))])
    before = list(written)
    asyncio.run(owners.flush())

    # Assert
    assert (before, written) == ([], [("session-1", "call-1", "productivity")])


@pytest.mark.asyncio
async def test_the_session_store_keeps_the_plugin_of_each_call(tmp_path: Path) -> None:
    """*Prepare*: A session's store with a subagent's record and another
      field's line, and owners that record to it.
    *Do*: Show a plugin tool call made now, flush, then read back this
      session's lines alone, as a reopen does.
    *Assert*: Owners of a reopened session name the call's plugin from the
      store alone, and a cleared record names none.
    """
    # Prepare
    store = SessionDataStore(tmp_path / "session-1")
    await store.append_tool_call("child-1", "call-1", {PLUGIN_NAME_FIELD: "elsewhere"})
    await store.append_tool_call("session-1", "call-0", {"other": 1})
    await store.append_tool_call("session-1", "call-2", {PLUGIN_NAME_FIELD: "gone"})
    await store.append_tool_call("session-1", "call-2", {PLUGIN_NAME_FIELD: None})

    async def record(session_id: str, tool_call_id: str, plugin: str | None) -> None:
        await store.append_tool_call(
            session_id, tool_call_id, {PLUGIN_NAME_FIELD: plugin}
        )

    owners = SessionPluginOwners(_catalogue, opened_at=_OPENED_AT, record=record)
    snapshot = _routes("records")
    owners.update_mcp_routes(snapshot, {"records": "productivity"}.get)
    name = _route_name(snapshot, "records")

    # Do
    owners.apply([_tool_call("effect-call-1", name)])
    await owners.flush()
    recorded = recorded_owners(
        await asyncio.to_thread(store.read_tool_calls, session_id="session-1")
    )
    reopened = SessionPluginOwners(_catalogue, opened_at=_LIVE + 100)
    reopened.restore(recorded)

    # Assert
    assert recorded == {"call-1": "productivity"}
    assert _owner(reopened, _tool_call("effect-call-1", name)) == "productivity"


def _state(*history: PublicHistoryEntry) -> PublicSessionState:
    return PublicSessionState(
        event_id=0,
        session=PublicSession(
            id="session-1", status=IdleSessionStatus(), created_at=1, updated_at=1
        ),
        history=list(history),
    )


def _message(entry_id: str) -> PublicMessageEntry:
    return PublicMessageEntry(
        id=entry_id,
        session_id="session-1",
        created_at=_LIVE,
        updated_at=_LIVE,
        generation_status=PublicEntryGenerationStatus.COMPLETED,
        role="user",
        content=[TextContentBlock(text="hi")],
    )


def _shown_owners(state: PublicSessionState) -> list[str | None]:
    return [
        entry.detail.plugin_name
        for entry in state.history or []
        if isinstance(entry, PublicEffectEntry)
        and isinstance(entry.detail, GenericEffectDetail | SkillEffectDetail)
    ]


@pytest.mark.asyncio
async def test_a_session_read_without_opening_names_only_recorded_plugins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A stored session's records: a plugin for ``call-1`` only,
      and lines of a subagent and of another field.
    *Do*: Show two windows of it as a read of a session not open here does:
      ``call-1``, ``call-2`` and a skill load, all created just now, then
      ``call-1`` again.
    *Assert*: Only ``call-1`` names a plugin, the records file is read once
      for both windows, and nothing is written: the reader saw no call made.
    """
    # Prepare
    session_dir = tmp_path / "session-1"
    store = SessionDataStore(session_dir)
    await store.append_tool_call("child-1", "call-1", {PLUGIN_NAME_FIELD: "elsewhere"})
    await store.append_tool_call("session-1", "call-0", {"other": 1})
    await store.append_tool_call(
        "session-1", "call-1", {PLUGIN_NAME_FIELD: "productivity"}
    )
    before = store.tool_calls_path.read_text()
    reads: list[str | None] = []
    read = SessionDataStore.read_tool_calls

    def counting(self: SessionDataStore, *, session_id: str | None = None) -> Any:
        reads.append(session_id)
        return read(self, session_id=session_id)

    monkeypatch.setattr(SessionDataStore, "read_tool_calls", counting)
    stored = StoredToolCalls(session_dir, "session-1")

    # Do
    first = await stored.apply(
        _state(
            _tool_call("effect-call-1", "mcp_records.lookup"),
            _tool_call("effect-call-2", "mcp_records.lookup"),
            _skill_load("effect-call-3", "productivity:prepare"),
        )
    )
    second = await stored.apply(
        _state(_tool_call("effect-call-1", "mcp_records.lookup"))
    )

    # Assert
    assert _shown_owners(first) == ["productivity", None, None]
    assert _shown_owners(second) == ["productivity"]
    assert reads == ["session-1"]
    assert store.tool_calls_path.read_text() == before


@pytest.mark.asyncio
async def test_a_read_of_a_window_with_no_tool_call_reads_no_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A stored session with records, read without opening it.
    *Do*: Show a window of messages only, and an empty one.
    *Assert*: The records file is never read, and the windows come back as
      they were.
    """
    # Prepare
    session_dir = tmp_path / "session-1"
    await SessionDataStore(session_dir).append_tool_call(
        "session-1", "call-1", {PLUGIN_NAME_FIELD: "productivity"}
    )
    reads: list[str | None] = []

    def spy(_self: SessionDataStore, *, session_id: str | None = None) -> Any:
        reads.append(session_id)
        return {}

    monkeypatch.setattr(SessionDataStore, "read_tool_calls", spy)
    stored = StoredToolCalls(session_dir, "session-1")
    messages = _state(_message("message-1"), _message("message-2"))
    empty = _state()

    # Do
    shown = [await stored.apply(messages), await stored.apply(empty)]

    # Assert
    assert reads == []
    assert shown[0] is messages
    assert shown[1] is empty
