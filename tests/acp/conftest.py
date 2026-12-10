from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
import functools
import json
from pathlib import Path
from typing import Any, cast

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import SessionStarter, VibeAcpAgent
from vibe.observability.sentry import _close_sentry, init_sentry


@pytest.fixture(autouse=True)
def explicit_session_update_discriminator(monkeypatch: pytest.MonkeyPatch) -> None:
    # Older ACP SDKs give session updates no default discriminator.
    send = FakeClient.session_update

    async def session_update(
        self: FakeClient, session_id: str, update: Any, **kwargs: Any
    ) -> None:
        assert "session_update" in update.model_fields_set, type(update).__name__
        await send(self, session_id, update, **kwargs)

    monkeypatch.setattr(FakeClient, "session_update", session_update)


def _create_acp_agent(session_starter: SessionStarter | None = None) -> VibeAcpAgent:
    agent = (
        VibeAcpAgent(session_starter=session_starter)
        if session_starter
        else VibeAcpAgent()
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    return agent


@pytest.fixture
def temp_session_dir(tmp_path: Path) -> Path:
    session_dir = tmp_path / "sessions"
    session_dir.mkdir()
    return session_dir


@pytest.fixture
def create_test_session():
    """Create a test session with configurable messages and metadata.

    Supports both messages parameter (for load_session tests) and
    end_time parameter (for list_sessions tests).
    """

    def _create_session(
        session_dir: Path,
        session_id: str,
        cwd: str,
        messages: list[dict] | None = None,
        title: str | None = None,
        end_time: str | None = None,
        parent_session_id: str | None = None,
    ) -> Path:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        session_folder = session_dir / f"session_{timestamp}_{session_id[:8]}"
        session_folder.mkdir(exist_ok=True)

        if messages is None:
            messages = [{"role": "user", "content": "Hello"}]

        messages_file = session_folder / "messages.jsonl"
        with messages_file.open("w", encoding="utf-8") as f:
            for msg in messages:
                f.write(json.dumps(msg) + "\n")

        metadata = {
            "session_id": session_id,
            "start_time": "2024-01-01T12:00:00Z",
            "end_time": end_time or "2024-01-01T12:05:00Z",
            "git_commit": None,
            "git_branch": None,
            "username": "test-user",
            "environment": {"working_directory": cwd},
            "title": title,
        }
        if parent_session_id is not None:
            metadata["parent_session_id"] = parent_session_id

        metadata_file = session_folder / "meta.json"
        with metadata_file.open("w", encoding="utf-8") as f:
            json.dump(metadata, f)

        return session_folder

    return _create_session


@pytest.fixture
def sentry_events(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    events: list[dict[str, Any]] = []

    class _CapturingTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            if (event := envelope.get_event()) is not None:
                events.append(cast(dict[str, Any], event))

    monkeypatch.setattr(
        "vibe.observability.sentry._ACP_SENTRY_DSN", "http://key@127.0.0.1:9/1"
    )
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        functools.partial(sentry_sdk.init, transport=_CapturingTransport),
    )
    assert init_sentry(
        enabled=True,
        headless=True,
        tags={"client_name": "vibe_acp", "client_version": "1.0.0"},
    )
    yield events
    _close_sentry()
