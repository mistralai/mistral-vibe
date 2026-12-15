"""Lazily convert closed target-runtime Sessions to local Sessions on rollback."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final, cast
from weakref import WeakValueDictionary

from mistralai.vibe.harness.app_server.session.local_saved import (
    export_saved_conversation,
)
from pydantic import JsonValue

from mistralai_vibe_local_harness.vibe import ExternalCommittedHistory
from mistralai_vibe_local_harness.vibe._storage import (
    SessionLease,
    SessionPin,
    UnifiedSessionStore,
)
from vibe.app_server._runtime_host_port import TARGET_JOURNAL
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_data_store import SessionDataStore, read_session_metadata
from vibe.app_server._time import optional_time_ms
from vibe.app_server._unified_scheduled_loops import unified_session_dir
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.observability.logging import logger
from vibe.utils.session_environment import fallback_cwd

if TYPE_CHECKING:
    from mistralai.vibe.harness.core.protocol import ConversationSeed

    from vibe.app_server._runtime_host import LocalRuntimeHost
    from vibe.app_server._runtime_host_port import ClosedContext
    from vibe.app_server._target_runtime import TargetRuntimeHost

TARGET_IMPORT_HARNESS: Final = "vibe_target"
_CONTENT_PART_TYPES: Final = frozenset({
    "text",
    "image",
    "audio",
    "resource_link",
    "resource",
})
_LOCKS: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()


def conversation_seed_to_interop(seed: ConversationSeed) -> list[dict[str, JsonValue]]:
    """Adapt a target ConversationSeed into local interop history dicts."""
    messages: list[dict[str, JsonValue]] = []
    for item in seed.messages:
        raw = cast(
            dict[str, JsonValue],
            item.message.model_dump(mode="json", by_alias=True, exclude_none=True),
        )
        if raw.get("role") == "assistant":
            raw_parts = raw.pop("content", [])
            if not isinstance(raw_parts, list):
                raise ValueError(
                    "Exported conversation contains invalid assistant content"
                )
            raw["parts"] = [
                (
                    {"type": "content", "content": part}
                    if isinstance(part, dict)
                    and part.get("type") in _CONTENT_PART_TYPES
                    else part
                )
                for part in raw_parts
            ]
        messages.append(raw)
    return messages


def _copy_pins(
    storage_root: str, session_id: str, pins: dict[SessionPin, str | None]
) -> None:
    if not (updates := {p.value: v for p, v in pins.items() if v is not None}):
        return
    root = Path(storage_root)
    lease = SessionLease(root, session_id)
    lease.acquire()
    try:
        store = UnifiedSessionStore(root, session_id, lease=lease)
        store.update_session_metadata(
            store.load().runtime_state.session_metadata.model_copy(update=updates)
        )
    finally:
        lease.release()


async def convert_target_session_to_local(
    storage_root: str,
    source_session_id: str,
    *,
    local_host: LocalRuntimeHost,
    target_host: TargetRuntimeHost,
    closed_context: ClosedContext,
) -> str:
    async with _LOCKS.setdefault((storage_root, source_session_id), asyncio.Lock()):
        existing = await asyncio.to_thread(
            local_host.host._resolve_external_import_id,
            TARGET_IMPORT_HARNESS,
            source_session_id,
        )
        if existing is not None:
            return existing

        source_dir = unified_session_dir(storage_root, source_session_id)
        seed = await export_saved_conversation(
            source_dir / TARGET_JOURNAL, source_session_id
        )
        if seed is None:
            raise SessionBackendError(
                ProtocolErrorCode.NOT_FOUND, f"Session not found: {source_session_id}"
            )
        source_meta = await asyncio.to_thread(read_session_metadata, source_dir)
        cwd = (
            await target_host.session_cwd(source_session_id)
            or (
                source_meta.environment.get("working_directory")
                if source_meta is not None
                else None
            )
            or str(fallback_cwd())
        )
        source = ExternalCommittedHistory(
            harness=TARGET_IMPORT_HARNESS,
            session_id=source_session_id,
            cwd=cwd,
            history=conversation_seed_to_interop(seed),
            source_cwd=cwd,
            title=source_meta.title if source_meta is not None else None,
            created_at=(
                optional_time_ms(source_meta.start_time)
                if source_meta is not None
                else None
            ),
        )
        pins = await target_host.session_pins(source_session_id)

        new_id = await local_host.host.import_committed_history(source)
        await asyncio.to_thread(_copy_pins, storage_root, new_id, pins)
        source_store = SessionDataStore(source_dir)
        target_store = SessionDataStore(unified_session_dir(storage_root, new_id))

        async def _tool_call_ids() -> set[str]:
            return {
                cid
                for msg in source.history
                if isinstance(cid := msg.get("tool_call_id"), str)
            }

        await source_store.copy_tool_calls_to(
            target_store,
            source_session_id=source_session_id,
            target_session_id=new_id,
            tool_call_ids=_tool_call_ids,
        )

        if source_meta is not None:
            await target_store.write_metadata(
                source_meta.model_copy(
                    update={
                        "session_id": new_id,
                        "runtime": "local",
                        "archived_at": None,
                    }
                ),
                base=None,
            )
        try:
            await target_host.archive(
                source_session_id, True, closed_context=closed_context
            )
        except Exception:
            logger.warning(
                "Failed to archive converted target Session %s in target catalog",
                source_session_id,
                exc_info=True,
            )
        if source_meta is not None:
            await source_store.patch_metadata_fields({
                "archived_at": datetime.now(UTC).isoformat()
            })
        return new_id
