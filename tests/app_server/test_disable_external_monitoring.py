"""Process-level ``--disable-external-monitoring`` flag on ``vibe-app-server``.

Desktop passes this flag when the org's ``externalMonitoringEnabled`` is off
or when running on Private Cloud / on-prem. It must stop GrowthBook
experiments, Vibe product analytics (session-level and shared-server exit
reports), crash reports, and OpenTelemetry spans even when user or Vibe
managed config enables telemetry/experiments, without mutating config.toml.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
import tomli_w

from tests.conftest import ConfigBuilder
from vibe.app_server import _otel, _shared_exit_report, _target_genai_spans, stdio
from vibe.app_server._config_introspect import (
    build_field_wires,
    collect_layer_values,
    effective_config_response,
    locking_layers,
)
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._shared_exit_report import (
    SessionLoad,
    SharedExitReport,
    SharedExitTelemetry,
)
from vibe.app_server.protocol import (
    TelemetrySettingReadResponse,
    TelemetrySettingUpdateResponse,
    TelemetrySettingView,
)
from vibe.core.config import VibeConfigSchema, build_default_orchestrator
from vibe.core.config._external_monitoring import (
    DISABLE_EXTERNAL_MONITORING_ENV_VAR,
    ExternalMonitoringPolicyLayer,
    external_monitoring_disabled_by_env,
    is_external_monitoring_disabled,
    set_external_monitoring_disabled,
)
from vibe.core.config._self_hosted import crash_reports_allowed, experiments_allowed
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.admin import admin_layer
from vibe.core.config.managed_config_cache import (
    managed_config_cache_key,
    store_cached_managed_config,
)
from vibe.core.config.otel import OtelConfig
from vibe.core.experiments.active import ExperimentSurface
from vibe.core.experiments.manager import ExperimentManager
from vibe.core.experiments.session import (
    initialize_experiments,
    resolve_plan_attributes,
)
from vibe.core.telemetry.send import TelemetryClient


def test_stdio_parse_arguments_supports_disable_external_monitoring() -> None:
    assert stdio.parse_arguments([]).disable_external_monitoring is False
    assert (
        stdio.parse_arguments([
            "--disable-external-monitoring"
        ]).disable_external_monitoring
        is True
    )


@pytest.mark.parametrize(
    ("raw_value", "expected"),
    [
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("", False),
    ],
)
def test_external_monitoring_disabled_by_env(
    monkeypatch: pytest.MonkeyPatch, raw_value: str, expected: bool
) -> None:
    monkeypatch.setenv(DISABLE_EXTERNAL_MONITORING_ENV_VAR, raw_value)
    assert external_monitoring_disabled_by_env() is expected


def test_stdio_main_disables_external_monitoring_from_env_without_cli_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Custom launch commands omit CLI flags; the env var still engages host-policy."""
    monkeypatch.setenv(DISABLE_EXTERNAL_MONITORING_ENV_VAR, "1")
    monkeypatch.setattr(stdio.asyncio, "run", lambda coroutine: coroutine.close())
    monkeypatch.setattr(
        "vibe.core.config.harness_files.init_harness_files_manager", lambda *_: None
    )
    monkeypatch.setattr("vibe.observability.logging.init_file_logging", lambda _: None)
    monkeypatch.setattr(stdio, "_neutralize_stdout", lambda: None)
    monkeypatch.setattr("setproctitle.setproctitle", lambda _: None)
    monkeypatch.setattr("vibe.core.config.load_dotenv_values", lambda: None)
    monkeypatch.setattr(
        "vibe.core.utils.windows_asyncio.silence_proactor_transport_teardown_warnings",
        lambda: None,
    )

    stdio.main([])

    assert is_external_monitoring_disabled() is True


def test_blocks_experiments_and_crash_reports_even_when_config_enables_them(
    build_config: ConfigBuilder,
) -> None:
    config = build_config(enable_telemetry=True, experiments={"enable": True})
    assert experiments_allowed(config) is True
    assert crash_reports_allowed(config) is True

    set_external_monitoring_disabled(True)

    assert is_external_monitoring_disabled() is True
    assert experiments_allowed(config) is False
    assert crash_reports_allowed(config) is False


@pytest.mark.asyncio
async def test_telemetry_client_sends_nothing_when_disabled(
    build_config: ConfigBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = build_config(enable_telemetry=True)
    client = TelemetryClient(config_getter=lambda: config)

    def _unexpected_mistral() -> Any:
        raise AssertionError("telemetry should exit before resolving credentials")

    monkeypatch.setattr(client, "_mistral", _unexpected_mistral)
    set_external_monitoring_disabled(True)

    assert client._is_enabled() is False
    client.send_telemetry_event("vibe.test", {})
    assert client._pending_tasks == set()


@pytest.mark.asyncio
async def test_experiments_session_helpers_skip_network_when_disabled(
    build_config: ConfigBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = build_config(enable_telemetry=True, experiments={"enable": True})
    manager = ExperimentManager()

    async def _unexpected(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("experiments network helper should not be called")

    monkeypatch.setattr(
        "vibe.core.experiments.session._fetch_plan_attributes", _unexpected
    )
    monkeypatch.setattr(manager, "initialize", _unexpected)
    set_external_monitoring_disabled(True)

    assert await resolve_plan_attributes(
        config=config,
        launch_context=None,
        resolve_identity=None,
        resolve_whoami=None,
        harness=ExperimentSurface.UNIFIED,
    ) == (None, None)
    assert await initialize_experiments(
        config=config,
        manager=manager,
        launch_context=None,
        harness=ExperimentSurface.UNIFIED,
    ) == (False, None)


@pytest.mark.asyncio
async def test_shared_exit_telemetry_sends_nothing_when_disabled(
    process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    def _fail_send(
        _self: TelemetryClient, event_name: str, properties: dict[str, Any]
    ) -> None:
        calls.append((event_name, properties))

    monkeypatch.setattr(TelemetryClient, "send_telemetry_event", _fail_send)
    set_external_monitoring_disabled(True)

    assert await _shared_exit_report._telemetry_client(process_services) is None

    telemetry = SharedExitTelemetry(SessionLoad(), started_at=0.0)
    report = SharedExitReport(
        reason="idle",
        uptime_s=1,
        peak_clients=1,
        peak_sessions=1,
        peak_working_sessions=0,
        sessions_created=1,
        rss_mib_at_exit=100,
        footprint_mib_at_exit=150,
        loop_lag_p50_ms=0.0,
        loop_lag_p99_ms=0.0,
        loop_lag_max_ms=0.0,
        slow_callback_count=0,
        peak_rss_mib=None,
        loop_lag_sample_count=0,
        loop_lag_histogram_ms={},
    )
    await telemetry.send(report, process_services, allowed_at_start=True)
    assert calls == []


def test_target_genai_spans_and_process_otel_are_disabled(
    build_config: ConfigBuilder, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = build_config(
        enable_telemetry=True,
        enable_otel=True,
        otel_endpoint="https://otel.example.test",
    )
    assert _target_genai_spans._enabled(config) is True

    def _unexpected_observability(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("ProcessOtel should exit before creating observability")

    monkeypatch.setattr(_otel, "_create_observability", _unexpected_observability)
    set_external_monitoring_disabled(True)

    assert _target_genai_spans._enabled(config) is False
    owner = _otel.ProcessOtel()
    owner.configure(
        OtelConfig(enable_otel=True, otel_endpoint="https://otel.example.test")
    )
    assert owner.configured is True
    assert owner.enabled is False
    assert owner.facade is None


@pytest.mark.asyncio
async def test_host_policy_layer_locks_all_config_views_even_with_admin_enable(
    config_dir: Path, process_services: ProcessServices
) -> None:
    (config_dir / "config.toml").write_text(
        tomli_w.dumps({
            "enable_telemetry": True,
            "enable_otel": True,
            "experiments": {"enable": True},
        }),
        encoding="utf-8",
    )
    store_cached_managed_config(
        managed_config_cache_key(VibeConfigSchema()),
        "enable_telemetry = true\nenable_otel = true\n[experiments]\nenable = true\n",
    )

    set_external_monitoring_disabled(True)

    orchestrator = await build_default_orchestrator(
        harness_files=HarnessFilesManager(sources=("user",))
    )
    layer = admin_layer(orchestrator)
    assert layer is not None
    layer.load_managed_toml(
        "enable_telemetry = true\nenable_otel = true\n[experiments]\nenable = true\n"
    )
    await orchestrator.arebuild()

    assert orchestrator.config.enable_telemetry is False
    assert orchestrator.config.experiments.enable is False
    assert orchestrator.config.enable_otel is False

    layer_values = await collect_layer_values(orchestrator.layers, orchestrator.config)
    fields = {
        field.name: field
        for field in build_field_wires(
            orchestrator.config,
            layer_values,
            locking_layers=locking_layers(orchestrator),
        )
    }
    assert fields["enable_telemetry"].value is False
    assert fields["enable_telemetry"].origin == ExternalMonitoringPolicyLayer.NAME
    assert fields["enable_telemetry"].locked is True
    assert fields["enable_otel"].value is False
    assert fields["enable_otel"].locked is True

    effective = effective_config_response(
        orchestrator.config, bypass_tool_permissions=False
    ).config
    assert effective["enable_telemetry"] is False
    assert effective["enable_otel"] is False
    experiments = effective["experiments"]
    assert isinstance(experiments, dict)
    assert experiments["enable"] is False

    handler = HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        org_config=process_services.org_config,
        worktrees=process_services.worktrees,
        experiments=process_services.experiments,
        model_catalog=process_services.model_catalog,
        session_configs=process_services.session_configs,
    )

    read_result = await handler.dispatch("config/telemetry/read", {})
    setting = cast(TelemetrySettingReadResponse, read_result.response).setting
    assert setting == TelemetrySettingView(
        enabled=False, origin=ExternalMonitoringPolicyLayer.NAME, locked=True
    )

    update_result = await handler.dispatch("config/telemetry/update", {"enabled": True})
    update = cast(TelemetrySettingUpdateResponse, update_result.response)
    assert update.rejected is True
    assert update.reason == "Usage telemetry is enforced by your organization."
    assert update.setting == TelemetrySettingView(
        enabled=False, origin=ExternalMonitoringPolicyLayer.NAME, locked=True
    )

    # User's config.toml was not mutated.
    assert "enable_telemetry = true" in (config_dir / "config.toml").read_text(
        encoding="utf-8"
    )
