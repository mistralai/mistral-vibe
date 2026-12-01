"""The context size a session shows after what keeps or clears its reading.

The Runtime keeps its last reading through a rewind and a model change, with or
without a change of model facts; only a compaction resets it. Both paths show
what the Runtime's own state holds.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import tomllib
from typing import Any

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import (
    BackendContractConnection,
    connect_backend_contract_host,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import PublicMessageEntry
from vibe.app_server.protocol import ClientCapabilities, SessionOptions
from vibe.app_server.session import AppServerSession
from vibe.core.types import SessionMetadata

pytestmark = pytest.mark.both_paths

# What one stubbed model call reports: 100 prompt and 50 completion tokens.
_MEASURED = 150


def _context_sizes(session: AppServerSession) -> tuple[int | None, int]:
    """The context size in the session's state and in its stats."""
    usage = session.state.session.context_usage
    return (
        None if usage is None else usage.input_tokens + usage.output_tokens,
        session.resources.runtime.stats.context_tokens,
    )


def _user_entry_id(session: AppServerSession, text: str) -> str:
    return next(
        entry.id
        for entry in session.history
        if isinstance(entry, PublicMessageEntry)
        and entry.role == "user"
        and entry.text == text
    )


async def _act(session: AppServerSession, prompt: str, client_message_id: str) -> None:
    _ = [
        event
        async for event in session.act(prompt, client_message_id=client_message_id)
    ]


async def _add_models(
    session: AppServerSession, config_dir: Path, *models: dict[str, Any]
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"].extend(models)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    await session.resources.config.reload(reload_runtime=True)


@pytest.mark.asyncio
async def test_a_model_change_that_changes_the_model_facts_keeps_the_context_size(
    config_dir: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A session that measured its context on one model call.
    *Do*: Switch to a model with another compaction threshold.
    *Assert*: The context size keeps the last reading, though it measured
        requests the new model facts no longer make.
    """
    # Prepare
    session = backend_contract_session
    await _add_models(
        session,
        config_dir,
        {
            "name": "small-window-model",
            "provider": "mistral",
            "alias": "small-window",
            "auto_compact_threshold": 1000,
        },
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )
    await _act(session, "hi", "user-1")
    assert _context_sizes(session) == (_MEASURED, _MEASURED)

    # Do
    await session.resources.config.update(
        {"active_model": "small-window"}, reload_runtime=True
    )

    # Assert
    assert _context_sizes(session) == (_MEASURED, _MEASURED)


@pytest.mark.asyncio
async def test_a_model_change_that_keeps_the_model_facts_keeps_the_context_size(
    config_dir: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_session: AppServerSession,
) -> None:
    """*Prepare*: A session on one of two models with the same settings, which
        measured its context on one model call.
    *Do*: Switch to the other model.
    *Assert*: The context size keeps the last reading.
    """
    # Prepare
    session = backend_contract_session
    await _add_models(
        session,
        config_dir,
        {"name": "twin-a", "provider": "mistral", "alias": "twin-a"},
        {"name": "twin-b", "provider": "mistral", "alias": "twin-b"},
    )
    await session.resources.config.update(
        {"active_model": "twin-a"}, reload_runtime=True
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )
    await _act(session, "hi", "user-1")
    assert _context_sizes(session) == (_MEASURED, _MEASURED)

    # Do
    await session.resources.config.update(
        {"active_model": "twin-b"}, reload_runtime=True
    )

    # Assert
    assert _context_sizes(session) == (_MEASURED, _MEASURED)


@pytest.mark.asyncio
async def test_an_in_place_rewind_keeps_the_context_size(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A session with two Turns, each measured by its model call.
    *Do*: Rewind in place onto the second Turn's message.
    *Assert*: The context size keeps the last reading, in the rewind's reply.
    """
    # Prepare
    session = backend_contract_persistent_session
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )
    await _act(session, "First", "user-1")
    await _act(session, "Second", "user-2")
    second = _user_entry_id(session, "Second")

    # Do
    result = await session.resources.sessions.rewind(
        second, restore_files=False, inplace=True
    )

    # Assert
    assert result.state.session.context_usage is not None
    assert result.state.session.context_usage.total_tokens == _MEASURED
    assert _context_sizes(session) == (_MEASURED, _MEASURED)


@pytest.mark.asyncio
async def test_a_change_of_model_facts_after_a_rewind_keeps_the_context_size(
    config_dir: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_session: AppServerSession,
) -> None:
    """*Prepare*: A session with two measured Turns, rewound in place onto the
        second Turn's message, which keeps the last reading.
    *Do*: Switch to a model with another compaction threshold.
    *Assert*: The context size keeps the last reading, as after any change of
        model facts.
    """
    # Prepare
    session = backend_contract_persistent_session
    await _add_models(
        session,
        config_dir,
        {
            "name": "small-window-model",
            "provider": "mistral",
            "alias": "small-window",
            "auto_compact_threshold": 1000,
        },
    )
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )
    await _act(session, "First", "user-1")
    await _act(session, "Second", "user-2")
    await session.resources.sessions.rewind(
        _user_entry_id(session, "Second"), restore_files=False, inplace=True
    )
    assert _context_sizes(session) == (_MEASURED, _MEASURED)

    # Do
    await session.resources.config.update(
        {"active_model": "small-window"}, reload_runtime=True
    )

    # Assert
    assert _context_sizes(session) == (_MEASURED, _MEASURED)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("last_action", "context_size"), [("rewind", _MEASURED), ("compaction", 0)]
)
async def test_a_resumed_session_shows_the_context_size_it_had_at_the_close(
    last_action: str,
    context_size: int,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session with two measured Turns, then rewound in place onto
        the second Turn's message, which keeps the last reading, or compacted,
        which resets it; then closed.
    *Do*: Resume it in a new app server.
    *Assert*: The context size is the one the session showed before the close.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )
    session = await backend_contract_persistent_connection.host.open_session()
    try:
        await _act(session, "First", "user-1")
        await _act(session, "Second", "user-2")
        if last_action == "rewind":
            await session.resources.sessions.rewind(
                _user_entry_id(session, "Second"), restore_files=False, inplace=True
            )
        else:
            await session.compact()
        assert _context_sizes(session) == (context_size, context_size)
        session_id = session.session_id
    finally:
        await session.close()

    # Do
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        resumed = await connection.host.resume_session(session_id)
        try:
            sizes = _context_sizes(resumed)
        finally:
            await resumed.close()
    finally:
        await connection.host.close()

    # Assert
    assert sizes == (context_size, context_size)


@pytest.mark.one_path
@pytest.mark.asyncio
async def test_a_resumed_session_resets_a_saved_size_older_than_a_compaction(
    config_dir: Path,
    tmp_path: Path,
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[[str], httpx.Response],
    backend_contract_persistent_connection: BackendContractConnection,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session with two measured Turns, then compacted and
        switched to a model with the same settings, which keeps the
        compaction's zero; then closed. Its ``meta.json`` is put back to the
        size and history position saved before the compaction, as a crash
        right after the compaction leaves it.
    *Do*: Resume it in a new app server.
    *Assert*: The position saved after the Turns is older than the one saved
        at the close, and the resumed session shows 0: the compaction after the
        saved position resets the saved size, and the model change keeps that 0.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        return_value=backend_contract_mistral_response("hello")
    )
    session = await backend_contract_persistent_connection.host.open_session()
    session_id = session.session_id
    meta = tmp_path / "sessions" / "unified" / session_id / "meta.json"
    try:
        await _add_models(
            session,
            config_dir,
            {"name": "twin-a", "provider": "mistral", "alias": "twin-a"},
            {"name": "twin-b", "provider": "mistral", "alias": "twin-b"},
        )
        await session.resources.config.update(
            {"active_model": "twin-a"}, reload_runtime=True
        )
        await _act(session, "First", "user-1")
        await _act(session, "Second", "user-2")
        before = SessionMetadata.model_validate_json(meta.read_text())
        await session.compact()
        await session.resources.config.update(
            {"active_model": "twin-b"}, reload_runtime=True
        )
        assert _context_sizes(session) == (0, 0)
    finally:
        await session.close()
    closed = SessionMetadata.model_validate_json(meta.read_text())
    meta.write_text(
        closed.model_copy(
            update={
                "context_tokens": before.context_tokens,
                "context_tokens_position": before.context_tokens_position,
            }
        ).model_dump_json()
    )

    # Do
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(),
        capabilities=ClientCapabilities(),
        process_services=process_services,
    )
    try:
        resumed = await connection.host.resume_session(session_id)
        try:
            sizes = _context_sizes(resumed)
        finally:
            await resumed.close()
    finally:
        await connection.host.close()

    # Assert
    assert before.context_tokens == _MEASURED
    assert before.context_tokens_position is not None
    assert closed.context_tokens == 0
    assert closed.context_tokens_position is not None
    assert closed.context_tokens_position > before.context_tokens_position
    assert sizes == (0, 0)
