"""Unified Harness adapter tests for refused config mutations: a reload or a
write the configuration refuses fails loudly, with the reason, and the session
keeps the configuration it has.

Split from ``test_unified_harness_backend_adapter.py``, which keeps the adapter's
core behaviour and the helpers these tests share.
"""

from __future__ import annotations

from dataclasses import replace
import logging
from pathlib import Path
from typing import Any, cast

import pytest

from tests.app_server._runtime_hosts import LOCAL_RUNTIME
from tests.app_server.test_unified_harness_backend_adapter import (
    _RecordingSession,
    _stub_unified_context,
)
from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server._config_errors import CORE_COMPACTION_THRESHOLD
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server.protocol import (
    AppServerResponseError,
    ConfigReloadParams,
    ConfigWriteOpWire,
    ConfigWriteParams,
    ModelConfigWriteParams,
    ProtocolErrorCode,
)
from vibe.core.config import VibeConfigSchema


@pytest.mark.asyncio
async def test_unified_config_reload_reports_a_refused_config_as_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """*Prepare*: A session whose reload builds a config the running agent
    refuses.
    *Do*: Reload the config.
    *Assert*: Invalid params of kind configuration with the refusal; the
    session keeps its derivation, nothing is applied.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.protocol import ConfigReloadParams
    from vibe.core.config.builder import InvalidConfigError

    refusal = "The 'reviewer' agent runs tools.bash with max_timeout_seconds 1200"

    class RefusingOrchestrator(FakeConfigOrchestrator[VibeConfigSchema]):
        async def reload(self, **_kwargs: object) -> None:
            raise InvalidConfigError(refusal)

    orchestrator = RefusingOrchestrator(build_test_vibe_config())
    context, derivation = _stub_unified_context(tmp_path, orchestrator)
    session = _RecordingSession()
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        context,
        derivation,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )

    with pytest.raises(SessionBackendError) as caught:
        await adapter.reload_config(
            ConfigReloadParams(session_id=_RecordingSession.session_id)
        )

    assert caught.value.code == ProtocolErrorCode.INVALID_PARAMS
    assert str(caught.value) == f"Cannot load the Vibe config. {refusal}"
    assert caught.value.data == {"kind": "configuration"}
    assert session.applied == []


@pytest.mark.asyncio
async def test_a_config_write_the_running_agent_refuses_returns_the_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: A session whose config write builds a config the running
    agent refuses.
    *Do*: Write the config.
    *Assert*: A rejected response with the refusal as its reason, logged at
    warning; nothing is applied.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )
    from vibe.app_server.protocol import ConfigWriteOpWire, ConfigWriteParams
    from vibe.core.config.builder import InvalidConfigError

    refusal = "The 'reviewer' agent runs tools.bash with max_timeout_seconds 1200"

    class RefusingOrchestrator(FakeConfigOrchestrator[VibeConfigSchema]):
        async def apply_patch(self, *_args: object, **_kwargs: object) -> list:
            raise InvalidConfigError(refusal)

    orchestrator = RefusingOrchestrator(build_test_vibe_config())
    context, derivation = _stub_unified_context(tmp_path, orchestrator)
    session = _RecordingSession()
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        context,
        derivation,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )

    with caplog.at_level(logging.WARNING):
        result = await adapter.write_config(
            ConfigWriteParams(
                session_id=_RecordingSession.session_id,
                ops=[
                    ConfigWriteOpWire(
                        op="set", path="/tools/bash/max_timeout_seconds", value=1200
                    )
                ],
            )
        )

    assert result.response.rejected is True
    assert result.response.reason == refusal
    assert any(
        record.levelno == logging.WARNING and refusal in record.getMessage()
        for record in caplog.records
    )
    assert session.applied == []


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("reviewer clashes", "Invalid configuration edit: reviewer clashes"),
        (None, "Invalid configuration edit"),
    ],
)
def test_a_rejected_config_write_raises_with_its_reason(
    reason: str | None, message: str
) -> None:
    """*Prepare*: A rejected config write, with and without a reason.
    *Do*: Turn it into the Python client's error.
    *Assert*: Invalid params whose message carries the reason when there is one.
    """
    from vibe.app_server._runtime_resources import _raise_for_write
    from vibe.app_server.protocol import ConfigWriteResponse

    with pytest.raises(AppServerResponseError) as caught:
        _raise_for_write(
            ConfigWriteResponse.model_construct(rejected=True, reason=reason)
        )

    assert caught.value.error.code is ProtocolErrorCode.INVALID_PARAMS
    assert caught.value.error.message == message


@pytest.mark.asyncio
async def test_a_config_reload_of_a_config_toml_the_schema_refuses_is_a_configuration_error(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A live session, then a direct edit of `config.toml` that sets
    `tools.bash.default_timeout` without `max_timeout_seconds`.
    *Do*: Reload the config.
    *Assert*: Invalid params of kind configuration naming both settings, as for
    any other config the user must fix; the session keeps its configuration.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
    )
    from vibe.app_server.protocol import ConfigReloadParams, SessionOptions

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = HarnessProcess(services=process_services)
    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path))
    )
    session = _RecordingSession()
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        context,
        context.derive(UnifiedSessionSettings()),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    config_file = config_dir / "config.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8")
        + "\n[tools.bash]\ndefault_timeout = 600\n",
        encoding="utf-8",
    )

    try:
        with pytest.raises(SessionBackendError) as caught:
            await adapter.reload_config(
                ConfigReloadParams(session_id=_RecordingSession.session_id)
            )
    finally:
        await process.close()

    assert caught.value.code == ProtocolErrorCode.INVALID_PARAMS
    assert caught.value.data == {"kind": "configuration"}
    assert "tools.bash: default_timeout is set without max_timeout_seconds" in str(
        caught.value
    )
    assert session.applied == []


@pytest.mark.asyncio
@pytest.mark.parametrize("refused_by", ["preflight", "live check"])
@pytest.mark.parametrize("change", ["model pick", "config write", "reload"])
async def test_a_config_the_agent_cannot_run_is_a_configuration_error(
    tmp_path: Path, change: str, refused_by: str, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: A session whose preflight, or its live context check, refuses
    the candidate config for its compaction threshold.
    *Do*: Pick a model, write a setting, or reload the config.
    *Assert*: Invalid params of kind configuration naming the settings to
    change, logged at warning with the model; nothing is applied.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from mistralai_vibe_local_harness.vibe import HarnessConfigurationRejectedError
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    refusal = "token threshold cannot fit the generated system prompt"
    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    context, derivation = _stub_unified_context(tmp_path, orchestrator)

    async def preflight(_config: Any, _settings: Any, _candidate: Any = None) -> Any:
        if refused_by == "live check":
            return derivation
        raise _CoreRefusal(refusal, CORE_COMPACTION_THRESHOLD)

    class LiveCheckRefusingSession(_RecordingSession):
        async def check_config_fits(self, config: object) -> None:
            raise HarnessConfigurationRejectedError(refusal) from _CoreRefusal(
                refusal, CORE_COMPACTION_THRESHOLD
            )

    session = (
        LiveCheckRefusingSession()
        if refused_by == "live check"
        else _RecordingSession()
    )
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        replace(context, preflight=preflight),
        derivation,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    alias = orchestrator.config.get_active_model().alias

    with caplog.at_level(logging.WARNING), pytest.raises(SessionBackendError) as caught:
        if change == "reload":
            await adapter.reload_config(
                ConfigReloadParams(session_id=_RecordingSession.session_id)
            )
        elif change == "config write":
            await adapter.write_config(
                ConfigWriteParams(
                    session_id=_RecordingSession.session_id,
                    ops=[
                        ConfigWriteOpWire(op="set", path="/vim_keybindings", value=True)
                    ],
                )
            )
        else:
            await adapter.write_model_config(
                ModelConfigWriteParams(
                    session_id=_RecordingSession.session_id,
                    model_alias=alias,
                    session_only=True,
                )
            )

    assert caught.value.code == ProtocolErrorCode.INVALID_PARAMS
    assert caught.value.data == {"kind": "configuration"}
    assert "auto_compact_threshold or max_context_length" in str(caught.value)
    assert any(
        record.levelno == logging.WARNING and alias in record.getMessage()
        for record in caplog.records
    )
    assert session.applied == []


@pytest.mark.asyncio
async def test_a_core_refusal_of_a_setting_vibe_derives_stays_a_vibe_error(
    tmp_path: Path,
) -> None:
    """*Prepare*: A session whose preflight finds Core refuses a setting Vibe
    builds, not one the user sets.
    *Do*: Reload the config.
    *Assert*: Core's refusal escapes as it is, an internal error, not a
    configuration error that would point the user at their config.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
    )

    refused = _CoreRefusal("must be greater than 0", "settings.turn.max_iterations")

    async def preflight(_config: Any, _settings: Any, _candidate: Any = None) -> Any:
        raise refused

    orchestrator = FakeConfigOrchestrator(build_test_vibe_config())
    context, derivation = _stub_unified_context(tmp_path, orchestrator)
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        replace(context, preflight=preflight),
        derivation,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )

    with pytest.raises(_CoreRefusal) as caught:
        await adapter.reload_config(
            ConfigReloadParams(session_id=_RecordingSession.session_id)
        )

    assert caught.value is refused


class _CoreRefusal(ValueError):
    """Core's refusal as the local runtime raises it, ``field`` naming the setting."""

    def __init__(self, message: str, field: str) -> None:
        super().__init__(message)
        self.field = field
