"""``read_session`` pages a long saved session back to its first message, and
reads that message whole from the ID its cut text carries, through the app
server's own store route, with no fake routing.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import json
from pathlib import Path
import tomllib
from typing import Any

import pytest
import respx
import tomli_w

from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import (
    HarnessProcess,
    HarnessServer,
    create_harness_server,
)
from vibe.app_server._session_peers import SessionPeerError
from vibe.app_server.client import AppServerClient
from vibe.app_server.host import AppServerHost
from vibe.app_server.protocol import (
    ClientCapabilities,
    ClientInfo,
    PeerSessionMessage,
    SessionOptions,
    SessionPeerReadParams,
)
from vibe.app_server.transport import memory_transport_pair
from vibe.utils.session_id import shorten_session_id

_TARGET = "11111111-2222-3333-4444-555555555555"
_COUNT = 450
# The first message, on the session's oldest page, too long to show whole: the
# cuts at 100, 200 and 400 end on a line break or a space.
_LONG_FIRST = "".join(f"line {index:03d}\n    " for index in range(36)).strip()


def _text(index: int) -> str:
    return _LONG_FIRST if index == 0 else f"message {index}"


def _save_session(save_dir: Path, *, count: int, message_ids: bool) -> None:
    """A saved session of ``count`` messages; without ``message_ids``, as an
    older Vibe saved it.
    """
    session_dir = save_dir / f"session_20260901_100000_{shorten_session_id(_TARGET)}"
    session_dir.mkdir(parents=True)
    messages: list[dict[str, Any]] = [
        {"role": "user" if index % 2 == 0 else "assistant", "content": _text(index)}
        | ({"message_id": f"message-{index}"} if message_ids else {})
        for index in range(count)
    ]
    meta = {
        "session_id": _TARGET,
        "start_time": "2026-09-01T10:00:00+00:00",
        "end_time": None,
        "git_commit": None,
        "git_branch": None,
        "username": "user",
        "environment": {"working_directory": str(save_dir)},
        "title": "Long session",
        "total_messages": count,
    }
    (session_dir / "meta.json").write_text(json.dumps(meta))
    (session_dir / "messages.jsonl").write_text(
        "".join(json.dumps(message) + "\n" for message in messages)
    )


@asynccontextmanager
async def _serving(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    *,
    count: int,
    message_ids: bool = True,
) -> AsyncIterator[HarnessServer]:
    """An app server with a session open, whose store holds the saved session."""
    save_dir = tmp_path / "sessions"
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["session_logging"] = {"enabled": True, "save_dir": str(save_dir)}
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    _save_session(save_dir, count=count, message_ids=message_ids)
    client_transport, server_transport = memory_transport_pair()
    harness = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    host = await AppServerHost.connect(
        AppServerClient(client_transport, run_peer=harness.serve),
        client_info=ClientInfo(name="read-session-pages", version="0"),
        capabilities=ClientCapabilities(session_peers=True),
        session_options=SessionOptions(),
        client_factory=harness.connect_client,
    )
    try:
        await host.open_session()
        yield harness
    finally:
        await host.close()


async def _read(harness: HarnessServer, **params: Any) -> list[PeerSessionMessage]:
    answer = await harness._server.read_peer_session(
        SessionPeerReadParams(
            target_session_id=_TARGET, limit=50, max_message_chars=100, **params
        )
    )
    return answer.messages


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_read_session_pages_a_saved_session_back_to_its_first_message(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    async with _serving(
        config_dir, tmp_path, process_services, count=_COUNT
    ) as harness:
        pages: list[list[PeerSessionMessage]] = []
        cursor: str | None = None
        while len(pages) < 20:
            answer = await harness._server.read_peer_session(
                SessionPeerReadParams(
                    target_session_id=_TARGET,
                    limit=50,
                    cursor=cursor,
                    max_message_chars=100,
                )
            )
            pages.append(answer.messages)
            cursor = answer.next_cursor
            if cursor is None:
                break
        read = [message for page in reversed(pages) for message in page]
        message = read[0]
        chunks = [message.text]
        while message.id is not None and message.next_offset is not None:
            [message] = await _read(
                harness, message_id=message.id, offset=message.next_offset
            )
            chunks.append(message.text)

    assert len(pages) == 9
    assert [message.text for message in read[1:]] == [
        _text(index) for index in range(1, _COUNT)
    ]
    assert len(chunks) == 5
    assert "".join(chunk.split("…")[0] for chunk in chunks) == _LONG_FIRST


@pytest.mark.both_paths
@pytest.mark.asyncio
async def test_a_cut_message_of_a_session_an_older_vibe_saved_says_it_cannot_be_read(
    config_dir: Path,
    tmp_path: Path,
    process_services: ProcessServices,
    backend_contract_mistral_api: respx.Route,
) -> None:
    async with _serving(
        config_dir, tmp_path, process_services, count=3, message_ids=False
    ) as harness:
        [message, *_] = await _read(harness)
        assert message.id is not None
        assert message.next_offset is not None

        with pytest.raises(SessionPeerError, match="the rest of it cannot be read"):
            await _read(harness, message_id=message.id, offset=message.next_offset)
