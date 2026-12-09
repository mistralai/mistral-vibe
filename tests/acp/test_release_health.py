from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
import functools
from pathlib import Path
from typing import Any, cast

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from tests.acp.test_crash_reporting import _agent_failing_with
from vibe import __version__
from vibe.observability.sentry import _close_sentry, init_cli_sentry, init_sentry

_TAGS = {"client_name": "vibe_acp", "client_version": "1.0.0"}


@dataclass
class _SentryEnvelopes:
    events: list[dict[str, Any]] = field(default_factory=list)
    sessions: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def sentry_envelopes(monkeypatch: pytest.MonkeyPatch) -> Iterator[_SentryEnvelopes]:
    captured = _SentryEnvelopes()

    class _CapturingTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            if (event := envelope.get_event()) is not None:
                captured.events.append(cast(dict[str, Any], event))
            captured.sessions.extend(
                cast(dict[str, Any], item.payload.json)
                for item in envelope.items
                if item.type == "session"
            )

    dsn = "http://key@127.0.0.1:9/1"
    monkeypatch.setattr("vibe.observability.sentry._ACP_SENTRY_DSN", dsn)
    monkeypatch.setattr("vibe.observability.sentry._cli_dsn", dsn)
    monkeypatch.setattr(
        sentry_sdk,
        "init",
        functools.partial(sentry_sdk.init, transport=_CapturingTransport),
    )
    yield captured
    _close_sentry()


def _summary(session: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": session["status"],
        "errors": session.get("errors", 0),
        "release": session["attrs"]["release"],
    }


def test_acp_sends_one_exited_session_on_close(
    sentry_envelopes: _SentryEnvelopes,
) -> None:
    assert init_sentry(enabled=True, headless=True, tags=_TAGS)
    _close_sentry()

    assert [_summary(s) for s in sentry_envelopes.sessions] == [
        {"status": "exited", "errors": 0, "release": f"vibe@{__version__}"}
    ]
    assert sentry_envelopes.events == []


@pytest.mark.asyncio
async def test_acp_session_counts_a_failed_request(
    sentry_envelopes: _SentryEnvelopes, tmp_path: Path
) -> None:
    assert init_sentry(enabled=True, headless=True, tags=_TAGS)
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        with pytest.raises(RuntimeError):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()
    _close_sentry()

    assert len(sentry_envelopes.events) == 1
    assert [_summary(s) for s in sentry_envelopes.sessions] == [
        {"status": "exited", "errors": 1, "release": f"vibe@{__version__}"}
    ]


def test_cli_sends_no_session(sentry_envelopes: _SentryEnvelopes) -> None:
    assert init_cli_sentry(enabled=True, headless=True, tags=_TAGS)
    _close_sentry()

    assert sentry_envelopes.sessions == []
