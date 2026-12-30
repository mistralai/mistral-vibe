"""The Host side of plugin resolution for a Unified Harness session.

Resolution runs once per session context: the roots are discovered, every
plugin is parsed and materialized, and the result is projected into the
portable snapshot the Session Runtime reads. Only the Unified backend reaches
this module — the legacy backend never resolves plugins.

This is also the single file in Vibe that implements the Session Runtime's
plugin port. `UnifiedPluginProvider` is the whole of the seam: everything
plugin-shaped stays on this side of it, and the Runtime below knows only names,
paths, and digests.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import (
    Awaitable,
    Callable,
    Hashable,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import suppress
from dataclasses import dataclass, replace
import json
import logging
import os
from pathlib import Path
import shutil
from types import MappingProxyType
from typing import TYPE_CHECKING
from uuid import uuid4

from pydantic import ValidationError

from vibe.agents import AgentType
from vibe.app_server._agent_types import (
    AgentToolCatalogue,
    AgentToolsFactory,
    AgentTypeRejection,
    AgentTypeSource,
    ResolvedAgentTypes,
    resolve_agent_types,
)
from vibe.app_server._skills import project_model_invocable_plugin_contexts
from vibe.app_server.models import (
    ConfigIssue,
    PluginComponent,
    PluginComponentKind,
    PluginInfo,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.models import MCPHttp, MCPStdio, MCPStreamableHttp
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.hooks.models import HookProtocol, RuntimeHookDefinition
from vibe.core.paths import PLUGIN_DATA_DIR, PLUGIN_STAGING_DIR
from vibe.core.plugins import (
    DetectedPluginFormat,
    MaterializedPluginSet,
    PluginAgentDefinition,
    PluginConfigIssue,
    PluginDescriptor,
    PluginKnowledgeDefinition,
    PluginMaterializer,
    PluginMCPServerDefinition,
    PluginPathRef,
    PluginResolver,
    PluginRouteKey,
    PluginRouteStatus,
    ResolvedPluginSet,
    ResolvedPluginSnapshot,
    build_snapshot,
    is_plugin_install_key,
    plugin_install_key,
    plugin_runtime_state_names,
    plugin_skill_runtime_path,
    reconcile_plugin_routes,
    redact_argv,
    redact_names,
    redact_url,
    resolve_plugin_path,
    retain_pinned_tools,
    snapshot_bytes,
    user_facing_issues,
    validate_resolved_plugin_snapshot,
)
from vibe.core.plugins.remote import (
    REMOTE_PLUGIN_DATA_DIR,
    is_library_account_folder,
    library_account_folder,
    library_plugin_data_root,
)
from vibe.core.plugins.unsupported import UnsupportedPart, unsupported_note
from vibe.core.skills.models import SkillInfo, SkillScope
from vibe.core.utils.matching import harness_mcp_server_prefix, namespace_excluded
from vibe.utils.session_environment import fallback_cwd

if TYPE_CHECKING:
    from pydantic import JsonValue

    from mistralai_vibe_local_harness.protocol import (
        RustAgentTypeDefinition,
        RustKnowledgeFolderDefinition,
        RustPluginContextDefinition,
        RustSkillDefinition,
        RustToolGroupDefinition,
    )
    from mistralai_vibe_local_harness.session_protocol import (
        PluginInfo as HarnessPluginInfo,
        ResolvedPluginDefinition,
    )
    from mistralai_vibe_local_harness.vibe.plugins import (
        PinnedPlugins,
        RejectedAgentType,
        RestoredPlugins,
        SessionPluginProjection,
    )
    from vibe.app_server._plugin_mcp import PluginMCPCatalog
    from vibe.app_server._sandbox_skills import SandboxSkills
    from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionContext
    from vibe.app_server._workspace_assets import WorkspaceAssetsCache
    from vibe.core.config.models import MCPServer
    from vibe.core.platform_auth import PlatformCredentialFactory
    from vibe.core.tools.connectors.connector_registry import ConnectorRegistry

logger = logging.getLogger(__name__)


def packaged_builtin_plugin_roots() -> list[Path]:
    """Discover built-in plugin directories shipped inside the package."""
    try:
        import vibe.plugins.builtins as _pkg
    except ImportError:
        return []
    return [Path(_pkg.__file__).parent]


def packaged_cli_plugin_root() -> Path:
    """The built-in plugins only the Vibe CLI loads, shipped inside the package.

    The CLI asks for them with ``vibe-app-server --cli-plugins``, as Desktop
    passes its own with ``--additional-builtin-plugin-root``: they describe one
    app, so another client must not offer them.
    """
    import vibe.plugins.cli as _pkg

    return Path(_pkg.__file__).parent


_MINIMAL_HARNESS_EXCLUDED_CLI_PLUGINS = frozenset({"vibe-cli"})


def session_builtin_plugin_roots(
    builtin_plugin_roots: Sequence[Path], *, minimal_harness_prompt: bool
) -> list[Path]:
    """Built-in plugin roots for one session or picker query.

    When ``minimal_harness_prompt`` is active, drop the packaged ``vibe`` and
    ``vibe-cli`` self-help plugins while keeping non-self-help bundled CLI
    plugins (such as ``herdr``) and client-supplied feature plugin roots intact.
    """
    if not minimal_harness_prompt:
        return list(builtin_plugin_roots)
    excluded_roots = {root.resolve() for root in packaged_builtin_plugin_roots()}
    cli_root = packaged_cli_plugin_root().resolve()
    result: list[Path] = []
    for root in builtin_plugin_roots:
        resolved = root.resolve()
        if resolved in excluded_roots:
            continue
        if resolved == cli_root:
            try:
                result.extend(
                    sorted(
                        (
                            path
                            for path in root.iterdir()
                            if path.is_dir()
                            and not path.name.startswith("__")
                            and path.name not in _MINIMAL_HARNESS_EXCLUDED_CLI_PLUGINS
                            and (path / "plugin.json").is_file()
                        ),
                        key=lambda path: path.name,
                    )
                )
            except OSError:
                continue
            continue
        result.append(root)
    return result


@dataclass(frozen=True, slots=True)
class SessionPlugins:
    """Everything one session needs to know about its plugins."""

    materialized: MaterializedPluginSet

    snapshot: ResolvedPluginSnapshot
    """The catalogue the session runs: at restore the pinned one, not this resolve's.

    A pinned tool the reconnected source dropped stays in it, marked; one the
    source now advertises that the pin does not carry is not added.
    """

    workdir: Path
    """Where discovery was rooted, so a reader is never answered from its own cwd."""

    routes: Mapping[PluginRouteKey, PluginRouteStatus] = MappingProxyType({})
    """Per-route status at restore. Empty at create, where every route is live."""

    @property
    def issues(self) -> tuple[PluginConfigIssue, ...]:
        return self.materialized.issues

    def route_status(self, group: str, function: str) -> PluginRouteStatus:
        """What a call into one route would do. ``live`` unless proven otherwise."""
        return self.routes.get((group, function), "live")


async def resolve_session_plugins(
    harness_files: HarnessFilesManager,
    *,
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
    plugin_mcp: PluginMCPCatalog | None = None,
    connector_registry: ConnectorRegistry | None = None,
    builtin_plugin_roots: list[Path] | None = None,
    credentials: PlatformCredentialFactory | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> SessionPlugins:
    """Resolve, materialize, and project the plugins visible to a session.

    Never raises on a bad plugin: it is dropped and reported through ``issues``,
    so one broken plugin cannot stop a session from starting.

    Without the MCP catalog and the connector registry no tools materialize,
    which is supported. The exception is a plugin declaring a managed connector
    while ``connector_registry`` is ``None``, which reports itself: an
    account-scoped source vanishing silently is a session the operator
    diagnoses by hand.

    ``builtin_plugin_roots`` overrides the default built-in plugin discovery.
    Pass an empty list to suppress built-in plugins (used in tests that assert
    exact plugin sets).
    """
    if builtin_plugin_roots is None:
        builtin_plugin_roots = packaged_builtin_plugin_roots()
    resolution = await asyncio.to_thread(
        _resolve_installed,
        harness_files,
        config_orchestrator,
        builtin_plugin_roots,
        credentials,
        workspace_assets,
    )
    materialized = await _materialize(
        resolution,
        plugin_mcp,
        connector_registry,
        enable_mcp=_mcp_enabled(config_orchestrator),
        config_orchestrator=config_orchestrator,
    )
    return SessionPlugins(
        materialized=materialized,
        snapshot=build_snapshot(materialized),
        workdir=harness_files.cwd or fallback_cwd(),
    )


def _resolve_installed(
    harness_files: HarnessFilesManager,
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema] | None,
    builtin_roots: list[Path],
    credentials: PlatformCredentialFactory | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> ResolvedPluginSet:
    """Discover and resolve the installed plugin tree, off the event loop.

    Both halves belong in the thread. Discovery walks the project roots looking
    for plugin directories, and the resolve behind it reads and digests every
    file under each one it found — a plugin that vendors its dependencies is
    tens of thousands of syscalls, and the session opening behind this is what
    waits. ``bind`` offloads the same work for the same reason.
    """
    config = config_orchestrator.config if config_orchestrator is not None else None
    return PluginResolver.from_harness_files(
        harness_files,
        builtin_roots=builtin_roots,
        data_root_base=PLUGIN_DATA_DIR.path,
        # Never in ${PLUGIN_DATA}: that folder is the plugin's own.
        staging_root_base=PLUGIN_STAGING_DIR.path,
        # Each plugin's data folder is keyed by where it is installed.
        install_keys={},
        remote_data_root=library_plugin_data_root(config, credentials),
        config_orchestrator=config_orchestrator,
        credentials=credentials,
        asset_cache=workspace_assets,
    ).resolve()


async def resolve_plugin_hooks(
    harness_files: HarnessFilesManager,
    *,
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema],
    builtin_plugin_roots: Sequence[Path],
    credentials: PlatformCredentialFactory | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> tuple[RuntimeHookDefinition, ...]:
    """The hooks installed plugins ship, Vibe-protocol or not, for listing."""
    resolution = await asyncio.to_thread(
        _resolve_installed,
        harness_files,
        config_orchestrator,
        list(builtin_plugin_roots),
        credentials,
        workspace_assets,
    )
    return resolution.runtime_hooks


async def resolve_plugin_mcp_servers(
    harness_files: HarnessFilesManager,
    *,
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema],
    builtin_plugin_roots: Sequence[Path],
    credentials: PlatformCredentialFactory | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> tuple[PluginMCPServerDefinition, ...]:
    """The MCP servers installed plugins declare, for listing: none is connected."""
    resolution = await asyncio.to_thread(
        _resolve_installed,
        harness_files,
        config_orchestrator,
        list(builtin_plugin_roots),
        credentials,
        workspace_assets,
    )
    return resolution.mcp_servers


async def resolve_plugin_skills(
    harness_files: HarnessFilesManager,
    *,
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema],
    builtin_plugin_roots: Sequence[Path] | None = None,
    credentials: PlatformCredentialFactory | None = None,
    workspace_assets: WorkspaceAssetsCache | None = None,
) -> tuple[Mapping[str, SkillInfo], list[RustPluginContextDefinition]]:
    """Plugin skills only: listing must not connect MCP servers or seed libraries."""
    roots = (
        packaged_builtin_plugin_roots()
        if builtin_plugin_roots is None
        else list(builtin_plugin_roots)
    )
    resolution = await asyncio.to_thread(
        _resolve_installed,
        harness_files,
        config_orchestrator,
        roots,
        credentials,
        workspace_assets,
    )
    return resolution.skills, _plugin_contexts(resolution, knowledge={}, agents={})


def installed_plugin_scopes(plugins: SessionPlugins) -> dict[str, SkillScope]:
    # Read off the resolve, never re-derived from paths: scope decides which
    # checks a plugin is held to, so a second derivation that disagrees drops
    # plugins the Host just loaded.
    return {
        plugin.name: plugin.scope for plugin in plugins.materialized.resolution.plugins
    }


def _mcp_enabled(orchestrator: ConfigOrchestrator[VibeConfigSchema] | None) -> bool:
    """Whether the admin left MCP on. No config to read means the default, on."""
    return orchestrator is None or orchestrator.config.enable_mcp


def _skip_excluded_plugin_mcp(
    plugin_mcp: PluginMCPCatalog | None,
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None,
) -> Callable[[PluginMCPServerDefinition], bool] | None:
    if plugin_mcp is None or orchestrator is None:
        return None
    config = orchestrator.config
    if not config.enabled_tools and not config.disabled_tools:
        return None
    enabled = tuple(config.enabled_tools)
    disabled = tuple(config.disabled_tools)

    def _excluded(definition: PluginMCPServerDefinition) -> bool:
        name = plugin_mcp.name_for(definition)
        if name is None:
            return False
        return namespace_excluded(harness_mcp_server_prefix(name), enabled, disabled)

    return _excluded


async def _materialize(
    resolution: ResolvedPluginSet,
    plugin_mcp: PluginMCPCatalog | None,
    connector_registry: ConnectorRegistry | None,
    *,
    enable_mcp: bool,
    config_orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
) -> MaterializedPluginSet:
    from vibe.core.plugins import RegistryConnectorCatalog

    # Before materialization, which is where the declared servers are connected.
    # With ``enable_mcp`` off the declarations are bound as an empty set rather
    # than skipped: skipping would leave a previous bind armed and connected,
    # and withholding the discovery is what keeps this pass off the network.
    if plugin_mcp is not None:
        await plugin_mcp.bind(resolution.mcp_servers if enable_mcp else [])
    materializer = PluginMaterializer(
        mcp_discovery=(
            None if plugin_mcp is None or not enable_mcp else plugin_mcp.discovery()
        ),
        connector_catalog=(
            None
            if connector_registry is None
            else RegistryConnectorCatalog(connector_registry)
        ),
        skip_mcp_server=_skip_excluded_plugin_mcp(plugin_mcp, config_orchestrator),
    )
    return await materializer.materialize(resolution)


def _requested_definitions_from_resolution(
    resolution: ResolvedPluginSet,
) -> list[ResolvedPluginDefinition]:
    from mistralai_vibe_local_harness.session_protocol import ResolvedPluginDefinition

    return [
        ResolvedPluginDefinition(
            name=plugin.name,
            namespace=plugin.namespace,
            version=plugin.version,
            source_format=plugin.source_format.value,
            manifest_digest=plugin.manifest_digest,
            content_digest=plugin.content_digest,
        )
        for plugin in sorted(resolution.plugins, key=lambda item: item.name)
    ]


def requested_plugin_definitions(
    plugins: SessionPlugins,
) -> list[ResolvedPluginDefinition]:
    """Project a resolve onto the plugin set a session asks to be pinned.

    The request half of the seam, travelling as ``AgentHarnessState.plugins``. It
    names packages and the bytes they must have, and nothing about what is
    inside them: anything more would be a plugin concept the Session Runtime is
    not allowed to hold.

    Only plugins that survived resolution are named. Pinning a dropped one would
    record a package the session never had.
    """
    return _requested_definitions_from_resolution(plugins.materialized.resolution)


# Next to a session's staged files: the name of the account folder its library
# plugins keep their data in, written once a pinned set is bound.
_LIBRARY_ACCOUNT_FILE = ".library-account"


# Next to them too: ``{plugin name: install key}`` of its local plugins, so a
# restore keeps the data folder of the install the pinned content came from.
_INSTALL_KEYS_FILE = ".install-keys.json"
# Where an install-keys record that could not be replaced is moved: read as {}.
_INSTALL_KEYS_INVALID_FILE = ".install-keys.invalid"


@dataclass(frozen=True, slots=True)
class _Pin:
    """What a pin read, for the bind that follows it to record."""

    # The account folder of its library plugins; None: none, or no account.
    account: str | None
    # Each local plugin's install key, by name.
    install_keys: Mapping[str, str]
    # The library plugins it took, whose data is the account's.
    library_names: frozenset[str]


@dataclass(frozen=True, slots=True)
class _PinRecord:
    """What the set a session last bound was pinned with, read back on a restore."""

    install_keys: Mapping[str, str]
    library_names: frozenset[str]


# In the install-keys record, the value of a library plugin.
_LIBRARY_PLUGIN = "library"


class _Unpinned:
    """A bind no pin came before: a restore."""


_UNPINNED = _Unpinned()


class PluginReloadUnavailableError(Exception):
    """This Runtime has no way to go looking for plugins a second time."""


def plugin_scan_inputs(
    harness_files: HarnessFilesManager, *, config_inputs: Hashable | None = None
) -> Hashable:
    from vibe.app_server._session_config_cache import session_config_inputs
    from vibe.core.plugins._compatibility import PLUGIN_MANIFEST_REL_PATHS
    from vibe.core.plugins.remote import remote_plugins_state_path
    from vibe.utils.io import file_signature

    def _dir_sig(path: Path) -> tuple[object, ...] | None:
        try:
            st = path.stat()
        except OSError:
            return None
        return (
            st.st_dev,
            st.st_ino,
            st.st_mode,
            st.st_nlink,
            st.st_mtime_ns,
            st.st_size,
        )

    def _plugins_root_sig(root: Path) -> tuple[object, ...] | None:
        root_sig = _dir_sig(root)
        if root_sig is None:
            return None
        children: list[tuple[str, tuple[object, ...] | None, tuple[object, ...]]] = []
        try:
            with os.scandir(root) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        continue
                    child = Path(entry.path)
                    manifests = tuple(
                        file_signature(child / rel) for rel in PLUGIN_MANIFEST_REL_PATHS
                    )
                    children.append((entry.name, _dir_sig(child), manifests))
        except OSError:
            return (root_sig, None)
        children.sort(key=lambda item: item[0])
        return (root_sig, tuple(children))

    return (
        session_config_inputs(harness_files)
        if config_inputs is None
        else config_inputs,
        tuple(_plugins_root_sig(path) for path in harness_files.project_plugins_dirs),
        tuple(_plugins_root_sig(path) for path in harness_files.user_plugins_dirs),
        file_signature(remote_plugins_state_path()),
    )


class UnifiedPluginProvider:
    """Vibe's implementation of the Session Runtime's plugin port.

    Four methods, and only ``pin`` reads an installed directory. Everything
    after it is rooted at the read-only checkouts the Runtime rebuilt, which is
    what lets a session outlive the plugin being upgraded or uninstalled.

    One instance serves every session. Per-session state — the bound set and
    the files staged under ``plugins/data/<session_id>/`` — is keyed by session
    id, because two sessions pinned to different content must not share staged
    copies of it. ``${PLUGIN_DATA}`` is not one of them: it is the plugin's own,
    one folder per installed plugin under ``PLUGIN_DATA_DIR`` that every session,
    restart and update of the plugin finds again (Agent Plugins 1.0 §9.1,
    DSK-2399). A plugin that runs in two sessions at once shares it.
    """

    def __init__(  # noqa: PLR0913 - one collaborator per concern, all keyword-only
        self,
        *,
        storage_root: Path,
        workdir: Path,
        installed_roots: Mapping[str, Path],
        installed_scopes: Mapping[str, SkillScope] | None = None,
        config_orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
        plugin_mcp: PluginMCPCatalog | None = None,
        connector_registry: ConnectorRegistry | None = None,
        harness_files: HarnessFilesManager | None = None,
        agent_tools: AgentToolsFactory | None = None,
        agent_types: Callable[[], Sequence[AgentTypeSource]] | None = None,
        agent_rejections: Callable[[], Sequence[AgentTypeRejection]] | None = None,
        builtin_plugin_roots: list[Path] | None = None,
        sandbox_skills: SandboxSkills | None = None,
        client_tool_groups: Callable[[SessionPlugins], list[RustToolGroupDefinition]]
        | None = None,
        client_tools_in_core: bool = True,
        credentials: PlatformCredentialFactory | None = None,
        supported_parts: frozenset[UnsupportedPart] = frozenset(),
        installed_definitions: Sequence[ResolvedPluginDefinition] | None = None,
        scanned_config_inputs: object = None,
        workspace_assets: WorkspaceAssetsCache | None = None,
    ) -> None:
        self._plugins_root = _plugins_root(storage_root)
        # Kept so ``plugin/reload`` reads the library plugins of the same account.
        self._credentials = credentials
        self._workspace_assets = workspace_assets
        self._workdir = workdir
        self._installed_roots = dict(installed_roots)
        self._plugin_scopes = dict(installed_scopes or {})
        self._installed_definitions: tuple[ResolvedPluginDefinition, ...] | None = (
            None if installed_definitions is None else tuple(installed_definitions)
        )
        self._config_orchestrator = config_orchestrator
        self._scanned_config_inputs: object = (
            None if installed_definitions is None else scanned_config_inputs
        )
        self._plugin_mcp = plugin_mcp
        self._connector_registry = connector_registry
        self._harness_files = harness_files
        self._builtin_plugin_roots = builtin_plugin_roots
        # Read once per bind. Absent, plugin agent types stay unexecutable: Core is
        # still told about them and the Host strips them for want of a binding, which
        # beats guessing at a ceiling with no catalogue to measure it against.
        self._agent_tools = agent_tools
        # The agents a user or a project wrote. They ride the same projection as
        # plugin agents because the Host binds a name without asking who owns it,
        # and read per bind for the same reason as the catalogue above: an edited
        # file has to reach the next bind.
        self._agent_types = agent_types
        # The agent files that never loaded. The Runtime is told their names so
        # a spawn reports why the type is missing rather than that it is unknown.
        self._agent_rejections = agent_rejections
        # Set when the session runs its tools in a sandbox: Core is pointed at
        # the copies of the skills there.
        self._sandbox_skills = sandbox_skills
        self._client_tool_groups = client_tool_groups
        # Off on the Session API path: the app server declares a session's
        # client tools in ``AgentHarnessState.tools`` instead (``client_tool_groups``).
        self._client_tools_in_core = client_tools_in_core
        # The plugin parts the session's client runs: the model is not told
        # they are unsupported (an MCP App Vibe Desktop renders, DSK-2287).
        self._supported_parts = supported_parts
        self._bound: dict[str, SessionPlugins] = {}
        self._bound_contexts: dict[
            str, tuple[SessionPlugins, tuple[RustPluginContextDefinition, ...]]
        ] = {}
        # Per session, the install folder each plugin was first pinned from.
        self._source_roots: dict[str, dict[str, Path]] = {}
        # The set each session started with, which a re-pin does not replace.
        self._first_bound: dict[str, SessionPlugins] = {}
        self._binding: set[str] = set()
        # What each pin read (library account, install keys), until the bind
        # that follows it.
        self._pins: dict[str, _Pin] = {}
        self._observers: list[Callable[[str, SessionPlugins], Awaitable[None]]] = []
        self._release_observers: list[Callable[[str], Awaitable[None]]] = []
        self._commit_observers: list[
            Callable[[str, SessionPlugins], Awaitable[None]]
        ] = []

    def observe_bind_commits(
        self, observer: Callable[[str, SessionPlugins], Awaitable[None]]
    ) -> None:
        self._commit_observers.append(observer)

    def observe_releases(self, observer: Callable[[str], Awaitable[None]]) -> None:
        self._release_observers.append(observer)

    def observe_binds(
        self, observer: Callable[[str, SessionPlugins], Awaitable[None]]
    ) -> None:
        self._observers.append(observer)

    def bound(self, session_id: str) -> SessionPlugins | None:
        """What this session is actually running, or ``None`` before its bind."""
        return self._bound.get(session_id)

    def first_bound(self, session_id: str) -> SessionPlugins | None:
        """The set this session bound first, or ``None`` before its bind.

        Plugin hooks run against it. Their commands are compiled when the session
        starts and a re-pin cannot recompile them, so their files must not move to
        the re-pinned checkout either: a kept command would run the new files.
        """
        return self._first_bound.get(session_id)

    def source_root(self, session_id: str, plugin_name: str) -> Path | None:
        """The install folder this session last pinned ``plugin_name`` from.

        Kept across content changes of that install, so an identity derived
        from it (an MCP App's origin) is one per install and survives updates;
        a re-pin from another install moves it there, with the code the
        session then runs. The lock records only content, so a restored
        session records the install it found when it was restored.
        """
        return self._source_roots.get(session_id, {}).get(plugin_name)

    @property
    def installed_roots(self) -> Mapping[str, Path]:
        """Where each plugin was pinned from, as of the last scan.

        A name missing here was uninstalled since the pin, and the session
        holding its checkout is the last thing running it.
        """
        return dict(self._installed_roots)

    async def current_installed_definitions(self) -> list[ResolvedPluginDefinition]:
        if (
            self._installed_definitions is not None
            and self._harness_files is not None
            and self._scanned_config_inputs is not None
            and await asyncio.to_thread(plugin_scan_inputs, self._harness_files)
            == self._scanned_config_inputs
        ):
            return list(self._installed_definitions)
        return await self.rescan()

    async def rescan(self) -> list[ResolvedPluginDefinition]:
        """Re-read the installed roots and report the pin they would produce now.

        The Host half of ``plugin/reload``. It re-runs the discovery that built
        this provider and adopts the roots it found, so a subsequent ``pin``
        hands over what was just seen rather than what the process started with.

        Nothing is bound and no session changes. The caller routes a difference
        through ``config/write``, which keeps re-pinning on the one path that
        knows how to fail without breaking a running session.

        Raises without the discovery inputs the Host resolved from: saying so
        beats rescanning an empty tree and reporting everything uninstalled.
        """
        if self._harness_files is None:
            raise PluginReloadUnavailableError(
                "this Runtime cannot rescan for plugins: no discovery roots were "
                "configured"
            )
        # Capture discovery inputs before reading/resolving so a concurrent edit
        # forces the next check to rescan instead of stamping the new stat onto
        # an older resolution.
        scanned_inputs = await asyncio.to_thread(
            plugin_scan_inputs, self._harness_files
        )
        # The switches the Plugins page saved from another process, read without
        # re-merging the session's own config.
        current_orchestrator = await _with_current_files(self._config_orchestrator)
        resolution = await asyncio.to_thread(
            _resolve_installed,
            self._harness_files,
            current_orchestrator,
            packaged_builtin_plugin_roots()
            if self._builtin_plugin_roots is None
            else list(self._builtin_plugin_roots),
            self._credentials,
            self._workspace_assets,
        )
        self._installed_roots = {
            plugin.name: plugin.root for plugin in resolution.plugins
        }
        self._plugin_scopes = {
            plugin.name: plugin.scope for plugin in resolution.plugins
        }
        definitions = _requested_definitions_from_resolution(resolution)
        self._installed_definitions = tuple(definitions)
        self._scanned_config_inputs = scanned_inputs
        return definitions

    async def pin(
        self, requested: Sequence[ResolvedPluginDefinition], *, session_id: str
    ) -> PinnedPlugins:
        """Hand over the installed root of every plugin the request names.

        It reads only the path of each installed directory. The roots come from
        the resolve that produced the request, so they disagree only if the tree
        moved in between — which the Runtime catches when the ingest digest
        misses.

        A name this provider does not hold is left out rather than guessed at,
        and the Runtime turns the gap into ``plugin_pin_mismatch``.

        Each root travels with the names the ingest must prune from it, taken
        off the request's own ``source_format`` so it is the set the resolve
        that produced the request digested with. Deriving it here from
        anything else would reintroduce the mismatch it exists to prevent.
        """
        from mistralai_vibe_local_harness.vibe.plugins import (
            PinnedPackage,
            PinnedPlugins,
        )

        self._pins[session_id] = _Pin(
            account=self._library_account(requested),
            install_keys=self._install_keys(requested),
            library_names=frozenset(
                definition.name
                for definition in requested
                if self._plugin_scopes.get(definition.name) is SkillScope.REMOTE
            ),
        )
        # A re-pin from another install runs that install's code: its root.
        recorded = self._source_roots.setdefault(session_id, {})
        for definition in requested:
            if (root := self._installed_roots.get(definition.name)) is not None:
                recorded[definition.name] = root
        return PinnedPlugins(
            packages={
                definition.name: PinnedPackage(
                    root=self._installed_roots[definition.name],
                    ignored_names=plugin_runtime_state_names(
                        DetectedPluginFormat(definition.source_format)
                    ),
                )
                for definition in requested
                if definition.name in self._installed_roots
            }
        )

    async def bind(
        self, plugins: RestoredPlugins, *, session_id: str
    ) -> tuple[bytes, SessionPluginProjection]:
        """Resolve, materialize, snapshot, and project one session's checkouts.

        Nothing installed is read. The checkouts are handed to the resolver as
        the plugin directories outright, so ``plugin.root`` and every
        ``${PLUGIN_ROOT}`` land inside the tree the Runtime rebuilt.

        The set is assembled in locals and published in one assignment, so a
        failed re-bind leaves the previous set bound and running and a rejected
        ``config/write`` is a no-op rather than a broken session.

        ``plugins.snapshot`` decides which catalogue is published. Bytes are a
        restore, and the pinned catalogue wins: the remote schemas behind it
        were never covered by a package digest, so the fresh derivation is
        measured against the pin rather than replacing it. ``None`` is a create,
        where the derivation is the pin — unless this session already had one,
        which makes it a re-pin that carries the tools the derivation lost.
        """
        self._binding.add(session_id)
        # A restore has no pin: record the install found now for its checkouts.
        # Not the install keys of ${PLUGIN_DATA}, which a restore reads from its
        # record: the two can differ after a same-name install replaced it.
        recorded = self._source_roots.setdefault(session_id, {})
        for name in plugins.checkouts:
            if (root := self._installed_roots.get(name)) is not None:
                recorded.setdefault(name, root)
        previous = self._bound.get(session_id)
        # Taken now, so a failed bind drops it with the set it was for.
        pinned = self._pins.pop(session_id, _UNPINNED)
        resolution = await asyncio.to_thread(
            self._resolve, session_id, plugins.checkouts, pinned
        )
        materialized = await _materialize(
            resolution,
            self._plugin_mcp,
            self._connector_registry,
            enable_mcp=_mcp_enabled(self._config_orchestrator),
            config_orchestrator=self._config_orchestrator,
        )
        derived = build_snapshot(materialized)
        published = _pinned_snapshot(plugins.snapshot)
        if published is None:
            published = (
                derived
                if previous is None
                else retain_pinned_tools(derived, previous.snapshot)
            )
        bound = SessionPlugins(
            materialized=materialized,
            snapshot=published,
            workdir=self._workdir,
            routes=(
                MappingProxyType({})
                if published is derived
                else reconcile_plugin_routes(published, materialized)
            ),
        )
        # Off the event loop: it lists each plugin's Views folder.
        contexts = await asyncio.to_thread(
            core_plugins, bound, supported_parts=self._supported_parts
        )
        if self._sandbox_skills is not None:
            await self._sandbox_skills.install(materialized.resolution.skills.values())
        for observer in self._observers:
            await observer(session_id, bound)
        self._bound[session_id] = bound
        self._bound_contexts[session_id] = (bound, tuple(contexts))
        self._first_bound.setdefault(session_id, bound)
        if not isinstance(pinned, _Unpinned):
            await asyncio.to_thread(self._record_pin, session_id, pinned)
        commit_failed = False
        try:
            for observer in self._commit_observers:
                try:
                    await observer(session_id, bound)
                except Exception:
                    commit_failed = True
                    logger.warning(
                        "Failed to bind plugin client context", exc_info=True
                    )
        finally:
            # CancelledError is not an Exception, so without the finally a bind
            # cancelled mid-await would skip this tail entirely.
            released_during_bind = session_id not in self._binding
            self._binding.discard(session_id)
            if released_during_bind:
                # release() ran while the commit observers were in flight and
                # only cleared the in-progress marker; finish the release here
                # so the freshly published set does not outlive the session.
                await self._release(session_id)
            elif commit_failed:
                # Fail closed: the plugin set is published, but a session whose
                # client context could not be re-committed must not keep
                # executing tools under the previous pin.
                for observer in self._release_observers:
                    try:
                        await observer(session_id)
                    except Exception:
                        logger.warning(
                            "Failed to release plugin client context", exc_info=True
                        )
        # Derived, never published: the lock records this resolve, not the
        # ghosts the bound catalogue carries. A restore discards these anyway.
        return snapshot_bytes(derived), self._project(
            bound, contexts, session_id=session_id
        )

    def client_tool_groups(self, session_id: str) -> list[RustToolGroupDefinition]:
        """The client tool groups the plugins bound to ``session_id`` let it call."""
        bound = self._bound.get(session_id)
        if bound is None or self._client_tool_groups is None:
            return []
        return self._client_tool_groups(bound)

    def pin_client_tools_in_core(self, in_core: bool) -> None:
        """Put client plugin tools in Core, or leave them to ``AgentHarnessState.tools``.

        Set from the path the session opened on, which a later switch change
        does not move.
        """
        self._client_tools_in_core = in_core

    def core_plugins(
        self,
        bound: SessionPlugins,
        contexts: list[RustPluginContextDefinition] | None = None,
    ) -> list[RustPluginContextDefinition]:
        """``contexts``: what the module's ``core_plugins`` built for this ``bound``."""
        if contexts is None:
            cached = next(
                (c for b, c in self._bound_contexts.values() if b is bound), None
            )
            definitions = (
                core_plugins(bound, supported_parts=self._supported_parts)
                if cached is None
                else list(cached)
            )
        else:
            definitions = contexts
        if self._client_tool_groups is None or not self._client_tools_in_core:
            return definitions
        groups = {group.name: group for group in self._client_tool_groups(bound)}
        return [
            definition.model_copy(
                update={
                    "capabilities": definition.capabilities.model_copy(
                        update={
                            "tool_groups": [groups[definition.name]]
                            if definition.name in groups
                            else []
                        }
                    )
                }
            )
            for definition in definitions
        ]

    def agent_types(
        self, bound: SessionPlugins, *, session_id: str | None = None
    ) -> SessionPluginProjection:
        """The agent types ``bound`` and the agents folders declare, with each
        one's per-call resolver, resolved as a bind resolves them, from the
        agent files as the last rescan (``config/reload``) read them.
        """
        return self._project(bound, session_id=session_id)

    def _project(
        self,
        bound: SessionPlugins,
        contexts: list[RustPluginContextDefinition] | None = None,
        *,
        session_id: str | None = None,
    ) -> SessionPluginProjection:
        # Both halves out of the same resolve: an advertised agent type with no
        # profile is a name the model can call and the Runtime cannot spawn.
        from mistralai_vibe_local_harness.vibe.plugins import SessionPluginProjection

        skills = bound.materialized.resolution.skills
        definitions = project_model_invocable_plugin_contexts(
            self.core_plugins(bound, contexts), skills
        )
        if self._sandbox_skills is not None:
            from vibe.app_server._sandbox_skills import relocate_plugin_contexts

            definitions = relocate_plugin_contexts(
                definitions, skills, self._sandbox_skills.locate
            )
        agents = list(bound.materialized.resolution.agents)
        workspace = list(self._agent_types() if self._agent_types is not None else ())
        unloaded = tuple(
            self._agent_rejections() if self._agent_rejections is not None else ()
        )
        if not agents and not workspace:
            return SessionPluginProjection(
                definitions=definitions,
                rejected_agent_types=_rejected_agent_types(unloaded),
            )
        if self._agent_tools is None:
            logger.warning(
                "Not binding %d agent type(s): no tool catalogue to "
                "resolve their ceilings against",
                len(agents) + len(workspace),
            )
            return SessionPluginProjection(
                definitions=definitions,
                rejected_agent_types=_rejected_agent_types(unloaded),
            )
        tools = self._agent_tools(session_id)
        if "skill" in tools.available:
            plugin_skill_names = frozenset(
                skill.name
                for definition in definitions
                for skill in definition.capabilities.skills
            )
            tools = replace(tools, loadable_skills=plugin_skill_names)
        # A plugin advertises its agent types inside its own capabilities,
        # which this module cannot edit, so a workspace agent cannot take a
        # name a plugin claims without the model reading one owner's
        # description and getting the other's behaviour. It loses the name
        # here on every half at once.
        resolved = (
            resolve_agent_types(workspace, tools, reserved=plugin_agent_names(agents)),
            declared_agent_types(agents, tools),
        )
        return SessionPluginProjection(
            definitions=definitions,
            agent_profiles=tuple(
                profile for types in resolved for profile in types.profiles
            ),
            agent_permission_resolvers={
                name: resolver
                for types in resolved
                for name, resolver in types.permission_resolvers.items()
            },
            rejected_agent_types=_rejected_agent_types((
                *unloaded,
                *(rejection for types in resolved for rejection in types.rejections),
            )),
        )

    async def info(self, *, session_id: str) -> HarnessPluginInfo:
        """Project the bound set for ``plugin/info``.

        The Runtime forwards this without reading a field, so what crosses the
        seam is the shared wire model rather than a Vibe type. A session that
        has not bound answers with an empty catalogue: a read is not the place
        to raise, and "nothing is bound" is an answer.
        """
        from mistralai_vibe_local_harness.session_protocol import (
            PluginInfo as HarnessPluginInfo,
        )

        bound = self._bound.get(session_id)
        if bound is None:
            return HarnessPluginInfo()
        return HarnessPluginInfo.model_validate(
            plugin_info(bound).model_dump(mode="json", by_alias=True)
        )

    async def release(self, *, session_id: str) -> None:
        """Drop a session's bound set and the files its bind staged.

        Never raises: the Runtime calls this in a ``finally``.

        After a failed ``bind`` nothing was published, so the previous set is
        still the one in ``_bound`` and this returns without touching it —
        otherwise a rejected re-pin would take a working session's plugins down.

        ``${PLUGIN_DATA}`` is the plugin's durable folder and is not touched.
        Only the staged runtime files go, and the next bind rebuilds them.
        """
        if session_id in self._binding:
            # A bind is in flight. It keeps the marker until its commit
            # observers finish and then runs the release itself, so a close
            # during a re-pin cannot race the commit.
            self._binding.discard(session_id)
            return
        await self._release(session_id)

    async def _release(self, session_id: str) -> None:
        self._bound.pop(session_id, None)
        self._bound_contexts.pop(session_id, None)
        # A pin no bind followed (the Runtime rejected it) must not reach the
        # next bind of this session, a restore.
        self._pins.pop(session_id, None)
        self._source_roots.pop(session_id, None)
        self._first_bound.pop(session_id, None)
        for observer in self._release_observers:
            try:
                await observer(session_id)
            except Exception:
                logger.warning("Failed to release plugin client context", exc_info=True)
        try:
            await asyncio.to_thread(self._discard_runtime_files, session_id)
        except Exception:
            logger.warning(
                "Failed to drop the staged plugin runtime files of session %r",
                session_id,
                exc_info=True,
            )

    def _resolve(
        self, session_id: str, checkouts: Mapping[str, Path], pinned: _Pin | _Unpinned
    ) -> ResolvedPluginSet:
        """Resolve the checkouts as the plugin set, staging per session.

        ``${PLUGIN_DATA}`` is the plugin's durable folder; what the host builds
        from the checkout goes to the session's own staging root.

        Sorted by plugin name so the order the resolver sees does not depend on
        the order the Runtime happened to check the packages out.
        """
        sorted_names = sorted(checkouts)
        # What the set was pinned with: which plugins came from the library,
        # and each local plugin's install. From the pin itself, else, on a
        # restore, from its record: what is listed or installed under those
        # names now may be other plugins.
        record = (
            self._read_pin_record(session_id)
            if isinstance(pinned, _Unpinned)
            else _PinRecord(
                install_keys=pinned.install_keys, library_names=pinned.library_names
            )
        )
        resolution = PluginResolver(
            plugin_dirs=[checkouts[name] for name in sorted_names],
            plugin_scopes={
                checkouts[name].resolve(): self._scope_of(name, record)
                for name in sorted_names
            },
            data_root_base=PLUGIN_DATA_DIR.path,
            staging_root_base=self._data_root(session_id),
            # The checkouts are copies: a local plugin's data is keyed by where
            # it is installed.
            install_keys=self._checkout_install_keys(checkouts, record),
            remote_data_root=self._library_data_root(session_id, pinned),
            config_orchestrator=self._config_orchestrator,
            apply_switches=False,
            asset_cache=self._workspace_assets,
        ).resolve()
        for plugin in resolution.plugins:
            # ${PLUGIN_DATA} is handed out as writable, so it has to exist first.
            plugin.data_root.mkdir(parents=True, exist_ok=True)
            plugin.staging_root.mkdir(parents=True, exist_ok=True)
        return resolution

    def _data_root(self, session_id: str) -> Path:
        """The session's staging root: knowledge copies, libraries, ``.runtime``."""
        return _session_data_root(self._plugins_root, session_id)

    def _library_account(
        self, requested: Sequence[ResolvedPluginDefinition]
    ) -> str | None:
        """The account folder for the library plugins this pin takes, if any.

        A pin reads the library of the account signed in now, so that is the
        account those plugins' data belongs to. None: no library plugin, or no
        account known.
        """
        if not any(
            self._plugin_scopes.get(definition.name) is SkillScope.REMOTE
            for definition in requested
        ):
            return None
        config = (
            self._config_orchestrator.config
            if self._config_orchestrator is not None
            else None
        )
        return library_account_folder(config, self._credentials)

    def _install_keys(
        self, requested: Sequence[ResolvedPluginDefinition]
    ) -> dict[str, str]:
        """Each local plugin this pin takes, by name: the key of its install."""
        return {
            definition.name: plugin_install_key(self._installed_roots[definition.name])
            for definition in requested
            if definition.name in self._installed_roots
            and self._plugin_scopes.get(definition.name)
            not in {SkillScope.REMOTE, SkillScope.BUILTIN}
        }

    def _scope_of(self, name: str, record: _PinRecord | None) -> SkillScope:
        """A checkout's scope: what it was pinned as, else what it is now."""
        scope = self._plugin_scopes.get(name, SkillScope.PROJECT)
        if record is None:
            return scope
        if name in record.library_names:
            return SkillScope.REMOTE
        if name in record.install_keys and scope is SkillScope.REMOTE:
            return SkillScope.PROJECT
        return scope

    def _checkout_install_keys(
        self, checkouts: Mapping[str, Path], record: _PinRecord | None
    ) -> dict[Path, str]:
        """The install key of each checkout, from the pin or its record.

        A restore keeps the keys recorded when the set was bound: the plugin
        installed under that name now may be another install. A session bound
        before keys were recorded falls back to what is installed now.
        """
        if record is not None:
            keys = dict(record.install_keys)
        else:
            keys = self._install_keys_now(checkouts)
        return {checkouts[name]: key for name, key in keys.items() if name in checkouts}

    def _install_keys_now(self, checkouts: Mapping[str, Path]) -> dict[str, str]:
        return {
            name: plugin_install_key(self._installed_roots[name])
            for name in checkouts
            if name in self._installed_roots
        }

    def _read_pin_record(self, session_id: str) -> _PinRecord | None:
        """The record of the set the session last bound; None before records."""
        staging = self._data_root(session_id)
        recorded = staging / _INSTALL_KEYS_FILE
        empty = _PinRecord(install_keys={}, library_names=frozenset())
        try:
            loaded = json.loads(recorded.read_text(encoding="utf-8"))
        except FileNotFoundError:
            if (staging / _INSTALL_KEYS_INVALID_FILE).exists():
                # The last bind could not record its keys: none is trusted.
                return empty
            return None
        except (OSError, ValueError):
            # Unreadable: no key is trusted, each checkout is its own install.
            return empty
        if not isinstance(loaded, dict):
            return empty
        return _PinRecord(
            install_keys={
                name: value
                for name, value in loaded.items()
                if isinstance(name, str)
                and isinstance(value, str)
                and is_plugin_install_key(value)
            },
            library_names=frozenset(
                name for name, value in loaded.items() if value == _LIBRARY_PLUGIN
            ),
        )

    def _record_pin(self, session_id: str, pin: _Pin) -> None:
        """Record what the bound set's pin read, for the session's restores.

        Written only once a bind published the set, so a rejected re-pin leaves
        the records of the set the session still runs. A record that cannot be
        written never stays describing an older set: the account record is
        removed (a restore keeps library data to the session), and the install
        keys are moved aside, read as ``{}`` (a restore keys each checkout by
        itself), never another account's or another install's folder.
        """
        staging = self._data_root(session_id)
        account = staging / _LIBRARY_ACCOUNT_FILE
        try:
            _write_record(account, pin.account)
        except OSError:
            with suppress(OSError):
                account.unlink(missing_ok=True)
            logger.warning(
                "Failed to record the library account of session %r",
                session_id,
                exc_info=True,
            )
        keys = staging / _INSTALL_KEYS_FILE
        invalid = staging / _INSTALL_KEYS_INVALID_FILE
        try:
            content = {
                **dict(pin.install_keys),
                **dict.fromkeys(pin.library_names, _LIBRARY_PLUGIN),
            }
            _write_record(keys, json.dumps(content, sort_keys=True))
        except OSError:
            # Not removed: a missing file means a session from before the
            # record, which falls back to what is installed now. Moved aside
            # instead, which needs no space on a full disk, and read as {}.
            with suppress(OSError):
                if keys.exists():
                    keys.replace(invalid)
                else:
                    invalid.touch()
            logger.warning(
                "Failed to record the install keys of session %r",
                session_id,
                exc_info=True,
            )
        else:
            # Only once the record is written: a marker left behind is the safe
            # side, since a present record always wins over it.
            with suppress(OSError):
                invalid.unlink(missing_ok=True)

    def _library_data_root(self, session_id: str, pinned: _Pin | _Unpinned) -> Path:
        """Where this session's library plugins keep their data.

        The folder of the account the pin being bound read the library of, else,
        on a restore, the one recorded for the set the session last bound. With
        neither (no account was known, or the session predates the record), the
        session keeps its library plugins' data to itself.
        """
        staging = self._data_root(session_id)
        if isinstance(pinned, _Unpinned):
            try:
                folder = (staging / _LIBRARY_ACCOUNT_FILE).read_text(encoding="utf-8")
            except (OSError, ValueError):
                # Unreadable, or not text: no record.
                folder = ""
        else:
            folder = pinned.account or ""
        if is_library_account_folder(folder):
            return REMOTE_PLUGIN_DATA_DIR.path / folder
        return staging / ".library-data"

    def _discard_runtime_files(self, session_id: str) -> None:
        shutil.rmtree(self._data_root(session_id) / ".runtime", ignore_errors=True)


class AgentTypesCache:
    """A Session's ``UnifiedPluginProvider.agent_types``, resolved again only
    once something it reads is replaced: the context (a move), its
    configuration (a write or a reload), its bound plugins, or the subagents
    its agents folders declare (a reload's rescan).

    The target runtime's approval gate and price limit read it at each
    subagent call, which a resolve per call would slow down; a local Session
    resolves once per bind.
    """

    def __init__(self) -> None:
        self._read: tuple[object, ...] = ()
        self._session_id: str | None = None
        self._projection: SessionPluginProjection | None = None

    def __call__(
        self, context: UnifiedSessionContext, *, session_id: str | None = None
    ) -> SessionPluginProjection:
        read = (
            context,
            context.config_orchestrator.config,
            context.plugins,
            *context.agents.get_subagents(),
        )
        if (
            self._projection is None
            or self._session_id != session_id
            or len(read) != len(self._read)
            or any(
                now is not before for now, before in zip(read, self._read, strict=True)
            )
        ):
            self._projection = (
                context.plugin_provider.agent_types(context.plugins)
                if session_id is None
                else context.plugin_provider.agent_types(
                    context.plugins, session_id=session_id
                )
            )
            self._read = read
            self._session_id = session_id
        return self._projection


def _write_record(recorded: Path, content: str | None) -> None:
    """Replace ``recorded`` with ``content`` at once, or remove it for None."""
    if content is None:
        recorded.unlink(missing_ok=True)
        return
    recorded.parent.mkdir(parents=True, exist_ok=True)
    staged = recorded.with_name(f"{recorded.name}.{uuid4().hex}")
    try:
        staged.write_text(content, encoding="utf-8")
        staged.replace(recorded)
    except OSError:
        staged.unlink(missing_ok=True)
        raise


def _plugins_root(storage_root: Path) -> Path:
    return Path(storage_root).expanduser().resolve() / "plugins"


def _session_data_root(plugins_root: Path, session_id: str) -> Path:
    return plugins_root / "data" / session_id


def delete_session_plugin_staging(storage_root: Path, session_id: str) -> None:
    """Remove a deleted session's staged plugin files, which outlive its closes.

    ``${PLUGIN_DATA}`` is not there: it belongs to the installed plugin and
    stays (DSK-2399). This is the session's own staging folder, with its
    records of the library account and install keys.

    ``storage_root`` is the one ``UnifiedPluginProvider`` was built with. An ID
    that is not a single path segment names no session's folder and is ignored.
    A folder that is a link goes as a link. A removal that fails is logged, not
    raised: the session itself is already deleted, so its delete has succeeded.
    """
    if session_id in {"", ".", ".."} or Path(session_id).name != session_id:
        return
    data = _session_data_root(_plugins_root(storage_root), session_id)
    try:
        if data.is_symlink():
            data.unlink()
        else:
            shutil.rmtree(data)
    except FileNotFoundError:
        return
    except OSError:
        logger.warning(
            "Could not remove the staged plugin files of deleted session %s at %s",
            session_id,
            data,
            exc_info=True,
        )


def _pinned_snapshot(blob: bytes | None) -> ResolvedPluginSnapshot | None:
    """The catalogue a restore recorded, or ``None`` when this is a create.

    Empty bytes mean "restored, and the lock pinned no plugins" — nothing to
    honour and nothing to compare, so it reads the same as a create.

    A blob that will not parse fails the restore. The bytes are digest-verified
    by the time they arrive, so the only way here is a schema this build no
    longer understands, and a session whose recorded catalogue cannot be read
    cannot have its history honestly replayed.
    """
    if not blob:
        return None

    from mistralai_vibe_local_harness.vibe.plugins import (
        PluginRestoreDiagnostic,
        PluginRestoreDiagnosticCode,
        PluginRestoreError,
    )

    try:
        snapshot = ResolvedPluginSnapshot.model_validate_json(blob)
        validate_resolved_plugin_snapshot(snapshot)
    except (ValidationError, ValueError) as error:
        raise PluginRestoreError([
            PluginRestoreDiagnostic(
                code=PluginRestoreDiagnosticCode.LOCK_INVALID,
                message=f"the pinned plugin snapshot cannot be read: {error}",
            )
        ]) from error
    return snapshot


def plugin_issues(plugins: SessionPlugins) -> list[ConfigIssue]:
    """Project the resolution diagnostics onto the session's runtime snapshot.

    Dropping a broken plugin is only defensible if the operator is told which
    one went, and ``runtime/read`` already carries config issues, so a dropped
    plugin joins them there rather than opening a surface of its own.

    Sorted, because resolution emits in pipeline order and that is not a
    contract. ``severity``, ``code`` and ``component`` stay Vibe-internal.

    Nothing is redacted here, because every diagnostic arrives redacted. A
    parse that would have seen a credential rejects the value with it left out,
    and a failure quoted from a client Vibe does not author is stripped where
    it is caught (`redact_failure`). This surface publishes the message
    verbatim, so a diagnostic that carries a secret has already leaked it.
    """
    return [
        ConfigIssue(file=str(issue.file), message=issue.message)
        for issue in sorted(
            user_facing_issues(plugins.issues),
            key=lambda item: (str(item.file), item.code or "", item.message),
        )
    ]


def plugin_info(plugins: SessionPlugins) -> PluginInfo:
    """Project the resolved plugins into the public ``plugin/info`` catalogue.

    The snapshot's collections are keyed by kind and the public shape is one
    flat list, so they fold into it plugin by plugin in snapshot order and
    within a plugin in a fixed kind order. Two Hosts that resolved the same tree
    render the same list, which is what the canonical ordering is carried for.

    ``mcp_server`` is the one kind not read off the snapshot, which carries the
    catalog those servers answered with and no server definitions. It comes off
    the materialized set, widened by the servers the pinned routes name: at
    restore a server that did not answer still owns tools the session runs. One
    that never answered and owns nothing is reported through ``plugin_issues``
    instead of listed as part of an environment nobody has.

    ``config`` is populated on that kind alone, through the redacting
    projection. The only other per-component configuration Vibe holds is a
    hook's, and a hook config is an operator's command line.
    """
    snapshot = plugins.snapshot
    resolution = plugins.materialized.resolution
    pins = {plugin.name: plugin.content_digest for plugin in resolution.plugins}
    sources = _component_sources(plugins)
    return PluginInfo(
        workdir=str(plugins.workdir),
        components=[
            component
            for entry in snapshot.plugins
            for component in _plugin_components(sources, entry.name)
        ],
        # A debugging aid, not a serialized snapshot: that schema is
        # Vibe-versioned and must not become public by being echoed here.
        raw={
            "version": snapshot.version,
            "plugins": {
                entry.name: {
                    "manifestDigest": entry.manifest_digest,
                    # Absent once a pinned plugin is uninstalled. The session
                    # runs off the checkout either way.
                    "contentSha256": pins.get(entry.name),
                }
                for entry in snapshot.plugins
            },
            # Only the routes that moved: a component absent here is live.
            "routes": {
                f"{group}.{function}": status
                for (group, function), status in sorted(plugins.routes.items())
                if status != "live"
            },
        },
    )


@dataclass(frozen=True, slots=True)
class PluginRouteFailure:
    """Why a call into a pinned tool route must not be executed."""

    code: str
    message: str

    retryable: bool = False
    """Never. Both causes are settled facts about this bind, so a retry repeats them."""


def plugin_route_failure(
    plugins: SessionPlugins, group: str, function: str
) -> PluginRouteFailure | None:
    """The failure a call into one route must produce, or ``None`` to proceed.

    The check ``schema_fingerprint`` exists for. A remote tool's schema is the
    one part of a plugin environment a package digest cannot pin, so the
    fingerprint recorded at pin time is compared against what the source
    answered with at bind.

    The conversation was built against the pinned schema — the model chose
    arguments for it, the journal records results shaped by it — so running
    those arguments against a schema that moved is not a degraded call but a
    call into a different tool wearing the same name.
    """
    status = plugins.route_status(group, function)
    if status == "live":
        return None
    name = f"{group}.{function}"
    if status == "stale":
        return PluginRouteFailure(
            code="plugin_catalog_changed",
            message=(
                f"The tool {name!r} is not the tool this session pinned: its source "
                "now advertises a different schema, or no longer advertises it at "
                "all. Start a new session to pick up the current catalogue."
            ),
        )
    if (group, function) in _excluded_mcp_route_keys(plugins):
        return PluginRouteFailure(
            code="plugin_source_unavailable",
            message=(
                f"The tool {name!r} cannot be called because its source is excluded "
                "by the current tool filters."
            ),
        )
    return PluginRouteFailure(
        code="plugin_source_unavailable",
        message=(
            f"The tool {name!r} cannot be called because its source did not answer "
            "when this session was restored. Reload the plugins once the source is "
            "reachable again."
        ),
    )


def _excluded_mcp_route_keys(plugins: SessionPlugins) -> set[PluginRouteKey]:
    """Pinned routes whose MCP server was intentionally skipped by tool filters."""
    excluded = plugins.materialized.excluded_mcp_sources
    if not excluded:
        return set()
    return {
        (route.group_name, route.function_name)
        for route in plugins.snapshot.tool_routes
        if route.source_kind == "mcp"
        and (route.plugin_name, route.source_id) in excluded
    }


_RELOAD_NOTICE_CODES = frozenset({
    "plugin.mcp.connection_failed",
    "plugin.connector.unavailable",
    "plugin.connector.runtime_unavailable",
})


def plugin_reload_notices(plugins: SessionPlugins) -> list[str]:
    """What a reload has to say when it worked and still did not fix everything.

    A reload that reaches here succeeded. What is left is the part a rescan
    cannot repair — a source still unreachable, and the tools the session keeps
    carrying because of it — which is a remark, not a failed command. There is
    no plugin event in the closed union, so a notice is the whole signal and a
    Client that cares re-reads ``plugin/info``.
    """
    notices = [
        issue.message
        for issue in sorted(plugins.issues, key=lambda item: item.message)
        if issue.code in _RELOAD_NOTICE_CODES
    ]
    excluded_routes = _excluded_mcp_route_keys(plugins)
    unavailable = sorted(
        f"{group}.{function}"
        for (group, function), status in plugins.routes.items()
        if status == "unavailable" and (group, function) not in excluded_routes
    )
    if unavailable:
        notices.append(
            "These plugin tools are no longer offered by their source and calling "
            f"one will fail: {', '.join(unavailable)}."
        )
    return notices


PLUGIN_HOOKS_RELOAD_NOTICE = (
    "Plugin hooks changed. They apply to new sessions; this session keeps the "
    "hooks it started with."
)


def plugin_hook_signature(plugins: SessionPlugins) -> tuple[str, ...]:
    """What a session's plugin hooks run, to tell whether a reload changed them.

    A session's hooks are bound to its engine when it starts, so a reload cannot swap
    them; comparing this before and after tells the user when it matters. The whole
    hook config counts, since a changed ``match``, ``timeout`` or ``strict`` changes
    what the session enforces, and so does the order: hooks run in it, so it decides
    who rewrites first and whose deny wins. Hooks written for another tool never run,
    so they do not count. Where the plugin files sit does not count either: the
    pinned copy moves whenever any file of the plugin changes.
    """
    return tuple(
        hook.model_dump_json(include={"config", "source", "plugin_name", "order"})
        for hook in plugins.materialized.resolution.runtime_hooks
        if hook.protocol is HookProtocol.VIBE
    )


async def _with_current_files(
    orchestrator: ConfigOrchestrator[VibeConfigSchema] | None,
) -> ConfigOrchestrator[VibeConfigSchema] | None:
    if orchestrator is None:
        return None
    current = orchestrator.copy()
    await current.reload_files()
    return current


def plugin_change_context(before: SessionPlugins, after: SessionPlugins) -> str | None:
    """What the model is told when a reload adds or removes plugins mid-session.

    The model only sees its skill and tool catalogue change between turns; without
    this, it reads the change as its own earlier mistake.
    """
    previous = _skills_by_plugin(before)
    current = _skills_by_plugin(after)
    added = sorted(current.keys() - previous.keys())
    removed = sorted(previous.keys() - current.keys())
    if not added and not removed:
        return None
    lines = ["The user changed which plugins this session uses."]
    lines += [f"- Turned on: {_plugin_line(name, current[name])}" for name in added]
    lines += [f"- Turned off: {_plugin_line(name, previous[name])}" for name in removed]
    lines.append(
        "Use the current plugins from now on; earlier answers about them may be "
        "out of date."
    )
    return "\n".join(lines)


def _skills_by_plugin(plugins: SessionPlugins) -> dict[str, list[str]]:
    return {
        plugin.descriptor.name: list(plugin.skills)
        for plugin in plugins.materialized.resolution.installed
        if plugin.status == "loaded"
    }


def _plugin_line(name: str, skills: list[str]) -> str:
    if not skills:
        return f"`{name}`"
    return f"`{name}` (skills: {', '.join(sorted(skills))})"


def pinned_plugin_hook(
    bound: SessionPlugins | None, hook: RuntimeHookDefinition
) -> RuntimeHookDefinition:
    """The session's pinned copy of ``hook``, which names its checkout and data dir.

    Matched by plugin and declared name. A plugin a reload dropped, or a session with
    no plugins bound, keeps the hook as resolved at start.
    """
    if bound is None:
        return hook
    return next(
        (
            candidate
            for candidate in bound.materialized.resolution.runtime_hooks
            if candidate.plugin_name == hook.plugin_name
            and candidate.declared_name == hook.declared_name
        ),
        hook,
    )


def plugin_components_by_owner(
    plugins: SessionPlugins,
) -> Mapping[str, tuple[PluginComponent, ...]]:
    """The same catalogue ``plugin/info`` publishes, kept attributed to its owners.

    ``plugin/info`` folds these into one flat list, and three of the kinds
    carry a name no client can trace back to a plugin. A Vibe-owned reader in
    this process keeps the boundaries the projection drops.
    """
    sources = _component_sources(plugins)
    return {
        entry.name: tuple(_plugin_components(sources, entry.name))
        for entry in plugins.snapshot.plugins
    }


@dataclass(frozen=True, slots=True)
class _ComponentSources:
    """The inputs the flat component list is folded from, prepared once."""

    snapshot: ResolvedPluginSnapshot
    roots: Mapping[str, Path]
    agent_kinds: Mapping[str, PluginComponentKind]
    mcp_servers: tuple[PluginMCPServerDefinition, ...]


def _component_sources(plugins: SessionPlugins) -> _ComponentSources:
    materialized = plugins.materialized
    resolution = materialized.resolution
    listed = materialized.connected_mcp_sources | {
        (route.plugin_name, route.source_id)
        for route in plugins.snapshot.tool_routes
        if route.source_kind == "mcp"
    }
    return _ComponentSources(
        snapshot=plugins.snapshot,
        roots={plugin.name: plugin.root for plugin in resolution.plugins},
        agent_kinds={
            definition.name: _agent_kind(definition) for definition in resolution.agents
        },
        mcp_servers=tuple(
            sorted(
                (
                    definition
                    for definition in resolution.mcp_servers
                    if (definition.plugin_name, definition.source_id) in listed
                ),
                key=lambda item: (item.plugin_name, item.source_id),
            )
        ),
    )


def _plugin_components(
    sources: _ComponentSources, plugin: str
) -> Iterator[PluginComponent]:
    """Fold one plugin's snapshot collections into the flat component list."""
    snapshot = sources.snapshot

    def owned[T: object](collection: Iterable[T]) -> Iterator[T]:
        return (
            item for item in collection if getattr(item, "plugin_name", None) == plugin
        )

    def component(
        kind: PluginComponentKind, name: str, ref: PluginPathRef | None
    ) -> PluginComponent:
        return PluginComponent(
            kind=kind, name=name, source_path=_source_path(ref, sources.roots)
        )

    for skill in owned(snapshot.skills):
        yield component("skill", skill.name, skill.path)
    for folder in owned(snapshot.knowledge):
        yield component("knowledge", folder.name, folder.path)
    for agent in owned(snapshot.agents):
        yield component(
            sources.agent_kinds.get(agent.name, "agent"), agent.name, agent.path
        )
    for library in owned(snapshot.libraries):
        yield component("library", library.alias, library.source_path)
    for hook in owned(snapshot.hooks):
        yield component("hook", hook.declared_name, hook.config_file)
    for definition in owned(sources.mcp_servers):
        yield PluginComponent(
            kind="mcp_server",
            name=definition.source_id,
            source_path=str(definition.config_file),
            config=_mcp_server_config(definition.server),
        )
    for connector in owned(snapshot.connectors):
        yield component("connector", connector.source_id, None)
    for group in owned(snapshot.tool_groups):
        for tool in group.tools:
            yield component("tool", f"{group.name}.{tool.name}", None)


def _mcp_server_config(server: MCPServer) -> dict[str, JsonValue]:
    """Project one MCP server onto the redacted shape ``plugin/info`` publishes.

    Positional, per the contract's redaction rule: a fixed list of positions
    known to hold no credential, not a dump with the risky keys removed. A field
    added to the config model upstream stays out until someone adds it here.

    The argument vector is the one position that looked safe and is not, so it
    is published by name like ``env`` and the headers rather than verbatim.
    """
    if isinstance(server, MCPStdio):
        return {
            "transport": server.transport,
            "argv": list(redact_argv(server.argv())),
            "env": list(redact_names(server.env)),
            "cwd": server.cwd,
        }
    if isinstance(server, MCPHttp | MCPStreamableHttp):
        return {
            "transport": server.transport,
            "url": redact_url(server.url),
            "headers": list(redact_names(server.http_headers())),
        }
    return {}


def _agent_kind(definition: PluginAgentDefinition) -> PluginComponentKind:
    """Split agents by the type their document declares."""
    return (
        "subagent" if definition.profile.agent_type is AgentType.SUBAGENT else "agent"
    )


def _source_path(ref: PluginPathRef | None, roots: Mapping[str, Path]) -> str | None:
    """Join a portable reference against the checkout root, at read time.

    A component with no file on disk keeps no source path, and a reference to a
    plugin that is not installed is dropped rather than guessed at.
    """
    if ref is None or ref.plugin not in roots:
        return None
    return str(resolve_plugin_path(ref, dict(roots)))


def core_plugins(
    plugins: SessionPlugins,
    *,
    supported_parts: frozenset[UnsupportedPart] = frozenset(),
) -> list[RustPluginContextDefinition]:
    """Project the resolved plugins into the Harness Core configuration.

    The lock pins what the plugin environment *is*; this is what Core can *use*.
    Core is handed real paths rather than the snapshot's portable refs, because
    it reads SKILL.md, knowledge folders and agent files off disk itself.

    Tool groups are withheld: Core calls what it advertises, and they have no
    execution adapter yet, so advertising them would fail turns rather than run
    anything. The tool catalogue still reaches the snapshot and ``plugin/info``.
    Hook bindings are withheld here too: the session compiles a plugin's hooks
    with the user's own, so they bind on the session's capability set instead.
    """
    resolution = plugins.materialized.resolution
    return _plugin_contexts(
        resolution,
        knowledge=_core_knowledge(plugins.materialized.knowledge),
        agents=_core_agents(resolution.agents),
        supported_parts=supported_parts,
    )


def _plugin_contexts(
    resolution: ResolvedPluginSet,
    *,
    knowledge: Mapping[str, list[RustKnowledgeFolderDefinition]],
    agents: Mapping[str, list[RustAgentTypeDefinition]],
    supported_parts: frozenset[UnsupportedPart] = frozenset(),
) -> list[RustPluginContextDefinition]:
    from mistralai_vibe_local_harness.protocol import (
        RustHarnessCapabilitySet,
        RustPluginContextDefinition,
    )

    owners = {plugin.component_prefix: plugin.name for plugin in resolution.plugins}
    skills = _core_skills(resolution.skills, owners)
    return [
        RustPluginContextDefinition(
            name=plugin.name,
            description=_described_with_unsupported_parts(plugin, supported_parts),
            path=str(plugin.root),
            capabilities=RustHarnessCapabilitySet(
                skills=skills[plugin.name],
                knowledge_folders=knowledge.get(plugin.name, []),
                agent_types=agents.get(plugin.name, []),
            ),
        )
        for plugin in sorted(resolution.plugins, key=lambda item: item.name)
    ]


def _described_with_unsupported_parts(
    plugin: PluginDescriptor, supported_parts: frozenset[UnsupportedPart]
) -> str:
    """The plugin's description, and the parts not supported here (DSK-2284)."""
    note = unsupported_note(plugin, supported=supported_parts)
    return plugin.description if note is None else f"{plugin.description} {note}"


def _core_skills(
    skills: Mapping[str, SkillInfo], owners: Mapping[str, str]
) -> Mapping[str, list[RustSkillDefinition]]:
    """Group plugin skills by owning plugin, under their ``plugin:name`` alias.

    Core accepts that alias verbatim, so the name the model sees is the one the
    resolver assigned. The path is the runtime path, which for a foreign format
    is the SKILL.md synthesized during resolution. Core takes one skill per
    path, so when two aliases share a SKILL.md the first keeps it.
    """
    from mistralai_vibe_local_harness.protocol import RustSkillDefinition

    grouped: dict[str, list[RustSkillDefinition]] = defaultdict(list)
    used: set[str] = set()
    for alias, skill in skills.items():
        prefix, _, _ = alias.partition(":")
        owner = owners.get(prefix)
        path = plugin_skill_runtime_path(skill)
        if owner is None or path is None:
            continue
        if str(path) in used:
            logger.warning(
                "Dropped skill %r: another skill has the same files at %s", alias, path
            )
            continue
        definition = _accept(
            RustSkillDefinition,
            owner,
            name=alias,
            description=skill.description,
            path=str(path),
        )
        if definition is not None:
            used.add(str(path))
            grouped[owner].append(definition)
    return grouped


def _core_knowledge(
    definitions: Iterable[PluginKnowledgeDefinition],
) -> Mapping[str, list[RustKnowledgeFolderDefinition]]:
    """Group materialized knowledge folders by owning plugin.

    The runtime root is the staged copy under the plugin data root, so Core
    never reads the plugin tree itself. It is read-only: a plugin publishes
    knowledge, it does not host a scratchpad.
    """
    from mistralai_vibe_local_harness.protocol import RustKnowledgeFolderDefinition

    grouped: dict[str, list[RustKnowledgeFolderDefinition]] = defaultdict(list)
    for definition in definitions:
        folder = _accept(
            RustKnowledgeFolderDefinition,
            definition.plugin_name,
            name=definition.name,
            description=definition.description,
            path=str(definition.runtime_root),
            access="read_only",
        )
        if folder is not None:
            grouped[definition.plugin_name].append(folder)
    return grouped


def plugin_agent_sources(
    definitions: Iterable[PluginAgentDefinition],
) -> list[AgentTypeSource]:
    # The plugin spelling of an agent file, in the shape the shared resolver reads.
    # One expression, shared by the advertised type and the profile behind it: if
    # the two drifted, the model would read one file and the child would spawn
    # from another.
    return [
        AgentTypeSource(
            name=definition.name,
            profile=definition.profile,
            path=definition.source_file,
            owner=definition.plugin_name,
            source_name=definition.source_name,
        )
        for definition in definitions
    ]


def plugin_agent_names(definitions: Iterable[PluginAgentDefinition]) -> frozenset[str]:
    """The agent-type names plugins claim, whether or not they resolve."""
    return frozenset(definition.name for definition in definitions)


def _core_agents(
    definitions: Iterable[PluginAgentDefinition],
) -> Mapping[str, list[RustAgentTypeDefinition]]:
    """Group plugin agent types by owning plugin."""
    by_plugin: dict[str, list[AgentTypeSource]] = defaultdict(list)
    for source in plugin_agent_sources(definitions):
        by_plugin[source.owner].append(source)
    # A plugin whose every agent was dropped keeps no entry at all, and a plugin
    # that declared none never had one. Callers read this per plugin and take a
    # missing name as "no agent types".
    grouped: dict[str, list[RustAgentTypeDefinition]] = defaultdict(list)
    for plugin_name, sources in by_plugin.items():
        for definition in resolve_agent_types(sources).definitions:
            grouped[plugin_name].append(definition)
    return grouped


def _rejected_agent_types(
    rejections: Iterable[AgentTypeRejection],
) -> tuple[RejectedAgentType, ...]:
    from mistralai_vibe_local_harness.vibe.plugins import RejectedAgentType

    return tuple(
        RejectedAgentType(agent_type=rejection.name, reason=rejection.reason)
        for rejection in rejections
        if rejection.name.strip()
    )


def declared_agent_types(
    definitions: Iterable[PluginAgentDefinition], tools: AgentToolCatalogue
) -> ResolvedAgentTypes:
    """The bindings behind a plugin's agent types, and the ones rejected."""
    return resolve_agent_types(plugin_agent_sources(definitions), tools)


def _accept[T](model: type[T], plugin: str, **fields: object) -> T | None:
    """Build a Core definition, dropping it if Core will not have it.

    Core validates harder than the resolver — a blank description or a name that
    is not a valid alias passes here and is rejected there. One bad component
    never stops a session, so it is dropped rather than allowed to fail config
    construction and take the session down.
    """
    try:
        return model(**fields)  # pyright: ignore[reportCallIssue]
    except ValidationError as error:
        logger.warning(
            "Dropped %s from plugin %r: %s",
            model.__name__,
            plugin,
            error,
            exc_info=True,
        )
        return None
