from __future__ import annotations

import asyncio
from collections.abc import Iterator, MutableMapping
import os
from pathlib import Path
import tomllib
from typing import Any

import pytest
import tomli_w

from tests.stubs.process_services import FakeOrgConfigServer
from vibe.app_server._org_config_service import OrgConfigService
from vibe.app_server._process_services import ProcessServices
import vibe.app_server._runtime as runtime_module
from vibe.app_server._session_config_cache import (
    BuiltSessionConfig,
    SessionConfigCache,
    SessionConfigKey,
)
from vibe.app_server.protocol import SessionOptions
from vibe.core.config import build_default_orchestrator
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider
from vibe.core.trusted_folders import trusted_folders_manager
from vibe.utils.api_keys import session_credentials
from vibe.utils.session_environment import SessionEnvironment, session_environ


class _CountedBuilds:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.count = 0
        build = runtime_module.build_session_orchestrator

        async def counted(*args: Any, **kwargs: Any) -> Any:
            self.count += 1
            return await build(*args, **kwargs)

        monkeypatch.setattr(runtime_module, "build_session_orchestrator", counted)


@pytest.fixture
def builds(monkeypatch: pytest.MonkeyPatch) -> _CountedBuilds:
    return _CountedBuilds(monkeypatch)


@pytest.fixture
def process(process_services: ProcessServices) -> runtime_module.HarnessProcess:
    return runtime_module.HarnessProcess(services=process_services)


def _write_user_config(config_dir: Path, **settings: Any) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config.update(settings)
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _write_config_fragment(config_dir: Path, name: str, content: str) -> None:
    fragment = config_dir / "config.d" / name
    fragment.parent.mkdir(exist_ok=True)
    fragment.write_text(content, encoding="utf-8")


def _write_project_config(root: Path) -> Path:
    config_file = root / ".vibe" / "config.toml"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text('theme = "project"\n', encoding="utf-8")
    return config_file


@pytest.mark.asyncio
async def test_reads_with_unchanged_inputs_share_one_build(
    tmp_path: Path, process: runtime_module.HarnessProcess, builds: _CountedBuilds
) -> None:
    options = SessionOptions(cwd=str(tmp_path))

    first = await process.build_unified_read_context(options)
    second = await process.build_unified_read_context(options)

    assert builds.count == 1
    assert first.config_orchestrator is not second.config_orchestrator
    assert first.config == second.config


@pytest.mark.asyncio
async def test_a_write_to_one_read_does_not_reach_the_next(
    tmp_path: Path, process: runtime_module.HarnessProcess
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    first = await process.build_unified_read_context(options)
    await first.config_orchestrator.set_field(
        "/theme", "changed", target_layer="overrides"
    )

    second = await process.build_unified_read_context(options)

    assert first.config.theme == "changed"
    assert second.config.theme != "changed"


@pytest.mark.asyncio
async def test_a_read_sees_an_edit_to_the_user_config(
    tmp_path: Path, config_dir: Path, process: runtime_module.HarnessProcess
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    _write_user_config(
        config_dir, session_logging={"save_dir": str(tmp_path / "before")}
    )
    before = await process.build_unified_read_context(options)

    _write_user_config(
        config_dir, session_logging={"save_dir": str(tmp_path / "after-the-edit")}
    )
    after = await process.build_unified_read_context(options)

    assert before.storage_root == str(tmp_path / "before")
    assert after.storage_root == str(tmp_path / "after-the-edit")


@pytest.mark.asyncio
async def test_a_new_config_fragment_rebuilds(
    tmp_path: Path,
    config_dir: Path,
    process: runtime_module.HarnessProcess,
    builds: _CountedBuilds,
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    await process.build_unified_read_context(options)

    _write_config_fragment(config_dir, "ui.toml", 'theme = "fragment"\n')
    context = await process.build_unified_read_context(options)

    assert builds.count == 2
    assert context.config.theme == "fragment"


@pytest.mark.asyncio
async def test_an_edit_to_a_config_fragment_rebuilds(
    tmp_path: Path,
    config_dir: Path,
    process: runtime_module.HarnessProcess,
    builds: _CountedBuilds,
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    _write_config_fragment(config_dir, "ui.toml", 'theme = "before"\n')
    await process.build_unified_read_context(options)

    _write_config_fragment(config_dir, "ui.toml", 'theme = "after-the-edit"\n')
    context = await process.build_unified_read_context(options)

    assert builds.count == 2
    assert context.config.theme == "after-the-edit"


@pytest.mark.asyncio
async def test_a_project_config_created_above_the_cwd_rebuilds(
    tmp_path: Path, process: runtime_module.HarnessProcess, builds: _CountedBuilds
) -> None:
    cwd = tmp_path / "repo" / "src"
    cwd.mkdir(parents=True)
    trusted_folders_manager.add_trusted(tmp_path / "repo")
    options = SessionOptions(cwd=str(cwd))
    await process.build_unified_read_context(options)

    _write_project_config(tmp_path / "repo")
    context = await process.build_unified_read_context(options)

    assert builds.count == 2
    assert context.config.theme == "project"


@pytest.mark.asyncio
async def test_trusting_the_project_config_rebuilds(
    tmp_path: Path, process: runtime_module.HarnessProcess
) -> None:
    _write_project_config(tmp_path)
    options = SessionOptions(cwd=str(tmp_path))
    untrusted = await process.build_unified_read_context(options)

    trusted_folders_manager.add_trusted(tmp_path)
    trusted = await process.build_unified_read_context(options)

    assert untrusted.config.theme != "project"
    assert trusted.config.theme == "project"


@pytest.mark.asyncio
async def test_an_environment_change_rebuilds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: runtime_module.HarnessProcess,
) -> None:
    options = SessionOptions(cwd=str(tmp_path))
    await process.build_unified_read_context(options)

    monkeypatch.setenv("VIBE_THEME", "from-the-environment")
    context = await process.build_unified_read_context(options)

    assert context.config.theme == "from-the-environment"


class _RacingEnviron(MutableMapping[str, str]):
    """``os.environ`` while GitPython runs git on another thread on Windows: it
    deleted ``NoDefaultCurrentDirectoryInExePath`` after a reader listed it.
    """

    _DELETED = "NODEFAULTCURRENTDIRECTORYINEXEPATH"

    def __init__(self, data: MutableMapping[str, str]) -> None:
        self._data = dict(data)

    def __iter__(self) -> Iterator[str]:
        return iter([*self._data, self._DELETED])

    def __len__(self) -> int:
        return len(self._data) + 1

    def __getitem__(self, name: str) -> str:
        return self._data[name]

    def __setitem__(self, name: str, value: str) -> None:
        self._data[name] = value

    def __delitem__(self, name: str) -> None:
        del self._data[name]

    def copy(self) -> dict[str, str]:
        return dict(self)


@pytest.mark.asyncio
async def test_a_variable_deleted_on_another_thread_does_not_fail_the_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: runtime_module.HarnessProcess,
) -> None:
    # A nested variable, as Desktop sets, parses on every build.
    monkeypatch.setenv("VIBE_SESSION_LOGGING__GENERATE_TITLES", "false")
    monkeypatch.setenv("VIBE_THEME", "from-the-environment")
    monkeypatch.setattr(os, "environ", _RacingEnviron(os.environ))

    context = await process.build_unified_read_context(
        SessionOptions(cwd=str(tmp_path))
    )

    assert context.config.theme == "from-the-environment"
    assert context.config.session_logging.generate_titles is False
    # What a command or a client's session starts from reads it too.
    assert session_environ()["VIBE_THEME"] == "from-the-environment"
    assert SessionEnvironment.from_client({}).settings_variables() == {}


@pytest.mark.asyncio
async def test_a_key_setup_saves_does_not_rebuild(
    tmp_path: Path, builds: _CountedBuilds, process: runtime_module.HarnessProcess
) -> None:
    """*Prepare*: A private server (no client environment) that built a read.
    *Do*: Setup saves a key: it holds it in the process and writes ``.env``.
      Read again.
    *Assert*: One build: the inputs are the process's variables, not the
      children's base, which adds the held key and what ``.env`` holds now.
    """
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils import api_keys

    # Prepare
    options = SessionOptions(cwd=str(tmp_path))
    await process.build_unified_read_context(options)

    # Do
    api_keys.hold_process_api_key("QA_SAVED_API_KEY", "held")
    try:
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        GLOBAL_ENV_FILE.path.write_text("QA_SAVED_API_KEY=saved\n", encoding="utf-8")
        await process.build_unified_read_context(options)
    finally:
        api_keys.release_process_api_key("QA_SAVED_API_KEY")

    # Assert
    assert builds.count == 1


@pytest.mark.asyncio
async def test_a_process_wide_setting_change_rebuilds_a_client_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    builds: _CountedBuilds,
    process: runtime_module.HarnessProcess,
) -> None:
    """*Prepare*: A shared server that built a read for a client.
    *Do*: Change a process-wide setting in the process's environment (the
      client's own value of it is never read), then read again for the client.
    *Assert*: Two builds: the inputs hold the setting the build reads.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    monkeypatch.delenv("VIBE_ENABLE_SYSTEM_TRUST_STORE", raising=False)
    options = SessionOptions(cwd=str(tmp_path))
    client = SessionEnvironment.from_client({
        "PATH": "/bin",
        "VIBE_ENABLE_SYSTEM_TRUST_STORE": "false",
    })
    with using_session_environment(client):
        await process.build_unified_read_context(options)

        # Do
        monkeypatch.setenv("VIBE_ENABLE_SYSTEM_TRUST_STORE", "true")
        await process.build_unified_read_context(options)

    # Assert
    assert builds.count == 2


@pytest.mark.asyncio
async def test_a_new_org_config_the_process_holds_rebuilds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    org_server: FakeOrgConfigServer,
    process_services: ProcessServices,
    process: runtime_module.HarnessProcess,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "a-key")
    options = SessionOptions(cwd=str(tmp_path))
    before = await process.build_unified_read_context(options)

    org_server.serve('default_approval_policy = "ask"\n')
    await process_services.org_config.refresh(
        OrgConfigService.key_for_config(before.config)
    )
    after = await process.build_unified_read_context(options)

    assert before.config.default_approval_policy != "ask"
    assert after.config.default_approval_policy == "ask"


@pytest.mark.asyncio
async def test_another_credential_rebuilds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: runtime_module.HarnessProcess,
    builds: _CountedBuilds,
) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "first-key")
    options = SessionOptions(cwd=str(tmp_path))
    await process.build_unified_read_context(options)

    with session_credentials({"MISTRAL_API_KEY": "second-key"}):
        await process.build_unified_read_context(options)

    assert builds.count == 2


@pytest.mark.asyncio
async def test_other_cwds_and_overrides_build_their_own(
    tmp_path: Path, process: runtime_module.HarnessProcess, builds: _CountedBuilds
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    await process.build_unified_read_context(SessionOptions(cwd=str(tmp_path / "a")))
    await process.build_unified_read_context(SessionOptions(cwd=str(tmp_path / "b")))
    await process.build_unified_read_context(
        SessionOptions(cwd=str(tmp_path / "a"), disabled_tools=["bash"])
    )

    assert builds.count == 3


@pytest.mark.asyncio
async def test_reads_arriving_together_share_one_build(
    tmp_path: Path, process: runtime_module.HarnessProcess, builds: _CountedBuilds
) -> None:
    options = SessionOptions(cwd=str(tmp_path))

    contexts = await asyncio.gather(
        *(process.build_unified_read_context(options) for _ in range(5))
    )

    assert builds.count == 1
    assert len({id(context.config_orchestrator) for context in contexts}) == 5


class _CountedCacheBuilds:
    def __init__(
        self, harness_files: HarnessFilesManager, *, credentials: Any = None
    ) -> None:
        self.count = 0
        self._harness_files = harness_files
        self._credentials = credentials
        self.pre_org_api_key_env_var: str | None = None
        self.release: asyncio.Event | None = None
        self.fail = False

    async def __call__(self) -> BuiltSessionConfig:
        self.count += 1
        if self.release is not None:
            await self.release.wait()
        if self.fail:
            raise RuntimeError("build failed")
        orchestrator = await build_default_orchestrator(
            harness_files=self._harness_files
        )
        pre_org_config = orchestrator.config
        if self.pre_org_api_key_env_var is not None:
            pre_org_config = pre_org_config.model_copy(
                update={
                    "providers": [
                        provider.model_copy(
                            update={"api_key_env_var": self.pre_org_api_key_env_var}
                        )
                        for provider in pre_org_config.providers
                    ]
                }
            )
        return BuiltSessionConfig(
            orchestrator,
            pre_org_config=pre_org_config,
            org_config_key=OrgConfigService.key_for_config(
                pre_org_config, self._credentials
            ),
            org_config_tried=None,
            org_config_failure=None,
        )


@pytest.mark.asyncio
async def test_a_build_older_than_the_backstop_is_rebuilt(tmp_path: Path) -> None:
    now = 0.0
    cache = SessionConfigCache(clock=lambda: now)
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(tmp_path, {}, org_config=True)
    build = _CountedCacheBuilds(harness_files)

    await cache.get(key, harness_files, None, build)
    now = 60.0
    await cache.get(key, harness_files, None, build)
    now = 3600.0
    await cache.get(key, harness_files, None, build)

    assert build.count == 2


@pytest.mark.asyncio
async def test_another_credential_for_the_provider_before_the_org_config_rebuilds(
    tmp_path: Path,
) -> None:
    # The org config moved the Mistral provider to another key: the org config
    # itself is held under the key from before it applied.
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(tmp_path, {}, org_config=True)
    build = _CountedCacheBuilds(harness_files)
    build.pre_org_api_key_env_var = "PRE_ORG_MISTRAL_API_KEY"

    with session_credentials({"PRE_ORG_MISTRAL_API_KEY": "first-account"}):
        await cache.get(key, harness_files, None, build)
    with session_credentials({"PRE_ORG_MISTRAL_API_KEY": "second-account"}):
        await cache.get(key, harness_files, None, build)

    assert build.count == 2


def _gated_cache(
    tmp_path: Path,
) -> tuple[
    SessionConfigCache, HarnessFilesManager, SessionConfigKey, _CountedCacheBuilds
]:
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    build = _CountedCacheBuilds(harness_files)
    build.release = asyncio.Event()
    return (
        SessionConfigCache(),
        harness_files,
        SessionConfigKey.of(tmp_path, {}, org_config=True),
        build,
    )


@pytest.mark.asyncio
async def test_a_failed_build_fails_every_waiter_and_is_not_kept(
    tmp_path: Path,
) -> None:
    cache, harness_files, key, build = _gated_cache(tmp_path)
    build.fail = True
    waiting = [
        asyncio.create_task(cache.get(key, harness_files, None, build))
        for _ in range(2)
    ]
    await asyncio.sleep(0)
    assert build.release is not None
    build.release.set()

    results = await asyncio.gather(*waiting, return_exceptions=True)
    build.fail = False
    await cache.get(key, harness_files, None, build)

    assert [type(result) for result in results] == [RuntimeError, RuntimeError]
    assert build.count == 2


@pytest.mark.asyncio
async def test_a_reader_that_stops_waiting_does_not_stop_the_others(
    tmp_path: Path,
) -> None:
    cache, harness_files, key, build = _gated_cache(tmp_path)
    leaving = asyncio.create_task(cache.get(key, harness_files, None, build))
    staying = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)

    leaving.cancel()
    assert build.release is not None
    build.release.set()
    built = await staying

    assert leaving.cancelled()
    assert built.config_orchestrator is not None
    assert build.count == 1


@pytest.mark.asyncio
async def test_a_read_after_an_input_changed_does_not_join_the_earlier_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache, harness_files, key, build = _gated_cache(tmp_path)
    before = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)

    monkeypatch.setenv("VIBE_THEME", "changed-while-building")
    after = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)
    assert build.release is not None
    build.release.set()
    await asyncio.gather(before, after)
    await cache.get(key, harness_files, None, build)

    assert build.count == 2


@pytest.mark.asyncio
async def test_multiplexed_channels_and_host_handler_share_one_session_config_cache(
    tmp_path: Path, process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch
) -> None:
    import vibe.app_server._host as host_module

    build_count = 0
    runtime_build = runtime_module.build_session_orchestrator
    host_build = host_module.build_session_orchestrator

    async def counted_runtime(*args: Any, **kwargs: Any) -> Any:
        nonlocal build_count
        build_count += 1
        return await runtime_build(*args, **kwargs)

    async def counted_host(*args: Any, **kwargs: Any) -> Any:
        nonlocal build_count
        build_count += 1
        return await host_build(*args, **kwargs)

    monkeypatch.setattr(runtime_module, "build_session_orchestrator", counted_runtime)
    monkeypatch.setattr(host_module, "build_session_orchestrator", counted_host)

    channel_a = runtime_module.HarnessProcess(services=process_services)
    channel_b = runtime_module.HarnessProcess(services=process_services)

    assert not hasattr(channel_a, "_session_configs")
    assert not hasattr(channel_a.host_handler, "_worktree_limit_configs")
    assert channel_a.host_handler._session_configs is process_services.session_configs
    assert channel_b.host_handler._session_configs is process_services.session_configs

    options = SessionOptions(cwd=str(tmp_path))
    await channel_a.build_unified_read_context(options)
    await channel_b.build_unified_read_context(options)
    await channel_a.host_handler._load_orchestrator(
        channel_a.host_handler._session_files(str(tmp_path))
    )
    await channel_b.host_handler._load_orchestrator(
        channel_b.host_handler._session_files(str(tmp_path))
    )

    assert build_count == 1


@pytest.mark.asyncio
async def test_multi_account_channels_in_same_cwd_are_isolated_without_thrashing(
    tmp_path: Path, process_services: ProcessServices, builds: _CountedBuilds
) -> None:

    channel_a = runtime_module.HarnessProcess(services=process_services)
    channel_b = runtime_module.HarnessProcess(services=process_services)
    channel_a.credentials.bind(
        lambda _env: ApiKeyPlatformCredentialProvider.from_api_key("account-a-key")
    )
    channel_b.credentials.bind(
        lambda _env: ApiKeyPlatformCredentialProvider.from_api_key("account-b-key")
    )
    options = SessionOptions(cwd=str(tmp_path))

    await channel_a.build_unified_read_context(options)
    await channel_b.build_unified_read_context(options)
    await channel_a.build_unified_read_context(options)
    await channel_b.build_unified_read_context(options)

    assert builds.count == 2


@pytest.mark.asyncio
async def test_session_only_trust_does_not_leak_to_untrusted_channel(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    _write_project_config(tmp_path)
    trusted_files = HarnessFilesManager(
        sources=("user", "project"), trust_store=trusted_folders_manager.for_session()
    )
    untrusted_files = HarnessFilesManager(
        sources=("user", "project"), trust_store=trusted_folders_manager.for_session()
    )
    channel_trusted = runtime_module.HarnessProcess(
        services=process_services, harness_files=trusted_files
    )
    channel_untrusted = runtime_module.HarnessProcess(
        services=process_services, harness_files=untrusted_files
    )

    trusted_ctx = await channel_trusted.build_unified_read_context(
        SessionOptions(cwd=str(tmp_path), trust_workspace=True)
    )
    untrusted_ctx = await channel_untrusted.build_unified_read_context(
        SessionOptions(cwd=str(tmp_path), trust_workspace=False)
    )

    assert trusted_ctx.config.theme == "project"
    assert untrusted_ctx.config.theme != "project"


@pytest.mark.asyncio
async def test_sources_and_user_config_are_isolated_in_shared_cache(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    _write_project_config(tmp_path)
    trusted_folders_manager.add_trusted(tmp_path)

    user_only = runtime_module.HarnessProcess(
        services=process_services, harness_files=HarnessFilesManager(sources=("user",))
    )
    with_project = runtime_module.HarnessProcess(
        services=process_services,
        harness_files=HarnessFilesManager(sources=("user", "project")),
    )
    supplied_a = runtime_module.HarnessProcess(
        services=process_services,
        harness_files=HarnessFilesManager(sources=("user",)),
        user_config={"theme": "nord"},
    )
    supplied_b = runtime_module.HarnessProcess(
        services=process_services,
        harness_files=HarnessFilesManager(sources=("user",)),
        user_config={"theme": "gruvbox"},
    )

    opts = SessionOptions(cwd=str(tmp_path))
    ctx_user = await user_only.build_unified_read_context(opts)
    ctx_project = await with_project.build_unified_read_context(opts)
    ctx_a = await supplied_a.build_unified_read_context(opts)
    ctx_b = await supplied_b.build_unified_read_context(opts)

    assert ctx_user.config.theme != "project"
    assert ctx_project.config.theme == "project"
    assert ctx_a.config.theme == "nord"
    assert ctx_b.config.theme == "gruvbox"


@pytest.mark.asyncio
async def test_invalidate_principal_evicts_cached_and_in_flight_without_affecting_others(
    tmp_path: Path,
) -> None:
    from vibe.core.platform_auth._api_key import api_key_principal

    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    creds_a = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key("key-a")
    creds_b = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key("key-b")
    principal_a = api_key_principal("key-a")

    key_a = SessionConfigKey.of(
        tmp_path, {}, org_config=True, harness_files=harness_files, credentials=creds_a
    )
    key_b = SessionConfigKey.of(
        tmp_path, {}, org_config=True, harness_files=harness_files, credentials=creds_b
    )
    build_a = _CountedCacheBuilds(harness_files, credentials=creds_a)
    build_b = _CountedCacheBuilds(harness_files, credentials=creds_b)

    await cache.get(key_a, harness_files, None, build_a, creds_a)
    await cache.get(key_b, harness_files, None, build_b, creds_b)
    assert build_a.count == 1
    assert build_b.count == 1

    cache.invalidate_principal(principal_a)
    await cache.get(key_b, harness_files, None, build_b, creds_b)
    assert build_b.count == 1

    build_a.release = asyncio.Event()
    in_flight = asyncio.create_task(
        cache.get(key_a, harness_files, None, build_a, creds_a)
    )
    await asyncio.sleep(0)
    cache.invalidate_principal(principal_a)
    build_a.release.set()
    await in_flight
    assert build_a.count == 2

    build_a.release = None
    await cache.get(key_a, harness_files, None, build_a, creds_a)
    assert build_a.count == 3
    await cache.get(key_b, harness_files, None, build_b, creds_b)
    assert build_b.count == 1


@pytest.mark.asyncio
async def test_concurrent_cold_principal_none_channels_do_not_coalesce(
    tmp_path: Path,
) -> None:
    from vibe.core.platform_auth import (
        PlatformCredentialIdentity,
        PlatformCredentialRequired,
        PlatformCredentialTarget,
    )

    class _ColdProvider:
        def __init__(self, principal: str) -> None:
            self._resolved_principal = principal
            self._principal: str | None = None

        def has_credential(self) -> bool:
            return True

        def cached_principal(self) -> str | None:
            return self._principal

        async def resolve(self, target: PlatformCredentialTarget) -> Any:
            del target
            return PlatformCredentialRequired(reason="missing")

        async def reject(
            self,
            target: PlatformCredentialTarget,
            *,
            observed: PlatformCredentialIdentity,
            reason: Any,
        ) -> Any:
            del target, observed, reason
            return PlatformCredentialRequired(reason="rejected")

    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    prov_a = _ColdProvider("oidc:v1:acct-a")
    prov_b = _ColdProvider("oidc:v1:acct-b")
    creds_a = lambda _env: prov_a
    creds_b = lambda _env: prov_b

    key_a = SessionConfigKey.of(
        tmp_path, {}, org_config=True, harness_files=harness_files, credentials=creds_a
    )
    key_b = SessionConfigKey.of(
        tmp_path, {}, org_config=True, harness_files=harness_files, credentials=creds_b
    )
    assert key_a.principal is None
    assert key_b.principal is None

    release_a = asyncio.Event()
    started_a = asyncio.Event()

    async def build_for(
        provider: _ColdProvider, theme: str, gate: asyncio.Event | None
    ) -> BuiltSessionConfig:
        if gate is not None:
            started_a.set()
            await gate.wait()
        provider._principal = provider._resolved_principal
        orch = await build_default_orchestrator(
            {"theme": theme}, harness_files=harness_files
        )
        return BuiltSessionConfig(
            orch,
            pre_org_config=orch.config,
            org_config_key=OrgConfigService.key_for_config(
                orch.config, lambda _e: provider
            ),
            org_config_tried=None,
            org_config_failure=None,
        )

    task_a = asyncio.create_task(
        cache.get(
            key_a,
            harness_files,
            None,
            lambda: build_for(prov_a, "nord", release_a),
            creds_a,
        )
    )
    await started_a.wait()
    task_b = asyncio.create_task(
        cache.get(
            key_b,
            harness_files,
            None,
            lambda: build_for(prov_b, "gruvbox", None),
            creds_b,
        )
    )
    built_b = await task_b
    release_a.set()
    built_a = await task_a

    assert built_a.config_orchestrator.config.theme == "nord"
    assert built_b.config_orchestrator.config.theme == "gruvbox"


@pytest.mark.asyncio
async def test_mid_flight_layers_version_change_starts_fresh_build(
    tmp_path: Path,
) -> None:
    from vibe.app_server._experiments_service import ExperimentsService

    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=True, harness_files=harness_files
    )
    from vibe.core.identity_cache import IdentityCache
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    experiments = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
    )
    build = _CountedCacheBuilds(harness_files)
    build.release = asyncio.Event()
    try:
        before = asyncio.create_task(
            cache.get(key, harness_files, None, build, experiments=experiments)
        )
        await asyncio.sleep(0)
        experiments.invalidate_principal(None)
        after = asyncio.create_task(
            cache.get(key, harness_files, None, build, experiments=experiments)
        )
        await asyncio.sleep(0)
        build.release.set()
        await asyncio.gather(before, after)

        assert build.count == 2
    finally:
        await experiments.close()


@pytest.mark.asyncio
async def test_ensured_store_does_not_stamp_post_build_layers_version(
    tmp_path: Path,
) -> None:
    from vibe.app_server._experiments_service import ExperimentsService

    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=True, harness_files=harness_files
    )
    from vibe.core.identity_cache import IdentityCache
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    experiments = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
    )
    build = _CountedCacheBuilds(harness_files)
    try:
        snapshot = cache.begin_build(harness_files, experiments=experiments)
        built = await build()
        experiments.invalidate_principal(None)
        cache.store(key, snapshot, built, experiments=experiments)

        # Because layers_version advanced during build, the stale build must not be served.
        assert (
            await cache.peek(key, harness_files, None, experiments=experiments) is None
        )
    finally:
        await experiments.close()


@pytest.mark.asyncio
async def test_custom_api_key_env_var_reuses_cached_entry(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    _write_user_config(
        config_dir,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "CUSTOM_MISTRAL_KEY",
                "backend": "mistral",
            }
        ],
    )
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    build = _CountedCacheBuilds(harness_files)

    with session_credentials({"CUSTOM_MISTRAL_KEY": "custom-secret"}):
        key = SessionConfigKey.of(
            tmp_path, {}, org_config=True, harness_files=harness_files
        )
        assert key.principal is None
        await cache.get(key, harness_files, None, build)
        await cache.get(key, harness_files, None, build)

    assert build.count == 1


@pytest.mark.asyncio
async def test_other_account_layer_refresh_or_invalidation_does_not_rebuild_session_config(
    tmp_path: Path,
) -> None:
    from tests.stubs.process_services import (
        FakeModelCatalogServer,
        fake_process_services,
        runnable_catalog,
    )
    from vibe.app_server._model_catalog_service import (
        ModelCatalogKey,
        ModelCatalogService,
    )
    from vibe.core.platform_auth._api_key import api_key_principal

    class _MemoryStore:
        def load(self, _key: Any) -> None:
            return None

        def save(self, _key: Any, _entry: Any) -> None:
            pass

    catalog_server = FakeModelCatalogServer(answers=[runnable_catalog("m1")])
    services = fake_process_services(model_catalog_server=catalog_server)
    mem_catalog = ModelCatalogService(
        fetch=lambda api_base, creds: catalog_server.fetch(api_base, creds),
        store=_MemoryStore(),  # type: ignore[arg-type]
    )
    object.__setattr__(services, "model_catalog", mem_catalog)
    try:
        harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
        cred_a = ApiKeyPlatformCredentialProvider.from_api_key("iso-key-a")
        cred_b = ApiKeyPlatformCredentialProvider.from_api_key("iso-key-b")
        factory_a = lambda _env: cred_a
        factory_b = lambda _env: cred_b
        principal_a = api_key_principal("iso-key-a")

        key_a = SessionConfigKey.of(
            tmp_path,
            {},
            org_config=True,
            harness_files=harness_files,
            credentials=factory_a,
        )
        key_b = SessionConfigKey.of(
            tmp_path,
            {},
            org_config=True,
            harness_files=harness_files,
            credentials=factory_b,
        )
        build_a = _CountedCacheBuilds(harness_files, credentials=factory_a)
        build_b = _CountedCacheBuilds(harness_files, credentials=factory_b)

        await services.session_configs.get(
            key_a,
            harness_files,
            None,
            build_a,
            factory_a,
            experiments=services.experiments,
            model_catalog=services.model_catalog,
        )
        await services.session_configs.get(
            key_b,
            harness_files,
            None,
            build_b,
            factory_b,
            experiments=services.experiments,
            model_catalog=services.model_catalog,
        )
        assert build_a.count == 1
        assert build_b.count == 1

        # Account A refreshes its model catalog and invalidates its account.
        await services.model_catalog.ensure(
            ModelCatalogKey(principal_a, "https://api.mistral.ai/v1", cred_a)
        )
        services.invalidate_account(principal_a)

        # Account B's cached session config must NOT be invalidated or rebuilt.
        await services.session_configs.get(
            key_b,
            harness_files,
            None,
            build_b,
            factory_b,
            experiments=services.experiments,
            model_catalog=services.model_catalog,
        )
        assert build_b.count == 1
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_cold_disk_model_catalog_hydration_still_caches_first_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.stubs.process_services import runnable_catalog
    from vibe.app_server._cached_layers import apply_cached_layers
    from vibe.app_server._model_catalog_service import (
        DiskModelCatalogStore,
        ModelCatalogKey,
        ModelCatalogService,
    )
    from vibe.core.platform_auth._api_key import api_key_principal
    from vibe.core.utils.remote_cache import Cached

    monkeypatch.setenv("MISTRAL_API_KEY", "cold-disk-cat-key")
    cred = ApiKeyPlatformCredentialProvider.from_api_key("cold-disk-cat-key")
    factory = lambda _env: cred
    principal = api_key_principal("cold-disk-cat-key")

    store = DiskModelCatalogStore()
    cat_key = ModelCatalogKey(principal, "https://api.mistral.ai/v1", cred)
    store.save(cat_key, Cached(runnable_catalog("m1"), stored_at=1_000_000_000_000.0))

    catalog_service = ModelCatalogService(store=store)
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    builds = 0

    async def build() -> BuiltSessionConfig:
        nonlocal builds
        builds += 1
        orch = await build_default_orchestrator(
            {"enable_model_catalog": True}, harness_files=harness_files
        )
        pre_org = orch.config
        org_key, tried, failure = await apply_cached_layers(
            orch, None, factory, model_catalog=catalog_service
        )
        return BuiltSessionConfig(orch, pre_org, org_key, tried, failure)

    try:
        key = SessionConfigKey.of(
            tmp_path,
            {"enable_model_catalog": True},
            org_config=False,
            harness_files=harness_files,
            credentials=factory,
        )
        await cache.get(
            key, harness_files, None, build, factory, model_catalog=catalog_service
        )
        await cache.get(
            key, harness_files, None, build, factory, model_catalog=catalog_service
        )
        assert builds == 1
    finally:
        await catalog_service.close()


@pytest.mark.asyncio
async def test_ensured_session_config_preserves_ensure_failure_between_load_and_ensure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.stubs.process_services import FakeOrgConfigServer, fake_process_services
    from vibe.app_server._runtime import HarnessProcess, OrgConfigSource, SessionOptions
    from vibe.core.config.admin_config import AdminConfigApplyResult, AdminConfigOutcome

    monkeypatch.setenv("MISTRAL_API_KEY", "ensured-fail-key")
    org_server = FakeOrgConfigServer(answers=['theme = "nord"\n'])
    services = fake_process_services(org_server=org_server)
    process = HarnessProcess(services=services)
    opts = SessionOptions(cwd=str(tmp_path))
    try:
        first = await process._build_session_config(
            opts, org_config=OrgConfigSource.ENSURED
        )
        assert first.config_orchestrator.config.theme == "nord"
        assert first.org_config.fetch_outcome is None

        failure = AdminConfigApplyResult(AdminConfigOutcome.FETCH_FAILED, error="boom")
        real_ensure = services.org_config.ensure
        ensure_calls = 0

        async def failing_ensure(key: Any) -> AdminConfigApplyResult | None:
            nonlocal ensure_calls
            ensure_calls += 1
            services.org_config.invalidate_principal(key.principal if key else None)
            return failure

        monkeypatch.setattr(services.org_config, "ensure", failing_ensure)

        second = await process._build_session_config(
            opts, org_config=OrgConfigSource.ENSURED
        )
        assert second.org_config.fetch_outcome == failure
        assert ensure_calls == 1
        monkeypatch.setattr(services.org_config, "ensure", real_ensure)
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_ensured_session_config_rebuilds_when_ensure_fetches_new_org_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.stubs.process_services import FakeOrgConfigServer, fake_process_services
    from vibe.app_server._org_config_service import ORG_CONFIG_POLICY
    from vibe.app_server._runtime import HarnessProcess, OrgConfigSource, SessionOptions

    monkeypatch.setenv("MISTRAL_API_KEY", "ensured-change-key")
    now = [100_000.0]
    org_server = FakeOrgConfigServer(
        answers=['theme = "nord"\n', 'theme = "dracula"\n']
    )
    services = fake_process_services(org_server=org_server, clock=lambda: now[0])
    process = HarnessProcess(services=services)
    opts = SessionOptions(cwd=str(tmp_path))
    try:
        first = await process._build_session_config(
            opts, org_config=OrgConfigSource.ENSURED
        )
        assert first.config_orchestrator.config.theme == "nord"

        real_ensure = services.org_config.ensure
        flipped = False

        async def expiring_ensure(key: Any) -> Any:
            nonlocal flipped
            if not flipped and key is not None:
                flipped = True
                now[0] += ORG_CONFIG_POLICY.max_age_s + 1
                services.org_config.invalidate_principal(key.principal)
            return await real_ensure(key)

        monkeypatch.setattr(services.org_config, "ensure", expiring_ensure)

        second = await process._build_session_config(
            opts, org_config=OrgConfigSource.ENSURED
        )
        assert second.config_orchestrator.config.theme == "dracula"
        assert second.org_config.fetch_outcome is None
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_custom_api_key_env_var_invalidation_drops_in_flight_with_default_key_set(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.core.platform_auth._api_key import api_key_principal

    monkeypatch.setenv("MISTRAL_API_KEY", "default-key")
    monkeypatch.setenv("CUSTOM_MISTRAL_KEY", "custom-key")
    _write_user_config(
        config_dir,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "CUSTOM_MISTRAL_KEY",
                "backend": "mistral",
            }
        ],
    )
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files
    )
    assert key.principal == api_key_principal("default-key")

    build = _CountedCacheBuilds(harness_files)
    build.release = asyncio.Event()
    first = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)

    cache.invalidate_principal(api_key_principal("custom-key"))
    second = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)
    build.release.set()
    await asyncio.gather(first, second)

    assert build.count == 2


@pytest.mark.asyncio
async def test_custom_api_key_env_var_layer_update_starts_fresh_flight(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server._experiments_service import ExperimentsService
    from vibe.core.platform_auth._api_key import api_key_principal

    monkeypatch.setenv("MISTRAL_API_KEY", "default-key-2")
    monkeypatch.setenv("CUSTOM_MISTRAL_KEY", "custom-key-2")
    _write_user_config(
        config_dir,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "CUSTOM_MISTRAL_KEY",
                "backend": "mistral",
            }
        ],
    )
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files
    )
    from vibe.core.identity_cache import IdentityCache
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    experiments = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
    )
    build = _CountedCacheBuilds(harness_files)
    build.release = asyncio.Event()
    try:
        first = asyncio.create_task(
            cache.get(key, harness_files, None, build, experiments=experiments)
        )
        await asyncio.sleep(0)
        experiments.invalidate_principal(api_key_principal("custom-key-2"))
        second = asyncio.create_task(
            cache.get(key, harness_files, None, build, experiments=experiments)
        )
        await asyncio.sleep(0)
        build.release.set()
        await asyncio.gather(first, second)

        assert build.count == 2
    finally:
        await experiments.close()


@pytest.mark.asyncio
async def test_process_services_close_cancels_in_flight_session_config_builds(
    tmp_path: Path,
) -> None:
    from tests.stubs.process_services import fake_process_services

    services = fake_process_services()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files
    )
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def slow_build() -> BuiltSessionConfig:
        entered.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        raise AssertionError("unreachable")

    waiter = asyncio.create_task(
        services.session_configs.get(key, harness_files, None, slow_build)
    )
    await entered.wait()
    # Even if invalidated out of _flights before close(), close() still cancels it.
    services.session_configs.invalidate_principal(None)
    await services.close()
    assert cancelled.is_set()
    with pytest.raises(asyncio.CancelledError):
        await waiter


@pytest.mark.asyncio
async def test_cold_disk_held_eval_hydration_bumps_experiments_version_and_rebuilds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server._cached_layers import apply_cached_layers
    from vibe.app_server._experiments_service import (
        DiskHeldEvalStore,
        ExperimentsKey,
        ExperimentsService,
        HeldEval,
    )
    from vibe.core.experiments.models import EvalResponse
    from vibe.core.identity_cache import IdentityCache
    from vibe.core.telemetry.types import LaunchContext
    from vibe.core.utils.remote_cache import Cached
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    monkeypatch.setenv("MISTRAL_API_KEY", "cold-held-eval-key")
    cred = ApiKeyPlatformCredentialProvider.from_api_key("cold-held-eval-key")
    factory = lambda _env: cred

    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    base_orch = await build_default_orchestrator(
        {"enable_telemetry": True}, harness_files=harness_files
    )
    exp_key = await ExperimentsKey.of(
        base_orch.config,
        launch_context=LaunchContext(
            agent_entrypoint="cli",
            agent_version="1.0.0",
            client_name="vibe-cli",
            client_version="1.0.0",
        ),
        experiment_system_prompt_id=None,
        credentials=factory,
    )
    assert exp_key is not None

    # Save ONLY EXPERIMENT_HELD_EVAL_CACHE_FILE on disk (EXPERIMENT_EVAL_CACHE_FILE absent).
    resp = EvalResponse.model_validate({
        "features": {"vibe_cli_smart_approve": {"defaultValue": True}}
    })
    store = DiskHeldEvalStore()
    store.save(
        exp_key, Cached(HeldEval(resp, None, None), stored_at=1_000_000_000_000.0)
    )

    experiments = ExperimentsService(
        store=store,
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
    )
    cache = SessionConfigCache()
    builds = 0

    async def build() -> BuiltSessionConfig:
        nonlocal builds
        builds += 1
        orch = await build_default_orchestrator(
            {"enable_telemetry": True}, harness_files=harness_files
        )
        pre_org = orch.config
        org_key, tried, failure = await apply_cached_layers(
            orch, None, factory, model_catalog=None, experiments=experiments
        )
        return BuiltSessionConfig(orch, pre_org, org_key, tried, failure)

    try:
        key = SessionConfigKey.of(
            tmp_path,
            {"enable_telemetry": True},
            org_config=False,
            harness_files=harness_files,
            credentials=factory,
        )
        first = await cache.get(
            key, harness_files, None, build, factory, experiments=experiments
        )
        assert builds == 1
        assert experiments.version_for(exp_key.principal) == 0

        # Cold disk hydration of EXPERIMENT_HELD_EVAL_CACHE_FILE must bump version_for(principal)
        # so the next SessionConfigCache read rebuilds and applies the hydrated variants.
        loaded = await experiments.load(exp_key)
        assert loaded is not None
        assert experiments.version_for(exp_key.principal) > 0

        second = await cache.get(
            key, harness_files, None, build, factory, experiments=experiments
        )
        assert builds == 2
        assert first is not second
    finally:
        await experiments.close()


@pytest.mark.asyncio
async def test_custom_api_key_env_var_without_default_mistral_key_drops_stale_layer_flight(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server._experiments_service import ExperimentsService
    from vibe.core.identity_cache import IdentityCache
    from vibe.core.platform_auth._api_key import api_key_principal
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv("CUSTOM_MISTRAL_KEY", "only-custom-key")
    _write_user_config(
        config_dir,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "CUSTOM_MISTRAL_KEY",
                "backend": "mistral",
            }
        ],
    )
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files
    )
    assert key.principal is None

    experiments = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
    )
    build = _CountedCacheBuilds(harness_files)
    build.release = asyncio.Event()
    try:
        first = asyncio.create_task(
            cache.get(key, harness_files, None, build, experiments=experiments)
        )
        await asyncio.sleep(0)
        experiments.invalidate_principal(api_key_principal("only-custom-key"))
        second = asyncio.create_task(
            cache.get(key, harness_files, None, build, experiments=experiments)
        )
        await asyncio.sleep(0)
        build.release.set()
        await asyncio.gather(first, second)

        assert build.count == 2
    finally:
        await experiments.close()


@pytest.mark.asyncio
async def test_invalidate_principal_drops_in_flight_rebuild_for_cached_key_with_non_matching_key_principal(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.core.platform_auth._api_key import api_key_principal

    monkeypatch.setenv("MISTRAL_API_KEY", "default-key")
    monkeypatch.setenv("CUSTOM_VIBE_KEY", "custom-key")
    _write_user_config(
        config_dir,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "CUSTOM_VIBE_KEY",
                "backend": "mistral",
            }
        ],
    )
    now = [0.0]
    cache = SessionConfigCache(clock=lambda: now[0])
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files
    )
    custom_principal = api_key_principal("custom-key")
    assert key.principal == api_key_principal("default-key")
    assert key.principal != custom_principal

    build = _CountedCacheBuilds(harness_files)
    await cache.get(key, harness_files, None, build)
    assert build.count == 1
    assert key in cache._entries

    now[0] += 600.0
    build.release = asyncio.Event()
    rebuild = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)

    cache.invalidate_principal(custom_principal)
    assert key not in cache._entries

    post_invalidation = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)

    build.release.set()
    await asyncio.gather(rebuild, post_invalidation)

    assert build.count == 3
    assert key in cache._entries
    await cache.get(key, harness_files, None, build)
    assert build.count == 3


@pytest.mark.asyncio
async def test_ensured_session_config_rebuilds_when_org_config_evicted_between_ensure_and_load(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.stubs.process_services import FakeOrgConfigServer, fake_process_services
    from vibe.app_server._org_config_service import ORG_CONFIG_POLICY
    from vibe.app_server._runtime import HarnessProcess, OrgConfigSource, SessionOptions

    monkeypatch.setenv("MISTRAL_API_KEY", "ensured-empty-evict-key")
    now = [100_000.0]
    org_server = FakeOrgConfigServer(answers=["", 'theme = "dracula"\n'])
    services = fake_process_services(org_server=org_server, clock=lambda: now[0])
    process = HarnessProcess(services=services)
    opts = SessionOptions(cwd=str(tmp_path))
    try:
        first = await process._build_session_config(
            opts, org_config=OrgConfigSource.ENSURED
        )
        assert first.config_orchestrator.config.theme != "dracula"

        real_ensure = services.org_config.ensure
        evicted = False

        async def evicting_ensure(key: Any) -> Any:
            nonlocal evicted
            outcome = await real_ensure(key)
            if not evicted and key is not None:
                evicted = True
                now[0] += ORG_CONFIG_POLICY.max_age_s + 1
                services.org_config.invalidate_principal(key.principal)
            return outcome

        monkeypatch.setattr(services.org_config, "ensure", evicting_ensure)

        second = await process._build_session_config(
            opts, org_config=OrgConfigSource.ENSURED
        )
        assert second.config_orchestrator.config.theme == "dracula"
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_untracked_principal_none_build_does_not_overwrite_tracked_slot(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    _write_user_config(config_dir)
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)

    class _UnresolvedProvider:
        def has_credential(self) -> bool:
            return False

        def cached_principal(self) -> str | None:
            return None

        async def resolve(self, target: Any) -> Any:
            raise AssertionError(f"unexpected resolve({target})")

        async def reject(self, target: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"unexpected reject({target})")

    provider_a = _UnresolvedProvider()
    provider_b = _UnresolvedProvider()
    creds_a: Any = lambda _env: provider_a
    creds_b: Any = lambda _env: provider_b

    key_a = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files, credentials=creds_a
    )
    key_b = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files, credentials=creds_b
    )
    assert key_a == key_b and key_a.principal is None

    build_a = _CountedCacheBuilds(harness_files, credentials=creds_a)
    build_b = _CountedCacheBuilds(harness_files, credentials=creds_b)
    build_a.release = asyncio.Event()
    build_b.release = asyncio.Event()

    task_a = asyncio.create_task(
        cache.get(key_a, harness_files, None, build_a, creds_a)
    )
    await asyncio.sleep(0)
    # Concurrent second principal=None channel takes the untracked path (track_flight=False).
    task_b = asyncio.create_task(
        cache.get(key_b, harness_files, None, build_b, creds_b)
    )
    await asyncio.sleep(0)

    # First release tracked build_a so it stores into key_a, then release untracked build_b.
    build_a.release.set()
    await task_a
    stored_a = cache._entries.get(key_a)
    assert stored_a is not None

    build_b.release.set()
    await task_b
    # Untracked principal=None build_b must NOT overwrite the tracked principal=None slot.
    assert cache._entries.get(key_a) is stored_a


@pytest.mark.asyncio
async def test_per_call_credential_factory_invalidation_for_account_a_keeps_account_b_in_flight_build(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server._experiments_service import ExperimentsService
    from vibe.core.identity_cache import IdentityCache
    from vibe.setup.auth.whoami import HttpAccountGateway, SharedAccountGateway

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    _write_user_config(config_dir)
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)

    class _PerCallProvider:
        def __init__(self, principal: str) -> None:
            self._principal = principal

        def has_credential(self) -> bool:
            return True

        def cached_principal(self) -> str | None:
            return self._principal

        async def resolve(self, target: Any) -> Any:
            raise AssertionError(f"unexpected resolve({target})")

        async def reject(self, target: Any, **kwargs: Any) -> Any:
            raise AssertionError(f"unexpected reject({target})")

    principal_a = "user:account-a"
    principal_b = "user:account-b"
    # Fresh provider object per call, matching Desktop's per-call credential factory.
    creds_b: Any = lambda _env: _PerCallProvider(principal_b)

    key_b = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files, credentials=creds_b
    )
    assert key_b.principal == principal_b

    experiments = ExperimentsService(
        identity=IdentityCache(),
        account_reads=SharedAccountGateway(HttpAccountGateway()),
    )
    build_b = _CountedCacheBuilds(harness_files, credentials=creds_b)
    build_b.release = asyncio.Event()
    try:
        first_b = asyncio.create_task(
            cache.get(
                key_b, harness_files, None, build_b, creds_b, experiments=experiments
            )
        )
        await asyncio.sleep(0)

        cache.invalidate_principal(principal_a)
        experiments.invalidate_principal(principal_a)

        second_b = asyncio.create_task(
            cache.get(
                key_b, harness_files, None, build_b, creds_b, experiments=experiments
            )
        )
        await asyncio.sleep(0)

        build_b.release.set()
        await asyncio.gather(first_b, second_b)
        assert build_b.count == 1
        assert key_b in cache._entries

        await cache.get(
            key_b, harness_files, None, build_b, creds_b, experiments=experiments
        )
        assert build_b.count == 1
    finally:
        await experiments.close()
        await cache.close()


@pytest.mark.asyncio
async def test_join_or_build_retry_refreshes_inputs_and_clock_after_invalidated_flight(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.core.platform_auth._api_key import api_key_principal

    monkeypatch.setenv("MISTRAL_API_KEY", "default-key")
    monkeypatch.setenv("CUSTOM_VIBE_KEY", "custom-key")
    _write_user_config(
        config_dir,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "CUSTOM_VIBE_KEY",
                "backend": "mistral",
            }
        ],
    )
    now = [100.0]
    cache = SessionConfigCache(clock=lambda: now[0])
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files
    )

    build = _CountedCacheBuilds(harness_files)
    build.release = asyncio.Event()
    first = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)

    cache.invalidate_principal(api_key_principal("custom-key"))
    second = asyncio.create_task(cache.get(key, harness_files, None, build))
    await asyncio.sleep(0)

    monkeypatch.setenv("UNRELATED_ENV_CHANGE", "v2")
    now[0] = 500.0
    build.release.set()
    await asyncio.gather(first, second)

    assert build.count == 2
    await cache.get(key, harness_files, None, build)
    assert build.count == 2


@pytest.mark.asyncio
async def test_post_invalidation_waiter_retries_when_stale_flight_fails(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.core.platform_auth._api_key import api_key_principal

    monkeypatch.setenv("MISTRAL_API_KEY", "default-key")
    monkeypatch.setenv("CUSTOM_VIBE_KEY", "custom-key")
    _write_user_config(
        config_dir,
        providers=[
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "CUSTOM_VIBE_KEY",
                "backend": "mistral",
            }
        ],
    )
    cache = SessionConfigCache()
    harness_files = HarnessFilesManager(sources=("user",)).for_session(tmp_path)
    key = SessionConfigKey.of(
        tmp_path, {}, org_config=False, harness_files=harness_files
    )

    release = asyncio.Event()
    real_build = _CountedCacheBuilds(harness_files)
    attempts = 0

    async def flaky_build() -> BuiltSessionConfig:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            await release.wait()
            raise RuntimeError("stale credential error")
        return await real_build()

    first = asyncio.create_task(cache.get(key, harness_files, None, flaky_build))
    await asyncio.sleep(0)

    cache.invalidate_principal(api_key_principal("custom-key"))
    second = asyncio.create_task(cache.get(key, harness_files, None, flaky_build))
    await asyncio.sleep(0)

    release.set()
    with pytest.raises(RuntimeError, match="stale credential error"):
        await first
    result = await second
    assert result.config_orchestrator.config is not None
    assert attempts == 2


@pytest.mark.asyncio
async def test_clients_with_their_own_environments_keep_their_own_entries(
    tmp_path: Path, process: runtime_module.HarnessProcess, builds: _CountedBuilds
) -> None:
    """*Prepare*: Two clients of a shared server, each with its own
      environment, reading the same folder.
    *Do*: Read the session config in turn, twice each.
    *Assert*: One build per client: neither invalidates the other's entry,
      and each reads its own settings.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    options = SessionOptions(cwd=str(tmp_path))
    client_a = SessionEnvironment.from_client({"VIBE_THEME": "theme-a"})
    client_b = SessionEnvironment.from_client({"VIBE_THEME": "theme-b"})

    # Do
    themes: list[str] = []
    for client in (client_a, client_b, client_a, client_b):
        with using_session_environment(client):
            context = await process.build_unified_read_context(options)
        themes.append(context.config.theme)

    # Assert
    assert builds.count == 2
    assert themes == ["theme-a", "theme-b", "theme-a", "theme-b"]


@pytest.mark.asyncio
async def test_a_build_after_a_cold_start_is_keyed_by_the_signed_in_account(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process: runtime_module.HarnessProcess,
) -> None:
    """*Prepare*: A CLI signed in with OIDC, its session in a keyring that takes
        0.5 s and that nothing has read yet.
    *Do*: Build a session config on the loop the reads are kept off.
    *Assert*: The build waits for the keyring off the loop and is keyed by the
        signed-in account, not built as if nobody were signed in.
    """
    import os
    import threading
    import time

    from pydantic import SecretStr

    from tests.stubs.slow_oidc_keyring import SlowOidcKeyring
    from vibe.setup.auth._cli_oidc_platform_credentials import principal_for_tokens
    from vibe.setup.auth._oidc_config import OidcConfig
    from vibe.setup.auth._oidc_credentials import (
        OidcTenant as StoredOidcTenant,
        OidcTokens,
    )
    from vibe.setup.auth._oidc_tenant import OidcTenantResolver
    from vibe.utils.api_keys import process_keyring_reads

    # Prepare
    for name in list(os.environ):
        if name.startswith("VIBE_CLI_OIDC_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("VIBE_CLI_OIDC_ENABLED", "true")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    oidc = OidcConfig.from_env(require_flag=False)
    tokens = OidcTokens(
        issuer=oidc.issuer,
        client_id=oidc.client_id,
        audience=oidc.audience,
        subject="subject-1",
        access_token=SecretStr("access-secret"),
        refresh_token=SecretStr("refresh-secret"),
        id_token=SecretStr("id-secret"),
        expires_at=time.time() + 3600,
        id_token_expires_at=time.time() + 3600,
        tenant=StoredOidcTenant(
            selection="", organization_id="org-1", workspace_id="ws-1"
        ),
    )
    keyring = SlowOidcKeyring(tokens).install(monkeypatch)
    keys: list[SessionConfigKey] = []
    key_of = SessionConfigKey.of

    def recorded_key(*args: Any, **kwargs: Any) -> SessionConfigKey:
        keys.append(key_of(*args, **kwargs))
        return keys[-1]

    monkeypatch.setattr(SessionConfigKey, "of", staticmethod(recorded_key))

    # Do
    with process_keyring_reads().off_loop(on_read=lambda: None):
        await process.build_unified_read_context(SessionOptions(cwd=str(tmp_path)))

    # Assert
    signed_in = principal_for_tokens(
        tokens, OidcTenantResolver(), audience=oidc.audience
    )
    assert signed_in is not None
    assert [key.principal for key in keys] == [signed_in]
    assert keyring.read_threads
    assert threading.current_thread() not in keyring.read_threads
