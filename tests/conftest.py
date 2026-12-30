from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Generator
import functools
import os
from pathlib import Path
import sys
import tempfile
import time
import tomllib
from types import SimpleNamespace
from typing import Any

import httpcore2
import keyring
from keyring.backend import KeyringBackend
import keyring.errors
import pytest
import pytest_asyncio
import respx.mocks
import tomli_w

from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from tests.stubs.process_services import (
    FakeModelCatalogServer,
    FakeOrgConfigServer,
    fake_process_services,
)
from tests.stubs.respx_httpx2 import HTTPCore2Mocker
from vibe.app_server._process_services import ProcessServices, StartupTiming
from vibe.core.config import (
    SessionLoggingConfig,
    VibeConfigSchema,
    VibeConfigSchemaType,
    build_default_orchestrator,
)
from vibe.core.config.harness_files import (
    HarnessFilesManager,
    init_harness_files_manager,
    reset_harness_files_manager,
)
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.paths import GlobalPath
from vibe.core.utils.concurrency import run_sync
from vibe.setup.auth._auth_mechanism import clear_auth_mechanism_cache
from vibe.setup.auth._cli_oidc_platform_credentials import (
    clear_default_cli_tenant_resolver,
)
from vibe.setup.auth._oidc_credentials import (
    clear_oidc_token_cache,
    reset_oidc_ssh_fallback_warning,
)
from vibe.utils import keyring as keyring_utils
from vibe.utils.platform import resolve_windows_shell_on
from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, reset_token_store_state

respx.mocks.DEFAULT_MOCKER = HTTPCore2Mocker.name

_TESTS_ROOT = Path(__file__).parent
_HOST_PLATFORM = sys.platform
# The `VIBE_<FIELD>` names the environment config layer reads; it also reads
# `VIBE_<FIELD>__<SUBFIELD>`, case-insensitively.
_CONFIG_ENV_NAMES = frozenset(
    f"VIBE_{field.upper()}" for field in VibeConfigSchema.model_fields
)
_LOCAL_XDIST_GROUPS = {
    Path("core/test_history_properties.py"): "history_properties",
    Path("core/test_system_prompt.py"): "git_processes",
    Path("core/test_trusted_folders.py"): "git_processes",
    Path("core/test_worktree.py"): "git_processes",
}


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    local_run = not os.environ.get("BUILDKITE") and not os.environ.get("GITHUB_ACTIONS")
    relative_paths = [_relative_test_path(item) for item in items]
    # Serialize e2e CLI trees only beside the unit suite, where they would overload the machine.
    serialize_e2e = any(
        path is not None and path.parts[0] != "e2e" for path in relative_paths
    )
    for item, relative_path in zip(items, relative_paths, strict=True):
        if relative_path is None:
            continue
        if local_run and (group := _LOCAL_XDIST_GROUPS.get(relative_path)):
            item.add_marker(pytest.mark.xdist_group(name=group))
            continue
        if relative_path.parts[0] != "e2e" or not serialize_e2e:
            continue
        if relative_path.name == "test_mock_server.py":
            continue
        group = (
            "subprocess_characterization"
            if relative_path.parts[1] == "agent_loop_characterization"
            else "subprocess_cli"
        )
        item.add_marker(pytest.mark.xdist_group(name=group))


def _relative_test_path(item: pytest.Item) -> Path | None:
    try:
        return Path(item.path).relative_to(_TESTS_ROOT)
    except ValueError:
        return None


class _EmptyKeyring(KeyringBackend):
    """A keyring backend that stores nothing, used to keep tests off the real OS keyring."""

    priority = 1  # type: ignore[assignment]

    def get_password(self, service: str, username: str) -> str | None:
        return None

    def set_password(self, service: str, username: str, password: str) -> None:
        return None

    def delete_password(self, service: str, username: str) -> None:
        raise keyring.errors.PasswordDeleteError()


@pytest.fixture(autouse=True, scope="session")
def _skip_fsync() -> Generator[None]:
    # Session storage fsyncs on every journal write, about a hundred times per
    # session test. On CI's shared disks those fsyncs, from every worker at once,
    # pushed whole files of tests past the 10 s timeout. Nothing in-process ever
    # crashes, so tests never rely on the durability fsync buys.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", lambda _fd: None)
        yield


@pytest.fixture(autouse=True)
def _no_generated_titles(monkeypatch: pytest.MonkeyPatch) -> None:
    # A generated title is a real model call, which would take a scripted
    # reply meant for a turn. A title test removes the variable.
    monkeypatch.setenv("VIBE_TEST_DISABLE_AUTO_TITLE", "1")


@pytest.fixture(autouse=True)
def _reset_windows_shell_cache() -> None:
    # resolve_windows_shell is cached per PATH; tests vary sys.platform, env,
    # and shutil.which between cases, so clear it before each test.
    resolve_windows_shell_on.cache_clear()


@pytest.fixture(autouse=True)
def _reset_mcp_manifest_cache() -> None:
    # Keyed by a manifest's path, size and mtime: a test that rewrites one in
    # the same tick with the same size would read another test's answer.
    from vibe.core.plugins import unsupported

    unsupported._servers_with_apps.cache_clear()


@pytest.fixture(autouse=True)
def _isolate_process_tls(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    # The process's TLS settings follow every config a test loads, so one
    # test's trust store or client certificate would reach the next test's
    # clients.
    from vibe.utils import http as http_module

    monkeypatch.setattr(http_module, "_use_system_trust_store", False)
    monkeypatch.setattr(http_module, "_client_certificate", None)
    monkeypatch.setattr(http_module, "_pinned", False)
    http_module.build_ssl_context.cache_clear()
    yield
    http_module.build_ssl_context.cache_clear()


@pytest.fixture(autouse=True)
def _no_provider_model_catalogue(monkeypatch: pytest.MonkeyPatch) -> None:
    # Sessions never ask a provider's model catalogue over the network; a test of
    # the catalogue sets its own fetcher factory.
    try:
        from mistralai_vibe_local_harness.vibe.completion_profile import (
            PROCESS_CATALOGUE_CACHE,
        )
        from vibe.app_server import _completion_facts
    except ImportError:
        return
    monkeypatch.setattr(_completion_facts, "catalogue_fetcher_factory", None)
    PROCESS_CATALOGUE_CACHE.clear()


@pytest.fixture(autouse=True)
def _no_learned_context_windows() -> Generator[None]:
    # A window a test learned from a refusal as too long stays in its process:
    # forget it so no later test runs on it.
    try:
        from vibe.app_server._context_limits import PROCESS_CONTEXT_LIMITS
    except ImportError:
        yield
        return
    PROCESS_CONTEXT_LIMITS.clear()
    yield
    PROCESS_CONTEXT_LIMITS.clear()


@pytest.fixture(autouse=True)
def _no_billing_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    # Account reads never ask the billing API over the network; a test of the
    # plan or budget passes its own gateway.
    from vibe.app_server import _billing

    monkeypatch.setattr(_billing, "billing_gateway_factory", None)


_MISTRAL_DOMAINS = (b"mistral.ai", b"mistral.services")
_MISTRAL_HOST_SUFFIXES = tuple(b"." + domain for domain in _MISTRAL_DOMAINS)


@pytest.fixture(autouse=True)
def _block_unmocked_mistral_requests() -> Generator[None]:
    """Fail every request to a Mistral host as offline, letting respx answer first.

    Tests hold fake keys; a request that reaches the real API is a 401 that
    counts toward the API's per-IP rate limits shared by every CI job.
    """
    reached_registry: list[str] = []
    send = httpcore2.AsyncConnectionPool.handle_async_request

    # respx patches this method in turn and needs its original name and signature.
    @functools.wraps(send)
    async def handle_async_request(
        self: httpcore2.AsyncConnectionPool, request: httpcore2.Request
    ) -> httpcore2.Response:
        url = request.url
        if url.host == b"api.mistral.ai" and url.target.startswith(b"/v1/skills"):
            reached_registry.append(url.target.decode())
            raise httpcore2.ConnectError("Tests never reach the real AI Registry")
        if url.host in _MISTRAL_DOMAINS or url.host.endswith(_MISTRAL_HOST_SUFFIXES):
            raise httpcore2.ConnectError(f"Tests never reach {url.host.decode()}")
        return await send(self, request)

    # These guards wrap one another. Let each fixture undo only its own patch.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(
            httpcore2.AsyncConnectionPool, "handle_async_request", handle_async_request
        )
        yield
    assert not reached_registry, (
        f"Mock the AI Registry with respx; this test reached {reached_registry}"
    )


@pytest.fixture(autouse=True)
def _isolate_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the suite off the developer's git config.

    Tests create throwaway repos and real commits; without this, settings from
    ~/.gitconfig leak in: commit.gpgsign=true makes every test commit ping the
    developer's signing agent (and fail where the agent can't prompt). Repos
    that need an identity set user.name/email themselves.

    Redirecting the global/system config is not enough on every git build, so we
    also inject commit.gpgsign=false through GIT_CONFIG_COUNT, which git applies
    after all config files and thus overrides any leaked signing setting.
    """
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setenv("GCM_INTERACTIVE", "never")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")


@pytest.fixture(autouse=True)
def _disable_os_keyring(_fixture_dirs: Path) -> Generator[None]:
    """Keep the suite off the real OS keyring.

    ``resolve_api_key`` and ``VibeConfigSchema`` API-key validation now consult the keyring, so
    without this every config construction would touch the real Keychain. We install an
    empty backend (rather than patching ``keyring.get_password``) so tests that swap in
    their own backend via ``keyring.set_keyring`` still work. Tests that exercise keyring
    behaviour opt in by patching ``keyring.get_password`` / ``set_password`` directly.

    Uses a private ``MonkeyPatch.context()`` so a test calling ``monkeypatch.undo()``
    cannot re-enable ``/usr/bin/security`` and touch the developer's real macOS Keychain.
    """
    original = keyring.get_keyring()
    with pytest.MonkeyPatch.context() as mp:
        # Pytest creates _fixture_dirs with mode 0700. Give the fake keyring's
        # UID-scoped OIDC locks that private directory, not the OS temp dir.
        mp.setenv("XDG_RUNTIME_DIR", str(_fixture_dirs))
        mp.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        mp.setattr(keyring_utils, "_should_use_macos_security", lambda: False)
        keyring.set_keyring(_EmptyKeyring())
        keyring_utils.clear_api_key_keyring_cache()
        clear_oidc_token_cache()
        reset_oidc_ssh_fallback_warning()
        clear_default_cli_tenant_resolver()
        clear_auth_mechanism_cache()
        reset_token_store_state()
        from vibe.core.config import vibe_schema

        vibe_schema._ENV_VALUE_ORIGINS.clear()
        try:
            yield
        finally:
            vibe_schema._ENV_VALUE_ORIGINS.clear()
            keyring_utils.clear_api_key_keyring_cache()
            clear_oidc_token_cache()
            reset_oidc_ssh_fallback_warning()
            clear_default_cli_tenant_resolver()
            clear_auth_mechanism_cache()
            reset_token_store_state()
            keyring.set_keyring(original)


def get_base_config() -> dict[str, Any]:
    return {
        "active_model": "devstral-latest",
        "providers": [
            {
                "name": "mistral",
                "api_base": "https://api.mistral.ai/v1",
                "api_key_env_var": "MISTRAL_API_KEY",
                "browser_auth_base_url": "https://console.mistral.ai",
                "browser_auth_api_base_url": "https://console.mistral.ai/api",
                "backend": "mistral",
            }
        ],
        "models": [
            {
                "name": "mistral-vibe-cli-latest",
                "provider": "mistral",
                "alias": "devstral-latest",
            }
        ],
        "enable_telemetry": False,
        # Connectors fetch the real bootstrap endpoint; connector tests opt in.
        "enable_connectors": False,
        # The model catalog fetches the real endpoint too; catalog tests opt in.
        "enable_model_catalog": False,
    }


@pytest.fixture(autouse=True)
def _fixture_dirs(tmp_path_factory: pytest.TempPathFactory) -> Path:
    # Avoid scanning the base for the next number on every test, but keep
    # pytest in charge of cleaning up the base directory.
    return Path(tempfile.mkdtemp(prefix="t-", dir=tmp_path_factory.getbasetemp()))


@pytest.fixture(autouse=True)
def tmp_working_directory(monkeypatch: pytest.MonkeyPatch, _fixture_dirs: Path) -> Path:
    tmp_working_directory = _fixture_dirs / "test_cwd"
    tmp_working_directory.mkdir()
    monkeypatch.chdir(tmp_working_directory)
    return tmp_working_directory


@pytest.fixture(autouse=True)
def config_dir(monkeypatch: pytest.MonkeyPatch, _fixture_dirs: Path) -> Path:
    tmp_path = _fixture_dirs / "vibe"
    config_dir = tmp_path / ".vibe"
    config_dir.mkdir(parents=True, exist_ok=True)
    config_file = config_dir / "config.toml"
    config_file.write_text(tomli_w.dumps(get_base_config()), encoding="utf-8")

    # Variables exported in the developer's shell would otherwise reach every
    # test: VIBE_HOME points them all at one directory, and config settings
    # override the test config through the environment layer. Other VIBE_*
    # variables, such as CI inputs, are left alone.
    for name in list(os.environ):
        key = name.upper()
        if key == "VIBE_HOME" or key.split("__", 1)[0] in _CONFIG_ENV_NAMES:
            monkeypatch.delenv(name)
    monkeypatch.setattr("vibe.utils.vibe_home._DEFAULT_VIBE_HOME", config_dir)
    agents_dir = tmp_path / ".agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("vibe.core.paths._agents_home._DEFAULT_AGENTS_HOME", agents_dir)
    monkeypatch.setattr(
        "vibe.core.paths._vibe_home.LOCAL_MANAGED_DIR",
        GlobalPath(lambda: tmp_path / "managed"),
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))

    return config_dir


@pytest.fixture
def connectors_enabled(config_dir: Path) -> None:
    """Turn connectors on in the user config; the test mocks the bootstrap endpoint."""
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["enable_connectors"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.fixture(autouse=True)
def _reset_trusted_folders_manager(config_dir: Path) -> None:
    """Prevent the singleton from writing to the real ~/.vibe/trusted_folders.toml.

    The module-level ``trusted_folders_manager`` captures its file path at import
    time (before any monkeypatch), so it would otherwise target the real home
    directory.  Redirect it to the temp config dir used by the ``config_dir``
    fixture.
    """
    from vibe.core.trusted_folders import _PersistedDecisions, trusted_folders_manager

    # Instance monkeypatches can leave restored methods bound to the singleton.
    vars(trusted_folders_manager).clear()
    trusted_folders_manager._decisions = _PersistedDecisions(
        config_dir / "trusted_folders.toml"
    )
    trusted_folders_manager._session_trusted = []


def forget_env_value_origin(env_key: str) -> None:
    """Drop the origin record a test made with ``record_env_value_origin``."""
    from vibe.core.config import vibe_schema

    vibe_schema._ENV_VALUE_ORIGINS.pop(env_key, None)


@pytest.fixture(autouse=True)
def _reset_external_monitoring_disabled() -> Generator[None]:
    """The ``--disable-external-monitoring`` flag is process-wide: never leak across tests."""
    from vibe.core.config._external_monitoring import set_external_monitoring_disabled

    set_external_monitoring_disabled(False)
    yield
    set_external_monitoring_disabled(False)


@pytest.fixture(autouse=True)
def _process_api_keys(
    monkeypatch: pytest.MonkeyPatch, _disable_os_keyring: None
) -> Generator[None]:
    """Each test runs as a process of its own would: with its own API keys.

    A keyring read an app server's loop left to a thread ends before the test
    does: it never reaches the keyring ``_disable_os_keyring``, set up first
    and so torn down after this, restores. One still running fails the test.
    """
    from vibe.utils import api_keys

    keys = api_keys._ProcessApiKeys()
    monkeypatch.setattr(api_keys, "_keys", keys)
    yield
    if not keys.keyring_reads.wait_for_reads(timeout=10):
        pytest.fail("A keyring read the loop left to a thread outlived the test")


@pytest.fixture(autouse=True)
def _init_harness_files_manager():
    reset_harness_files_manager()
    init_harness_files_manager("user", "project")
    yield
    reset_harness_files_manager()


@pytest.fixture(autouse=True)
def _scratchpad_dir(
    monkeypatch: pytest.MonkeyPatch, _fixture_dirs: Path
) -> Generator[Path]:
    scratchpad_root = _fixture_dirs / "scratchpad"
    scratchpad_root.mkdir()
    _counter = 0

    def _fake_mkdtemp(prefix: str = "") -> str:
        nonlocal _counter
        _counter += 1
        d = scratchpad_root / f"{prefix}{_counter}"
        d.mkdir(parents=True, exist_ok=True)
        return str(d)

    # Replace Scratchpad's module reference instead of mutating the process-wide
    # tempfile module, which would also affect build-backend tests.
    monkeypatch.setattr(
        "vibe.core.scratchpad.tempfile", SimpleNamespace(mkdtemp=_fake_mkdtemp)
    )

    yield scratchpad_root


@pytest.fixture(autouse=True)
def _mock_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MISTRAL_API_KEY", "mock")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "mock")
    monkeypatch.setenv("OPENAI_API_KEY", "mock")
    monkeypatch.setenv("VERTEX_API_KEY", "mock")
    monkeypatch.setenv("REASONING_API_KEY", "mock")


@pytest.fixture(autouse=True)
def _no_connector_warm_up(monkeypatch: pytest.MonkeyPatch) -> None:
    """A served app server fetches the connector catalog at start; with the
    mock key above that would be a real request.
    """
    from vibe.app_server._runtime import HarnessProcess

    monkeypatch.setattr(HarnessProcess, "start_connector_warm_up", lambda _self: None)


@pytest.fixture(autouse=True)
def _offline_production_services(monkeypatch: pytest.MonkeyPatch) -> None:
    """Services an entry point builds itself (``LocalHarnessHost``, stdio) fetch
    from an offline endpoint: with the mock key above, a real request.
    """
    offline = FakeOrgConfigServer()

    def create(
        _cls: type[ProcessServices], *, startup_timing: StartupTiming | None = None
    ) -> ProcessServices:
        return fake_process_services(offline, startup_timing=startup_timing)

    monkeypatch.setattr(ProcessServices, "create", classmethod(create))


@pytest.fixture
def org_server() -> FakeOrgConfigServer:
    """The managed-config endpoint ``process_services`` fetch from: offline unless
    the test serves an answer.
    """
    return FakeOrgConfigServer()


@pytest.fixture
def model_catalog_server() -> FakeModelCatalogServer:
    """The model-catalog endpoint ``process_services`` fetch from: offline
    unless the test serves an answer.
    """
    return FakeModelCatalogServer()


@pytest_asyncio.fixture
async def process_services(
    org_server: FakeOrgConfigServer, model_catalog_server: FakeModelCatalogServer
) -> AsyncIterator[ProcessServices]:
    """This test's process services, as an entry point would build them."""
    services = fake_process_services(
        org_server, model_catalog_server=model_catalog_server
    )
    yield services
    await services.close()


@pytest.fixture(autouse=True)
def _mock_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the platform to Linux with /bin/sh on POSIX hosts.

    This keeps platform-specific system prompt generation consistent on the
    Linux CI runners and macOS dev machines. On Windows the real platform
    stays, so the suite exercises the Windows branches there (DSK-1495).
    """
    if _HOST_PLATFORM == "win32":
        return
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("SHELL", "/bin/sh")
    if not hasattr(time, "CLOCK_BOOTTIME") and hasattr(time, "CLOCK_MONOTONIC_RAW"):
        monkeypatch.setattr(
            time, "CLOCK_BOOTTIME", time.CLOCK_MONOTONIC_RAW, raising=False
        )


@pytest.fixture(autouse=True)
def _isolate_oidc_flow_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep OIDC flow selection independent of the runner's SSH/display env.

    ``_mock_platform`` pins ``sys.platform`` to ``linux`` even on macOS, where
    ``DISPLAY`` is unset, which would otherwise auto-select the device flow in
    browser-flow OIDC tests. Tests of auto-selection or device flow override
    ``VIBE_CLI_OIDC_FLOW`` or pass an explicit ``flow``/``environ``.
    """
    monkeypatch.setenv("VIBE_CLI_OIDC_FLOW", "browser")


@pytest.fixture(autouse=True)
def _empty_login_profile(monkeypatch: pytest.MonkeyPatch, _fixture_dirs: Path) -> None:
    """Keep the developer's shell startup files out of commands the tests run.

    The Unified Harness picks zsh when no shell is configured and reads its
    login profile once per session; a slow profile made shell tests time out.
    ``ZDOTDIR`` names an empty directory, so zsh reads none of the user's
    files, and the variables naming a startup file for sh and bash are unset.
    ``HOME`` is left alone: tests rely on it for git and tool caches.
    """
    zdotdir = _fixture_dirs / "zdotdir"
    zdotdir.mkdir()
    monkeypatch.setenv("ZDOTDIR", str(zdotdir))
    for name in ("BASH_ENV", "ENV"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def host_platform(_mock_platform: None, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(sys, "platform", _HOST_PLATFORM)
    return _HOST_PLATFORM


@pytest.fixture(autouse=True)
def _isolate_model_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep availability checks off the network; reset their state per test.

    A test that needs a verdict records one with ``MODEL_AVAILABILITY.remember``.
    """
    from vibe.core.llm import model_probe

    class _NoVerdictSource:
        async def check(self, **_: Any) -> dict[str, bool]:
            return {}

    async def _no_verdict(**_: Any) -> None:
        return None

    monkeypatch.setattr(model_probe, "_probe", _no_verdict)
    monkeypatch.setattr(model_probe.MODEL_AVAILABILITY, "_source", _NoVerdictSource())
    model_probe.MODEL_AVAILABILITY.reset()


@pytest.fixture(autouse=True)
def telemetry_events(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []

    def record_telemetry(
        self: Any,
        event_name: str,
        properties: dict[str, Any],
        *,
        correlation_id: str | None = None,
    ) -> None:
        merged = self.build_client_event_metadata() | properties
        event: dict[str, Any] = {"event_name": event_name, "properties": merged}
        if correlation_id is not None:
            event["correlation_id"] = correlation_id
        events.append(event)

    monkeypatch.setattr(
        "vibe.core.telemetry.send.TelemetryClient.send_telemetry_event",
        record_telemetry,
    )
    return events


@pytest.fixture
def mock_prompts_dirs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    project = tmp_path / "project" / ".vibe" / "prompts"
    user = tmp_path / "home" / ".vibe" / "prompts"
    project.mkdir(parents=True)
    user.mkdir(parents=True)

    class _MockManager(HarnessFilesManager):
        @property
        def project_prompts_dirs(self) -> list[Path]:
            return [project]

        @property
        def user_prompts_dirs(self) -> list[Path]:
            return [user]

    monkeypatch.setattr(
        "vibe.core.prompts.get_harness_files_manager",
        lambda: _MockManager(sources=("user",)),
    )
    return project, user


@pytest.fixture
def vibe_config() -> VibeConfigSchema:
    return build_test_vibe_config()


@pytest.fixture(params=[VibeConfigSchema], ids=["vibe_config_schema"])
def config_cls(request: pytest.FixtureRequest) -> VibeConfigSchemaType:
    return request.param


@pytest.fixture
def make_config(config_cls: VibeConfigSchemaType) -> Callable[..., VibeConfigSchema]:
    def _make(**kwargs: Any) -> VibeConfigSchema:
        return build_test_vibe_config(config_cls=config_cls, **kwargs)

    return _make


@pytest.fixture
def make_orchestrator() -> Callable[
    [], Awaitable[ConfigOrchestrator[VibeConfigSchema]]
]:
    """Build the default config orchestrator lazily.

    The factory is async because the orchestrator builds its layer stack lazily;
    call it after seeding the on-disk config.
    """

    async def _make() -> ConfigOrchestrator[VibeConfigSchema]:
        return await build_default_orchestrator()

    return _make


def _prepare_test_config_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    session_logging = kwargs.pop("session_logging", None)
    kwargs["session_logging"] = (
        SessionLoggingConfig(enabled=False)
        if session_logging is None
        else session_logging
    )
    enable_update_checks = kwargs.pop("enable_update_checks", None)
    kwargs["enable_update_checks"] = (
        False if enable_update_checks is None else enable_update_checks
    )
    if models := kwargs.get("models"):
        if isinstance(models, dict):
            kwargs.setdefault("active_model", next(iter(models)))
        else:
            kwargs.setdefault("active_model", models[0].alias)
    # Connectors trigger a real HTTP discovery on agent construction; off by
    # default so tests don't pay for it. Connector tests pass enable_connectors=True.
    kwargs.setdefault("enable_connectors", False)
    # Telemetry gates the remote experiment fetch (experiments.mistral.services);
    # off by default so a leaked MISTRAL_API_KEY never triggers an unmocked call.
    kwargs.setdefault("enable_telemetry", False)
    # PR monitoring runs gh/glab against the session's checkout in the
    # background; off in the configs built here so a checkout with a forge
    # remote never reaches the real CLI. Artifact tests pass
    # enable_pr_monitoring=True. Sessions built from config files (api_host,
    # HarnessProcess) keep the schema default, which is on.
    kwargs.setdefault("enable_pr_monitoring", False)
    # The model catalog replaces the configured models once it lands; off in
    # the configs built here so a test's models stay the only ones. Catalog
    # tests pass enable_model_catalog=True.
    kwargs.setdefault("enable_model_catalog", False)
    # Use the lightweight test system prompt unless a test asks for a real one.
    kwargs.setdefault("system_prompt_id", "tests")
    # Keep the test prompt minimal: skip project-context discovery unless a
    # test opts in.
    kwargs.setdefault("include_project_context", False)
    return kwargs


async def wait_until(
    pilot: Any, predicate: Callable[[], bool], timeout: float = 2.0
) -> bool:
    """Poll the Textual app until ``predicate`` holds, returning whether it did.

    Returns ``True`` as soon as ``predicate()`` is truthy, or ``False`` if the
    timeout elapses first. It deliberately does not raise: callers assert the
    result (``assert await wait_until(...)`` to require the state, or
    ``assert not await wait_until(...)`` to require a state stays absent for the
    window).

    The short ``pilot.pause`` delay both yields to the message pump and advances
    wall-clock time so timer/debounce-driven UI state settles. This is *not* a
    substitute for synchronising on real state: wait on *authoritative* signals
    (e.g. server-confirmed queue length via ``app.app_server``) rather than the
    client's optimistic projections (``len(app._queue)`` is set before the enqueue
    RPC lands), which is a common source of ordering flakes.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await pilot.pause(0.05)
    return predicate()


def build_test_vibe_config(
    config_cls: VibeConfigSchemaType = VibeConfigSchema, **kwargs
) -> VibeConfigSchema:
    return config_cls(**_prepare_test_config_kwargs(kwargs))


def build_test_vibe_config_schema(**kwargs) -> VibeConfigSchema:
    return VibeConfigSchema(**_prepare_test_config_kwargs(kwargs))


type ConfigBuilder = Callable[..., VibeConfigSchema]


@pytest.fixture(params=[build_test_vibe_config_schema], ids=["vibe_config_schema"])
def build_config(request: pytest.FixtureRequest) -> ConfigBuilder:
    return request.param


type ConfigLoader = Callable[[], VibeConfigSchema]


def _load_vibe_config_schema() -> VibeConfigSchema:
    return run_sync(build_default_orchestrator()).config


@pytest.fixture(params=[_load_vibe_config_schema], ids=["vibe_config_schema"])
def load_config(request: pytest.FixtureRequest) -> ConfigLoader:
    """Loader that reads the persisted config through the orchestrator layer stack."""
    return request.param


type OrchestratorLoader[C: VibeConfigSchema] = Callable[[C], ConfigOrchestrator[C]]


async def _load_orchestrator(
    config: VibeConfigSchema,
) -> ConfigOrchestrator[VibeConfigSchema]:
    return FakeConfigOrchestrator(config)


@pytest.fixture
def load_orchestrator() -> OrchestratorLoader[VibeConfigSchema]:
    """Wraps a config into the default orchestrator by injecting its set fields
    into the highest-priority OverridesLayer, exposed via ConfigOrchestrator.
    """

    def load(config: VibeConfigSchema) -> ConfigOrchestrator[VibeConfigSchema]:
        return run_sync(_load_orchestrator(config))

    return load
