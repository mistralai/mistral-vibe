from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
import functools
from pathlib import Path
from typing import Any, cast

from acp.schema import Implementation
import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from tests.acp.test_authenticate import build_mistral_provider
from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.app_server.local import LocalHarnessOptions
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolError,
    ProtocolErrorCode,
)
from vibe.app_server.session import AppServerSession
from vibe.observability.sentry import _close_sentry, init_sentry
from vibe.setup.auth.onboarding_context import OnboardingContext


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


async def _onboarding_context() -> OnboardingContext:
    return OnboardingContext(provider=build_mistral_provider())


def _agent_failing_with(error: Exception) -> VibeAcpAgent:
    async def start_session(options: LocalHarnessOptions) -> AppServerSession:
        raise error

    agent = VibeAcpAgent(
        session_starter=start_session, onboarding_context_loader=_onboarding_context
    )
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    return agent


def _tags(events: list[dict[str, Any]], *keys: str) -> list[dict[str, str]]:
    return [{key: event["tags"].get(key) for key in keys} for event in events]


@pytest.mark.asyncio
async def test_crash_reports_name_the_editor_from_initialize(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        await agent.initialize(
            protocol_version=1,
            client_info=Implementation(name="zed", version="0.201.0"),
        )
        with pytest.raises(RuntimeError):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert _tags(sentry_events, "client_name", "client_version") == [
        {"client_name": "zed", "client_version": "0.201.0"}
    ]


@pytest.mark.asyncio
async def test_crash_reports_keep_vibe_acp_when_the_editor_sends_no_info(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        await agent.initialize(protocol_version=1)
        with pytest.raises(RuntimeError):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert _tags(sentry_events, "client_name", "client_version") == [
        {"client_name": "vibe_acp", "client_version": "1.0.0"}
    ]


def _new_session(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.new_session(cwd=cwd, mcp_servers=[])


def _load_session(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.load_session(cwd=cwd, session_id="missing", mcp_servers=[])


def _resume_session(agent: VibeAcpAgent, cwd: str) -> Awaitable[Any]:
    return agent.resume_session(session_id="missing", cwd=cwd, mcp_servers=[])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("request_handler", "acp_method"),
    [
        (_new_session, "session/new"),
        (_load_session, "session/load"),
        (_resume_session, "session/resume"),
    ],
)
async def test_an_unexpected_request_failure_is_reported_with_its_method(
    sentry_events: list[dict[str, Any]],
    tmp_path: Path,
    request_handler: Callable[[VibeAcpAgent, str], Awaitable[Any]],
    acp_method: str,
) -> None:
    agent = _agent_failing_with(RuntimeError("boom"))
    try:
        with pytest.raises(RuntimeError):
            await request_handler(agent, str(tmp_path))
    finally:
        await agent.close()

    assert _tags(sentry_events, "vibe_boundary", "acp_method", "fatal") == [
        {
            "vibe_boundary": "acp_request_handler",
            "acp_method": acp_method,
            "fatal": "false",
        }
    ]


@pytest.mark.asyncio
async def test_expected_acp_errors_are_not_reported(
    sentry_events: list[dict[str, Any]], tmp_path: Path
) -> None:
    agent = _agent_failing_with(
        AppServerResponseError(
            ProtocolError(code=ProtocolErrorCode.INVALID_PARAMS, message="bad cwd")
        )
    )
    try:
        with pytest.raises(Exception, match="bad cwd"):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
        with pytest.raises(Exception, match="missing"):
            await agent.set_session_mode(session_id="missing", mode_id="default")
    finally:
        await agent.close()

    assert sentry_events == []
