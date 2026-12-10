"""A config the agent refuses to run is a configuration error naming what to change."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionConfigRejectedError,
)
from tests.app_server._session_api_harness import api_host, use_answering_model
from vibe.app_server._config_errors import CORE_COMPACTION_THRESHOLD, core_refusal_error
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedHarnessBackendAdapter,
)
from vibe.app_server.events import TurnCompleted
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    ConfigReloadParams,
    PageRequest,
    ProtocolErrorCode,
    SessionHistoryClearParams,
    SessionOptions,
    SessionReadParams,
    SessionResumeParams,
    SessionStartParams,
    TurnStartParams,
)

_CONFIG = """
active_model = "bench"
include_project_context = false
[experiments]
enable = false
[telemetry]
enable = false
[[providers]]
name = "fake"
api_base = "http://127.0.0.1:1/v1"
api_key_env_var = "TEST_FAKE_API_KEY"
api_style = "openai"
[[models]]
name = "bench"
provider = "fake"
alias = "bench"
thinking = "off"
"""

# A window this small leaves a compaction threshold under what Vibe's own
# system prompt and tools take.
_TOO_SMALL = 16_000

_THRESHOLD_TOO_SMALL = (
    "The model's compaction threshold is too small to hold Vibe's system"
    " prompt, tools and compaction prompt. Use a model with a larger context"
    " window, raise the model's auto_compact_threshold or max_context_length"
    " in config.toml if the model allows it, raise the agent's"
    " auto_compact_threshold if it sets one, or turn off MCP servers,"
    " connectors or plugins you do not need."
)


@pytest.fixture
def write_window(config_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("TEST_FAKE_API_KEY", "test")
    use_answering_model(monkeypatch)

    def write(window: int) -> None:
        (config_dir / "config.toml").write_text(
            f"{_CONFIG}max_context_length = {window}\n", encoding="utf-8"
        )

    return write


def _options(tmp_path: Path) -> SessionOptions:
    return SessionOptions(cwd=str(tmp_path), auto_approve=True, trust_workspace=True)


async def _run_turn(backend: Any) -> None:
    subscription = await backend.subscribe(
        SessionReadParams(session_id=backend.session_id, history=PageRequest(limit=50))
    )
    events = cast(AsyncGenerator[Any], subscription.events)
    await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text="hi")]
        )
    )
    try:
        async with asyncio.timeout(15):
            async for event in events:
                if isinstance(event.event, TurnCompleted):
                    return
    finally:
        await events.aclose()


def _assert_threshold_too_small(
    error: SessionBackendError, caplog: pytest.LogCaptureFixture
) -> None:
    assert error.code is ProtocolErrorCode.INVALID_PARAMS
    assert error.data == {"kind": "configuration"}
    assert str(error) == _THRESHOLD_TOO_SMALL
    assert any(
        "too small for model bench" in record.getMessage() for record in caplog.records
    )


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_reloading_a_window_too_small_for_vibe_is_a_configuration_error(
    tmp_path: Path,
    write_window: Any,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A session that ran a turn on a roomy context window.
    *Do*: Shrink the window in config.toml below what Vibe's prompt and tools
    take, and reload the config.
    *Assert*: A configuration error naming the settings to change.
    """
    # Prepare
    caplog.set_level(logging.WARNING)
    write_window(40_000)
    host = await api_host(
        tmp_path,
        _options(tmp_path),
        process_services=process_services,
        sources=("user",),
    )
    try:
        started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
        backend = cast(Any, started.backend)
        await _run_turn(backend)
        write_window(_TOO_SMALL)

        # Do
        with pytest.raises(SessionBackendError) as refused:
            await backend.reload_config(
                ConfigReloadParams(session_id=backend.session_id)
            )
    finally:
        await host.shutdown()

    # Assert
    _assert_threshold_too_small(refused.value, caplog)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_resuming_on_a_window_too_small_for_vibe_is_a_configuration_error(
    tmp_path: Path,
    write_window: Any,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A saved session, then a config whose context window is
    below what Vibe's prompt and tools take.
    *Do*: Resume the session.
    *Assert*: A configuration error naming the settings to change.
    """
    # Prepare
    caplog.set_level(logging.WARNING)
    write_window(40_000)
    host = await api_host(
        tmp_path,
        _options(tmp_path),
        process_services=process_services,
        sources=("user",),
    )
    started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
    session_id = started.backend.session_id
    await _run_turn(started.backend)
    await host.shutdown()
    write_window(_TOO_SMALL)
    host = await api_host(
        tmp_path,
        _options(tmp_path),
        process_services=process_services,
        sources=("user",),
    )

    # Do
    try:
        with pytest.raises(SessionBackendError) as refused:
            await host.resume(
                SessionResumeParams(
                    session_id=session_id,
                    agent_config=_options(tmp_path),
                    history_limit=50,
                )
            )
    finally:
        await host.shutdown()

    # Assert
    _assert_threshold_too_small(refused.value, caplog)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_clearing_on_a_window_too_small_for_vibe_is_a_configuration_error(
    tmp_path: Path,
    write_window: Any,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A session that ran a turn, then a config whose context window
    is below what Vibe's prompt and tools take.
    *Do*: Clear the history (`/clear`).
    *Assert*: A configuration error naming the settings to change.
    """
    # Prepare
    caplog.set_level(logging.WARNING)
    write_window(40_000)
    host = await api_host(
        tmp_path,
        _options(tmp_path),
        process_services=process_services,
        sources=("user",),
    )
    try:
        started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
        backend = cast(Any, started.backend)
        await _run_turn(backend)
        write_window(_TOO_SMALL)

        # Do
        with pytest.raises(SessionBackendError) as refused:
            await host.clear_history(
                backend, SessionHistoryClearParams(session_id=backend.session_id)
            )
    finally:
        await host.shutdown()

    # Assert
    _assert_threshold_too_small(refused.value, caplog)


# A direct tool of about 50k estimated tokens: over a 40k window's threshold, which
# Vibe's own prompt and tools fit under.
_OVERSIZED = ToolDefinition(
    namespace="sandbox",
    name="echo",
    description="Echo the input. " * 12_500,
    input_schema={"type": "object"},
    model_access="direct",
)


def _offer_oversized(monkeypatch: pytest.MonkeyPatch, *, now: bool) -> Any:
    """Add ``_OVERSIZED`` to the app server's tools, unless the session refused
    it; returns a switch that turns it on later when ``now`` is false.

    It stands for an agent socket's group with ``modelAccess: "direct"``: no
    fixture here binds an agent socket, and a client capability's tools are
    programmatic, which the threshold counts by namespace only.
    """
    offered = {"on": now}
    definitions = UnifiedHarnessBackendAdapter._app_server_tool_definitions

    def with_oversized(self: UnifiedHarnessBackendAdapter) -> list[ToolDefinition]:
        refused = _OVERSIZED.namespace in self._refused_client_tool_groups
        extra = [_OVERSIZED] if offered["on"] and not refused else []
        return [*definitions(self), *extra]

    monkeypatch.setattr(
        UnifiedHarnessBackendAdapter, "_app_server_tool_definitions", with_oversized
    )
    return offered


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_opening_with_a_tool_group_over_the_threshold_is_a_configuration_error(
    tmp_path: Path,
    write_window: Any,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A window that holds Vibe's own prompt and tools, and an
    optional tool group that takes more than the compaction threshold.
    *Do*: Start a session.
    *Assert*: A configuration error naming the settings to change: the session
    does not open without the group.
    """
    # Prepare
    caplog.set_level(logging.WARNING)
    write_window(40_000)
    _offer_oversized(monkeypatch, now=True)
    host = await api_host(
        tmp_path,
        _options(tmp_path),
        process_services=process_services,
        sources=("user",),
    )

    # Do
    try:
        with pytest.raises(SessionBackendError) as refused:
            await host.start(SessionStartParams(agent_config=_options(tmp_path)))
    finally:
        await host.shutdown()

    # Assert
    _assert_threshold_too_small(refused.value, caplog)


@pytest.mark.asyncio
@pytest.mark.timeout(60)
async def test_a_tool_group_over_the_threshold_after_a_turn_is_dropped(
    tmp_path: Path,
    write_window: Any,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A session that ran a turn, then an optional tool group that
    takes more than the compaction threshold.
    *Do*: Write the tools directly, then sync them as a plugin re-pin does.
    *Assert*: Core's refusal names the threshold, so it maps to the
    configuration error; the sync drops the group, since no request waits on it.
    """
    # Prepare
    write_window(40_000)
    offered = _offer_oversized(monkeypatch, now=False)
    host = await api_host(
        tmp_path,
        _options(tmp_path),
        process_services=process_services,
        sources=("user",),
    )
    try:
        started = await host.start(SessionStartParams(agent_config=_options(tmp_path)))
        backend = cast(Any, started.backend)
        await _run_turn(backend)
        offered["on"] = True

        # Do
        with pytest.raises(SessionConfigRejectedError) as refused:
            await backend._commands.write_tools(backend._app_server_tool_definitions())
        await backend._sync_app_server_tools()
    finally:
        await host.shutdown()

    # Assert
    assert core_refusal_error(refused.value) is not None
    assert "sandbox" in backend._refused_client_tool_groups
    written = backend._tool_bridge._written
    assert written is not None
    assert "sandbox" not in {tool.namespace for tool in written}


class _CoreRefusal(ValueError):
    """Core's refusal as the local runtime raises it, ``field`` naming the setting."""

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field


def test_a_wrapped_core_refusal_of_the_threshold_is_a_configuration_error() -> None:
    """*Prepare*: Core's threshold refusal wrapped twice, as the runtime reports
    it for declared tools.
    *Do*: Ask for the configuration error.
    *Assert*: The configuration error naming the settings to change.
    """
    # Prepare
    core = _CoreRefusal("token threshold cannot fit", CORE_COMPACTION_THRESHOLD)
    try:
        try:
            raise ValueError("declared tools refused") from core
        except ValueError as tools:
            raise RuntimeError(
                "This Runtime cannot offer the declared tools"
            ) from tools
    except RuntimeError as wrapped:
        refused = wrapped

    # Do
    error = core_refusal_error(refused)

    # Assert
    assert error is not None
    assert error.message == _THRESHOLD_TOO_SMALL
    assert error.data == {"kind": "configuration"}


@pytest.mark.parametrize(
    "field", ["settings.turn.max_iterations", "capabilities", "tool_groups"]
)
def test_a_core_refusal_of_another_setting_is_not_a_configuration_error(
    field: str,
) -> None:
    """*Prepare*: Core's refusal of a setting other than the compaction threshold.
    *Do*: Ask for the configuration error.
    *Assert*: There is none: the refusal stays a Vibe error.
    """
    # Prepare
    refused = _CoreRefusal("must be greater than 0", field)

    # Do
    error = core_refusal_error(refused)

    # Assert
    assert error is None
