from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
from pathlib import Path
import tomllib
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock

import pytest
import respx
import tomli_w

from tests.app_server._runtime_hosts import LOCAL_RUNTIME
from tests.skills.registry.conftest import (
    fetched_versions,
    pin_deploy,
    registry_serves_deploy,
    store_deploy,
)
from tests.stubs.experiment_responses import behavior_eval_response
from tests.stubs.process_services import (
    fake_process_services,
    locked_catalog as _locked_catalog,
    runnable_catalog as _runnable_catalog,
)
from vibe.app_server._listed_rows import ListedRows
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._session_lease_poll import SharedSessionLeases
from vibe.app_server.models import AccountPlanKind
from vibe.app_server.protocol import ClientInfo, SessionOptions
from vibe.core.experiments.client import RemoteEvalClient
from vibe.core.experiments.manager import ExperimentManager
from vibe.core.experiments.models import EvalResponse, ExperimentAttributes
from vibe.core.experiments.wait import experiments_fetch
from vibe.core.identity import IdentityResult
from vibe.core.paths import EXPERIMENT_EVAL_CACHE_FILE
from vibe.core.platform_auth._api_key import api_key_principal
import vibe.core.platform_auth._mistral as platform_mistral
from vibe.core.telemetry.types import LaunchContext
from vibe.setup.auth.whoami import WhoAmIResult, store_cached_whoami

if TYPE_CHECKING:
    # Typing only: the module pulls in the optional Harness extra, and these
    # tests skip rather than fail when it is absent.
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext

_BEHAVIOR = "Experiment behavior."


# ``defaultValue`` alone resolves for ``get_variant`` but is deliberately not a
# config override — only a forced rule or a confirmed track is.
def _behavior_response() -> EvalResponse:
    return behavior_eval_response(_BEHAVIOR)


class _StubEvalClient(RemoteEvalClient):
    def __init__(self, response: EvalResponse | None) -> None:
        self._response = response
        self.attributes: ExperimentAttributes | None = None
        self.closed = False

    async def evaluate(self, attributes: ExperimentAttributes) -> EvalResponse | None:
        self.attributes = attributes
        return self._response

    async def aclose(self) -> None:
        self.closed = True


class _RecordingSession:
    session_id = "session-1"
    started_by_session_id: str | None = None
    cwd: str | None = None
    widened_roots: tuple[Path, ...] = ()

    def __init__(self, *, active_turn_id: str | None = None) -> None:
        self.active_turn_id = active_turn_id
        self.applied: list[object] = []
        self.settings: list[object] = []
        self.capabilities: list[object] = []
        self.system_instructions: list[str | None] = []
        self.notices: list[str] = []
        self.shut_down = False

    def configure_turn_settlement(self, settle: object) -> None:
        """Held, not called: this double admits no turns."""
        self.settle_configuration = settle

    def configure_waiting_turn_steer(self, steered: object) -> None:
        """Unused: no queued input joins a waiting turn here."""

    def configure_model_wait_wake_source(self, source: object) -> None:
        """Unused: nothing outside the session ends a wait here."""

    def turn_admission_boundary(self) -> Any:
        """Free: this double admits no turns."""
        return contextlib.nullcontext()

    @property
    def turn_queue(self) -> Any:
        """Empty: this double admits no turns."""
        return SimpleNamespace(items=[], paused=False, editing=None)

    async def apply_config(
        self, configuration: Any, *, allow_reserved_turn: bool = False
    ) -> None:
        del allow_reserved_turn
        self.system_instructions.append(configuration.core.system_instructions)
        self.settings.append(configuration.core.settings)
        self.applied.append(configuration.local)
        self.capabilities.append(configuration.core.capabilities)

    async def check_config_fits(self, _configuration: Any) -> None:
        """No Runtime here: every configuration fits."""

    def publish_notice(self, message: str, **_kwargs: object) -> None:
        self.notices.append(message)

    async def shutdown(self) -> None:
        self.shut_down = True


class _RecordingServices:
    def __init__(self) -> None:
        self.finished: list[object] = []

    def client_info(self) -> ClientInfo:
        return ClientInfo(name="test-client", version="0")

    def task_finished(self, task: object) -> None:
        self.finished.append(task)


# The shared test config keeps telemetry and the A/B opt-in off so a leaked key
# can never reach GrowthBook; a test about experiments opts itself back in.
def _enable_experiments(
    config_dir: Path, *, enable: bool = True, system_prompt_id: str | None = None
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["enable_telemetry"] = True
    config["experiments"] = {"enable": enable}
    if system_prompt_id is not None:
        config["system_prompt_id"] = system_prompt_id
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _stub_identity_and_whoami(
    monkeypatch: pytest.MonkeyPatch,
    context: UnifiedSessionContext,
    *,
    api_key_scope: str | None = None,
    is_vibe_api_key: bool | None = None,
) -> None:
    monkeypatch.setattr(
        "vibe.core.identity_cache.fetch_identity",
        _async_return(IdentityResult(id="user-1", organization=None, workspace=None)),
    )
    whoami = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="INDIVIDUAL",
        customer_id="cust-1",
        prompt_switching_to_pro_plan=False,
        api_key_scope=api_key_scope,
        is_vibe_api_key=is_vibe_api_key,
    )
    context.whoami_cache.populate(
        base_url=context.config_orchestrator.config.console_base_url,
        principal=api_key_principal("mock"),
        result=whoami,
    )
    # What a live /whoami leaves for every cache of the process, the shared
    # eval's included.
    store_cached_whoami(api_key_principal("mock"), whoami)


def _async_return(value: object) -> Any:
    async def _call(*_args: object, **_kwargs: object) -> object:
        return value

    return _call


async def _build_adapter(
    tmp_path: Path,
    *,
    response: EvalResponse | None,
    session: _RecordingSession,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    api_key_scope: str | None = None,
    is_vibe_api_key: bool | None = None,
) -> tuple[Any, _StubEvalClient]:
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
        _built_from,
        _remote_values_of,
    )

    process = HarnessProcess(services=process_services)
    built = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path))
    )
    client = _StubEvalClient(response)
    # The process evaluates for every session: the next fetch asks this client.
    monkeypatch.setattr(
        process_services.experiments, "_client_factory", lambda _url: client
    )
    context = replace(built, experiment_manager=ExperimentManager())
    _stub_identity_and_whoami(
        monkeypatch,
        context,
        api_key_scope=api_key_scope,
        is_vibe_api_key=is_vibe_api_key,
    )
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        context,
        _built_from(
            context.derive(UnifiedSessionSettings()), _remote_values_of(context)
        ),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    return adapter, client


def _launch_context() -> LaunchContext:
    return LaunchContext(
        agent_entrypoint="cli",
        agent_version="0",
        client_name="test-client",
        client_version="0",
        terminal_emulator=None,
    )


def _model_aliases(adapter: Any) -> list[str]:
    return [model.alias for model in adapter._runtime.config.models]


def _behavior(adapter: Any) -> str:
    return adapter._context.config_orchestrator.config.system_prompt_behavior


@pytest.mark.asyncio
async def test_unified_experiment_variants_reach_the_live_session(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    session = _RecordingSession()
    adapter, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    assert _behavior(adapter) != _BEHAVIOR

    await adapter.initialize_experiments(_launch_context())

    assert _behavior(adapter) == _BEHAVIOR
    assert session.applied, "the derivation was never pushed into the live session"
    assert _BEHAVIOR in (session.system_instructions[-1] or "")


@pytest.mark.asyncio
async def test_unified_experiment_reports_its_surface_to_growthbook(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.core.experiments.active import ExperimentSurface

    _enable_experiments(config_dir)
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    await adapter.initialize_experiments(_launch_context())

    assert client.attributes is not None
    assert client.attributes.harness is ExperimentSurface.UNIFIED
    assert client.attributes.userId == "user-1"
    assert client.attributes.planName == "INDIVIDUAL"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("experiment_prompt", "user_prompt", "custom"),
    [("cli_ml4_2026-10_v2", None, False), (None, "cli_2026-08_v3", True)],
)
async def test_unified_custom_system_prompt_ignores_the_experiment_prompt(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    experiment_prompt: str | None,
    user_prompt: str | None,
    custom: bool,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.core.config.layers.growthbook import GrowthbookLayer

    _enable_experiments(config_dir, system_prompt_id=user_prompt)
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    if experiment_prompt is not None:
        # A session opens with the previous eval's cached variants applied.
        orchestrator = adapter._context.config_orchestrator
        layer = orchestrator.get_layer(GrowthbookLayer.NAME)
        assert isinstance(layer, GrowthbookLayer)
        layer.set_variants({"vibe_cli_system_prompt": experiment_prompt})
        await orchestrator.reload()
        assert orchestrator.config.system_prompt_id == experiment_prompt

    await adapter.initialize_experiments(_launch_context())

    assert client.attributes is not None
    assert client.attributes.custom_system_prompt is custom


@pytest.mark.asyncio
async def test_unified_variants_resolved_mid_turn_wait_for_the_next_turn(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    session = _RecordingSession(active_turn_id="turn-1")
    adapter, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    await adapter.initialize_experiments(_launch_context())
    mid_turn_pushes = len(session.applied)
    session.active_turn_id = None
    await adapter._settle_configuration()

    # The Core reads its settings at turn start, so a mid-turn push would swap
    # the configuration underneath the running turn.
    assert mid_turn_pushes == 0
    assert len(session.applied) == 1
    assert _BEHAVIOR in (session.system_instructions[-1] or "")


def _syncs(adapter: Any) -> set[asyncio.Task[None]]:
    """Its registry syncs, not the store cleanup a session runs with them off."""
    return {
        task
        for task in adapter._registry_sync._tasks
        if task.get_name() == "vibe-unified-registry-sync"
    }


@pytest.mark.asyncio
async def test_unified_an_eval_turning_registry_skills_on_starts_their_sync(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    respx_mock: respx.MockRouter,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _enable_experiments(config_dir)
    rollout = EvalResponse.model_validate({
        "features": {
            "vibe_cli_registry_skills": {
                "defaultValue": False,
                "rules": [{"force": True, "tracks": []}],
            }
        }
    })
    await store_deploy(1)
    await pin_deploy()
    deploy = registry_serves_deploy(respx_mock)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=rollout,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    adapter.start_registry_sync()
    opened_with = _syncs(adapter)

    await adapter.initialize_experiments(_launch_context())
    [rolled_out] = _syncs(adapter)
    await rolled_out

    assert opened_with == set()
    assert (
        adapter._context.config_orchestrator.config.experimental_enable_registry_skills
    )
    assert fetched_versions(deploy) == [None]


@pytest.mark.asyncio
async def test_unified_experiments_are_skipped_when_the_ab_opt_out_is_set(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir, enable=False)
    session = _RecordingSession()
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    await adapter.initialize_experiments(_launch_context())

    assert client.attributes is None
    assert session.applied == []


@pytest.mark.asyncio
async def test_unified_a_self_hosted_session_never_asks_growthbook(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"] = [
        {
            "name": "mistral",
            "api_base": "https://api.asml.example/v1",
            "api_key_env_var": "MISTRAL_API_KEY",
            "backend": "mistral",
        }
    ]
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")
    # Left by a session from before the deployment counted as self-hosted.
    EXPERIMENT_EVAL_CACHE_FILE.path.write_text("{}", encoding="utf-8")
    session = _RecordingSession()
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    await adapter.initialize_experiments(_launch_context())

    assert client.attributes is None
    assert session.applied == []
    assert not EXPERIMENT_EVAL_CACHE_FILE.path.exists()


@pytest.mark.asyncio
async def test_unified_failed_eval_leaves_the_session_as_it_opened(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    session = _RecordingSession()
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    opened_with = _model_aliases(adapter)

    await adapter.initialize_experiments(_launch_context())

    assert session.applied == []
    assert _model_aliases(adapter) == opened_with


@pytest.mark.asyncio
async def test_unified_experiment_initialization_never_raises(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    session = _RecordingSession()
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    async def _explode(_attributes: ExperimentAttributes) -> EvalResponse | None:
        raise RuntimeError("eval exploded")

    monkeypatch.setattr(client, "evaluate", _explode)

    await adapter.initialize_experiments(_launch_context())
    assert session.applied == []


@pytest.mark.asyncio
async def test_unified_the_eval_client_is_closed_once_the_eval_landed(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    session = _RecordingSession()
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())

    assert client.closed


@pytest.mark.asyncio
async def test_unified_resolved_variants_carry_to_the_next_session_through_the_cache(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._runtime import HarnessProcess

    # Unified persists nothing per session, so the global eval cache is the whole
    # of its continuity.
    _enable_experiments(config_dir)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())

    reopened = await HarnessProcess(
        services=process_services
    ).build_unified_session_context(SessionOptions(cwd=str(tmp_path)))

    assert reopened.config_orchestrator.config.system_prompt_behavior == _BEHAVIOR


@pytest.mark.asyncio
async def test_the_experiment_task_is_handed_to_the_server_as_a_done_callback(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )

    _enable_experiments(config_dir)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    services = _RecordingServices()
    host = UnifiedHarnessBackendHostAdapter(
        cast(Any, None),
        cast(Any, None),
        cast(Any, services),
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
    )

    host._start_experiments(adapter)
    started = adapter._experiments_task

    # ``task_finished`` is a *done* callback: calling it on a running task
    # raises InvalidStateError out of session open.
    assert services.finished == []
    assert started is not None
    await started
    assert services.finished == [started]
    assert started.exception() is None


@pytest.mark.asyncio
async def test_closing_a_session_drops_an_eval_still_in_flight(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    import asyncio

    _enable_experiments(config_dir)
    session = _RecordingSession()
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    hung = asyncio.Event()

    async def _never_answers(_attributes: ExperimentAttributes) -> EvalResponse | None:
        hung.set()
        await asyncio.Event().wait()
        return None

    monkeypatch.setattr(client, "evaluate", _never_answers)
    adapter._experiments = experiments_fetch(
        adapter.initialize_experiments(_launch_context()), holds_start=False
    )
    task = adapter._experiments_task
    await hung.wait()

    await adapter.shutdown()

    assert task.cancelled()
    assert session.shut_down


def _serve_catalog(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices, fetch: Any
) -> None:
    """Have the process's model catalog endpoint answer with *fetch*."""
    monkeypatch.setattr(process_services.model_catalog, "_fetch_catalog", fetch)


async def _open_catalog(adapter: Any) -> None:
    """What a session open does with the catalog: follow it, and load it."""
    adapter._start_model_catalog_fetch()
    if (background := adapter._model_catalog_fetch) is not None:
        await background.task


async def _adapter_fetching(
    tmp_path: Path,
    config_dir: Path,
    session: _RecordingSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    process_services: ProcessServices,
) -> tuple[Any, AsyncMock]:
    _write_user_config(config_dir)
    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(return_value=_runnable_catalog("fetched-model")),
    )
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    announced = AsyncMock()
    # Records the announcement and clears what is left to announce, as the
    # real one does.
    monkeypatch.setattr(adapter, "_notify_runtime_updated", announced)
    monkeypatch.setattr(adapter, "wait_announced", AsyncMock())
    return adapter, announced


@pytest.mark.asyncio
async def test_unified_fetched_catalog_reaches_the_live_model_list(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )

    await _open_catalog(adapter)

    assert "fetched-model" in _model_aliases(adapter)
    assert session.applied, "the derivation was never pushed into the live session"
    announced.assert_awaited_once()


@pytest.mark.asyncio
async def test_unified_catalog_fetched_mid_turn_waits_for_the_next_turn(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession(active_turn_id="turn-1")
    adapter, announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )

    await _open_catalog(adapter)
    mid_turn_aliases = _model_aliases(adapter)
    session.active_turn_id = None
    await adapter._settle_configuration()

    assert "fetched-model" not in mid_turn_aliases
    assert len(session.applied) == 1
    assert "fetched-model" in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_fetch_returning_the_same_catalog_announces_nothing(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog(adapter)

    await _open_catalog(adapter)

    assert len(session.applied) == 1
    announced.assert_awaited_once()


async def _hold_upgraded_catalog(
    adapter: Any, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Have the process hold a newer catalog, as a refresh after a plan upgrade
    leaves it, without the session loading it.
    """
    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(return_value=_runnable_catalog("unlocked-model")),
    )
    key = adapter._model_catalog_key
    assert key is not None
    await process_services.model_catalog.refresh(key)


@pytest.mark.asyncio
async def test_unified_config_read_loads_a_refreshed_catalog_into_an_idle_session(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog(adapter)
    adapter.mark_announced()
    await _hold_upgraded_catalog(adapter, monkeypatch, process_services)

    response = await adapter._dispatch_config_read("config/read", {})

    assert "unlocked-model" in [model.alias for model in response.config.models]
    assert len(session.applied) == 2
    assert announced.await_count == 2


def _catalog_locking(model_id: str) -> Any:
    """The fetched model, runnable, and *model_id*, which the plan locks."""
    return _runnable_catalog("fetched-model").model_copy(
        update={
            "models": [
                *_runnable_catalog("fetched-model").models,
                *_locked_catalog(model_id).models,
            ]
        }
    )


async def _open_catalog_locking(
    adapter: Any, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Open the session on a catalog that locks ``paid-model``."""
    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(return_value=_catalog_locking("paid-model")),
    )
    await _open_catalog(adapter)
    adapter.mark_announced()


@pytest.mark.asyncio
async def test_unified_picker_opening_loads_the_model_the_plan_now_includes(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Seconds after the last fetch, the user upgraded their plan: opening the
    # picker fetches at once and answers with the unlocked model.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog_locking(adapter, monkeypatch, process_services)
    fetch = AsyncMock(return_value=_runnable_catalog("fetched-model", "paid-model"))
    _serve_catalog(monkeypatch, process_services, fetch)

    response = await adapter._dispatch_config_read(
        "config/read", {"refreshModelCatalog": True}
    )

    fetch.assert_awaited_once()
    paid = next(m for m in response.config.models if m.alias == "paid-model")
    assert paid.requires is None
    assert len(session.applied) == 2
    assert announced.await_count == 2


@pytest.mark.asyncio
async def test_unified_plain_config_read_does_not_force_a_recent_catalog_fetch(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, _announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog_locking(adapter, monkeypatch, process_services)
    fetch = AsyncMock(return_value=_runnable_catalog("fetched-model", "paid-model"))
    _serve_catalog(monkeypatch, process_services, fetch)

    await adapter._dispatch_config_read("config/read", {})
    await asyncio.sleep(0.05)

    fetch.assert_not_awaited()
    assert len(session.applied) == 1


@pytest.mark.asyncio
async def test_unified_picker_opening_answers_with_the_held_catalog_when_the_fetch_fails(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog_locking(adapter, monkeypatch, process_services)
    _serve_catalog(monkeypatch, process_services, AsyncMock(return_value=None))

    response = await adapter._dispatch_config_read(
        "config/read", {"refreshModelCatalog": True}
    )

    paid = next(m for m in response.config.models if m.alias == "paid-model")
    assert paid.requires is not None
    assert len(session.applied) == 1
    announced.assert_awaited_once()


@pytest.mark.asyncio
async def test_unified_picker_opening_mid_turn_fetches_nothing(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, _announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog_locking(adapter, monkeypatch, process_services)
    fetch = AsyncMock(return_value=_runnable_catalog("fetched-model", "paid-model"))
    _serve_catalog(monkeypatch, process_services, fetch)
    session.active_turn_id = "turn-1"

    await adapter._dispatch_config_read("config/read", {"refreshModelCatalog": True})

    fetch.assert_not_awaited()
    assert len(session.applied) == 1


@pytest.mark.asyncio
async def test_unified_config_read_before_the_announce_keeps_the_running_catalog(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The session/start answer carries the runtime: a read before it must
    # not announce one the client has not seen the first of.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog(adapter)
    await _hold_upgraded_catalog(adapter, monkeypatch, process_services)

    response = await adapter._dispatch_config_read("config/read", {})

    assert "unlocked-model" not in [model.alias for model in response.config.models]
    assert len(session.applied) == 1
    announced.assert_awaited_once()


@pytest.mark.asyncio
async def test_unified_config_read_answers_when_loading_the_catalog_fails(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, _announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog(adapter)
    adapter.mark_announced()
    # Loaded by the read alone, not as it lands.
    for stop in adapter._remote_value_listeners:
        stop()
    await _hold_upgraded_catalog(adapter, monkeypatch, process_services)
    monkeypatch.setattr(
        adapter, "_load_model_catalog", AsyncMock(side_effect=RuntimeError("boom"))
    )

    response = await adapter._dispatch_config_read("config/read", {})

    assert "fetched-model" in [model.alias for model in response.config.models]
    assert len(session.applied) == 1


@pytest.mark.asyncio
async def test_unified_config_read_mid_turn_keeps_the_running_catalog(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, _announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog(adapter)
    adapter.mark_announced()
    # The catalog lands during the turn: the session leaves it for the boundary.
    session.active_turn_id = "turn-1"
    await _hold_upgraded_catalog(adapter, monkeypatch, process_services)
    fetch = AsyncMock(return_value=_runnable_catalog("another-model"))
    _serve_catalog(monkeypatch, process_services, fetch)
    lock = adapter._context.admin_config_lock

    # Under the catalog lock: a read that took it would never answer.
    async with lock:
        response = await asyncio.wait_for(
            adapter._dispatch_config_read("config/read", {}), timeout=5
        )
    await asyncio.sleep(0.05)

    assert "unlocked-model" not in [model.alias for model in response.config.models]
    assert len(session.applied) == 1
    fetch.assert_not_awaited()


@pytest.mark.asyncio
async def test_unified_catalog_loaded_after_a_turn_tells_subscribed_clients(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    session = _RecordingSession()
    adapter, _announced = await _adapter_fetching(
        tmp_path, config_dir, session, monkeypatch, process_services=process_services
    )
    await _open_catalog(adapter)
    adapter.mark_announced()
    # Lands during a turn: neither its arrival nor a read loads it.
    session.active_turn_id = "turn-1"
    await _hold_upgraded_catalog(adapter, monkeypatch, process_services)
    await adapter._dispatch_config_read("config/read", {})
    published: list[None] = []
    process_services.config_changes.subscribe(lambda: published.append(None))
    session.active_turn_id = None

    loaded = await adapter._load_model_catalog(reserved_turn=False, strict=False)

    assert loaded
    assert published == [None]


@pytest.mark.asyncio
async def test_unified_pin_on_a_catalog_alias_selects_the_fetched_model(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.core.model_catalog import parse_model_catalog_response

    _write_user_config(config_dir, active_model="fetched-old")
    catalog = parse_model_catalog_response({
        "models": [
            {
                "id": "fetched-model",
                "label": "Fetched",
                "aliases": ["fetched-old"],
                "capabilities": {"function_calling": True},
            }
        ]
    })
    _serve_catalog(monkeypatch, process_services, AsyncMock(return_value=catalog))
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(adapter, "_announce_runtime", AsyncMock())
    monkeypatch.setattr(adapter, "wait_announced", AsyncMock())

    await _open_catalog(adapter)

    resolved = adapter._context.config_orchestrator.config
    assert resolved.active_model == "fetched-model"
    assert resolved.get_active_model().alias == "fetched-model"


def _write_user_config(config_dir: Path, **fields: object) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update({"enable_model_catalog": True, **fields})
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
async def test_unified_readiness_waits_for_the_catalog_an_unpinned_session_needs(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _write_user_config(config_dir, active_model="")
    released = asyncio.Event()

    async def _slow_fetch(_config: object, _credentials: object = None) -> object:
        await released.wait()
        return _runnable_catalog("fetched-model")

    _serve_catalog(monkeypatch, process_services, _slow_fetch)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(adapter, "_announce_runtime", AsyncMock())
    monkeypatch.setattr(adapter, "wait_announced", AsyncMock())

    adapter._start_model_catalog_fetch()
    read = await adapter.dispatch_extension("session/ready/read", {})
    waiter = asyncio.create_task(adapter.dispatch_extension("session/ready/wait", {}))
    await asyncio.sleep(0)

    assert read.response.ready is False
    assert not waiter.done()
    released.set()
    result = await waiter
    assert result.response.ready is True
    assert "fetched-model" in _model_aliases(adapter)
    read_after = await adapter.dispatch_extension("session/ready/read", {})
    assert read_after.response.ready is True


@pytest.mark.asyncio
async def test_unified_readiness_skips_the_catalog_for_a_locally_defined_pin(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _write_user_config(config_dir)  # the test config pins a built-in model
    released = asyncio.Event()

    async def _slow_fetch(_config: object, _credentials: object = None) -> object:
        await released.wait()
        return None

    _serve_catalog(monkeypatch, process_services, _slow_fetch)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    adapter._start_model_catalog_fetch()
    read = await adapter.dispatch_extension("session/ready/read", {})

    assert read.response.ready is True
    released.set()
    background = adapter._model_catalog_fetch
    assert background is not None
    await background.task


def _replacement_adapter(source: Any) -> Any:
    """An adapter over *source*'s context, as ``/clear`` builds one."""
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
        _built_from,
        _remote_values_of,
    )

    context = source._context
    return UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        context,
        _built_from(
            context.derive(UnifiedSessionSettings()), _remote_values_of(context)
        ),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )


@pytest.mark.asyncio
async def test_unified_a_catalog_fetch_that_failed_is_waited_for_again_after_its_retry_delay(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._model_catalog_service import MODEL_CATALOG_POLICY

    _write_user_config(config_dir, active_model="")
    clock = [1_000_000.0]
    services = fake_process_services(clock=lambda: clock[0])
    answers: list[object] = [None, _runnable_catalog("fetched-model")]
    calls: list[object] = []

    async def _fetch(_config: object, _credentials: object = None) -> object:
        calls.append(None)
        return answers[min(len(calls), len(answers)) - 1]

    _serve_catalog(monkeypatch, services, _fetch)
    try:
        # The endpoint answers nothing the first time.
        first, _client = await _build_adapter(
            tmp_path,
            response=None,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=services,
        )
        first._start_model_catalog_fetch()
        assert (
            first._model_catalog_fetch is not None
            and first._model_catalog_fetch.holds_start
        )
        await first.dispatch_extension("session/ready/wait", {})

        # Within the retry delay: not asked again, and nothing to wait for.
        cleared = _replacement_adapter(first)
        cleared._start_model_catalog_fetch()
        await asyncio.wait_for(cleared._wait_for_first_turn_fetches(), timeout=2)
        assert len(calls) == 1

        # After it: a new session waits for the retry and gets its models.
        clock[0] += MODEL_CATALOG_POLICY.retry_after_s
        after, _client = await _build_adapter(
            tmp_path,
            response=None,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=services,
        )
        monkeypatch.setattr(after, "_announce_runtime", AsyncMock())
        monkeypatch.setattr(after, "wait_announced", AsyncMock())
        after._start_model_catalog_fetch()
        assert (
            after._model_catalog_fetch is not None
            and after._model_catalog_fetch.holds_start
        )
        await after._wait_for_first_turn_fetches()
        assert len(calls) == 2
        assert "fetched-model" in _model_aliases(after)
        for adapter in (first, cleared, after):
            background = adapter._model_catalog_fetch
            assert background is not None
            await background.task
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_unified_a_restored_pin_only_the_catalog_defines_runs_once_ready(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override

    _write_user_config(config_dir)  # pinned to a built-in model: no wait alone
    released = asyncio.Event()

    async def _slow_fetch(_config: object, _credentials: object = None) -> object:
        await released.wait()
        return _runnable_catalog("fetched-model")

    _serve_catalog(monkeypatch, process_services, _slow_fetch)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(adapter, "_announce_runtime", AsyncMock())
    monkeypatch.setattr(adapter, "wait_announced", AsyncMock())
    orchestrator = adapter._context.config_orchestrator
    # What a reopened session does with the model it was left on.
    assert not await set_session_active_model_override(
        orchestrator, "fetched-model", reason="restore"
    )

    adapter._start_model_catalog_fetch()
    read = await adapter.dispatch_extension("session/ready/read", {})
    waiter = asyncio.create_task(adapter.dispatch_extension("session/ready/wait", {}))
    await asyncio.sleep(0)

    assert read.response.ready is False
    assert not waiter.done()
    released.set()
    await waiter
    assert orchestrator.config.get_active_model().alias == "fetched-model"


@pytest.mark.asyncio
async def test_unified_a_session_joins_a_catalog_fetch_still_running_past_another_cap(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    import vibe.core.model_catalog.wait as wait_module

    _write_user_config(config_dir, active_model="")
    released = asyncio.Event()

    async def _stuck_fetch(_config: object, _credentials: object = None) -> None:
        await released.wait()

    _serve_catalog(monkeypatch, process_services, _stuck_fetch)
    monkeypatch.setattr(wait_module, "MODEL_CATALOG_WAIT_CAP_SECONDS", 0.05)
    first, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    first._start_model_catalog_fetch()

    result = await asyncio.wait_for(
        first.dispatch_extension("session/ready/wait", {}), timeout=2
    )

    assert result.response.ready is True
    second, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    second._start_model_catalog_fetch()
    cleared = _replacement_adapter(first)
    cleared._start_model_catalog_fetch()
    # Each joins the fetch still running, within its own cap.
    for joined in (second, cleared):
        background = joined._model_catalog_fetch
        assert background is not None
        assert background.holds_start
        assert background.waiting
    released.set()
    for adapter in (first, second, cleared):
        background = adapter._model_catalog_fetch
        assert background is not None
        await background.task


@pytest.mark.asyncio
async def test_unified_no_mistral_credential_means_no_wait(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _write_user_config(config_dir, active_model="")
    monkeypatch.setattr(
        platform_mistral, "mistral_credentials", lambda _config, _credentials=None: None
    )
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    adapter._start_model_catalog_fetch()

    assert (
        adapter._model_catalog_fetch is not None
        and not adapter._model_catalog_fetch.holds_start
    )
    read = await adapter.dispatch_extension("session/ready/read", {})
    assert read.response.ready is True
    background = adapter._model_catalog_fetch
    assert background is not None
    await background.task


def _unpin_with_experiments(config_dir: Path) -> None:
    _enable_experiments(config_dir)
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = ""
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _start_experiments(adapter: Any) -> None:
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )

    host = UnifiedHarnessBackendHostAdapter(
        cast(Any, None),
        cast(Any, None),
        cast(Any, _RecordingServices()),
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
    )
    host._start_experiments(adapter)


def _hold_eval(
    client: _StubEvalClient,
    monkeypatch: pytest.MonkeyPatch,
    *,
    started: asyncio.Event | None = None,
) -> asyncio.Event:
    released = asyncio.Event()
    answer = client.evaluate

    async def _held(attributes: ExperimentAttributes) -> EvalResponse | None:
        if started is not None:
            started.set()
        await released.wait()
        return await answer(attributes)

    monkeypatch.setattr(client, "evaluate", _held)
    return released


async def _assert_first_turn_waits_for_eval(
    adapter: Any, client: _StubEvalClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    eval_started = asyncio.Event()
    released = _hold_eval(client, monkeypatch, started=eval_started)
    _start_experiments(adapter)
    eval_task = adapter._experiments_task
    assert eval_task is not None

    waiter = asyncio.create_task(adapter._wait_for_first_turn_fetches())
    started = asyncio.create_task(eval_started.wait())
    try:
        await asyncio.wait(
            (started, eval_task, waiter), return_when=asyncio.FIRST_COMPLETED
        )
        if eval_task.done():
            assert eval_started.is_set(), (
                "Eval finished without reaching the fake client"
            )
        assert not waiter.done(), "First-turn wait ended before the eval was released"
        released.set()
        await waiter
        assert eval_task.done(), "First-turn wait ended before the eval finished"
        await eval_task
    finally:
        if not eval_task.done():
            eval_task.cancel()
        released.set()
        started.cancel()
        waiter.cancel()
        await asyncio.gather(started, waiter, eval_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_unified_an_uncached_eval_holds_an_unpinned_session_until_it_lands(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _unpin_with_experiments(config_dir)
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await _assert_first_turn_waits_for_eval(adapter, client, monkeypatch)
    assert _behavior(adapter) == _BEHAVIOR


@pytest.mark.asyncio
async def test_unified_a_pinned_session_does_not_wait_for_the_eval(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)  # the test config pins a built-in model
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    released = _hold_eval(client, monkeypatch)

    _start_experiments(adapter)

    await asyncio.wait_for(adapter._wait_for_first_turn_fetches(), timeout=2)
    released.set()
    task = adapter._experiments_task
    assert task is not None
    await task


@pytest.mark.asyncio
async def test_unified_a_reopened_session_with_a_pinned_model_does_not_wait(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override
    from vibe.core.config.vibe_schema import DEFAULT_ACTIVE_MODEL_CONFIG

    _unpin_with_experiments(config_dir)
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    released = _hold_eval(client, monkeypatch)
    # What a reopened session does with the model its first turn pinned.
    assert not await set_session_active_model_override(
        adapter._context.config_orchestrator,
        DEFAULT_ACTIVE_MODEL_CONFIG.alias,
        reason="restore",
    )

    _start_experiments(adapter)

    await asyncio.wait_for(adapter._wait_for_first_turn_fetches(), timeout=2)
    released.set()
    task = adapter._experiments_task
    assert task is not None
    await task


@pytest.mark.asyncio
async def test_unified_a_cached_eval_means_no_wait(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _unpin_with_experiments(config_dir)
    first, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    _start_experiments(first)
    assert first._experiments is not None and first._experiments.holds_start
    first_task = first._experiments_task
    assert first_task is not None
    await first_task

    second, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    _start_experiments(second)

    assert second._experiments is not None and not second._experiments.holds_start
    second_task = second._experiments_task
    assert second_task is not None
    await second_task


@pytest.mark.asyncio
async def test_unified_an_eval_that_failed_is_waited_for_again_after_its_retry_delay(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._experiments_service import EXPERIMENTS_POLICY

    _unpin_with_experiments(config_dir)
    clock = [1_000_000.0]
    services = fake_process_services(clock=lambda: clock[0])
    try:
        first, _client = await _build_adapter(
            tmp_path,
            response=None,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=services,
        )
        _start_experiments(first)
        assert first._experiments is not None and first._experiments.holds_start
        first_task = first._experiments_task
        assert first_task is not None
        await first_task

        # Within the retry delay: the eval is not asked again, and the first
        # turn finds it already over.
        within, client = await _build_adapter(
            tmp_path,
            response=_behavior_response(),
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=services,
        )
        _start_experiments(within)
        await asyncio.wait_for(within._wait_for_first_turn_fetches(), timeout=2)
        assert client.attributes is None
        assert within._context.config_orchestrator.config.system_prompt_behavior != (
            _BEHAVIOR
        )

        # After it: the next session waits for the retry and runs on it.
        clock[0] += EXPERIMENTS_POLICY.retry_after_s
        after, client = await _build_adapter(
            tmp_path,
            response=_behavior_response(),
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=services,
        )
        await _assert_first_turn_waits_for_eval(after, client, monkeypatch)
        assert _behavior(after) == _BEHAVIOR
        for adapter in (within, after):
            task = adapter._experiments_task
            assert task is not None
            await task
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_unified_a_session_joins_an_eval_still_running_past_another_cap(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    import vibe.core.experiments.wait as wait_module

    _unpin_with_experiments(config_dir)
    monkeypatch.setattr(wait_module, "EVAL_WAIT_CAP_SECONDS", 0.05)
    first, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    released = _hold_eval(client, monkeypatch)
    _start_experiments(first)
    ready = asyncio.create_task(first.dispatch_extension("session/ready/wait", {}))

    # Nothing waits on the first session's turns: the cap still counts.
    await asyncio.sleep(0.2)

    background = first._experiments
    assert background is not None
    assert background.holds_start
    assert not background.waiting
    # Readiness ends at the same cap; the eval goes on in the background.
    assert ready.done()
    assert ready.result().response.ready is True
    assert not background.task.done()
    second, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    _start_experiments(second)
    # It joins the eval still running, within its own cap.
    assert second._experiments is not None
    assert second._experiments.holds_start
    assert second._experiments.waiting
    first._cancel_experiments_task()
    await ready
    # The second session joined the eval the first one started: closing the
    # first leaves it running for the second.
    released.set()
    second_task = second._experiments_task
    assert second_task is not None
    await second_task
    assert _behavior(second) == _BEHAVIOR


async def _fresh_session_with_a_held_eval(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> tuple[Any, asyncio.Event]:
    """A fresh session reporting its start once its eval lands, as
    ``session/start`` opens one, with an eval that answers only when released.
    """
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )
    import vibe.core.experiments.wait as wait_module

    _enable_experiments(config_dir)
    monkeypatch.setattr(wait_module, "EVAL_WAIT_CAP_SECONDS", 0.05)
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    released = _hold_eval(client, monkeypatch)
    host = UnifiedHarnessBackendHostAdapter(
        cast(Any, None),
        cast(Any, None),
        cast(Any, _RecordingServices()),
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
    )
    host._start_experiments(adapter, after=adapter._emit_fresh_start_telemetry)
    return adapter, released


def _startup_events(telemetry_events: list[dict[str, Any]]) -> list[str]:
    return [
        event["event_name"]
        for event in telemetry_events
        if event["event_name"] in {"vibe.new_session", "vibe.ready"}
    ]


@pytest.mark.asyncio
async def test_unified_readiness_ends_at_the_eval_cap_and_startup_is_reported_once_it_lands(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """*Prepare*: A fresh session whose eval does not answer.
    *Do*: Wait for the session to be ready, read readiness, then let the eval
      land.
    *Assert*: Both report ready at the eval's cap; the startup telemetry fires
      once, when the eval lands.
    """
    # Prepare
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    adapter, released = await _fresh_session_with_a_held_eval(
        tmp_path, config_dir, monkeypatch, process_services
    )

    # Do
    result = await asyncio.wait_for(
        adapter.dispatch_extension("session/ready/wait", {}), timeout=1
    )
    reported_at_ready = _startup_events(telemetry_events)
    read = await adapter.dispatch_extension("session/ready/read", {})
    released.set()
    task = adapter._experiments_task
    assert task is not None
    await task

    # Assert
    assert result.response.ready is True
    assert read.response.ready is True
    assert reported_at_ready == []
    assert _startup_events(telemetry_events) == ["vibe.new_session", "vibe.ready"]


@pytest.mark.asyncio
async def test_unified_a_session_closed_past_the_eval_cap_never_reports_its_start(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    telemetry_events: list[dict[str, Any]],
) -> None:
    """*Prepare*: A fresh session ready at its eval's cap, the eval still
      running.
    *Do*: Close the session as the host shutdown does, without cancelling the
      eval, then let the eval land.
    *Assert*: Neither new_session nor ready is reported.
    """
    # Prepare
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    adapter, released = await _fresh_session_with_a_held_eval(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await asyncio.wait_for(
        adapter.dispatch_extension("session/ready/wait", {}), timeout=1
    )
    task = adapter._experiments_task
    assert task is not None

    # Do
    adapter._emit_session_closed_telemetry()
    released.set()
    await task

    # Assert
    assert _startup_events(telemetry_events) == []


@pytest.mark.asyncio
async def test_unified_an_eval_outlasting_a_pinned_session_cap_is_still_waited_for(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    import vibe.core.experiments.wait as wait_module

    _enable_experiments(config_dir)  # the test config pins a built-in model
    monkeypatch.setattr(wait_module, "EVAL_WAIT_CAP_SECONDS", 0.05)
    pinned, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    released = _hold_eval(client, monkeypatch)
    _start_experiments(pinned)

    await asyncio.sleep(0.2)

    _unpin_with_experiments(config_dir)
    unpinned, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    _start_experiments(unpinned)
    assert unpinned._experiments is not None and unpinned._experiments.holds_start
    pinned._cancel_experiments_task()
    released.set()
    task = unpinned._experiments_task
    assert task is not None
    await task


@pytest.mark.asyncio
async def test_unified_a_cache_written_after_the_session_was_built_still_waits(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _unpin_with_experiments(config_dir)
    second, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    first, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    # Another session's eval writes the cache before this one opens.
    await first.initialize_experiments(_launch_context())

    _start_experiments(second)

    assert second._experiments is not None and second._experiments.holds_start
    task = second._experiments_task
    assert task is not None
    await task


@pytest.mark.asyncio
async def test_unified_a_slow_lookup_without_an_eval_is_not_an_eval_failure(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    import vibe.core.experiments.wait as wait_module

    # The A/B opt-out still resolves identity for telemetry, but sends no eval.
    _enable_experiments(config_dir, enable=False)
    monkeypatch.setattr(wait_module, "EVAL_WAIT_CAP_SECONDS", 0.05)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    released = asyncio.Event()

    async def _slow_identity(*_args: object, **_kwargs: object) -> object:
        await released.wait()
        return IdentityResult(id="user-1", organization=None, workspace=None)

    monkeypatch.setattr("vibe.core.identity_cache.fetch_identity", _slow_identity)
    _start_experiments(adapter)

    await asyncio.sleep(0.2)

    assert adapter._experiments is not None and not adapter._experiments.holds_start
    released.set()
    task = adapter._experiments_task
    assert task is not None
    await task


def _recommended_catalog(model_id: str) -> Any:
    from vibe.core.model_catalog import parse_model_catalog_response

    return parse_model_catalog_response({
        "models": [
            {
                "id": model_id,
                "label": model_id,
                "recommended": True,
                "capabilities": {"function_calling": True},
            }
        ]
    })


@pytest.mark.asyncio
async def test_unified_the_catalog_is_not_fetched_again_after_the_eval(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _unpin_with_experiments(config_dir)
    _write_user_config(config_dir)
    fetch = AsyncMock(return_value=_recommended_catalog("catalog-model"))
    _serve_catalog(monkeypatch, process_services, fetch)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(adapter, "wait_announced", AsyncMock())

    _start_experiments(adapter)
    await adapter._wait_for_first_turn_fetches()
    await adapter._experiments_task
    if (background := adapter._model_catalog_fetch) is not None:
        await background.task

    fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_unified_an_eval_the_session_was_built_with_reloads_nothing(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    # A session opened after another one evaluated is built from the eval cache
    # that eval wrote. Reloading its config for the same variants would race an
    # agent switch sent with its first message, which rebuilds the same config
    # synchronously, and deadlock the app server.
    _enable_experiments(config_dir)
    first, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await first.initialize_experiments(_launch_context())
    second, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    reloads: list[None] = []
    orchestrator = second._context.config_orchestrator
    reload = orchestrator.reload

    async def counting_reload(*args: Any, **kwargs: Any) -> Any:
        reloads.append(None)
        return await reload(*args, **kwargs)

    monkeypatch.setattr(orchestrator, "reload", counting_reload)

    await second.initialize_experiments(_launch_context())

    assert reloads == []
    assert _behavior(second) == _BEHAVIOR


@pytest.mark.asyncio
async def test_unified_a_restarted_app_server_opens_sessions_without_waiting_on_growthbook(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    # An earlier app server evaluated this account and client. The next one
    # serves its sessions that eval from disk: readiness and the first turn of
    # an unpinned session never wait on GrowthBook, which here never answers.
    _unpin_with_experiments(config_dir)
    earlier, _client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    _start_experiments(earlier)
    assert earlier._experiments_task is not None
    await earlier._experiments_task
    restarted = fake_process_services()
    adapter, client = await _build_adapter(
        tmp_path,
        response=_behavior_response(),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=restarted,
    )
    _hold_eval(client, monkeypatch)

    _start_experiments(adapter)
    await asyncio.wait_for(adapter._wait_for_first_turn_fetches(), timeout=1)
    task = adapter._experiments_task
    assert task is not None
    # Readiness waits for this task: served from disk, it is done at once.
    await asyncio.wait_for(task, timeout=0.5)

    assert client.attributes is None
    assert _behavior(adapter) == _BEHAVIOR
    assert adapter._context.experiment_manager.attributes() is not None
    await restarted.close()


async def _catalog_adapter(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    session: _RecordingSession | None = None,
    **config: object,
) -> Any:
    _write_user_config(config_dir, **config)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=session or _RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(adapter, "_announce_runtime", AsyncMock())
    monkeypatch.setattr(adapter, "wait_announced", AsyncMock())
    return adapter


async def _refresh_held_catalog(process_services: ProcessServices) -> None:
    """What another session's background refresh leaves held."""
    from vibe.app_server._model_catalog_service import ModelCatalogKey
    from vibe.core.config import VibeConfigSchema

    key = await ModelCatalogKey.of(VibeConfigSchema(enable_model_catalog=True), None)
    assert key is not None
    await process_services.model_catalog.refresh(key)


@pytest.mark.asyncio
async def test_unified_sessions_after_the_first_share_its_catalog_fetch(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    released = asyncio.Event()

    async def held(_api_base: object, _credentials: object) -> Any:
        await released.wait()
        return _runnable_catalog("fetched-model")

    fetch = AsyncMock(side_effect=held)
    _serve_catalog(monkeypatch, process_services, fetch)
    sessions = [
        await _catalog_adapter(tmp_path, config_dir, monkeypatch, process_services)
        for _ in range(3)
    ]

    for adapter in sessions:
        adapter._start_model_catalog_fetch()
    await asyncio.sleep(0.05)
    released.set()
    for adapter in sessions:
        await adapter._model_catalog_fetch.task
    later = await _catalog_adapter(tmp_path, config_dir, monkeypatch, process_services)
    await _open_catalog(later)

    fetch.assert_awaited_once()
    for adapter in (*sessions, later):
        assert "fetched-model" in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_a_refreshed_catalog_reaches_a_running_session_at_its_boundary(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("first-model"),
                _runnable_catalog("first-model", "second-model"),
            ]
        ),
    )
    session = _RecordingSession()
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, session
    )
    await _open_catalog(adapter)
    assert "first-model" in _model_aliases(adapter)
    pushed = len(session.applied)

    session.active_turn_id = "turn-1"
    await _refresh_held_catalog(process_services)
    await adapter._load_remote_values()

    # The running turn keeps the config it started with.
    assert "second-model" not in _model_aliases(adapter)
    assert "second-model" not in adapter._context.config_orchestrator.config.models
    assert len(session.applied) == pushed

    session.active_turn_id = None
    await adapter._settle_configuration()

    assert "second-model" in _model_aliases(adapter)
    assert len(session.applied) == pushed + 1


@pytest.mark.asyncio
async def test_unified_a_catalog_installed_while_a_sibling_derives_reaches_it(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # A sibling session derives from the shared config, then a session
    # installs a new catalog there while the sibling pushes what it derived.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("first-model"),
                _runnable_catalog("first-model", "second-model"),
            ]
        ),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    sibling = _replacement_adapter(adapter)
    monkeypatch.setattr(sibling, "_announce_runtime", AsyncMock())
    pushing = asyncio.Event()
    release = asyncio.Event()
    push = sibling._commands.apply_config

    async def held_push(configuration: Any, **kwargs: Any) -> None:
        pushing.set()
        await release.wait()
        await push(configuration, **kwargs)

    monkeypatch.setattr(sibling._commands, "apply_config", held_push)
    applying = asyncio.create_task(sibling._deferred.apply())
    await pushing.wait()
    await _refresh_held_catalog(process_services)
    await adapter._load_remote_values()
    assert "second-model" in _model_aliases(adapter)
    release.set()
    await applying
    assert "second-model" not in _model_aliases(sibling)

    await sibling._load_remote_values()

    assert "second-model" in _model_aliases(sibling)


@pytest.mark.asyncio
async def test_unified_variants_installed_while_a_sibling_derives_reach_it(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # A sibling session derives from the shared config, then a session
    # installs new variants there while the sibling pushes what it derived.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _enable_experiments(config_dir)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    sibling = _replacement_adapter(adapter)
    monkeypatch.setattr(sibling, "_announce_runtime", AsyncMock())
    pushing = asyncio.Event()
    release = asyncio.Event()
    push = sibling._commands.apply_config

    async def held_push(configuration: Any, **kwargs: Any) -> None:
        pushing.set()
        await release.wait()
        await push(configuration, **kwargs)

    monkeypatch.setattr(sibling._commands, "apply_config", held_push)
    applying = asyncio.create_task(sibling._deferred.apply())
    await pushing.wait()
    adapter._context.experiment_manager.hydrate(_behavior_response())
    await adapter._load_remote_values()
    assert _BEHAVIOR in (adapter._session.system_instructions[-1] or "")
    release.set()
    await applying
    assert _BEHAVIOR not in (sibling._session.system_instructions[-1] or "")

    await sibling._load_remote_values()

    assert _BEHAVIOR in (sibling._session.system_instructions[-1] or "")


@pytest.mark.asyncio
async def test_unified_a_derivation_during_an_install_records_what_the_config_ran(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The GrowthBook layer holds the new variants from the start of the
    # install, the shared config only once its rebuild ends: a sibling deriving
    # in between records the variants that config was built from.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedSessionSettings,
        _derive_shared,
    )
    from vibe.core.config.orchestrator import ConfigOrchestrator

    _enable_experiments(config_dir)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    sibling = _replacement_adapter(adapter)
    shared = adapter._context.config_orchestrator
    before = sibling._remote_values_running.variants
    rebuilding = asyncio.Event()
    release = asyncio.Event()
    reload_layer = ConfigOrchestrator.reload_layer

    async def held(self: Any, name: str) -> None:
        if self is shared:
            rebuilding.set()
            await release.wait()
        await reload_layer(self, name)

    monkeypatch.setattr(ConfigOrchestrator, "reload_layer", held)
    adapter._context.experiment_manager.hydrate(_behavior_response())
    loading = asyncio.create_task(adapter._load_remote_values())
    await rebuilding.wait()

    derivation = await _derive_shared(sibling._context, UnifiedSessionSettings())
    release.set()
    await loading

    assert derivation.remote_values is not None
    assert derivation.remote_values.variants == before
    assert adapter._remote_values_running.variants != before


@pytest.mark.asyncio
async def test_unified_a_catalog_the_config_cannot_build_is_not_tried_by_a_sibling(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.core.config.layers.model_catalog import ModelCatalogLayer

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("first-model"),
                _runnable_catalog("first-model", "second-model"),
            ]
        ),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    sibling = _replacement_adapter(adapter)
    build_snapshot = ModelCatalogLayer._build_config_snapshot
    tried: list[object] = []

    async def failing(layer: ModelCatalogLayer) -> Any:
        catalog = layer.catalog
        if catalog is not None and any(
            entry.id == "second-model" for entry in catalog.models
        ):
            tried.append(catalog)
            raise ValueError("invalid catalog")
        return await build_snapshot(layer)

    monkeypatch.setattr(ModelCatalogLayer, "_build_config_snapshot", failing)
    await _refresh_held_catalog(process_services)

    await adapter._load_remote_values()
    await sibling._load_remote_values()

    assert len(tried) == 1
    assert adapter._context.refused_model_catalog.value is not None
    assert "second-model" not in _model_aliases(sibling)


@pytest.mark.asyncio
async def test_unified_a_catalog_refused_for_the_context_reaches_a_sibling_once_it_runs(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The config could not be built from the catalog; once fixed, a /reload in
    # one session runs it, and a sibling then loads it too.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.core.config.layers.model_catalog import ModelCatalogLayer

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("first-model"),
                _runnable_catalog("first-model", "second-model"),
            ]
        ),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    sibling = _replacement_adapter(adapter)
    build_snapshot = ModelCatalogLayer._build_config_snapshot

    async def failing(layer: ModelCatalogLayer) -> Any:
        catalog = layer.catalog
        if catalog is not None and any(
            entry.id == "second-model" for entry in catalog.models
        ):
            raise ValueError("invalid catalog")
        return await build_snapshot(layer)

    with monkeypatch.context() as broken:
        broken.setattr(ModelCatalogLayer, "_build_config_snapshot", failing)
        await _refresh_held_catalog(process_services)
        await adapter._load_remote_values()
        await sibling._load_remote_values()
    assert "second-model" not in _model_aliases(sibling)
    following = adapter._model_catalog_following()
    assert following is not None
    # What /reload does once the config is fixed.
    following[1].force()
    await adapter._load_remote_values()

    await sibling._load_remote_values()

    assert adapter._context.refused_model_catalog.value is None
    assert "second-model" in _model_aliases(adapter)
    assert "second-model" in _model_aliases(sibling)


@pytest.mark.asyncio
async def test_unified_a_reload_tries_a_refused_catalog_under_a_follower_it_did_not_force(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # /reload forces the catalog follower before its org config loads; an org
    # config that moves the catalog key leaves a new follower nobody forced.
    # The reload's strict load still tries a catalog refused for the context.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.core.config.layers.model_catalog import ModelCatalogLayer

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("first-model"),
                _runnable_catalog("first-model", "second-model"),
            ]
        ),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    build_snapshot = ModelCatalogLayer._build_config_snapshot

    async def failing(layer: ModelCatalogLayer) -> Any:
        catalog = layer.catalog
        if catalog is not None and any(
            entry.id == "second-model" for entry in catalog.models
        ):
            raise ValueError("invalid catalog")
        return await build_snapshot(layer)

    with monkeypatch.context() as broken:
        broken.setattr(ModelCatalogLayer, "_build_config_snapshot", failing)
        await _refresh_held_catalog(process_services)
        await adapter._load_remote_values()
    assert adapter._context.refused_model_catalog.value is not None
    # As after a key move: the next read builds a follower nobody forced.
    adapter._model_catalog = None

    await adapter._load_model_catalog(reserved_turn=False, strict=True)

    assert adapter._context.refused_model_catalog.value is None
    assert "second-model" in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_a_pin_keeps_recording_the_catalog_core_runs(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The pin re-derives from a shared config another session moved to a new
    # catalog, but hands Core nothing: the session still runs the first one.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import _catalog_layer_of
    from vibe.core.config.layers.model_catalog import set_catalog_and_reload

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(return_value=_runnable_catalog("first-model")),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    running = adapter._remote_values_running.catalog
    orchestrator = adapter._context.config_orchestrator
    layer = _catalog_layer_of(orchestrator)
    assert layer is not None
    await set_catalog_and_reload(
        orchestrator, layer, _runnable_catalog("first-model", "second-model")
    )
    monkeypatch.setattr(
        "vibe.app_server._unified_harness_backend_adapter._moved_only_active_model",
        lambda *_args: False,
    )
    # The pins themselves are written by the Session, which this one stubs.
    monkeypatch.setattr(adapter, "_pin_session_agent", AsyncMock())
    monkeypatch.setattr(adapter, "_persist_session_catalogue", AsyncMock())
    monkeypatch.setattr(
        adapter, "_persist_session_active_model", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        adapter, "_persist_session_reasoning_effort", AsyncMock(return_value=False)
    )

    assert await adapter._pin_session_model_choice()

    assert adapter._remote_values_running.catalog == running


@pytest.mark.asyncio
async def test_unified_a_catalog_whose_install_failed_is_recorded_as_running(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Core runs the new catalog, but the shared config could not take it.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("first-model"),
                _runnable_catalog("first-model", "second-model"),
            ]
        ),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    await _refresh_held_catalog(process_services)

    async def failing(*_args: Any) -> None:
        raise ValueError("install failed")

    monkeypatch.setattr(
        "vibe.app_server._unified_harness_backend_adapter.set_catalog_and_reload",
        failing,
    )

    await adapter._load_remote_values()

    running = adapter._remote_values_running.catalog
    assert running is not None
    assert any(entry.id == "second-model" for entry in running.models)
    assert "second-model" in _model_aliases(adapter)
    assert "second-model" not in adapter._context.config_orchestrator.config.models


@pytest.mark.asyncio
async def test_unified_a_refreshed_catalog_keeps_a_pinned_model(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The session runs a model the user picked from the catalog; a refresh
    # that retires it must not move the session off it.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("picked-model", "other-model"),
                _runnable_catalog("other-model"),
            ]
        ),
    )
    session = _RecordingSession()
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, session, active_model=""
    )
    await _open_catalog(adapter)
    orchestrator = adapter._context.config_orchestrator
    assert not await set_session_active_model_override(
        orchestrator, "picked-model", reason="pick"
    )
    pushed = len(session.applied)

    await _refresh_held_catalog(process_services)
    await adapter._settle_configuration()

    assert orchestrator.config.active_model == "picked-model"
    assert orchestrator.config.get_active_model().alias == "picked-model"
    assert len(session.applied) == pushed
    assert any("'picked-model' is no longer" in notice for notice in session.notices)
    # Refused once, not on every later boundary.
    assert not adapter._model_catalog.due


@pytest.mark.asyncio
async def test_unified_a_catalog_renaming_a_pinned_model_keeps_it_through_its_alias(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override
    from vibe.core.model_catalog import parse_model_catalog_response

    renamed = parse_model_catalog_response({
        "models": [
            {
                "id": "renamed-model",
                "label": "Renamed",
                "aliases": ["picked-model"],
                "capabilities": {"function_calling": True},
            }
        ]
    })
    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(side_effect=[_runnable_catalog("picked-model"), renamed]),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, active_model=""
    )
    await _open_catalog(adapter)
    orchestrator = adapter._context.config_orchestrator
    assert not await set_session_active_model_override(
        orchestrator, "picked-model", reason="pick"
    )

    await _refresh_held_catalog(process_services)
    await adapter._settle_configuration()

    assert orchestrator.config.get_active_model().alias == "renamed-model"
    assert "renamed-model" in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_a_catalog_load_waiting_out_a_move_follows_what_the_move_left(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # A worktree move holds the switch lock and drops what the session
    # followed; a load that waited for it must not commit the old catalog.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._model_catalog_service import ModelCatalogKey

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(return_value=_runnable_catalog("old-account-model")),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _refresh_held_catalog(process_services)

    async with adapter._agent_switching:
        load = asyncio.create_task(
            adapter._load_model_catalog(reserved_turn=False, strict=False)
        )
        await asyncio.sleep(0.05)
        adapter._close_org_config()
        monkeypatch.setattr(
            ModelCatalogKey, "current", classmethod(lambda _cls, *_args: None)
        )

    assert await load is False
    assert "old-account-model" not in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_a_catalog_fetched_across_a_move_follows_the_new_context(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The fetch the session opened with lands after a worktree move: the key
    # it resolved is the old context's, so the session follows the new one's.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._model_catalog_service import ModelCatalogKey

    released = asyncio.Event()

    async def held(_api_base: object, _credentials: object) -> Any:
        await released.wait()
        return _runnable_catalog("old-context-model")

    _serve_catalog(monkeypatch, process_services, AsyncMock(side_effect=held))
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    adapter._start_model_catalog_fetch()
    await asyncio.sleep(0.05)
    moved = replace(adapter._context)
    adapter._context = moved
    monkeypatch.setattr(
        ModelCatalogKey, "current", classmethod(lambda _cls, *_args: None)
    )

    released.set()
    await adapter._model_catalog_fetch.task

    assert adapter._model_catalog_key is None
    assert "old-context-model" not in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_a_retired_pick_is_kept_over_a_configured_default(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The user's config names a default model; the session picked a catalog
    # model over it. A refresh retiring the pick must not move the session to
    # that default.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("picked-model", "other-model"),
                _runnable_catalog("other-model"),
            ]
        ),
    )
    session = _RecordingSession()
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, session
    )
    orchestrator = adapter._context.config_orchestrator
    configured = orchestrator.config.active_model
    assert configured
    await _open_catalog(adapter)
    assert not await set_session_active_model_override(
        orchestrator, "picked-model", reason="pick"
    )

    await _refresh_held_catalog(process_services)
    await adapter._settle_configuration()

    assert orchestrator.config.get_active_model().alias == "picked-model"
    assert any("'picked-model' is no longer" in notice for notice in session.notices)


@pytest.mark.asyncio
async def test_unified_a_catalog_refused_for_a_pin_loads_once_another_model_is_picked(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("picked-model", "other-model"),
                _runnable_catalog("other-model", "new-model"),
            ]
        ),
    )
    session = _RecordingSession()
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, session, active_model=""
    )
    await _open_catalog(adapter)
    orchestrator = adapter._context.config_orchestrator
    assert not await set_session_active_model_override(
        orchestrator, "picked-model", reason="pick"
    )
    await _refresh_held_catalog(process_services)
    await adapter._settle_configuration()
    assert "new-model" not in _model_aliases(adapter)

    # The user follows the notice and picks a model the refresh kept.
    assert not await set_session_active_model_override(
        orchestrator, "other-model", reason="pick"
    )
    await adapter._settle_configuration()

    assert "new-model" in _model_aliases(adapter)
    assert orchestrator.config.get_active_model().alias == "other-model"
    assert sum("is no longer" in notice for notice in session.notices) == 1


@pytest.mark.asyncio
async def test_unified_a_session_following_a_new_account_fetches_its_catalog(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # A login moves the session to an account nothing in the process fetched:
    # the boundary that follows it starts the fetch, and a later one loads it.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._model_catalog_service import ModelCatalogKey

    fetch = AsyncMock(
        side_effect=[_runnable_catalog("first-model"), _runnable_catalog("new-model")]
    )
    _serve_catalog(monkeypatch, process_services, fetch)
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    first = adapter._model_catalog_key
    assert first is not None
    other = ModelCatalogKey("other-account", first.api_base, first.credentials)
    monkeypatch.setattr(
        ModelCatalogKey, "current", classmethod(lambda _cls, *_args: other)
    )

    adopted = asyncio.Event()

    def on_adopted(key: ModelCatalogKey) -> None:
        if key == other:
            adopted.set()

    unsubscribe = process_services.model_catalog._cache.on_adopted(on_adopted)
    try:
        await adapter._settle_configuration()
        await adopted.wait()
    finally:
        unsubscribe()
    await adapter._settle_configuration()

    assert fetch.await_count == 2
    assert "new-model" in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_a_catalog_whose_install_failed_does_not_come_back(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The install's reload loads the new catalog, then fails: the shared
    # config keeps the one it had, and no later rebuild brings the other back.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import _catalog_layer_of
    from vibe.core.config.layers.model_catalog import set_catalog_and_reload

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(return_value=_runnable_catalog("first")),
    )
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    await _open_catalog(adapter)
    orchestrator = adapter._context.config_orchestrator
    builder = orchestrator._builder
    build = builder.build

    async def build_then_fail(**kwargs: Any) -> Any:
        await build(**kwargs)
        raise ValueError("config rejected")

    monkeypatch.setattr(builder, "build", build_then_fail)
    second = _runnable_catalog("second")
    assert not await adapter._install_layer_value(
        _catalog_layer_of,
        lambda orchestrator, layer: set_catalog_and_reload(orchestrator, layer, second),
        "model catalog",
    )
    monkeypatch.setattr(builder, "build", build)

    await orchestrator.arebuild()

    assert "first" in orchestrator.config.models
    assert "second" not in orchestrator.config.models


@pytest.mark.asyncio
async def test_unified_a_catalog_loaded_after_a_refusal_is_not_pushed_again_on_a_pick(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # Refused for the pin, then a newer catalog that keeps the pinned model
    # loads on its own: a later pick has nothing left to load.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("picked-model", "other-model"),
                _runnable_catalog("other-model"),
                _runnable_catalog("picked-model", "other-model", "new-model"),
            ]
        ),
    )
    session = _RecordingSession()
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, session, active_model=""
    )
    await _open_catalog(adapter)
    orchestrator = adapter._context.config_orchestrator
    assert not await set_session_active_model_override(
        orchestrator, "picked-model", reason="pick"
    )
    await _refresh_held_catalog(process_services)
    await adapter._settle_configuration()
    await _refresh_held_catalog(process_services)
    await adapter._settle_configuration()
    assert "new-model" in _model_aliases(adapter)
    pushed = len(session.applied)

    assert not await set_session_active_model_override(
        orchestrator, "other-model", reason="pick"
    )
    await adapter._load_remote_values()

    assert len(session.applied) == pushed


@pytest.mark.asyncio
async def test_unified_a_session_opened_before_its_account_is_known_gets_its_catalog(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # A user token whose tenant is discovered by the open's own resolve: the
    # catalog it fetched still loads.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._model_catalog_service import ModelCatalogKey

    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services
    )
    resolved: list[ModelCatalogKey] = []
    known = ModelCatalogKey.current
    of = ModelCatalogKey.of

    def current(_cls: Any, *args: Any) -> ModelCatalogKey | None:
        return known(*args) if resolved else None

    async def resolve(_cls: Any, *args: Any) -> ModelCatalogKey | None:
        key = await of(*args)
        if key is not None:
            resolved.append(key)
        return key

    monkeypatch.setattr(ModelCatalogKey, "current", classmethod(current))
    monkeypatch.setattr(ModelCatalogKey, "of", classmethod(resolve))
    _serve_catalog(
        monkeypatch, process_services, AsyncMock(return_value=_runnable_catalog("m"))
    )

    await _open_catalog(adapter)

    assert resolved
    assert "m" in _model_aliases(adapter)


@pytest.mark.asyncio
async def test_unified_a_retired_pick_is_announced_once_across_refreshes(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("picked-model", "other-model"),
                _runnable_catalog("other-model"),
                _runnable_catalog("other-model", "new-model"),
            ]
        ),
    )
    session = _RecordingSession()
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, session, active_model=""
    )
    await _open_catalog(adapter)
    assert not await set_session_active_model_override(
        adapter._context.config_orchestrator, "picked-model", reason="pick"
    )

    for _ in range(2):
        await _refresh_held_catalog(process_services)
        await adapter._settle_configuration()

    assert sum("is no longer" in notice for notice in session.notices) == 1


@pytest.mark.asyncio
async def test_unified_a_config_read_loads_a_refused_catalog_once_another_model_runs(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    # The catalog that retired the pinned model was refused for it. Once the
    # user picks another model, the picker's read loads it, with no message.
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_model import set_session_active_model_override

    _serve_catalog(
        monkeypatch,
        process_services,
        AsyncMock(
            side_effect=[
                _runnable_catalog("picked-model", "other-model"),
                _runnable_catalog("other-model", "new-model"),
            ]
        ),
    )
    session = _RecordingSession()
    adapter = await _catalog_adapter(
        tmp_path, config_dir, monkeypatch, process_services, session, active_model=""
    )
    await _open_catalog(adapter)
    orchestrator = adapter._context.config_orchestrator
    assert not await set_session_active_model_override(
        orchestrator, "picked-model", reason="pick"
    )
    await _refresh_held_catalog(process_services)
    await adapter._settle_configuration()
    assert adapter._model_catalog_refused_for == "picked-model"
    adapter.mark_announced()
    assert not await set_session_active_model_override(
        orchestrator, "other-model", reason="pick"
    )

    response = await adapter._dispatch_config_read("config/read", {})

    assert "new-model" in [model.alias for model in response.config.models]


# -- A model pick on a cold start ----------------------------------------------


def _pick(adapter: Any, model: str) -> Any:
    from vibe.app_server.protocol import ModelConfigWriteParams

    return adapter.write_model_config(
        ModelConfigWriteParams(
            session_id=adapter.session_id, model_alias=model, session_only=True
        )
    )


async def _cold_catalog_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    catalog: Any,
) -> tuple[Any, asyncio.Event]:
    """An adapter with no catalog cached, whose catalog fetch is held. The
    session is not announced: a pick in session/start runs before it is.
    """
    released = asyncio.Event()

    async def _held_fetch(_config: object, _credentials: object = None) -> object:
        await released.wait()
        return catalog

    _serve_catalog(monkeypatch, process_services, _held_fetch)
    adapter, _client = await _build_adapter(
        tmp_path,
        response=None,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    adapter._start_model_catalog_fetch()
    return adapter, released


@pytest.mark.asyncio
@pytest.mark.parametrize("active_model", [None, ""], ids=["built-in", "unset"])
async def test_unified_a_pick_waits_for_the_catalog_that_brings_its_model(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    active_model: str | None,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    if active_model is None:
        _write_user_config(config_dir)
    else:
        _write_user_config(config_dir, active_model=active_model)
    adapter, released = await _cold_catalog_adapter(
        tmp_path, monkeypatch, process_services, _runnable_catalog("fetched-model")
    )

    pick = asyncio.create_task(_pick(adapter, "fetched-model"))
    await asyncio.sleep(0.01)
    assert not pick.done()
    released.set()
    written = await pick

    assert not written.response.failures
    config = adapter._context.config_orchestrator.config
    assert config.get_active_model().alias == "fetched-model"
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_a_pick_ends_with_unknown_model_at_the_catalog_cap(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._session_backend_port import SessionBackendError
    import vibe.core.model_catalog.wait as wait_module

    _write_user_config(config_dir)
    monkeypatch.setattr(wait_module, "MODEL_CATALOG_WAIT_CAP_SECONDS", 0.05)
    adapter, _released = await _cold_catalog_adapter(
        tmp_path, monkeypatch, process_services, _runnable_catalog("fetched-model")
    )

    with pytest.raises(SessionBackendError, match="Unknown model: fetched-model"):
        await asyncio.wait_for(_pick(adapter, "fetched-model"), timeout=2)
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_a_pick_of_a_model_the_config_offers_does_not_wait(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    _write_user_config(config_dir)
    adapter, _released = await _cold_catalog_adapter(
        tmp_path, monkeypatch, process_services, _runnable_catalog("fetched-model")
    )
    offered = adapter._context.config_orchestrator.config.get_active_model().alias

    written = await asyncio.wait_for(_pick(adapter, offered), timeout=2)

    assert not written.response.failures
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_session_start_takes_a_model_only_the_catalog_brings(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """`vibe -p … --model <catalog model>` on a first run: no catalog cached,
    the fetch still running when session/start applies the model.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.protocol import (
        RuntimeReadParams,
        RuntimeReadResponse,
        SessionReadResponse,
        SessionStartParams,
    )
    from vibe.app_server.transport import memory_transport_pair

    _write_user_config(config_dir)
    fetching = asyncio.Event()

    async def _slow_fetch(_config: object, _credentials: object = None) -> object:
        fetching.set()
        await asyncio.sleep(0.2)
        return _runnable_catalog("fetched-model")

    _serve_catalog(monkeypatch, process_services, _slow_fetch)
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.initialize(ClientInfo(name="test", version="0"))
        await client.notify("initialized")
        started = SessionReadResponse.model_validate(
            await asyncio.wait_for(
                client.request(
                    "session/start",
                    SessionStartParams(model="fetched-model", session_only=True),
                ),
                timeout=4,
            )
        )
        runtime = RuntimeReadResponse.model_validate(
            await client.request(
                "runtime/read", RuntimeReadParams(session_id=started.state.session.id)
            )
        ).runtime
    finally:
        await client.close()

    assert fetching.is_set()
    assert runtime.config.active_model.alias == "fetched-model"


@pytest.mark.asyncio
async def test_cached_forced_oidc_migration_confirms_live_and_marks_layer_live(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A disk-cached forced eval must confirm live and promote GrowthbookLayer even when variants match."""
    from vibe.app_server._unified_harness_backend_adapter import _growthbook_layer_of
    from vibe.core.experiments.active import ExperimentName
    from vibe.setup.auth._oidc_migration import oidc_migration_rollout_mode

    _enable_experiments(config_dir)
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        "VIBE_CLI_OIDC_MIGRATION_MODE",
        "VIBE_CLI_OIDC_MIGRATION_ENABLED",
        "VIBE_AUTH_MECHANISM",
    ):
        monkeypatch.delenv(var, raising=False)

    forced = EvalResponse.model_validate({
        "features": {
            ExperimentName.OIDC_MIGRATION_MODE.value: {
                "defaultValue": "forced",
                "rules": [{"force": "forced"}],
            }
        }
    })
    rolled_back = EvalResponse.model_validate({
        "features": {
            ExperimentName.OIDC_MIGRATION_MODE.value: {
                "defaultValue": "soft",
                "rules": [{"force": "soft"}],
            }
        }
    })
    launch = LaunchContext(
        agent_entrypoint="cli",
        agent_version="0",
        client_name="vibe-cli",
        client_version="0",
    )

    # First process populates both disk caches with "forced".
    first_services = fake_process_services()
    try:
        adapter1, _ = await _build_adapter(
            tmp_path,
            response=forced,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=first_services,
            api_key_scope="vibe",
        )
        await adapter1.initialize_experiments(launch)
        layer1 = _growthbook_layer_of(adapter1._context.config_orchestrator)
        assert layer1 is not None
        assert layer1.from_cache is False
        assert (
            oidc_migration_rollout_mode(adapter1._context.config_orchestrator)
            == "forced"
        )
    finally:
        await first_services.close()

    # Second process starts with disk-cached "forced" (from_cache=True, RemoteFollower.due=False):
    # live confirmation confirms the same variants and promotes the layer to live.
    second_services = fake_process_services()
    try:
        adapter2, client2 = await _build_adapter(
            tmp_path,
            response=forced,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=second_services,
            api_key_scope="vibe",
        )
        layer2 = _growthbook_layer_of(adapter2._context.config_orchestrator)
        assert layer2 is not None
        assert layer2.from_cache is True
        assert (
            oidc_migration_rollout_mode(adapter2._context.config_orchestrator) == "soft"
        )

        await adapter2.initialize_experiments(launch)
        assert client2.attributes is not None
        assert layer2.from_cache is False
        assert (
            oidc_migration_rollout_mode(adapter2._context.config_orchestrator)
            == "forced"
        )
    finally:
        await second_services.close()

    # Third process starts with disk-cached "forced", but GrowthBook is unreachable:
    # layer stays from_cache=True and downgrades safely to "soft".
    offline_services = fake_process_services()
    try:
        adapter3, _ = await _build_adapter(
            tmp_path,
            response=None,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=offline_services,
            api_key_scope="vibe",
        )
        await adapter3.initialize_experiments(launch)
        layer3 = _growthbook_layer_of(adapter3._context.config_orchestrator)
        assert layer3 is not None
        assert layer3.from_cache is True
        assert (
            oidc_migration_rollout_mode(adapter3._context.config_orchestrator) == "soft"
        )
    finally:
        await offline_services.close()

    # Fourth process starts with disk-cached "forced", but GrowthBook flipped kill-switch to "soft":
    # live confirmation immediately applies "soft" on the very first run.
    rollback_services = fake_process_services()
    try:
        adapter4, _ = await _build_adapter(
            tmp_path,
            response=rolled_back,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=rollback_services,
            api_key_scope="vibe",
        )
        await adapter4.initialize_experiments(launch)
        layer4 = _growthbook_layer_of(adapter4._context.config_orchestrator)
        assert layer4 is not None
        assert layer4.from_cache is False
        assert (
            oidc_migration_rollout_mode(adapter4._context.config_orchestrator) == "soft"
        )
    finally:
        await rollback_services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key_scope", ["workspace", "codestral", None])
async def test_cached_forced_oidc_migration_skips_confirm_live_for_non_vibe_keys(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    api_key_scope: str | None,
) -> None:
    """Non-vibe API keys never await confirm_live on a disk-cached forced eval."""
    from vibe.app_server._unified_harness_backend_adapter import _growthbook_layer_of
    from vibe.core.experiments.active import ExperimentName
    from vibe.setup.auth._oidc_migration import oidc_migration_rollout_mode

    _enable_experiments(config_dir)
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        "VIBE_CLI_OIDC_MIGRATION_MODE",
        "VIBE_CLI_OIDC_MIGRATION_ENABLED",
        "VIBE_AUTH_MECHANISM",
    ):
        monkeypatch.delenv(var, raising=False)

    forced = EvalResponse.model_validate({
        "features": {
            ExperimentName.OIDC_MIGRATION_MODE.value: {
                "defaultValue": "forced",
                "rules": [{"force": "forced"}],
            }
        }
    })
    launch = LaunchContext(
        agent_entrypoint="cli",
        agent_version="0",
        client_name="vibe-cli",
        client_version="0",
    )

    seed_services = fake_process_services()
    try:
        seed_adapter, _ = await _build_adapter(
            tmp_path,
            response=forced,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=seed_services,
            api_key_scope=api_key_scope,
        )
        await seed_adapter.initialize_experiments(launch)
    finally:
        await seed_services.close()

    next_services = fake_process_services()
    try:
        confirm_spy = AsyncMock(return_value=None)
        monkeypatch.setattr(next_services.experiments, "confirm_live", confirm_spy)
        adapter, client = await _build_adapter(
            tmp_path,
            response=forced,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=next_services,
            api_key_scope=api_key_scope,
        )
        await adapter.initialize_experiments(launch)
        confirm_spy.assert_not_awaited()
        assert client.attributes is None
        layer = _growthbook_layer_of(adapter._context.config_orchestrator)
        assert layer is not None
        assert layer.from_cache is True
        assert (
            oidc_migration_rollout_mode(adapter._context.config_orchestrator) == "soft"
        )
    finally:
        await next_services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_vibe_api_key", "api_key_scope", "expected_confirm_awaited"),
    [(True, None, True), (False, None, False), (False, "vibe", False)],
)
async def test_cached_forced_oidc_migration_honors_is_vibe_api_key_for_confirm_live(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    is_vibe_api_key: bool,
    api_key_scope: str | None,
    expected_confirm_awaited: bool,
) -> None:
    """PR #100731 ``is_vibe_api_key=True`` confirms live forced eval without
    needing ``api_key_scope``, while ``is_vibe_api_key=False`` skips it even if
    a stale ``api_key_scope="vibe"`` is present.
    """
    from vibe.core.experiments.active import ExperimentName

    _enable_experiments(config_dir)
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        "VIBE_CLI_OIDC_MIGRATION_MODE",
        "VIBE_CLI_OIDC_MIGRATION_ENABLED",
        "VIBE_AUTH_MECHANISM",
    ):
        monkeypatch.delenv(var, raising=False)

    forced = EvalResponse.model_validate({
        "features": {
            ExperimentName.OIDC_MIGRATION_MODE.value: {
                "defaultValue": "forced",
                "rules": [{"force": "forced"}],
            }
        }
    })
    launch = LaunchContext(
        agent_entrypoint="cli",
        agent_version="0",
        client_name="vibe-cli",
        client_version="0",
    )

    seed_services = fake_process_services()
    try:
        seed_adapter, _ = await _build_adapter(
            tmp_path,
            response=forced,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=seed_services,
            api_key_scope=api_key_scope,
            is_vibe_api_key=is_vibe_api_key,
        )
        await seed_adapter.initialize_experiments(launch)
    finally:
        await seed_services.close()

    next_services = fake_process_services()
    try:
        confirm_spy = AsyncMock(return_value=None)
        monkeypatch.setattr(next_services.experiments, "confirm_live", confirm_spy)
        adapter, _ = await _build_adapter(
            tmp_path,
            response=forced,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=next_services,
            api_key_scope=api_key_scope,
            is_vibe_api_key=is_vibe_api_key,
        )
        await adapter.initialize_experiments(launch)
        if expected_confirm_awaited:
            confirm_spy.assert_awaited_once()
        else:
            confirm_spy.assert_not_awaited()
    finally:
        await next_services.close()


@pytest.mark.asyncio
async def test_session_initialized_from_cache_transitions_layer_to_live_on_later_refresh(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session booted from disk cache transitions GrowthbookLayer to from_cache=False
    when a subsequent live eval lands on its context (both when variants change and match).
    """
    from vibe.app_server._unified_harness_backend_adapter import _growthbook_layer_of
    from vibe.core.experiments.active import ExperimentName
    from vibe.setup.auth._oidc_migration import oidc_migration_rollout_mode

    _enable_experiments(config_dir)
    for var in (
        "CI",
        "GITHUB_ACTIONS",
        "BUILDKITE",
        "GITLAB_CI",
        "JENKINS_URL",
        "CIRCLECI",
        "TF_BUILD",
        "VIBE_CLI_OIDC_MIGRATION_MODE",
        "VIBE_CLI_OIDC_MIGRATION_ENABLED",
        "VIBE_AUTH_MECHANISM",
    ):
        monkeypatch.delenv(var, raising=False)

    cached_soft = EvalResponse.model_validate({
        "features": {
            ExperimentName.OIDC_MIGRATION_MODE.value: {
                "defaultValue": "soft",
                "rules": [{"force": "soft"}],
            }
        }
    })
    live_forced = EvalResponse.model_validate({
        "features": {
            ExperimentName.OIDC_MIGRATION_MODE.value: {
                "defaultValue": "forced",
                "rules": [{"force": "forced"}],
            }
        }
    })
    launch = LaunchContext(
        agent_entrypoint="cli",
        agent_version="0",
        client_name="vibe-cli",
        client_version="0",
    )

    # Seed disk cache with "soft".
    seed_services = fake_process_services()
    try:
        seed_adapter, _ = await _build_adapter(
            tmp_path,
            response=cached_soft,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=seed_services,
            api_key_scope="vibe",
        )
        await seed_adapter.initialize_experiments(launch)
    finally:
        await seed_services.close()

    # Boot fresh session from disk cache (from_cache=True), then hydrate a live
    # refresh with changed variants ("forced"): layer must become from_cache=False.
    services = fake_process_services()
    try:
        adapter, _ = await _build_adapter(
            tmp_path,
            response=None,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=services,
            api_key_scope="vibe",
        )
        await adapter.initialize_experiments(launch)
        layer = _growthbook_layer_of(adapter._context.config_orchestrator)
        assert layer is not None
        assert layer.from_cache is True

        adapter._context.experiment_manager.hydrate(
            live_forced, source="process", from_cache=False
        )
        await adapter._load_experiment_variants()
        assert layer.from_cache is False
        assert (
            oidc_migration_rollout_mode(adapter._context.config_orchestrator)
            == "forced"
        )
    finally:
        await services.close()

    # Also verify matching variants: boot from disk cache ("soft"), then hydrate
    # a live eval with identical "soft" variants: layer must promote to live.
    services2 = fake_process_services()
    try:
        adapter2, _ = await _build_adapter(
            tmp_path,
            response=None,
            session=_RecordingSession(),
            monkeypatch=monkeypatch,
            process_services=services2,
            api_key_scope="vibe",
        )
        await adapter2.initialize_experiments(launch)
        layer2 = _growthbook_layer_of(adapter2._context.config_orchestrator)
        assert layer2 is not None
        assert layer2.from_cache is True

        adapter2._context.experiment_manager.hydrate(
            cached_soft, source="process", from_cache=False
        )
        await adapter2._load_experiment_variants()
        assert layer2.from_cache is False
    finally:
        await services2.close()


@pytest.mark.asyncio
async def test_sync_growthbook_layer_liveness_does_not_promote_mismatched_cached_variants(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """mark_live() must NOT promote a cached GrowthbookLayer whose variants differ
    from the live eval held by ExperimentManager (e.g. while a commit is parked mid-turn).
    """
    from vibe.app_server._unified_harness_backend_adapter import _growthbook_layer_of
    from vibe.core.experiments.active import ExperimentName
    from vibe.setup.auth._oidc_migration import oidc_migration_rollout_mode

    _enable_experiments(config_dir)
    for var in ("VIBE_CLI_OIDC_MIGRATION_MODE", "VIBE_CLI_OIDC_MIGRATION_ENABLED"):
        monkeypatch.delenv(var, raising=False)

    session = _RecordingSession(active_turn_id="turn-1")
    adapter, _ = await _build_adapter(
        tmp_path,
        response=None,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
        api_key_scope="vibe",
    )
    orchestrator = adapter._context.config_orchestrator
    layer = _growthbook_layer_of(orchestrator)
    assert layer is not None
    layer.set_variants(
        {ExperimentName.OIDC_MIGRATION_MODE.value: "forced"}, from_cache=True
    )
    await orchestrator.reload()
    assert layer.from_cache is True
    assert oidc_migration_rollout_mode(orchestrator) == "soft"

    # A live eval rolls back to "soft" while a turn is active so the commit is parked.
    live_soft = EvalResponse.model_validate({
        "features": {
            ExperimentName.OIDC_MIGRATION_MODE.value: {
                "defaultValue": "soft",
                "rules": [{"force": "soft"}],
            }
        }
    })
    adapter._context.experiment_manager.hydrate(
        live_soft, source="process", from_cache=False
    )

    # Neither _sync_growthbook_layer_liveness nor a parked _load_experiment_variants
    # may promote the stale cached "forced" layer to live.
    adapter._sync_growthbook_layer_liveness()
    assert layer.from_cache is True
    assert oidc_migration_rollout_mode(orchestrator) == "soft"

    assert await adapter._load_experiment_variants() is False
    assert layer.from_cache is True
    assert oidc_migration_rollout_mode(orchestrator) == "soft"


class _SwitchableCredentialProvider:
    """In-memory credential provider that switches between OIDC, API key, and signed-out."""

    def __init__(self, snapshot: Any | None) -> None:
        self.snapshot = snapshot

    def has_credential(self) -> bool:
        return self.snapshot is not None

    def cached_principal(self) -> str | None:
        return None if self.snapshot is None else self.snapshot.principal

    async def resolve(self, _target: Any) -> Any:
        from vibe.core.platform_auth import PlatformCredentialRequired

        if self.snapshot is None:
            return PlatformCredentialRequired(reason="missing")
        return self.snapshot

    async def reject(self, _target: Any, **_kwargs: Any) -> Any:
        from vibe.core.platform_auth import PlatformCredentialRequired

        return PlatformCredentialRequired(reason="rejected")


class _RecordingEvalClient(RemoteEvalClient):
    """Eval client that records every evaluate call and picks responses per attributes."""

    def __init__(self, responder: Any) -> None:
        self._responder = responder
        self.calls: list[ExperimentAttributes] = []

    async def evaluate(self, attributes: ExperimentAttributes) -> EvalResponse | None:
        self.calls.append(attributes)
        return self._responder(attributes)

    async def aclose(self) -> None:
        pass


def _make_credential_snapshot(
    *, kind: Any, token: str, principal: str, revision: str
) -> Any:
    from vibe.core.platform_auth import PlatformCredentialSnapshot

    return PlatformCredentialSnapshot(
        kind=kind,
        headers={"Authorization": f"Bearer {token}"},
        cache_namespace="test-switch",
        revision=revision,
        principal=principal,
    )


async def _wait_for_refresh(adapter: Any) -> None:
    task = adapter._experiments_refresh_task
    if task is not None:
        await asyncio.wait_for(task, timeout=5)


async def _build_switchable_adapter(
    tmp_path: Path,
    *,
    credentials: _SwitchableCredentialProvider,
    identities: dict[str, IdentityResult],
    whoamis: dict[str, WhoAmIResult],
    eval_responder: Any,
    session: _RecordingSession,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> tuple[Any, _RecordingEvalClient]:
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
        _built_from,
        _remote_values_of,
    )
    from vibe.setup.auth.whoami import SharedAccountGateway

    async def _principal_of(provider: Any) -> str | None:
        if getattr(provider, "snapshot", None) is not None:
            return provider.snapshot.principal
        cached = provider.cached_principal()
        if cached is not None:
            return cached
        from vibe.core.platform_auth import (
            PlatformCredentialSnapshot,
            PlatformCredentialTarget,
        )

        resolved = await provider.resolve(
            PlatformCredentialTarget("https://console.mistral.ai")
        )
        return (
            resolved.principal
            if isinstance(resolved, PlatformCredentialSnapshot)
            else None
        )

    class _MapAccountGateway:
        async def read(
            self, *, base_url: str, credentials: Any, timeout: float | None = None
        ) -> WhoAmIResult:
            del base_url, timeout
            principal = await _principal_of(credentials)
            assert principal is not None
            return whoamis[principal]

    shared_gateway = SharedAccountGateway(_MapAccountGateway())
    monkeypatch.setattr(process_services.experiments, "_account_reads", shared_gateway)

    async def _fetch_identity(
        *,
        base_url: str,
        credentials: Any,
        gateway: Any = None,
        timeout: float | None = None,
    ) -> IdentityResult | None:
        del base_url, gateway, timeout
        principal = await _principal_of(credentials)
        if principal is None:
            return None
        return identities.get(principal)

    monkeypatch.setattr("vibe.core.identity_cache.fetch_identity", _fetch_identity)

    client = _RecordingEvalClient(eval_responder)
    monkeypatch.setattr(
        process_services.experiments, "_client_factory", lambda _url: client
    )

    def _cred_factory(_env_var: Any) -> Any:
        return credentials

    process = HarnessProcess(services=process_services)
    built = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path))
    )
    context = replace(
        built,
        experiment_manager=ExperimentManager(),
        platform_credentials=cast(Any, _cred_factory),
        account_gateway=shared_gateway,
    )
    adapter = UnifiedHarnessBackendAdapter(
        cast(Any, session),
        context,
        _built_from(
            context.derive(UnifiedSessionSettings()), _remote_values_of(context)
        ),
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    return adapter, client


@pytest.mark.asyncio
async def test_unified_mid_session_oidc_rollback_to_api_key_clears_stale_org_and_reevaluates_experiments(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    oidc_principal = "oidc:v1:user-oidc:org-oidc"
    api_principal = api_key_principal("sk-rollback")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok",
            principal=oidc_principal,
            revision="rev-oidc",
        )
    )
    identities = {
        oidc_principal: IdentityResult.model_validate({
            "id": "user-oidc",
            "organization": {"id": "org-browser", "name": "Browser"},
            "workspace": {"id": "ws-browser", "name": "Browser WS"},
        }),
        api_principal: IdentityResult.model_validate({
            "id": "user-api",
            "organization": {"id": "org-api", "name": "API Org"},
            "workspace": {"id": "ws-api", "name": "API WS"},
        }),
    }
    whoamis = {
        oidc_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-oidc",
            workspace_id="ws-oidc",
            customer_id="cust-oidc",
            organization_kind="C",
        ),
        api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            organization_id=None,
            workspace_id=None,
            customer_id="cust-api",
            organization_kind="S",
        ),
    }

    def _respond(attrs: ExperimentAttributes) -> EvalResponse:
        if attrs.organizationId == "org-oidc":
            return behavior_eval_response("OIDC variant.")
        return behavior_eval_response("API rollback variant.")

    session = _RecordingSession()
    adapter, client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_respond,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())

    assert _behavior(adapter) == "OIDC variant."
    attrs = adapter._context.experiment_manager.attributes()
    assert attrs is not None
    assert attrs.organizationId == "org-oidc"
    assert attrs.workspaceId == "ws-oidc"
    assert attrs.userId == "user-oidc"
    assert len(client.calls) == 1

    # Roll back from OIDC to API key mid-session (e.g. account_mismatch).
    creds.snapshot = _make_credential_snapshot(
        kind="api_key", token="sk-rollback", principal=api_principal, revision="rev-api"
    )
    await adapter._account_controller.read()

    # Immediately after account/read, stale OIDC org/workspace/user must be cleared,
    # never inherited into API-key telemetry.
    immediate_attrs = adapter._context.experiment_manager.attributes()
    assert immediate_attrs is not None
    assert immediate_attrs.organizationId != "org-oidc"
    assert immediate_attrs.workspaceId != "ws-oidc"
    assert immediate_attrs.userId != "user-oidc"

    # Once the bounded background GrowthBook refresh lands, API key attributes &
    # variants are active in both ExperimentManager and GrowthbookLayer.
    await _wait_for_refresh(adapter)
    assert len(client.calls) == 2
    assert client.calls[1].userId == "user-api"
    assert client.calls[1].organizationId == "org-api"
    assert client.calls[1].workspaceId == "ws-api"
    assert client.calls[1].planType == AccountPlanKind.API.value
    refreshed_attrs = adapter._context.experiment_manager.attributes()
    assert refreshed_attrs is not None
    assert refreshed_attrs.organizationId == "org-api"
    assert refreshed_attrs.workspaceId == "ws-api"
    assert refreshed_attrs.userId == "user-api"
    assert _behavior(adapter) == "API rollback variant."
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_mid_session_api_key_to_oidc_and_tenant_switch_reevaluates_experiments(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    api_principal = api_key_principal("sk-initial")
    oidc_org_a = "oidc:v1:user-1:org-a"
    oidc_org_b = "oidc:v1:user-1:org-b"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key",
            token="sk-initial",
            principal=api_principal,
            revision="rev-api",
        )
    )
    identities = {
        api_principal: IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-api", "name": "API Org"},
            "workspace": {"id": "ws-api", "name": "API WS"},
        }),
        oidc_org_a: IdentityResult(id="user-1", organization=None, workspace=None),
        oidc_org_b: IdentityResult(id="user-1", organization=None, workspace=None),
    }
    whoamis = {
        api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            customer_id="cust-api",
            organization_kind="S",
        ),
        oidc_org_a: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-a",
            workspace_id="ws-a",
            customer_id="cust-a",
            organization_kind="C",
        ),
        oidc_org_b: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="TEAM",
            organization_id="org-b",
            workspace_id="ws-b",
            customer_id="cust-b",
            organization_kind="C",
        ),
    }

    def _respond(attrs: ExperimentAttributes) -> EvalResponse:
        if attrs.organizationId == "org-a":
            return behavior_eval_response("OIDC tenant A.")
        if attrs.organizationId == "org-b":
            return EvalResponse(features={})
        return behavior_eval_response("API initial.")

    session = _RecordingSession()
    adapter, client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_respond,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    assert _behavior(adapter) == "API initial."
    assert len(client.calls) == 1

    # Mid-session API-key -> OIDC switch (tenant A).
    creds.snapshot = _make_credential_snapshot(
        kind="user_token",
        token="oidc-tok-a",
        principal=oidc_org_a,
        revision="rev-oidc-a",
    )
    await adapter._account_controller.read()
    await _wait_for_refresh(adapter)

    assert len(client.calls) == 2
    assert client.calls[1].organizationId == "org-a"
    assert client.calls[1].workspaceId == "ws-a"
    assert _behavior(adapter) == "OIDC tenant A."

    # Mid-session OIDC tenant switch (tenant A -> tenant B with empty/control variants).
    creds.snapshot = _make_credential_snapshot(
        kind="user_token",
        token="oidc-tok-b",
        principal=oidc_org_b,
        revision="rev-oidc-b",
    )
    await adapter._account_controller.read()
    await _wait_for_refresh(adapter)

    assert len(client.calls) == 3
    assert client.calls[2].organizationId == "org-b"
    assert client.calls[2].workspaceId == "ws-b"
    assert client.calls[2].planName == "TEAM"
    # Tenant B has no override: tenant A's behavior variant must be cleared.
    assert _behavior(adapter) == ""
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_repeated_apply_account_whoami_with_unchanged_principal_does_not_refetch(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    api_principal = api_key_principal("sk-stable")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key",
            token="sk-stable",
            principal=api_principal,
            revision="rev-stable",
        )
    )
    identities = {
        api_principal: IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-1", "name": "Org 1"},
            "workspace": {"id": "ws-1", "name": "WS 1"},
        })
    }
    whoamis = {
        api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            customer_id="cust-1",
            organization_kind="S",
        )
    }
    session = _RecordingSession()
    adapter, client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: behavior_eval_response("Stable variant."),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    assert len(client.calls) == 1

    # Repeated account/read with unchanged principal/tenant/plan must not re-evaluate.
    for _ in range(3):
        await adapter._account_controller.read()
        assert adapter._experiments_refresh_task is None
    await asyncio.sleep(0.05)

    assert len(client.calls) == 1
    attrs = adapter._context.experiment_manager.attributes()
    assert attrs is not None
    assert attrs.organizationId == "org-1"
    assert attrs.workspaceId == "ws-1"
    assert attrs.userId == "user-1"
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_same_principal_plan_change_invalidates_and_reevaluates_experiments(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    oidc_principal = "oidc:v1:user-1:org-a"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok",
            principal=oidc_principal,
            revision="rev-1",
        )
    )
    identities = {
        oidc_principal: IdentityResult(id="user-1", organization=None, workspace=None)
    }
    whoamis = {
        oidc_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="FREE",
            organization_id="org-a",
            workspace_id="ws-a",
            customer_id="cust-a",
            organization_kind="S",
        )
    }

    def _respond(attrs: ExperimentAttributes) -> EvalResponse:
        if attrs.planName == "PRO":
            return behavior_eval_response("Pro variant.")
        return behavior_eval_response("Free variant.")

    session = _RecordingSession()
    adapter, client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_respond,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    assert _behavior(adapter) == "Free variant."
    assert len(client.calls) == 1

    # Backend plan upgrades for the same principal; live account/read picks it up.
    whoamis[oidc_principal] = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="PRO",
        organization_id="org-a",
        workspace_id="ws-a",
        customer_id="cust-a",
        organization_kind="S",
    )
    # Bypass SharedAccountGateway's short read reuse window to simulate a fresh read.
    adapter._context.account_gateway.invalidate_principal(oidc_principal)
    await adapter._account_controller.read()
    await _wait_for_refresh(adapter)

    assert len(client.calls) == 2
    assert client.calls[1].planName == "PRO"
    assert _behavior(adapter) == "Pro variant."
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_auth_switch_mid_turn_defers_variant_commit_until_turn_boundary(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    api_principal = api_key_principal("sk-mid-turn")
    oidc_principal = "oidc:v1:user-1:org-oidc"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key",
            token="sk-mid-turn",
            principal=api_principal,
            revision="rev-api",
        )
    )
    identities = {
        api_principal: IdentityResult(id="user-1", organization=None, workspace=None),
        oidc_principal: IdentityResult(id="user-1", organization=None, workspace=None),
    }
    whoamis = {
        api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            customer_id="cust-api",
            organization_kind="S",
        ),
        oidc_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-oidc",
            workspace_id="ws-oidc",
            customer_id="cust-oidc",
            organization_kind="C",
        ),
    }

    def _respond(attrs: ExperimentAttributes) -> EvalResponse:
        if attrs.organizationId == "org-oidc":
            return behavior_eval_response("OIDC after turn.")
        return behavior_eval_response("API during turn.")

    session = _RecordingSession()
    adapter, _client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_respond,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    assert _behavior(adapter) == "API during turn."

    # Start an active turn, then switch credentials mid-turn.
    session.active_turn_id = "turn-1"
    creds.snapshot = _make_credential_snapshot(
        kind="user_token",
        token="oidc-tok",
        principal=oidc_principal,
        revision="rev-oidc",
    )
    await adapter._account_controller.read()
    await _wait_for_refresh(adapter)

    # Active turn keeps the config it started with.
    assert _behavior(adapter) == "API during turn."

    # At the next turn boundary, the new OIDC variants land automatically.
    session.active_turn_id = None
    await adapter._settle_configuration()
    assert _behavior(adapter) == "OIDC after turn."
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_refresh_experiments_for_auth_change_handles_switch_and_logout(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    oidc_principal = "oidc:v1:user-oidc:org-oidc"
    api_principal = api_key_principal("sk-direct")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok",
            principal=oidc_principal,
            revision="rev-oidc",
        )
    )
    identities = {
        oidc_principal: IdentityResult(
            id="user-oidc", organization=None, workspace=None
        ),
        api_principal: IdentityResult.model_validate({
            "id": "user-api",
            "organization": {"id": "org-api", "name": "API Org"},
            "workspace": {"id": "ws-api", "name": "API WS"},
        }),
    }
    whoamis = {
        oidc_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-oidc",
            workspace_id="ws-oidc",
            customer_id="cust-oidc",
            organization_kind="C",
        ),
        api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            customer_id="cust-api",
            organization_kind="S",
        ),
    }

    def _respond(attrs: ExperimentAttributes) -> EvalResponse:
        if attrs.organizationId == "org-oidc":
            return behavior_eval_response("OIDC direct.")
        return behavior_eval_response("API direct.")

    session = _RecordingSession()
    adapter, client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_respond,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    assert _behavior(adapter) == "OIDC direct."

    # Server-side auth switch (without an intervening account/read) clears stale
    # OIDC attributes immediately and re-evaluates GrowthBook in the background.
    creds.snapshot = _make_credential_snapshot(
        kind="api_key", token="sk-direct", principal=api_principal, revision="rev-api"
    )
    adapter.refresh_experiments_for_auth_change()

    cleared_attrs = adapter._context.experiment_manager.attributes()
    assert cleared_attrs is not None
    assert cleared_attrs.organizationId is None
    assert cleared_attrs.workspaceId is None
    assert cleared_attrs.userId is None

    await _wait_for_refresh(adapter)
    assert len(client.calls) == 2
    assert _behavior(adapter) == "API direct."

    # Calling refresh again with unchanged credential is a no-op.
    adapter.refresh_experiments_for_auth_change()
    assert adapter._experiments_refresh_task is None

    # Sign-out (no credentials left) clears stale variants from GrowthbookLayer.
    creds.snapshot = None
    adapter.refresh_experiments_for_auth_change()
    await _wait_for_refresh(adapter)

    assert adapter._context.experiment_manager.export_state() is None
    assert _behavior(adapter) == ""
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_startup_eval_does_not_overwrite_mid_startup_auth_switch(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    oidc_principal = "oidc:v1:user-oidc:org-oidc"
    api_principal = api_key_principal("sk-mid-startup")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok",
            principal=oidc_principal,
            revision="rev-oidc",
        )
    )
    identities = {
        oidc_principal: IdentityResult(
            id="user-oidc", organization=None, workspace=None
        ),
        api_principal: IdentityResult.model_validate({
            "id": "user-api",
            "organization": {"id": "org-api", "name": "API Org"},
            "workspace": {"id": "ws-api", "name": "API WS"},
        }),
    }
    whoamis = {
        oidc_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-oidc",
            workspace_id="ws-oidc",
            customer_id="cust-oidc",
            organization_kind="C",
        ),
        api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            customer_id="cust-api",
            organization_kind="S",
        ),
    }

    oidc_started = asyncio.Event()
    release_oidc = asyncio.Event()

    class _GatedEvalClient(RemoteEvalClient):
        def __init__(self) -> None:
            self.calls: list[ExperimentAttributes] = []

        async def evaluate(
            self, attributes: ExperimentAttributes
        ) -> EvalResponse | None:
            self.calls.append(attributes)
            if attributes.organizationId == "org-oidc":
                oidc_started.set()
                await release_oidc.wait()
                return behavior_eval_response("Stale OIDC variant.")
            return behavior_eval_response("Switched API variant.")

        async def aclose(self) -> None:
            pass

    session = _RecordingSession()
    adapter, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    gated_client = _GatedEvalClient()
    monkeypatch.setattr(
        process_services.experiments, "_client_factory", lambda _url: gated_client
    )

    startup_task = asyncio.create_task(
        adapter.initialize_experiments(_launch_context())
    )
    adapter._context.experiments_init_gate.track(startup_task)
    await asyncio.wait_for(oidc_started.wait(), timeout=5)

    # Switch to API key while startup OIDC eval is still in flight.
    creds.snapshot = _make_credential_snapshot(
        kind="api_key",
        token="sk-mid-startup",
        principal=api_principal,
        revision="rev-api",
    )
    adapter.refresh_experiments_for_auth_change()

    # Let the older OIDC startup eval finish: it must NOT hydrate stale OIDC
    # attributes or variants, and the queued refresh must land the API key eval.
    release_oidc.set()
    await asyncio.wait_for(startup_task, timeout=5)
    assert adapter._context.experiment_manager.principal() != oidc_principal
    assert _behavior(adapter) != "Stale OIDC variant."

    await _wait_for_refresh(adapter)
    assert adapter._context.experiment_manager.principal() == api_principal
    refreshed = adapter._context.experiment_manager.attributes()
    assert refreshed is not None
    assert refreshed.organizationId == "org-api"
    assert refreshed.userId == "user-api"
    assert _behavior(adapter) == "Switched API variant."
    await adapter.shutdown()


def _tracked_behavior_eval_response(
    behavior: str, *, experiment_key: str
) -> EvalResponse:
    from vibe.core.experiments.active import ExperimentName

    return EvalResponse.model_validate({
        "features": {
            ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value: {
                "defaultValue": "",
                "rules": [
                    {
                        "force": behavior,
                        "tracks": [
                            {
                                "experiment": {"key": experiment_key},
                                "result": {
                                    "inExperiment": True,
                                    "value": behavior,
                                    "variationId": 1,
                                    "featureId": ExperimentName.SYSTEM_PROMPT_BEHAVIOR.value,
                                },
                            }
                        ],
                    }
                ],
            }
        }
    })


@pytest.mark.asyncio
async def test_unified_clear_and_rewind_handoff_pending_refresh_without_blocking(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """/clear and /rewind hand off an in-flight auth-switch refresh without blocking on GrowthBook."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
        _built_from,
        _remote_values_of,
    )

    _enable_experiments(config_dir)
    oidc_principal = "oidc:v1:user-oidc:org-oidc"
    api_principal = api_key_principal("sk-clear-handoff")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token",
            token="oidc-tok",
            principal=oidc_principal,
            revision="rev-oidc",
        )
    )
    identities = {
        oidc_principal: IdentityResult(
            id="user-oidc", organization=None, workspace=None
        ),
        api_principal: IdentityResult.model_validate({
            "id": "user-api",
            "organization": {"id": "org-api", "name": "API Org"},
            "workspace": {"id": "ws-api", "name": "API WS"},
        }),
    }
    whoamis = {
        oidc_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-oidc",
            workspace_id="ws-oidc",
            customer_id="cust-oidc",
            organization_kind="C",
        ),
        api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PAY_AS_YOU_GO",
            customer_id="cust-api",
            organization_kind="S",
        ),
    }

    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    class _GatedRefreshClient(RemoteEvalClient):
        async def evaluate(
            self, attributes: ExperimentAttributes
        ) -> EvalResponse | None:
            if attributes.organizationId == "org-api":
                refresh_started.set()
                await release_refresh.wait()
                return behavior_eval_response("Refreshed after handoff.")
            return behavior_eval_response("Initial OIDC.")

        async def aclose(self) -> None:
            pass

    source_session = _RecordingSession()
    source, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=source_session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(
        process_services.experiments,
        "_client_factory",
        lambda _url: _GatedRefreshClient(),
    )
    await source.initialize_experiments(_launch_context())
    assert _behavior(source) == "Initial OIDC."

    # Mid-session switch leaves refresh blocked on a slow GrowthBook call.
    creds.snapshot = _make_credential_snapshot(
        kind="api_key",
        token="sk-clear-handoff",
        principal=api_principal,
        revision="rev-api",
    )
    source.refresh_experiments_for_auth_change()
    await asyncio.wait_for(refresh_started.wait(), timeout=5)
    assert source._experiments_refresh_task is not None
    assert not source._experiments_refresh_task.done()

    # Build a replacement adapter sharing source's context (as clear_history and
    # _rewind_fork do) and hand off while GrowthBook is STILL blocked.
    replacement_session = _RecordingSession()
    replacement = UnifiedHarnessBackendAdapter(
        cast(Any, replacement_session),
        source._context,
        _built_from(
            source._context.derive(UnifiedSessionSettings()),
            _remote_values_of(source._context),
        ),
        launch_context=source._launch_context,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    source._handoff_experiments_refresh_to(replacement)

    # Handoff returned synchronously without blocking on GrowthBook, cancelled
    # the source's task, and scheduled the same refresh on the replacement.
    assert not release_refresh.is_set()
    assert source._experiments_refresh_task is None
    assert replacement._experiments_refresh_task is not None
    assert not replacement._experiments_refresh_task.done()

    # Closing the source while GrowthBook is still blocked does not cancel the
    # replacement's handed-off refresh.
    await source.shutdown()
    assert not replacement._experiments_refresh_task.done()

    release_refresh.set()
    await _wait_for_refresh(replacement)
    assert replacement._context.experiment_manager.principal() == api_principal
    refreshed = replacement._context.experiment_manager.attributes()
    assert refreshed is not None
    assert refreshed.organizationId == "org-api"
    assert _behavior(replacement) == "Refreshed after handoff."
    await replacement.shutdown()


@pytest.mark.asyncio
async def test_unified_stale_api_key_whoami_rejected_when_active_oidc_principal_is_none(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """A stale API-key /whoami landing while a newly switched OIDC principal is still
    None must be rejected so it cannot re-stamp old org/plan/principal or cancel the
    pending OIDC refresh.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    old_api_principal = api_key_principal("sk-old-key")

    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    oidc_snapshot = _make_credential_snapshot(
        kind="user_token",
        token="oidc-tok",
        principal="oidc:v1:user-new:org-new",
        revision="rev-oidc-new",
    )

    class _UncachedOidcSwitchProvider(_SwitchableCredentialProvider):
        def __init__(self, snapshot: Any | None) -> None:
            super().__init__(snapshot)
            self.uncached_oidc = False

        def has_credential(self) -> bool:
            return self.uncached_oidc or super().has_credential()

        def cached_principal(self) -> str | None:
            if self.uncached_oidc and self.snapshot is None:
                return None
            return super().cached_principal()

        async def resolve(self, target: Any) -> Any:
            if self.uncached_oidc and self.snapshot is None:
                refresh_started.set()
                await release_refresh.wait()
                self.snapshot = oidc_snapshot
                return oidc_snapshot
            return await super().resolve(target)

    creds = _UncachedOidcSwitchProvider(
        _make_credential_snapshot(
            kind="api_key",
            token="sk-old-key",
            principal=old_api_principal,
            revision="rev-api-old",
        )
    )
    identities = {
        old_api_principal: IdentityResult.model_validate({
            "id": "user-a",
            "organization": {"id": "org-a", "name": "Org A"},
            "workspace": {"id": "ws-a", "name": "WS A"},
        }),
        "oidc:v1:user-new:org-new": IdentityResult(
            id="user-new", organization=None, workspace=None
        ),
    }
    whoamis = {
        old_api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PRO",
            customer_id="cust-a",
            organization_kind="C",
        ),
        "oidc:v1:user-new:org-new": WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="TEAM",
            organization_id="org-new",
            workspace_id="ws-new",
            customer_id="cust-new",
            organization_kind="C",
        ),
    }

    def _responder(attrs: ExperimentAttributes) -> EvalResponse | None:
        if attrs.organizationId == "org-new":
            return behavior_eval_response("New OIDC variant.")
        return behavior_eval_response("Old API variant.")

    session = _RecordingSession()
    adapter, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_responder,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    assert adapter._context.experiment_manager.principal() == old_api_principal

    # Switch to an OIDC credential whose cached_principal() is still None.
    creds.snapshot = None
    creds.uncached_oidc = True
    adapter.refresh_experiments_for_auth_change()
    await asyncio.wait_for(refresh_started.wait(), timeout=5)
    pending_refresh_task = adapter._experiments_refresh_task
    assert pending_refresh_task is not None and not pending_refresh_task.done()

    from vibe.app_server.models import OidcRecoveryKind

    adapter._context.oidc_recovery_eligibility.record(
        "oidc:v1:user-new:org-new", OidcRecoveryKind.EXPIRED_SIGN_IN
    )

    # A stale API-key /whoami arrives during the active=None window.
    await adapter._account_controller._agent_loop.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=old_api_principal,
        whoami=whoamis[old_api_principal],
    )

    manager = adapter._context.experiment_manager
    attrs = manager.attributes()
    assert manager.principal() is None
    assert attrs is not None
    assert attrs.organizationId is None
    assert attrs.planName is None
    assert attrs.customerId is None
    # Pending OIDC refresh was NOT cancelled and recovery eligibility stayed intact.
    assert adapter._experiments_refresh_task is pending_refresh_task
    assert not pending_refresh_task.cancelled()
    assert (
        adapter._context.oidc_recovery_eligibility.get("oidc:v1:user-new:org-new")
        is OidcRecoveryKind.EXPIRED_SIGN_IN
    )

    release_refresh.set()
    await _wait_for_refresh(adapter)
    assert manager.principal() == "oidc:v1:user-new:org-new"
    assert _behavior(adapter) == "New OIDC variant."
    await adapter.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("eval_outcome", ["none", "raises", "empty"])
@pytest.mark.parametrize("trigger", ["auth_refresh", "account_read"])
async def test_unified_tenant_switch_clears_old_org_and_variant_on_failed_raised_or_empty_eval(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    eval_outcome: str,
    trigger: str,
) -> None:
    """Tenant A -> B whose eval fails, raises, or returns empty must still drop A's org, assignments, and variant."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    principal_a = "oidc:v1:user-1:org-a"
    principal_b = "oidc:v1:user-1:org-b"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token", token="tok-a", principal=principal_a, revision="rev-a"
        )
    )
    identities = {
        principal_a: IdentityResult(id="user-1", organization=None, workspace=None),
        principal_b: IdentityResult(id="user-1", organization=None, workspace=None),
    }
    whoamis = {
        principal_a: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="ENTERPRISE",
            organization_id="org-a",
            workspace_id="ws-a",
            customer_id="cust-a",
            organization_kind="C",
        ),
        principal_b: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="FREE",
            organization_id="org-b",
            workspace_id="ws-b",
            customer_id="cust-b",
            organization_kind="S",
        ),
    }

    def _responder(attrs: ExperimentAttributes) -> EvalResponse | None:
        if attrs.organizationId == "org-a":
            return _tracked_behavior_eval_response(
                "Tenant A behavior.", experiment_key="exp-tenant-a"
            )
        if eval_outcome == "none":
            return None
        if eval_outcome == "raises":
            raise RuntimeError("GrowthBook exploded")
        return EvalResponse(features={})

    session = _RecordingSession()
    adapter, _client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_responder,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    manager = adapter._context.experiment_manager
    assert _behavior(adapter) == "Tenant A behavior."
    assert len(manager.assignments()) == 1
    assert manager.assignments()[0].experiment_name == "exp-tenant-a"

    creds.snapshot = _make_credential_snapshot(
        kind="user_token", token="tok-b", principal=principal_b, revision="rev-b"
    )
    if trigger == "auth_refresh":
        adapter.refresh_experiments_for_auth_change()
    else:
        await adapter._account_controller._agent_loop.apply_account_whoami(
            console_base_url="https://console.mistral.ai",
            principal=principal_b,
            whoami=whoamis[principal_b],
        )
    await _wait_for_refresh(adapter)

    attrs = manager.attributes()
    assert attrs is not None
    assert attrs.organizationId != "org-a"
    assert attrs.workspaceId != "ws-a"
    assert manager.assignments() == []
    assert _behavior(adapter) != "Tenant A behavior."
    await adapter.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["eval_fails", "eval_disabled"])
async def test_unified_same_principal_refresh_clears_old_variant_when_eval_fails_or_disabled(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    path: str,
) -> None:
    """When a same-principal refresh fails or eval is disabled, clear_response() drops the stale variant."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    principal = "oidc:v1:user-1:org-a"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token", token="tok-a", principal=principal, revision="rev-a"
        )
    )
    identities = {
        principal: IdentityResult(id="user-1", organization=None, workspace=None)
    }
    whoamis = {
        principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-a",
            workspace_id="ws-a",
            customer_id="cust-a",
            organization_kind="C",
        )
    }
    fail_next = False

    def _responder(_attrs: ExperimentAttributes) -> EvalResponse | None:
        if fail_next:
            return None
        return _tracked_behavior_eval_response(
            "Old plan variant.", experiment_key="exp-old-plan"
        )

    session = _RecordingSession()
    adapter, _client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_responder,
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    manager = adapter._context.experiment_manager
    assert _behavior(adapter) == "Old plan variant."
    assert len(manager.assignments()) == 1

    # Same principal plan upgrade triggers refresh while manager STILL holds the
    # previous eval response (neither clear_response upfront nor principal switch).
    if path == "eval_fails":
        fail_next = True
    else:
        monkeypatch.setattr(
            "vibe.app_server._unified_harness_backend_adapter.experiments_eval_runs",
            lambda _cfg, _creds=None: False,
        )
    upgraded = WhoAmIResult(
        plan_type=AccountPlanKind.CHAT,
        plan_name="ENTERPRISE",
        organization_id="org-a",
        workspace_id="ws-a",
        customer_id="cust-a",
        organization_kind="C",
    )
    whoamis[principal] = upgraded
    await adapter._account_controller._agent_loop.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=principal,
        whoami=upgraded,
    )
    await _wait_for_refresh(adapter)

    assert manager.export_state() is None
    assert manager.assignments() == []
    assert _behavior(adapter) != "Old plan variant."
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_experiments_seq_guard_alone_rejects_superseded_same_key_eval(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """The seq guard independently blocks stale same-key evals both mid-evaluate and after init gate."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    principal = api_key_principal("sk-seq-guard")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key", token="sk-seq-guard", principal=principal, revision="rev-1"
        )
    )
    identities = {
        principal: IdentityResult.model_validate({
            "id": "user-1",
            "organization": {"id": "org-1", "name": "Org 1"},
            "workspace": {"id": "ws-1", "name": "WS 1"},
        })
    }
    whoamis = {
        principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="FREE",
            customer_id="cust-1",
            organization_kind="S",
        )
    }

    first_started = asyncio.Event()
    release_first = asyncio.Event()
    eval_calls = 0

    class _SeqClient(RemoteEvalClient):
        async def evaluate(
            self, attributes: ExperimentAttributes
        ) -> EvalResponse | None:
            nonlocal eval_calls
            del attributes
            eval_calls += 1
            first_started.set()
            await release_first.wait()
            return behavior_eval_response("Stale same-key variant.")

        async def aclose(self) -> None:
            pass

    session = _RecordingSession()
    adapter, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(
        process_services.experiments, "_client_factory", lambda _url: _SeqClient()
    )

    # Part A: credential key NEVER changes (key guard stays True); only seq advances.
    old_seq = adapter._experiments_refresh_seq
    stale_eval_task = asyncio.create_task(
        adapter._evaluate_experiments(_launch_context(), refresh_seq=old_seq)
    )
    await asyncio.wait_for(first_started.wait(), timeout=5)
    adapter._experiments_refresh_seq = old_seq + 1
    adapter._context.experiment_manager.hydrate(
        behavior_eval_response("Newer same-key variant."),
        principal=principal,
        source="process",
    )
    await adapter._apply_experiment_variants()

    release_first.set()
    await asyncio.wait_for(stale_eval_task, timeout=5)
    assert _behavior(adapter) == "Newer same-key variant."

    # Part B: seq advances while _run_experiments_refresh waits on experiments_init_gate.
    calls_before_gate = eval_calls
    gate_release = asyncio.Event()

    async def _blocking_init() -> None:
        await gate_release.wait()

    blocking_task = asyncio.create_task(_blocking_init())
    adapter._context.experiments_init_gate.track(blocking_task)
    queued_seq = adapter._experiments_refresh_seq
    queued_refresh = asyncio.create_task(
        adapter._run_experiments_refresh(
            seq=queued_seq,
            expected_principal=principal,
            expected_whoami=None,
            invalidate_principal=True,
        )
    )
    await asyncio.sleep(0)
    # Supersede seq without cancelling queued_refresh, then release init gate.
    adapter._experiments_refresh_seq = queued_seq + 1
    gate_release.set()
    await asyncio.wait_for(blocking_task, timeout=5)
    await asyncio.wait_for(queued_refresh, timeout=5)
    assert eval_calls == calls_before_gate
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_experiments_key_guard_alone_rejects_stale_credential_without_seq_bump(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """The key guard independently rejects an eval whose credential switched even with unchanged seq."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    principal_a = api_key_principal("sk-key-a")
    principal_b = api_key_principal("sk-key-b")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key", token="sk-key-a", principal=principal_a, revision="rev-a"
        )
    )
    identities = {
        principal_a: IdentityResult.model_validate({
            "id": "user-a",
            "organization": {"id": "org-a", "name": "Org A"},
            "workspace": {"id": "ws-a", "name": "WS A"},
        })
    }
    whoamis = {
        principal_a: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PRO",
            customer_id="cust-a",
            organization_kind="C",
        )
    }

    eval_started = asyncio.Event()
    release_eval = asyncio.Event()

    class _KeyGuardClient(RemoteEvalClient):
        async def evaluate(
            self, attributes: ExperimentAttributes
        ) -> EvalResponse | None:
            del attributes
            eval_started.set()
            await release_eval.wait()
            return behavior_eval_response("Stale credential A variant.")

        async def aclose(self) -> None:
            pass

    session = _RecordingSession()
    adapter, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(
        process_services.experiments, "_client_factory", lambda _url: _KeyGuardClient()
    )

    seq_before = adapter._experiments_refresh_seq
    eval_task = asyncio.create_task(adapter._evaluate_experiments(_launch_context()))
    await asyncio.wait_for(eval_started.wait(), timeout=5)

    # Switch credential WITHOUT calling refresh_experiments_for_auth_change so
    # _experiments_refresh_seq stays unchanged and ONLY _key_matches_active_credential fires.
    creds.snapshot = _make_credential_snapshot(
        kind="api_key", token="sk-key-b", principal=principal_b, revision="rev-b"
    )
    assert adapter._experiments_refresh_seq == seq_before

    release_eval.set()
    await asyncio.wait_for(eval_task, timeout=5)

    assert adapter._context.experiment_manager.principal() != principal_a
    assert adapter._context.experiment_manager.export_state() is None
    assert _behavior(adapter) != "Stale credential A variant."
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_carry_experiments_propagates_variants_cleared_to_moved_context(
    tmp_path: Path, config_dir: Path, process_services: ProcessServices
) -> None:
    """Moving a context after variants were cleared preserves variants_cleared so GrowthbookLayer clears."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._runtime import HarnessProcess
    from vibe.app_server._unified_harness_backend_adapter import (
        _carry_experiments,
        _HeldEvalVariants,
    )

    _enable_experiments(config_dir)
    process = HarnessProcess(services=process_services)
    previous = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path))
    )
    incoming = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path))
    )
    previous.experiment_manager.hydrate(
        behavior_eval_response("Old org variant."),
        principal="oidc:v1:user-1:org-a",
        source="process",
    )
    previous.experiment_manager.clear_response()
    assert previous.experiment_manager.variants_cleared is True

    _carry_experiments(previous, incoming)

    assert incoming.experiment_manager.variants_cleared is True
    assert incoming.experiment_manager.export_state() is None
    assert _HeldEvalVariants(lambda: incoming).held() == {}


@pytest.mark.asyncio
async def test_unified_account_host_stale_whoami_preserves_oidc_recovery_eligibility_pre_and_post_gate(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """A stale /whoami rejected pre-gate or post-gate must not clear the new principal's oidc_recovery_eligibility."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    _enable_experiments(config_dir)
    principal_a = api_key_principal("sk-stale-a")
    principal_b = api_key_principal("sk-active-b")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key", token="sk-stale-a", principal=principal_a, revision="rev-a"
        )
    )
    whoamis = {
        principal_a: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PRO",
            customer_id="cust-a",
            organization_kind="C",
        ),
        principal_b: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="FREE",
            customer_id="cust-b",
            organization_kind="S",
        ),
    }
    session = _RecordingSession()
    adapter, _client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities={},
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    account_host = adapter._account_controller._agent_loop

    # Part A: Post-gate rejection (principal A active at entry, switched to B while blocked at init gate).
    gate_release = asyncio.Event()

    async def _blocking_init() -> None:
        await gate_release.wait()

    init_task = asyncio.create_task(_blocking_init())
    adapter._context.experiments_init_gate.track(init_task)
    apply_task = asyncio.create_task(
        account_host.apply_account_whoami(
            console_base_url="https://console.mistral.ai",
            principal=principal_a,
            whoami=whoamis[principal_a],
        )
    )
    await asyncio.sleep(0)

    from vibe.app_server.models import OidcRecoveryKind

    # Switch to principal B and record B's OIDC recovery eligibility while A is waiting on the gate.
    creds.snapshot = _make_credential_snapshot(
        kind="api_key", token="sk-active-b", principal=principal_b, revision="rev-b"
    )
    adapter._context.oidc_recovery_eligibility.record(
        principal_b, OidcRecoveryKind.STORED_API_KEY
    )
    gate_release.set()
    await asyncio.wait_for(init_task, timeout=5)
    await asyncio.wait_for(apply_task, timeout=5)

    assert adapter._context.experiment_manager.principal() != principal_a
    assert (
        adapter._context.oidc_recovery_eligibility.get(principal_b)
        is OidcRecoveryKind.STORED_API_KEY
    )
    assert adapter._experiments_refresh_task is None

    # Part B: Pre-gate rejection (principal A already inactive at entry) also preserves B's eligibility.
    await account_host.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=principal_a,
        whoami=whoamis[principal_a],
    )
    assert (
        adapter._context.oidc_recovery_eligibility.get(principal_b)
        is OidcRecoveryKind.STORED_API_KEY
    )
    assert adapter._context.experiment_manager.principal() != principal_a
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_apply_account_whoami_populates_experiments_service_whoami_cache(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """apply_account_whoami updates ExperimentsService's shared whoami cache so re-eval sees the live plan."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.setup.auth.whoami import SharedAccountGateway

    _enable_experiments(config_dir)
    principal = api_key_principal("sk-pop-cache")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key", token="sk-pop-cache", principal=principal, revision="rev-1"
        )
    )
    stale_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="FREE",
        customer_id="cust-1",
        organization_kind="S",
    )
    live_whoami = WhoAmIResult(
        plan_type=AccountPlanKind.API,
        plan_name="ENTERPRISE",
        customer_id="cust-1",
        organization_kind="C",
    )
    gateway_reads = 0

    class _CountingGateway:
        async def read(
            self, *, base_url: str, credentials: Any, timeout: float | None = None
        ) -> WhoAmIResult:
            nonlocal gateway_reads
            del base_url, credentials, timeout
            gateway_reads += 1
            return stale_whoami

    session = _RecordingSession()
    adapter, _client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities={},
        whoamis={principal: stale_whoami},
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=session,
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    counting_shared = SharedAccountGateway(_CountingGateway())
    monkeypatch.setattr(process_services.experiments, "_account_reads", counting_shared)

    # Seed the shared ExperimentsService cache with stale FREE.
    first = await counting_shared.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cast(Any, creds)
    )
    assert first is not None and first.plan_name == "FREE"
    assert gateway_reads == 1

    # Live account read populates ExperimentsService's shared cache with ENTERPRISE.
    await adapter._account_controller._agent_loop.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=principal,
        whoami=live_whoami,
    )
    cached = await counting_shared.resolve_cached(
        base_url="https://console.mistral.ai", credentials=cast(Any, creds)
    )
    assert cached is not None and cached.plan_name == "ENTERPRISE"
    assert gateway_reads == 1
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_two_session_host_and_shared_process_fan_out_on_auth_switch(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """Switching credentials through the server fans out to non-root sessions on the same host and other hosts."""
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
    )
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.transport import memory_transport_pair

    _enable_experiments(config_dir)
    principal_a = api_key_principal("sk-host-org-a")
    principal_b = api_key_principal("sk-host-org-b")
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="api_key",
            token="sk-host-org-a",
            principal=principal_a,
            revision="rev-a",
        )
    )
    identities = {
        principal_a: IdentityResult.model_validate({
            "id": "user-a",
            "organization": {"id": "org-a", "name": "Org A"},
            "workspace": {"id": "ws-a", "name": "WS A"},
        }),
        principal_b: IdentityResult.model_validate({
            "id": "user-b",
            "organization": {"id": "org-b", "name": "Org B"},
            "workspace": {"id": "ws-b", "name": "WS B"},
        }),
    }
    whoamis = {
        principal_a: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PRO",
            customer_id="cust-a",
            organization_kind="C",
        ),
        principal_b: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="ENTERPRISE",
            customer_id="cust-b",
            organization_kind="C",
        ),
    }

    def _responder(attrs: ExperimentAttributes) -> EvalResponse | None:
        if attrs.organizationId == "org-a":
            return _tracked_behavior_eval_response(
                "Org A behavior.", experiment_key="exp-org-a"
            )
        return _tracked_behavior_eval_response(
            "Org B behavior.", experiment_key="exp-org-b"
        )

    # Two live sessions on one host (root + non-root) plus a background session on a second host.
    root_adapter, _ = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_responder,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    non_root_adapter, _ = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_responder,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    other_conn_adapter, _ = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_responder,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )

    for adapter in (root_adapter, non_root_adapter, other_conn_adapter):
        await adapter.initialize_experiments(_launch_context())
        attrs = adapter._context.experiment_manager.attributes()
        assert attrs is not None and attrs.organizationId == "org-a"
        assert [
            a.experiment_name for a in adapter._context.experiment_manager.assignments()
        ] == ["exp-org-a"]

    host_1 = UnifiedHarnessBackendHostAdapter(
        cast(Any, None),
        cast(Any, None),
        cast(Any, _RecordingServices()),
        open_sessions=process_services.open_sessions,
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
    )
    host_1._adapters["session-root"] = root_adapter
    host_1._adapters["session-non-root"] = non_root_adapter

    host_2 = UnifiedHarnessBackendHostAdapter(
        cast(Any, None),
        cast(Any, None),
        cast(Any, _RecordingServices()),
        open_sessions=process_services.open_sessions,
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
    )
    host_2._adapters["session-background"] = other_conn_adapter

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        await client.initialize(ClientInfo(name="test", version="0", entrypoint="cli"))
        await client.notify("initialized")
        # Switch credentials and trigger server-level logout (or credential switch).
        creds.snapshot = _make_credential_snapshot(
            kind="api_key",
            token="sk-host-org-b",
            principal=principal_b,
            revision="rev-b",
        )
        await client.request("setup/logout", {})
    finally:
        await client.close()

    for adapter in (root_adapter, non_root_adapter, other_conn_adapter):
        await _wait_for_refresh(adapter)
        attrs = adapter._context.experiment_manager.attributes()
        assert attrs is not None
        assert attrs.organizationId == "org-b"
        assert attrs.organizationId != "org-a"
        assert [
            a.experiment_name for a in adapter._context.experiment_manager.assignments()
        ] == ["exp-org-b"]
        assert _behavior(adapter) == "Org B behavior."

    # Also verify ProcessServices.invalidate_account fans out across all hosts directly.
    creds.snapshot = _make_credential_snapshot(
        kind="api_key", token="sk-host-org-a", principal=principal_a, revision="rev-a2"
    )
    process_services.invalidate_account(principal_b)
    for adapter in (root_adapter, non_root_adapter, other_conn_adapter):
        await _wait_for_refresh(adapter)
        attrs = adapter._context.experiment_manager.attributes()
        assert attrs is not None
        assert attrs.organizationId == "org-a"
        assert [
            a.experiment_name for a in adapter._context.experiment_manager.assignments()
        ] == ["exp-org-a"]

    process_services.open_sessions.unregister(host_1)
    process_services.open_sessions.unregister(host_2)
    for adapter in (root_adapter, non_root_adapter, other_conn_adapter):
        await adapter.shutdown()


@pytest.mark.asyncio
async def test_server_auth_switch_hooks_reach_refresh_experiments_on_live_sessions(
    monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Real initialized AppServer routes setup/logout, setup/oidc-select-tenant,
    setup/store-credential (Desktop), and platformCredentials/invalidated to live sessions.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._runtime import HarnessProcess, create_harness_server
    from vibe.app_server._setup_oidc_migration import OidcSelectTenantResponse
    from vibe.app_server.client import AppServerClient
    from vibe.app_server.protocol import (
        ClientCapabilities,
        PlatformCredentialsCapability,
        SetupStoreCredentialResponse,
    )
    from vibe.app_server.transport import memory_transport_pair

    refresh_calls: list[str] = []

    class _SpyOpenHost:
        async def reload_config_files(self) -> None:
            pass

        async def config_rules_revoked(self, _rules: Any) -> None:
            pass

        def open_selection(self, _session_id: str) -> tuple[str, str] | None:
            return None

        def open_session_ids(self) -> dict[str, str]:
            return {}

        def refresh_experiments_for_auth_change(self) -> None:
            refresh_calls.append("refreshed")

    spy_host = _SpyOpenHost()
    process_services.open_sessions.register(cast(Any, spy_host))
    try:
        # 1. CLI connection: setup/logout and setup/oidc-select-tenant.
        cli_client_t, cli_server_t = memory_transport_pair()
        cli_server = await create_harness_server(
            cli_server_t,
            transport_kind="in_process",
            process=HarnessProcess(services=process_services),
        )
        cli_client = AppServerClient(cli_client_t, run_peer=cli_server.serve)
        try:
            await cli_client.initialize(
                ClientInfo(name="test", version="0", entrypoint="cli")
            )
            await cli_client.notify("initialized")

            refresh_calls.clear()
            await cli_client.request("setup/logout", {})
            assert refresh_calls, "setup/logout did not reach refresh_experiments"

            monkeypatch.setattr(
                cli_server._server._setup_oidc,
                "dispatch",
                AsyncMock(
                    return_value=OidcSelectTenantResponse(
                        organization_id="org-b", workspace_id="ws-b"
                    )
                ),
            )
            refresh_calls.clear()
            await cli_client.request(
                "setup/oidc-select-tenant",
                {"organizationId": "org-b", "workspaceId": "ws-b"},
            )
            assert refresh_calls, (
                "setup/oidc-select-tenant did not reach refresh_experiments"
            )
        finally:
            await cli_client.close()

        # 2. Desktop connection: platformCredentials/invalidated and setup/store-credential.
        desk_client_t, desk_server_t = memory_transport_pair()
        desk_server = await create_harness_server(
            desk_server_t,
            transport_kind="in_process",
            process=HarnessProcess(services=process_services),
        )
        desk_client = AppServerClient(desk_client_t, run_peer=desk_server.serve)
        try:
            await desk_client.initialize(
                ClientInfo(name="desktop", version="0", entrypoint="desktop"),
                capabilities=ClientCapabilities(
                    platform_credentials=PlatformCredentialsCapability(
                        version=1, kind="oauth_access_token"
                    )
                ),
            )
            await desk_client.notify("initialized")

            refresh_calls.clear()
            await desk_client.notify(
                "platformCredentials/invalidated", {"reason": "account_changed"}
            )
            # Yield so the server task processes the client notification.
            for _ in range(20):
                if refresh_calls:
                    break
                await asyncio.sleep(0.01)
            assert refresh_calls, (
                "platformCredentials/invalidated did not reach refresh_experiments"
            )

            refresh_calls.clear()
            await desk_server._server._credential_stored(
                SetupStoreCredentialResponse(outcome="completed"),
                api_key_selected=False,
            )
            assert refresh_calls, (
                "Desktop setup/store-credential did not reach refresh_experiments"
            )
        finally:
            await desk_client.close()
    finally:
        process_services.open_sessions.unregister(cast(Any, spy_host))


@pytest.mark.asyncio
async def test_unified_stale_api_key_clear_does_not_cancel_pending_uncached_oidc_refresh(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """A stale API-key 401 landing while a newly switched OIDC principal is still
    None must not wipe oidc_recovery_eligibility or cancel the pending OIDC refresh.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server.models import OidcRecoveryKind

    _enable_experiments(config_dir)
    old_api_principal = api_key_principal("sk-stale-401-old")
    new_oidc_principal = "oidc:v1:user-new:org-new"
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    oidc_snapshot = _make_credential_snapshot(
        kind="user_token",
        token="oidc-tok-new",
        principal=new_oidc_principal,
        revision="rev-oidc-new",
    )

    class _UncachedOidcProvider(_SwitchableCredentialProvider):
        def __init__(self, snapshot: Any | None) -> None:
            super().__init__(snapshot)
            self.uncached_oidc = False

        def has_credential(self) -> bool:
            return self.uncached_oidc or super().has_credential()

        def cached_principal(self) -> str | None:
            if self.uncached_oidc and self.snapshot is None:
                return None
            return super().cached_principal()

        async def resolve(self, target: Any) -> Any:
            if self.uncached_oidc and self.snapshot is None:
                refresh_started.set()
                await release_refresh.wait()
                self.snapshot = oidc_snapshot
                return oidc_snapshot
            return await super().resolve(target)

    creds = _UncachedOidcProvider(
        _make_credential_snapshot(
            kind="api_key",
            token="sk-stale-401-old",
            principal=old_api_principal,
            revision="rev-old",
        )
    )
    identities = {
        old_api_principal: IdentityResult.model_validate({
            "id": "user-old",
            "organization": {"id": "org-old", "name": "Old Org"},
            "workspace": {"id": "ws-old", "name": "Old WS"},
        }),
        new_oidc_principal: IdentityResult(
            id="user-new", organization=None, workspace=None
        ),
    }
    whoamis = {
        old_api_principal: WhoAmIResult(
            plan_type=AccountPlanKind.API,
            plan_name="PRO",
            customer_id="cust-old",
            organization_kind="C",
        ),
        new_oidc_principal: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="TEAM",
            organization_id="org-new",
            workspace_id="ws-new",
            customer_id="cust-new",
            organization_kind="C",
        ),
    }

    def _responder(attrs: ExperimentAttributes) -> EvalResponse | None:
        if attrs.organizationId == "org-new":
            return behavior_eval_response("New OIDC variant.")
        return behavior_eval_response("Old API variant.")

    adapter, _client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=_responder,
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    await adapter.initialize_experiments(_launch_context())
    assert _behavior(adapter) == "Old API variant."

    # Switch to OIDC whose cached_principal() is still None.
    creds.snapshot = None
    creds.uncached_oidc = True
    adapter.refresh_experiments_for_auth_change()
    await asyncio.wait_for(refresh_started.wait(), timeout=5)
    pending_refresh_task = adapter._experiments_refresh_task
    assert pending_refresh_task is not None and not pending_refresh_task.done()

    adapter._context.oidc_recovery_eligibility.record(
        new_oidc_principal, OidcRecoveryKind.EXPIRED_SIGN_IN
    )

    # Stale 401 from the previous API key arrives during the uncached OIDC window.
    await adapter._account_controller._agent_loop.clear_account_whoami(
        principal=old_api_principal
    )

    assert adapter._experiments_refresh_task is pending_refresh_task
    assert not pending_refresh_task.cancelled()
    assert (
        adapter._context.oidc_recovery_eligibility.get(new_oidc_principal)
        is OidcRecoveryKind.EXPIRED_SIGN_IN
    )

    release_refresh.set()
    await _wait_for_refresh(adapter)
    assert adapter._context.experiment_manager.principal() == new_oidc_principal
    assert _behavior(adapter) == "New OIDC variant."
    await adapter.shutdown()


@pytest.mark.asyncio
async def test_unified_failed_refresh_does_not_suppress_retry_and_aba_handoff_runs(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    """A failed refresh must not stamp _experiments_last_refreshed_target, and
    scheduling a new target must clear it so A -> B -> A + /clear handoff runs.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendAdapter,
        UnifiedSessionSettings,
        _built_from,
        _remote_values_of,
    )

    _enable_experiments(config_dir)
    principal_a = "oidc:v1:user-1:org-a"
    principal_b = "oidc:v1:user-1:org-b"
    creds = _SwitchableCredentialProvider(
        _make_credential_snapshot(
            kind="user_token", token="tok-a", principal=principal_a, revision="rev-a"
        )
    )
    identities = {
        principal_a: IdentityResult(id="user-1", organization=None, workspace=None),
        principal_b: IdentityResult(id="user-1", organization=None, workspace=None),
    }
    whoamis = {
        principal_a: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="PRO",
            organization_id="org-a",
            workspace_id="ws-a",
            customer_id="cust-a",
            organization_kind="C",
        ),
        principal_b: WhoAmIResult(
            plan_type=AccountPlanKind.CHAT,
            plan_name="ENTERPRISE",
            organization_id="org-b",
            workspace_id="ws-b",
            customer_id="cust-b",
            organization_kind="C",
        ),
    }

    fail_b = True
    gate_a_handoff = False
    a_started = asyncio.Event()
    release_a = asyncio.Event()

    class _FlakyThenGatedClient(RemoteEvalClient):
        async def evaluate(
            self, attributes: ExperimentAttributes
        ) -> EvalResponse | None:
            if attributes.organizationId == "org-b":
                if fail_b:
                    return None
                return behavior_eval_response("Tenant B recovered.")
            if gate_a_handoff:
                a_started.set()
                await release_a.wait()
            return behavior_eval_response("Tenant A behavior.")

        async def aclose(self) -> None:
            pass

    source, _unused_client = await _build_switchable_adapter(
        tmp_path,
        credentials=creds,
        identities=identities,
        whoamis=whoamis,
        eval_responder=lambda _attrs: EvalResponse(features={}),
        session=_RecordingSession(),
        monkeypatch=monkeypatch,
        process_services=process_services,
    )
    monkeypatch.setattr(
        process_services.experiments,
        "_client_factory",
        lambda _url: _FlakyThenGatedClient(),
    )
    await source.initialize_experiments(_launch_context())
    assert _behavior(source) == "Tenant A behavior."

    # Part A: Switch to B while GrowthBook fails -> _experiments_last_refreshed_target
    # must stay unset so a subsequent retry for the same (B, whoami_b) runs.
    creds.snapshot = _make_credential_snapshot(
        kind="user_token", token="tok-b", principal=principal_b, revision="rev-b"
    )
    await source._account_controller._agent_loop.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=principal_b,
        whoami=whoamis[principal_b],
    )
    await _wait_for_refresh(source)
    assert source._context.experiment_manager.export_state() is None
    assert source._experiments_last_refreshed_target is None

    fail_b = False
    process_services.experiments.invalidate_principal(principal_b)
    source._schedule_experiments_refresh(
        principal=principal_b, whoami=whoamis[principal_b], invalidate_principal=False
    )
    await _wait_for_refresh(source)
    assert _behavior(source) == "Tenant B recovered."
    assert source._experiments_last_refreshed_target is not None

    # Part B: Switch B -> A (completes so _last = (A, fpA)), then A -> B -> A with
    # /clear handoff while A's refresh is in flight.
    creds.snapshot = _make_credential_snapshot(
        kind="user_token", token="tok-a", principal=principal_a, revision="rev-a2"
    )
    await source._account_controller._agent_loop.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=principal_a,
        whoami=whoamis[principal_a],
    )
    await _wait_for_refresh(source)
    assert source._experiments_last_refreshed_target is not None

    # Switch A -> B, then immediately back to A while GrowthBook is gated.
    creds.snapshot = _make_credential_snapshot(
        kind="user_token", token="tok-b", principal=principal_b, revision="rev-b2"
    )
    await source._account_controller._agent_loop.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=principal_b,
        whoami=whoamis[principal_b],
    )
    process_services.experiments.invalidate_principal(principal_a)
    gate_a_handoff = True
    creds.snapshot = _make_credential_snapshot(
        kind="user_token", token="tok-a", principal=principal_a, revision="rev-a3"
    )
    await source._account_controller._agent_loop.apply_account_whoami(
        console_base_url="https://console.mistral.ai",
        principal=principal_a,
        whoami=whoamis[principal_a],
    )
    await asyncio.wait_for(a_started.wait(), timeout=5)
    assert source._context.experiment_manager.export_state() is None

    # Mirror clear_history / _rewind_fork: copy _experiments_last_refreshed_target then hand off.
    replacement = UnifiedHarnessBackendAdapter(
        cast(Any, _RecordingSession()),
        source._context,
        _built_from(
            source._context.derive(UnifiedSessionSettings()),
            _remote_values_of(source._context),
        ),
        launch_context=source._launch_context,
        runtime_host=LOCAL_RUNTIME,
        session_hosts=NO_SESSION_HOSTS,
    )
    replacement._experiments_last_refreshed_target = (
        source._experiments_last_refreshed_target
    )
    source._handoff_experiments_refresh_to(replacement)
    assert replacement._experiments_refresh_task is not None
    await source.shutdown()

    release_a.set()
    await _wait_for_refresh(replacement)
    assert replacement._context.experiment_manager.principal() == principal_a
    assert _behavior(replacement) == "Tenant A behavior."
    await replacement.shutdown()
