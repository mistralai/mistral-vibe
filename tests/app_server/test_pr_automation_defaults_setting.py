from __future__ import annotations

from pathlib import Path
import tomllib
from typing import Any, cast

import pytest

from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._host import HostRequestHandler
from vibe.app_server._open_sessions import OpenSessions
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.protocol import (
    SERVER_METHODS,
    PrAutomationDefaultsReadResponse,
    PrAutomationDefaultsUpdateResponse,
    PrAutomationDefaultsView,
    PrAutomationSettingView,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.managed_config_cache import (
    managed_config_cache_key,
    store_cached_managed_config,
)


class _RecordingHost:
    def __init__(self) -> None:
        self.reloads = 0

    async def reload_config_files(self) -> None:
        self.reloads += 1

    async def config_rules_revoked(self, rules: Any) -> None:
        self.reloads += 1


def _handler(
    services: ProcessServices,
    *,
    open_sessions: OpenSessions | None = None,
    config_changes: ConfigChanges | None = None,
) -> HostRequestHandler:
    return HostRequestHandler(
        HarnessFilesManager(sources=("user",)),
        org_config=services.org_config,
        worktrees=services.worktrees,
        experiments=services.experiments,
        model_catalog=services.model_catalog,
        session_configs=services.session_configs,
        open_sessions=open_sessions,
        config_changes=config_changes,
    )


async def _read(handler: HostRequestHandler) -> PrAutomationDefaultsView:
    result = await handler.dispatch("config/pr_automations/read", {})
    return cast(PrAutomationDefaultsReadResponse, result.response).settings


async def _update(
    handler: HostRequestHandler, **params: bool
) -> PrAutomationDefaultsUpdateResponse:
    wire = {
        {
            "auto_fix": "autoFix",
            "auto_merge": "autoMerge",
            "archive_on_merge": "archiveOnMerge",
        }[key]: value
        for key, value in params.items()
    }
    result = await handler.dispatch("config/pr_automations/update", wire)
    return cast(PrAutomationDefaultsUpdateResponse, result.response)


def _user_config(config_dir: Path) -> dict[str, Any]:
    return tomllib.loads((config_dir / "config.toml").read_text())


def _off(origin: str = "default") -> PrAutomationSettingView:
    return PrAutomationSettingView(enabled=False, origin=origin, locked=False)


def test_the_methods_are_advertised() -> None:
    assert {"config/pr_automations/read", "config/pr_automations/update"} <= set(
        SERVER_METHODS
    )


@pytest.mark.asyncio
async def test_reads_the_three_defaults_off_and_unavailable_by_default(
    config_dir: Path, process_services: ProcessServices
) -> None:
    assert await _read(_handler(process_services)) == PrAutomationDefaultsView(
        available=False, auto_fix=_off(), auto_merge=_off(), archive_on_merge=_off()
    )


@pytest.mark.asyncio
async def test_is_available_once_pr_auto_fix_is_on(
    config_dir: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_ENABLE_PR_AUTO_FIX", "true")

    assert (await _read(_handler(process_services))).available is True


@pytest.mark.asyncio
async def test_is_available_on_the_target_runtime(
    config_dir: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("VIBE_EXPERIMENTAL_ENABLE_PR_AUTO_FIX", "true")
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")

    assert (await _read(_handler(process_services))).available is True


@pytest.mark.asyncio
async def test_update_writes_only_the_given_default_and_tells_open_sessions(
    config_dir: Path, process_services: ProcessServices
) -> None:
    open_sessions = OpenSessions()
    host = _RecordingHost()
    open_sessions.register(cast(Any, host))
    changes = ConfigChanges()
    told: list[None] = []
    changes.subscribe(lambda: told.append(None))
    handler = _handler(
        process_services, open_sessions=open_sessions, config_changes=changes
    )

    response = await _update(handler, auto_fix=True)

    assert response.rejected is False
    assert response.failures == []
    assert response.settings.auto_fix == PrAutomationSettingView(
        enabled=True, origin="user-toml", locked=False
    )
    assert response.settings.archive_on_merge == _off()
    assert response.settings.auto_merge == _off()
    assert _user_config(config_dir)["pr_auto_fix_new_prs"] is True
    assert "pr_archive_on_merge_new_prs" not in _user_config(config_dir)
    assert host.reloads == 1
    assert told == [None]
    assert (await _read(handler)).auto_fix.enabled is True


@pytest.mark.asyncio
async def test_the_auto_merge_default_is_written_on_its_own(
    config_dir: Path, process_services: ProcessServices
) -> None:
    handler = _handler(process_services)

    response = await _update(handler, auto_merge=True)

    assert response.rejected is False
    assert response.settings.auto_merge == PrAutomationSettingView(
        enabled=True, origin="user-toml", locked=False
    )
    assert _user_config(config_dir)["pr_auto_merge_new_prs"] is True
    assert "pr_auto_fix_new_prs" not in _user_config(config_dir)


@pytest.mark.asyncio
async def test_an_empty_update_writes_nothing(
    config_dir: Path, process_services: ProcessServices
) -> None:
    changes = ConfigChanges()
    told: list[None] = []
    changes.subscribe(lambda: told.append(None))

    response = await _update(_handler(process_services, config_changes=changes))

    assert response.rejected is False
    assert told == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "setting"),
    [
        ("VIBE_PR_ARCHIVE_ON_MERGE_NEW_PRS", "archive_on_merge"),
        ("VIBE_PR_AUTO_MERGE_NEW_PRS", "auto_merge"),
    ],
)
async def test_the_environment_variable_locks_a_default(
    config_dir: Path,
    process_services: ProcessServices,
    monkeypatch: pytest.MonkeyPatch,
    variable: str,
    setting: str,
) -> None:
    monkeypatch.setenv(variable, "true")
    handler = _handler(process_services)

    assert getattr(await _read(handler), setting) == PrAutomationSettingView(
        enabled=True, origin="environment", locked=True
    )
    response = await _update(handler, auto_fix=True, **{setting: False})

    assert response.rejected is True
    assert response.reason == "This default is set by an environment variable."
    assert "pr_auto_fix_new_prs" not in _user_config(config_dir)


@pytest.mark.asyncio
async def test_the_org_admin_config_locks_a_default(
    config_dir: Path, process_services: ProcessServices
) -> None:
    store_cached_managed_config(
        managed_config_cache_key(VibeConfigSchema()), "pr_auto_fix_new_prs = false\n"
    )
    handler = _handler(process_services)

    assert (await _read(handler)).auto_fix == PrAutomationSettingView(
        enabled=False, origin="admin", locked=True
    )
    response = await _update(handler, auto_fix=True)

    assert response.rejected is True
    assert response.reason == "This default is enforced by your organization."
