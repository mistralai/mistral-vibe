"""Run Sessions on the target runtime.

Operations not yet routed to the target runtime are refused rather than sent
to the local one. The store loads only to start, reopen, fork, delete, title,
archive or preview a Session, to list them once one is saved, to find the
folder of one it saved, or to read the model of one saved without its model
pin.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from functools import partial
import os
from pathlib import Path
import stat
from typing import TYPE_CHECKING, Any, Literal, Never, cast

from mistralai_vibe_local_harness.session_protocol import (
    BlockedSessionStatus,
    IdleSessionStatus,
    JsonValue,
    PublicSession as HarnessPublicSession,
    RunningSessionStatus,
    SessionReadParams as HarnessSessionReadParams,
    TokenUsage as HarnessTokenUsage,
)
from mistralai_vibe_local_harness.vibe import (
    HarnessSessionListItem,
    HarnessSessionReadResult,
    HarnessTurnConflictError,
)
from mistralai_vibe_local_harness.vibe._projection import (
    preserve_resuming_projection,
    settle_stalled_projection,
)
from mistralai_vibe_local_harness.vibe._session_id import generate_session_id
from mistralai_vibe_local_harness.vibe._storage import SessionPin
from vibe.app_server._execution import raise_if_cancelled
from vibe.app_server._harness_errors import harness_call
from vibe.app_server._runtime_host_port import (
    TARGET_JOURNAL,
    LocalOnlyOperation,
    OpenedSession,
    OpenRequest,
    RuntimeType,
    sessions_dir,
    target_unsupported,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_data_store import read_session_metadata
from vibe.app_server._target_session_pins import read_target_pins
from vibe.app_server._time import now_ms
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.session.session_lease import held_session_ids
from vibe.core.session.session_loader import METADATA_FILENAME
from vibe.observability.logging import logger
from vibe.utils.io import FileSignature, file_signature

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.session_protocol import SessionSnapshot
    from vibe.app_server._http_pool import SharedHttpTransportPool
    from vibe.app_server._otel import ProcessOtel
    from vibe.app_server._runtime_host_port import ClosedContext
    from vibe.app_server._runtime_session_port import RuntimeSessionPort
    from vibe.app_server._session_api_commands import SessionApiCommands
    from vibe.app_server._target_runtime_session import TargetRuntimeSession
    from vibe.app_server._target_session_store import TargetSessionStore
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedRuntimeDerivation,
    )


class TargetRuntimeHost:
    """The target runtime's Sessions in one store."""

    def __init__(
        self,
        storage_root: str,
        *,
        http_pool: SharedHttpTransportPool | None = None,
        otel: ProcessOtel | None = None,
    ) -> None:
        self._storage_root = storage_root
        self._http_pool = http_pool
        self._otel = otel
        self._store: TargetSessionStore | None = None
        # Each Session's folders and starter, read again only once its ``meta.json``
        # changed.
        self._recorded: dict[str, tuple[FileSignature, _Recorded]] = {}
        self._pins: dict[
            Path, tuple[FileSignature, dict[SessionPin, str | None], str | None]
        ] = {}
        self._folders = _SessionFolders()

    @property
    def runtime_type(self) -> RuntimeType:
        return "target"

    def require(self, operation: LocalOnlyOperation) -> Never:
        target_unsupported(operation)

    async def start(self, request: OpenRequest) -> OpenedSession:
        """A new Session, created in the runtime on its first command.

        Its Agent is built from Vibe's settings then; until then nothing is saved.
        A configuration Core refuses is refused now, as a local Session's start
        refuses it.
        """
        from vibe.app_server._runtime import check_core_config

        await harness_call(
            asyncio.to_thread(check_core_config, request.derivation),
            model=request.derivation.runtime.config.active_model.alias,
        )
        session_id = request.session_id or generate_session_id()
        return await self._loaded().open(session_id, request, create=True)

    async def reopen(self, session_id: str, request: OpenRequest) -> OpenedSession:
        """Reopen ``session_id`` with the Agent it was saved with.

        Loads it and takes its lock now, so a broken or locked Session fails here.
        Without a folder recorded in ``meta.json`` (see ``session_cwd``), the
        tools would run in the caller's folder, so it is refused.
        """
        if await self.session_cwd(session_id) is None:
            raise SessionBackendError(
                ProtocolErrorCode.INTERNAL_ERROR,
                f"Session {session_id} cannot be opened: it has no recorded "
                "folder (its meta.json is missing, unreadable or has no "
                "working directory).",
                expected=True,
            )
        return await self._loaded().open(session_id, request, create=False)

    async def fork(
        self, source_id: str, request: OpenRequest, *, entry_id: str | None
    ) -> tuple[OpenedSession, UnifiedRuntimeDerivation]:
        opened = await harness_call(
            self._loaded().fork(source_id, request, entry_id=entry_id)
        )
        return opened, request.derivation

    async def close_session(self, session: RuntimeSessionPort) -> None:
        if self._store is not None:
            await self._store.close_session(session)

    async def rename(
        self, session_id: str, title: str, *, closed_context: ClosedContext
    ) -> None:
        del closed_context
        await self._loaded().write_title(
            session_id, title, closed=lambda: self._closed_folder(session_id)
        )

    async def write_title(self, session_id: str, title: str) -> None:
        await self._loaded().write_title(session_id, title)

    async def stamp_owner(
        self, session_id: str, owner: JsonValue, *, only_unstamped: bool = False
    ) -> bool:
        return await self._loaded().stamp_owner(
            session_id, owner, only_unstamped=only_unstamped
        )

    async def archive(
        self, session_id: str, archived: bool, *, closed_context: ClosedContext
    ) -> None:
        del closed_context
        await self._loaded().archive(
            session_id, archived, closed=lambda: self._closed_folder(session_id)
        )

    async def _closed_folder(self, session_id: str) -> tuple[str, None]:
        cwd = await self.session_cwd(session_id)
        if cwd is None:
            raise _not_found(session_id)
        return cwd, None

    async def read_closed(
        self,
        params: HarnessSessionReadParams,
        *,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
    ) -> HarnessSessionReadResult:
        """Read a closed Session through a short-lived runtime manager.

        The read loads nothing, so a Turn a stopped process left unfinished is
        read as saved. It needs nothing of the folder's setup, so a broken
        config there does not fail it.
        """
        session_id = params.session_id
        cwd = await self.session_cwd(session_id)
        if cwd is None:
            journal = sessions_dir(self._storage_root) / session_id / TARGET_JOURNAL
            try:
                has_journal = await asyncio.to_thread(_has_saved_journal, journal)
            except OSError as exc:
                raise SessionBackendError(
                    ProtocolErrorCode.CONFLICT,
                    f"Session '{session_id}' has an unreadable saved journal.",
                ) from exc
            if has_journal:
                cwd = await self._loaded().saved_workdir(session_id)
        if cwd is None:
            raise _not_found(session_id)
        snapshot = await self._loaded().read_preview(
            session_id, cwd, params.history_limit
        )
        state = snapshot.state
        active = isinstance(
            state.session.status, RunningSessionStatus | BlockedSessionStatus
        )
        if active or state.turn_queue.items:
            root_id = state.session.root_session_id or session_id
            storage_root = Path(self._storage_root)
            live_ids = (session_id,) if root_id == session_id else (session_id, root_id)
            if not await asyncio.to_thread(
                held_session_ids, storage_root, only=live_ids
            ):
                latest = state.latest_turn
                resuming = (
                    active
                    and latest is not None
                    and latest.status == "in_progress"
                    and await self._is_resuming_left_turn(
                        session_id,
                        root_id,
                        latest.id,
                        resuming_owner,
                        resuming_session_ids,
                    )
                )
                settled = (
                    preserve_resuming_projection(state)
                    if resuming
                    else settle_stalled_projection(state, observed_at=now_ms())
                )
                snapshot = snapshot.model_copy(update={"state": settled})
        return HarnessSessionReadResult(
            snapshot=snapshot,
            cwd=cwd,
            started_by_session_id=self._started_by(session_id),
        )

    async def _is_resuming_left_turn(
        self,
        session_id: str,
        root_id: str,
        turn_id: str,
        resuming_owner: JsonValue,
        resuming_session_ids: Collection[str] | None,
    ) -> bool:
        if resuming_session_ids is not None:
            if (
                session_id not in resuming_session_ids
                and root_id not in resuming_session_ids
            ):
                return False
        elif resuming_owner is None:
            return False
        from vibe.app_server._target_recovery import read_owner, recovery_exhausted

        sessions = sessions_dir(self._storage_root)
        if not await asyncio.to_thread(
            lambda: (
                (
                    resuming_session_ids is not None
                    or read_owner(sessions / root_id) == resuming_owner
                )
                and not recovery_exhausted(sessions / session_id / "target", turn_id)
            )
        ):
            return False
        store = self._loaded()
        left = await store.saved_left_turns(root_id)
        return not (left and await store.is_recovery_exhausted(left))

    def _started_by(self, session_id: str) -> str | None:
        """The Session whose attached start started it, from its ``meta.json``."""
        return self._saved_record(
            sessions_dir(self._storage_root), session_id
        ).started_by

    async def started_by_session_id(self, session_id: str) -> str | None:
        return await asyncio.to_thread(self._started_by, session_id)

    async def delete(
        self, session_id: str, *, owner: object | None = None
    ) -> list[str]:
        deleted = await self._loaded().delete(session_id, owner=owner)
        for deleted_id in deleted:
            self._recorded.pop(deleted_id, None)
            self._pins.pop(
                sessions_dir(self._storage_root) / deleted_id / "target" / "pins.json",
                None,
            )
        return deleted

    async def session_cwd(self, session_id: str) -> str | None:
        return await asyncio.to_thread(
            self._saved_cwd, sessions_dir(self._storage_root), session_id
        )

    async def list_sessions(
        self,
        *,
        interrupted: bool = False,
        unheld_owned: bool = False,
        owner: JsonValue = None,
        resuming_owner: JsonValue = None,
        resuming_session_ids: Collection[str] | None = None,
        session_ids: Collection[str] | None = None,
    ) -> list[HarnessSessionListItem]:
        sessions = sessions_dir(self._storage_root)
        if (
            loaded := await self._list_candidates(
                sessions,
                session_ids,
                interrupted=interrupted,
                unheld_owned=unheld_owned,
                owner=owner,
            )
        ) is None:
            return []
        store, catalog, candidates = loaded
        if interrupted:
            matched = await store.interrupted_catalog(candidates, owner)
            visible = [session for session, _ in matched]
            turns: dict[str, str | None] = {s.id: t for s, t in matched}
        elif unheld_owned:
            visible = await self._unheld_owned(store, sessions, candidates, owner)
            turns = {}
        else:
            from vibe.app_server._target_recovery import read_owner

            storage_root = Path(self._storage_root)
            open_turns = store.open_turns_snapshot()
            resuming_ids = (
                None
                if resuming_session_ids is None
                else frozenset(resuming_session_ids)
            )

            def select_visible() -> tuple[list[Any], list[tuple[str, bool]]]:
                selected: list[Any] = []
                probes: list[tuple[str, bool]] = []
                live_candidates: list[str] = []
                for s in candidates:
                    stamp = read_owner(sessions / s.id) if owner is not None else None
                    if owner is not None and stamp is not None and stamp != owner:
                        continue
                    selected.append(s)
                    if s.id in open_turns:
                        continue
                    if resuming_ids is not None and s.id in resuming_ids:
                        probes.append((s.id, True))
                    elif s.status == "running":
                        resuming_match = (
                            resuming_ids is None
                            and resuming_owner is not None
                            and (
                                stamp
                                if owner is not None
                                else read_owner(sessions / s.id)
                            )
                            == resuming_owner
                        )
                        if resuming_match:
                            probes.append((s.id, True))
                        else:
                            live_candidates.append(s.id)
                if live_candidates:
                    held = held_session_ids(storage_root, only=live_candidates)
                    probes.extend(
                        (sid, False) for sid in live_candidates if sid in held
                    )
                return selected, probes

            visible, probes = await asyncio.to_thread(select_visible)
            turns = dict(open_turns)
            for sid, gate_exhausted in probes:
                left = await store.saved_left_turns(sid)
                if left and (
                    not gate_exhausted
                    or not await store.is_recovery_exhausted(left)
                    or bool(
                        await asyncio.to_thread(
                            held_session_ids, storage_root, only=(sid,)
                        )
                    )
                ):
                    turns[sid] = left[0][1]

        if not visible and (interrupted or unheld_owned or session_ids is not None):
            return []

        def listed() -> list[HarnessSessionListItem]:
            if not interrupted and not unheld_owned and session_ids is None:
                paths = {sessions / s.id / "target" / "pins.json" for s in catalog}
                self._pins = {p: v for p, v in self._pins.copy().items() if p in paths}
            items: list[HarnessSessionListItem] = []
            for session in visible:
                saved = self._saved_record(sessions, session.id)
                # Pins have their own signature cache: a model pick can change
                # them without changing meta.json. Never load a Session here.
                pins = read_target_pins(sessions / session.id, cache=self._pins)
                items.append(
                    HarnessSessionListItem(
                        session=HarnessPublicSession(
                            id=session.id,
                            root_session_id=session.root_session_id,
                            title=session.title,
                            preview=session.preview,
                            status=IdleSessionStatus()
                            if (turn := turns.get(session.id)) is None
                            else RunningSessionStatus(active_turn_id=turn),
                            created_at=session.created_at,
                            updated_at=session.updated_at,
                            token_usage=saved.token_usage,
                            context_usage=saved.context_usage,
                        ),
                        cwd=saved.cwd,
                        origin_cwd=saved.origin,
                        started_by_session_id=saved.started_by,
                        active_model=pins[SessionPin.ACTIVE_MODEL] or saved.model_name,
                        reasoning_effort=pins[SessionPin.REASONING_EFFORT] or None,
                    )
                )
            return items

        return await asyncio.to_thread(listed)

    async def _list_candidates(
        self,
        sessions: Path,
        session_ids: Collection[str] | None,
        *,
        interrupted: bool,
        unheld_owned: bool,
        owner: JsonValue,
    ) -> tuple[TargetSessionStore, list[Any], list[Any]] | None:
        if (interrupted or unheld_owned) and owner is None:
            return None
        asked = None if session_ids is None else frozenset(session_ids)
        if asked is not None:
            if unheld_owned and self._store is not None:
                asked -= self._store.local_live_session_ids()
            if asked and not interrupted:
                ids = asked
                asked = await asyncio.to_thread(
                    lambda: frozenset(
                        sid
                        for sid in ids
                        if (sessions / sid / TARGET_JOURNAL).is_file()
                    )
                )
            if not asked:
                return None
        if (
            (asked is None or interrupted)
            and self._store is None
            and not await asyncio.to_thread(self._folders.any_saved, sessions)
        ):
            return None
        store = self._loaded()
        catalog = await store.catalog()
        candidates = catalog if asked is None else [s for s in catalog if s.id in asked]
        if asked is not None and not candidates:
            return None
        return store, catalog, candidates

    async def _unheld_owned(
        self,
        store: TargetSessionStore,
        sessions: Path,
        candidates: list[Any],
        owner: JsonValue,
    ) -> list[Any]:
        from vibe.app_server._target_recovery import read_owner

        live = store.local_live_session_ids()
        unopened = [s for s in candidates if s.id not in live]
        if not unopened:
            return []

        def select() -> list[Any]:
            owned = [s for s in unopened if read_owner(sessions / s.id) == owner]
            if not owned:
                return []
            held = held_session_ids(
                Path(self._storage_root), only=[s.id for s in owned]
            )
            return [s for s in owned if s.id not in held]

        return [
            s
            for s in await asyncio.to_thread(select)
            if s.id not in store.local_live_session_ids()
        ]

    def _saved_cwd(self, sessions: Path, session_id: str) -> str | None:
        return self._saved_record(sessions, session_id).cwd

    def _saved_record(self, sessions: Path, session_id: str) -> _Recorded:
        signature = file_signature(sessions / session_id / METADATA_FILENAME)
        cached = self._recorded.get(session_id)
        if cached is not None and signature is not None and cached[0] == signature:
            return cached[1]
        folders = _read_record(sessions / session_id)
        self._recorded[session_id] = (signature, folders)
        return folders

    async def reopen_cwd(self, session_id: str) -> str | None:
        """The folder the runtime saved for the Session, else ``meta.json``'s.

        A move writes the runtime's folder first and ``meta.json`` after it,
        best effort: the runtime's is the one its tools run in. ``None``, as
        ``session_cwd``, when ``meta.json`` names no folder.
        """
        recorded = await self.session_cwd(session_id)
        if recorded is None:
            return None
        journal = sessions_dir(self._storage_root) / session_id / TARGET_JOURNAL
        try:
            has_journal = await asyncio.to_thread(_has_saved_journal, journal)
        except OSError as exc:
            raise SessionBackendError(
                ProtocolErrorCode.CONFLICT,
                f"Session '{session_id}' has an unreadable saved journal.",
            ) from exc
        if not has_journal:
            return recorded
        return await self._loaded().saved_workdir(session_id) or recorded

    async def move_closed(
        self,
        session_id: str,
        workdir: Path,
        request: OpenRequest,
        *,
        selection: Mapping[SessionPin, str],
    ) -> SessionSnapshot:
        """Move ``session_id``, which no client has open, to ``workdir``; return it
        as the move left it.

        ``selection`` is the agent and approval policy pins of the new folder's
        context, saved once the move lands: its instructions are built for
        that agent, which a reopen reads back.

        It opens with ``request``, the new folder's context and settings, moves
        as an open Session does (``SessionApiCommands.move_to``), and closes as
        an adapter closes it. A Turn its last process left running refuses the
        move, as a Turn running in an open Session does, before the open: the
        open would carry that Turn on with no client following it.
        """
        if (turn := await self._loaded().saved_running_turn(session_id)) is not None:
            raise HarnessTurnConflictError(turn)
        opened = await self.reopen(session_id, request)
        commands = cast("SessionApiCommands", opened.commands)
        try:
            await commands.move_to(str(workdir), request.derivation.session_config)
            session = cast("TargetRuntimeSession", opened.session)
            await session.follow_provider(request.derivation.session_config)
            try:
                for pin, value in selection.items():
                    await session.persist_pin(pin, value)
            except Exception:
                logger.warning(
                    "Could not save the agent of moved target Session %s",
                    session_id,
                    exc_info=True,
                )
            read = await opened.session.read(
                HarnessSessionReadParams(
                    session_id=session_id, history_limit=request.history_limit
                )
            )
            return read.snapshot
        finally:
            # Logged, not raised: the move has landed by then, and a failed
            # close must not roll back the Vibe side of it.
            try:
                await commands.close()
            except Exception:
                logger.warning(
                    "Could not close target Session %s after its move",
                    session_id,
                    exc_info=True,
                )
            finally:
                try:
                    await self.close_session(opened.session)
                except Exception:
                    logger.warning(
                        "Could not unload target Session %s after its move",
                        session_id,
                        exc_info=True,
                    )

    async def session_pins(self, session_id: str) -> dict[SessionPin, str | None]:
        """The saved pins, the model one filled from what the target runs.

        A Session saved before it kept a model pin would otherwise reopen on
        the default, which the next model write sends to it. That pin names
        the model by its provider's name, not by a Vibe alias.
        """
        pins = await asyncio.to_thread(
            read_target_pins, sessions_dir(self._storage_root) / session_id
        )
        if pins[SessionPin.ACTIVE_MODEL] is None:
            pins[SessionPin.ACTIVE_MODEL] = await self._loaded().running_model(
                session_id
            )
        return pins

    async def check_summarizable(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: Any,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> Any:
        from vibe.app_server._target_summarize import check_summarizable

        async with self._loaded()._using_execution(session_id) as execution:
            return await check_summarizable(
                execution, entry_id, scope=scope, running_processes=running_processes
            )

    async def summarize(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: Any,
        summary: str,
        message: str,
        expected_last_entry_id: str | None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> None:
        from vibe.app_server._target_summarize import summarize

        async with self._loaded()._using_execution(session_id) as execution:
            await summarize(
                execution,
                entry_id,
                scope=scope,
                summary=summary,
                message=message,
                expected_last_entry_id=expected_last_entry_id,
                running_processes=running_processes,
            )

    def turn_limit(self, session_id: str) -> int | None:
        return None if self._store is None else self._store.turn_limit(session_id)

    def set_turn_limit(self, session_id: str, turn_limit: int | None) -> None:
        if self._store is not None:
            self._store.set_turn_limit(session_id, turn_limit)

    async def rewrite_session_plugins(self, session_id: str, requested: Any) -> Any:
        return await self._loaded().rewrite_session_plugins(session_id, requested)

    async def stop_background_processes(
        self, session_id: str, *, before_entry_id: str
    ) -> list[str]:
        return await self._loaded().stop_background_processes(
            session_id, before_entry_id=before_entry_id
        )

    async def close(self) -> None:
        if self._store is not None:
            await self._store.close()

    def _loaded(self) -> TargetSessionStore:
        if self._store is None:
            from vibe.app_server._target_session_store import TargetSessionStore

            self._store = TargetSessionStore(
                self,
                sessions_dir(self._storage_root),
                http_transport_pool=(
                    self._http_pool.target if self._http_pool is not None else None
                ),
                otel=self._otel,
            )
        return self._store


def _has_saved_journal(journal: Path) -> bool:
    """Return True when ``journal`` is a regular file, False when absent, and
    propagate permission or I/O errors (Python 3.14 ``Path.is_file`` suppresses
    them).
    """
    try:
        return stat.S_ISREG(journal.stat().st_mode)
    except FileNotFoundError:
        return False


async def read_interrupted_target(
    host: TargetRuntimeHost, session_id: str
) -> HarnessSessionReadResult | None:
    """Inspect the tree before read_closed settles a stranded projection."""
    if not await host._loaded()._has_interrupted_turn(session_id):
        return None
    return await host.read_closed(
        HarnessSessionReadParams(session_id=session_id, history_limit=0)
    )


def _not_found(session_id: str) -> SessionBackendError:
    return SessionBackendError(
        ProtocolErrorCode.NOT_FOUND, f"Session not found: {session_id}"
    )


@dataclass(frozen=True, slots=True)
class _Recorded:
    cwd: str | None
    origin: str | None
    """Where a moved Session started; a folder filter matches it, as it does a
    moved local Session. ``None`` while it has not moved."""
    started_by: str | None = None
    """The Session whose attached start started this one."""
    model_name: str | None = None
    token_usage: HarnessTokenUsage | None = None
    context_usage: HarnessTokenUsage | None = None


def _read_record(folder: Path) -> _Recorded:
    metadata = read_session_metadata(folder)
    if metadata is None:
        return _Recorded(None, None)
    cwd = metadata.environment.get("working_directory")
    origin = metadata.origin_directory
    model_name = (metadata.config or {}).get("model_name")
    usages: list[HarnessTokenUsage | None] = []
    for saved in (metadata.token_usage, metadata.context_usage):
        usages.append(
            HarnessTokenUsage(
                input_tokens=saved.input_tokens,
                output_tokens=saved.output_tokens,
                total_tokens=saved.total_tokens,
                cached_input_tokens=saved.cached_input_tokens,
            )
            if saved is not None
            else None
        )
    return _Recorded(
        cwd=cwd,
        origin=origin if origin != cwd else None,
        started_by=metadata.started_by_session_id,
        model_name=model_name if isinstance(model_name, str) and model_name else None,
        token_usage=usages[0],
        context_usage=usages[1],
    )


class _SessionFolders:
    """The Sessions folder's entries, listed again only once its mtime moves."""

    def __init__(self) -> None:
        self._listed: tuple[int, tuple[str, ...]] | None = None

    def any_saved(self, sessions: Path) -> bool:
        """Whether the target runtime saved a Session here, without loading it."""
        try:
            # Read before the listing: a change in between lists again next time.
            changed = sessions.stat().st_mtime_ns
            if self._listed is None or self._listed[0] != changed:
                with os.scandir(sessions) as entries:
                    names = tuple(entry.name for entry in entries)
                self._listed = (changed, names)
        except OSError:
            return False
        return any(
            (sessions / name / TARGET_JOURNAL).is_file() for name in self._listed[1]
        )


class TargetRuntimeHosts:
    def __init__(
        self,
        *,
        http_pool: SharedHttpTransportPool | None = None,
        otel: ProcessOtel | None = None,
    ) -> None:
        self._http_pool = http_pool
        self._otel = otel
        self._hosts: dict[Path, TargetRuntimeHost] = {}

    def for_storage_root(self, storage_root: str) -> TargetRuntimeHost:
        key = Path(storage_root).expanduser().resolve()
        host = self._hosts.get(key)
        if host is None:
            host = self._hosts[key] = TargetRuntimeHost(
                str(key), http_pool=self._http_pool, otel=self._otel
            )
        return host

    async def borrow_lease(
        self, storage_root: str, session_id: str
    ) -> Callable[[], Awaitable[None]] | None:
        """This process's lease of ``session_id``, a closed Session
        ``storage_root``'s store keeps loaded until its deferred unload, lent
        for a write to its files: the call that gives it back, or ``None`` when
        none is kept.
        """
        host = self._hosts.get(Path(storage_root).expanduser().resolve())
        store = None if host is None else host._store
        if store is None or not await store.borrow_lease(session_id):
            return None
        return partial(store.return_lease, session_id)

    async def close(self) -> None:
        hosts, self._hosts = self._hosts, {}
        errors: list[BaseException] = []
        for host in hosts.values():
            try:
                await host.close()
            except BaseException as exc:
                errors.append(exc)
        raise_if_cancelled(errors)
        if len(errors) == 1:
            raise errors[0]
        if errors:
            raise BaseExceptionGroup("Failed to close target runtime hosts", errors)


__all__ = ["TargetRuntimeHost", "TargetRuntimeHosts", "read_interrupted_target"]
