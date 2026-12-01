"""The plugin that owns each plugin MCP tool call and plugin skill load.

A session names, on each call to a tool of a plugin's own MCP server and on
each load of a plugin's skill, the plugin it came from, so a client can show
which plugins a turn used. Owners come from what the session runs, never from
the names: a server name can carry a digest suffix, and a skill's prefix can be
a namespace. A connector a plugin declares shows as a connector: its calls name
no plugin.

A plugin MCP tool call carries the route the session's MCP runtime published
(``mcp_<server>.<tool>``), not the plugin catalogue's tool group: the catalogue
advertises no tool group to the runtime (see ``core_plugins``). So a tool's
owner is read off the MCP route snapshot, and a skill's off the plugin
catalogue the session runs.

Both are read only for a call this process saw made: one created after the
session opened here. The owner is then recorded with the call in the
session's ``tool-calls.jsonl`` (``plugin_name``, keyed by its
``tool_call_id``), and an earlier call reads it from there only: what the
session runs now says nothing sure about a call it made before (the plugin may
be off, removed, or its server name another plugin's since), so a call with no
record names no plugin.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
import sys
from typing import TYPE_CHECKING, Final

from vibe.app_server._mcp_apps import connector_effect_tool_name
from vibe.app_server._session_data_store import SessionDataStore
from vibe.app_server.models import (
    GenericEffectDetail,
    PublicEffectEntry,
    PublicHistoryEntry,
    PublicSessionState,
    SkillEffectDetail,
)
from vibe.observability.logging import logger

if TYPE_CHECKING:
    # The catalog imports this module at startup; the Harness loads later.
    from mistralai_vibe_local_harness.vibe import MCPRouteSnapshot
    from vibe.app_server._session_data_store import ToolCallRecord
    from vibe.core.plugins import ResolvedPluginSnapshot

PLUGIN_NAME_FIELD: Final = "plugin_name"
"""The ``tool-calls.jsonl`` field holding the plugin of a tool call."""

type RecordOwner = Callable[[str, str, str | None], Awaitable[None]]
"""Persist ``(session_id, tool_call_id, plugin_name)``; None clears it."""


def recorded_owners(
    records: Mapping[tuple[str, str], ToolCallRecord],
) -> dict[str, str]:
    """The plugin each tool call of ``records`` recorded, by call ID."""
    return {
        tool_call_id: plugin
        for (_session_id, tool_call_id), record in records.items()
        if isinstance(plugin := record.data.get(PLUGIN_NAME_FIELD), str)
    }


def effect_tool_call_id(entry: PublicEffectEntry) -> str:
    """The ``tool_call_id`` that keys ``entry``'s call in ``tool-calls.jsonl``.

    As ``tool_call_ids_of`` reads it, so a fork copies the record with the call.
    """
    return entry.tool_call_id or entry.id.removeprefix("effect-")


class SessionPluginOwners:
    """The owning plugin of each plugin tool call and skill load in one session.

    ``opened_at`` (ms) is when the session opened in this process: an entry
    created after it is a call this process saw made (a fork's copied
    entries carry the fork's time, which is not after), and takes its owner from
    the MCP routes or ``catalogue()``, the plugin catalogue the session runs;
    it is then recorded. An earlier entry takes only its recorded owner.

    An entry's plugin is kept once named, keyed by its ID and creation time:
    a completed entry is immutable for clients, so a later catalogue must not
    move it to another plugin, and an entry a rewind reissued under the same
    ID is a new call. No plugin is not kept: the records can still load.
    """

    def __init__(
        self,
        catalogue: Callable[[], ResolvedPluginSnapshot],
        *,
        opened_at: int,
        record: RecordOwner | None = None,
    ) -> None:
        self._catalogue = catalogue
        self._opened_at = opened_at
        self._record = record
        self._tools: dict[str, str] = {}
        self._skills: tuple[ResolvedPluginSnapshot | None, dict[str, str]] = (None, {})
        self._by_entry: dict[tuple[str, int], str] = {}
        self._recorded: dict[str, str] = {}
        self._pending: list[tuple[str, str, str | None]] = []
        self._writing: asyncio.Task[None] | None = None

    def restore(self, recorded: Mapping[str, str]) -> None:
        """Adopt the owners the session's earlier calls recorded, by call ID.

        One recorded by this process since it opened stays: it is newer.
        """
        self._recorded = {**recorded, **self._recorded}

    def update_mcp_routes(
        self, snapshot: MCPRouteSnapshot, plugin_of: Callable[[str], str | None]
    ) -> None:
        """Name the plugin of each routed tool of a plugin's own MCP server.

        ``plugin_of(server)`` is the plugin whose server the session runs
        under that name, or None for a server of the user's or project's
        config. A route the session stops running keeps its plugin for a call
        made just before; one it now runs to a server no plugin owns names
        none.
        """
        for group in snapshot.groups:
            for tool in group.tools:
                name = connector_effect_tool_name(
                    tool.group_name, tool.programmatic_name
                )
                plugin = plugin_of(tool.server_name)
                if plugin is None:
                    # The name now routes to a server no plugin owns.
                    self._tools.pop(name, None)
                else:
                    self._tools[name] = plugin

    def apply(self, history: Sequence[PublicHistoryEntry]) -> list[PublicHistoryEntry]:
        return [self._with_owner(entry) for entry in history]

    def _with_owner(self, entry: PublicHistoryEntry) -> PublicHistoryEntry:
        if not isinstance(entry, PublicEffectEntry):
            return entry
        detail = entry.detail
        if not isinstance(detail, GenericEffectDetail | SkillEffectDetail):
            return entry
        key = (entry.id, entry.created_at)
        owner = self._by_entry.get(key)
        if owner is None:
            owner = (
                self._live_owner(entry, detail)
                if entry.created_at > self._opened_at
                else self._recorded.get(effect_tool_call_id(entry))
            )
            if owner is None:
                return entry
            self._by_entry[key] = owner
        return entry.model_copy(
            update={"detail": detail.model_copy(update={"plugin_name": owner})}
        )

    def _live_owner(
        self, entry: PublicEffectEntry, detail: GenericEffectDetail | SkillEffectDetail
    ) -> str | None:
        """The owner of a call made now, recorded for a later reopen."""
        if isinstance(detail, GenericEffectDetail):
            owner = self._tools.get(detail.tool_name)
        elif detail.input is not None:
            owner = self._skill_owners().get(detail.input.name)
        else:
            owner = None
        call_id = effect_tool_call_id(entry)
        if owner is not None:
            self._recorded[call_id] = owner
            self._queue((entry.session_id, call_id, owner))
        elif self._recorded.pop(call_id, None) is not None:
            # A call an in-place rewind dropped left this ID's record: the new
            # call must not read it after a reopen.
            self._queue((entry.session_id, call_id, None))
        return owner

    def _skill_owners(self) -> dict[str, str]:
        catalogue = self._catalogue()
        seen, owners = self._skills
        if seen is not catalogue:
            owners = {skill.name: skill.plugin_name for skill in catalogue.skills}
            self._skills = (catalogue, owners)
        return owners

    def _queue(self, record: tuple[str, str, str | None]) -> None:
        if self._record is None:
            return
        self._pending.append(record)
        if self._writing is not None and not self._writing.done():
            return
        try:
            self._writing = asyncio.get_running_loop().create_task(
                self._write_pending(), name="vibe-plugin-owners-record"
            )
        except RuntimeError:
            # No loop to write from: ``flush`` writes it.
            self._writing = None

    async def _write_pending(self) -> None:
        record = self._record
        if record is None:
            return
        while self._pending:
            session_id, call_id, owner = self._pending.pop(0)
            try:
                await record(session_id, call_id, owner)
            except Exception:
                # The call still shows its plugin while the session is open;
                # only a later reopen would miss it.
                logger.warning(
                    "Could not record the plugin of tool call %s",
                    call_id,
                    exc_info=True,
                )

    async def flush(self) -> None:
        """Write every plugin still to record, as the session closes."""
        if self._writing is not None and not self._writing.done():
            await self._writing
        await self._write_pending()


def _no_catalogue() -> ResolvedPluginSnapshot:
    from vibe.core.plugins import ResolvedPluginSnapshot

    return ResolvedPluginSnapshot()


def _may_name_a_plugin(entry: PublicHistoryEntry) -> bool:
    return isinstance(entry, PublicEffectEntry) and isinstance(
        entry.detail, GenericEffectDetail | SkillEffectDetail
    )


class StoredPluginOwners:
    """The owners of a session read without opening it, from its records alone.

    It saw no call made, so every call takes only its recorded plugin, and
    nothing is written. The records are read once, and only for a window
    with a tool call or skill load: most windows of a long session have none.
    """

    def __init__(self, session_dir: Path, session_id: str) -> None:
        self._session_dir = session_dir
        self._session_id = session_id
        self._owners: SessionPluginOwners | None = None

    async def apply(self, state: PublicSessionState) -> PublicSessionState:
        history = state.history or []
        if not any(_may_name_a_plugin(entry) for entry in history):
            return state
        owners = self._owners
        if owners is None:
            records = await asyncio.to_thread(
                SessionDataStore(self._session_dir).read_tool_calls,
                session_id=self._session_id,
            )
            owners = SessionPluginOwners(_no_catalogue, opened_at=sys.maxsize)
            owners.restore(recorded_owners(records))
            self._owners = owners
        return state.model_copy(update={"history": owners.apply(history)})


__all__ = [
    "PLUGIN_NAME_FIELD",
    "SessionPluginOwners",
    "StoredPluginOwners",
    "effect_tool_call_id",
    "recorded_owners",
]
