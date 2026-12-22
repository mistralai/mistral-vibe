"""Advisory records for saved work a shared CLI may not have seen stop.

A record is never authority to run a turn. The store's lease and the saved
turns, not the age of a process or its build, decide what can be offered.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from vibe.app_server._run_dir import check_run_dir, prepare_run_dir
from vibe.app_server._session_backend_port import (
    SessionBackendCutSource,
    SessionBackendError,
)
from vibe.app_server.protocol import (
    CutSession,
    CutSessionsReadResponse,
    ProtocolErrorCode,
)
from vibe.core.session.session_lease import held_session_ids, is_session_id
from vibe.observability.logging import logger
from vibe.utils.io import FileStat, atomic_write_bytes, file_signature

if TYPE_CHECKING:
    from vibe.app_server._shared_exit_report import ExitReason
    from vibe.app_server.models import PublicSession
    from vibe.core.config import SessionLoggingConfig

_LIFETIME_MS = 7 * 24 * 60 * 60 * 1000


class _Record(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")
    kind: str = Field(min_length=1)
    cwd: str
    at: int = Field(ge=0)
    build: str


def _directory(store: Path, *, create: bool = False) -> Path:
    directory = store / "active" / "background-sessions"
    if not create and not directory.exists():
        raise FileNotFoundError
    if sys.platform == "win32":
        from vibe.app_server._shared_pipe import (
            check_owner_only_dir,
            prepare_owner_only_dir,
        )
        from vibe.app_server._win_security import current_user_sid

        (prepare_owner_only_dir if create else check_owner_only_dir)(
            directory, current_user_sid()
        )
    else:
        (prepare_run_dir if create else check_run_dir)(directory, euid=os.geteuid())
    return directory


def _update(
    store: Path,
    session_id: str,
    record: _Record | None,
    *,
    expected: FileStat | None = None,
) -> None:
    if not is_session_id(session_id):
        return
    try:
        path = _directory(store, create=record is not None) / f"{session_id}.json"
        if record is None:
            # A reader can finish checking a saved tree after another process
            # has recovered and parked the same session again.
            if expected is None or file_signature(path) == expected:
                path.unlink(missing_ok=True)
        else:
            atomic_write_bytes(path, record.model_dump_json().encode(), mode=0o600)
    except FileNotFoundError:
        if record is not None:
            logger.warning("Could not save a cut session record", exc_info=True)
    except Exception:
        logger.warning("Could not update a cut session record", exc_info=True)


def _records(store: Path) -> dict[str, tuple[_Record, FileStat]]:
    try:
        paths = list(_directory(store).glob("*.json"))
    except FileNotFoundError:
        return {}
    except Exception:
        logger.warning("Could not list cut session records", exc_info=True)
        return {}
    records: dict[str, tuple[_Record, FileStat]] = {}
    cutoff = time.time_ns() // 1_000_000 - _LIFETIME_MS
    for path in paths:
        try:
            if not is_session_id(path.stem) or path.is_symlink() or not path.is_file():
                continue
            if (signature := file_signature(path)) is None:
                continue
            record = _Record.model_validate_json(path.read_bytes())
        except (ValueError, OSError):
            continue
        if record.at <= cutoff:
            _update(store, path.stem, None, expected=signature)
        else:
            records[path.stem] = record, signature
    for held in held_session_ids(store, only=records) if records else ():
        del records[held]
    return records


def _still_available(
    store: Path, session_id: str, signature: FileStat, *, stale: bool
) -> bool:
    if held_session_ids(store, only=[session_id]):
        return False
    if stale:
        _update(store, session_id, None, expected=signature)
        return False
    path = store / "active" / "background-sessions" / f"{session_id}.json"
    return file_signature(path) == signature


@dataclass(slots=True)
class CutSessions:
    build: str
    drain: ExitReason | None = None

    async def keep(self, root: object) -> None:
        await self._write(root, "kept")

    async def stopping(self, root: object, *, parked: bool) -> None:
        if not isinstance(root, SessionBackendCutSource):
            return
        if self.drain == "stop":
            await self.remove(root)
        elif parked and self.drain == "signal":
            return
        elif root.has_tree_turn_work:
            # Parking follows the root's turn. Closing it can still cut a
            # child short, even when the root finished before disconnect.
            await self._write(root, "stopped")
        elif parked:
            await self.remove(root)

    async def _write(self, root: object, kind: Literal["kept", "stopped"]) -> None:
        if (
            not isinstance(root, SessionBackendCutSource)
            or (store := root.saved_store) is None
        ):
            return
        record = _Record(
            kind=kind,
            cwd=root.cwd or "",
            at=time.time_ns() // 1_000_000,
            build=self.build,
        )
        await asyncio.to_thread(_update, store, root.session_id, record)

    async def recovered(self, root: object, *, taken_back: bool = False) -> None:
        # Opening (and later releasing) work held for another owner does
        # neither: the runtime reports no turn work on that attachment.
        if isinstance(root, SessionBackendCutSource) and (
            taken_back or root.has_tree_turn_work or root.ended_left_turn
        ):
            await self.remove(root)

    async def remove(self, root: object) -> None:
        if (
            isinstance(root, SessionBackendCutSource)
            and (store := root.saved_store) is not None
        ):
            await self.deleted(store, root.session_id)

    async def deleted(self, store: Path, session_id: str) -> None:
        await asyncio.to_thread(_update, store, session_id, None)

    async def read(self, config: SessionLoggingConfig) -> CutSessionsReadResponse:
        if not config.enabled:
            return CutSessionsReadResponse()
        store = Path(config.save_dir)
        records = await asyncio.to_thread(_records, store)
        if not records:
            return CutSessionsReadResponse()
        from vibe.app_server._cut_session_reader import interrupted_sessions

        sessions: list[CutSession] = []
        async with interrupted_sessions(store) as read:
            for session_id, (record, signature) in records.items():
                session: PublicSession | None
                try:
                    session = await read(session_id)
                except SessionBackendError as exc:
                    if exc.code is not ProtocolErrorCode.NOT_FOUND:
                        continue
                    session = None
                except Exception:
                    logger.warning("Could not check a cut session", exc_info=True)
                    continue
                if (
                    not await asyncio.to_thread(
                        _still_available,
                        store,
                        session_id,
                        signature,
                        stale=session is None,
                    )
                    or session is None
                ):
                    continue
                sessions.append(
                    CutSession(
                        session_id=session_id,
                        title=session.title or session.preview or None,
                        cwd=session.cwd or record.cwd,
                        kind=record.kind,
                        at=record.at,
                    )
                )
        sessions.sort(key=lambda row: row.at, reverse=True)
        return CutSessionsReadResponse(sessions=sessions)
