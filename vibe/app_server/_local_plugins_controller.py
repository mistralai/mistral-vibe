"""The ``plugins/local/*`` API: installed plugins listed and toggled from Desktop.

A plugin is addressed by its manifest name, which is also what
``disabled_plugins`` lists.

Each row is the effective entry of the RFC "Plugins local and remote
resolution" (DSK-2061): what a new session gets where no linked project
applies (``effective``), whether the user's switch can change it
(``locked``), and the linked projects where sessions get something else
(``exceptions``). One list call covers every linked project: the layers they
all share are built once, and each project only adds its own config and
plugins on top.

The user's AI Registry plugins are listed too, as the ``remote`` scope
(``vibe.core.plugins.remote``): those that are on resolve from their download,
those that are off from the last synced list. Their switch writes to le-chat,
the choice Vibe Work reads, rather than to ``disabled_plugins``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence, Set as AbstractSet
from dataclasses import dataclass, replace
import json
import logging
from pathlib import Path
import tempfile
from typing import TYPE_CHECKING, Any, TypedDict, cast

if TYPE_CHECKING:
    from vibe.app_server._workspace_assets import WorkspaceAssetsCache

from pydantic import JsonValue, ValidationError

from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._model import ProtocolModel
from vibe.app_server._plugins import session_builtin_plugin_roots
from vibe.app_server._session_backend_port import (
    ResolvedConnector,
    ResolvedConnectorCatalog,
)
from vibe.app_server.connector_catalog import connector_readiness
from vibe.app_server.models import PluginComponentKind, PluginScope
from vibe.app_server.protocol import (
    LocalPluginComponent,
    LocalPluginConnector,
    LocalPluginConnectorStatus,
    LocalPluginContents,
    LocalPluginEffective,
    LocalPluginException,
    LocalPluginIssue,
    LocalPluginStarterPrompt,
    LocalPluginSummary,
    LocalPluginWarning,
    LocalSkillRefusalData,
    PluginsLocalDetailsParams,
    PluginsLocalDetailsResponse,
    PluginsLocalListParams,
    PluginsLocalListResponse,
    PluginsLocalSetEnabledParams,
    PluginsLocalSetEnabledResponse,
    PluginUnsupportedPart,
    ProtocolErrorCode,
    RemoteRegistryPluginRef,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.default_orchestrator import with_project_layer
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layer import ConfigLayerError
from vibe.core.config.models import MCPServer, MCPStdio
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.paths import PLUGIN_DATA_DIR, PLUGIN_STAGING_DIR
from vibe.core.platform_auth import PlatformCredentialFactory
from vibe.core.plugins import (
    InstalledPlugin,
    PluginConfigIssue,
    PluginDescriptor,
    PluginResolver,
    PluginSwitchShadowedError,
    PluginToggles,
    ResolvedPluginSet,
    is_library_switch_locked,
    is_required_plugin,
    set_plugin_enabled,
    user_facing_issues,
)
from vibe.core.plugins._compatibility import typescript_identifier
from vibe.core.plugins.remote import (
    RemotePlugin,
    RemotePluginConnector,
    RemotePluginsError,
    RemotePluginsState,
    current_remote_plugins_state,
    library_plugin_data_root,
    refresh_remote_plugins,
    remote_plugin_for_root,
    remote_plugin_pending,
    remote_plugin_preview,
    remote_plugin_progress,
    remote_plugins_read_error,
    remote_plugins_syncing,
    set_remote_plugin_enabled,
)
from vibe.core.plugins.unsupported import UnsupportedPart, unsupported_parts
from vibe.core.plugins.views import plugin_views
from vibe.core.skills.models import SkillScope

__all__ = ["LOCAL_PLUGIN_METHODS", "ConnectorCatalogReader", "LocalPluginsController"]

logger = logging.getLogger(__name__)

LOCAL_PLUGIN_METHODS = frozenset({
    "plugins/local/details",
    "plugins/local/list",
    "plugins/local/setEnabled",
})

type SessionFiles = Callable[[Path | None], HarnessFilesManager]
type OrchestratorLoader = Callable[
    [HarnessFilesManager], Awaitable[ConfigOrchestrator[VibeConfigSchema]]
]
# The connector catalog the process holds for the account a config names,
# never waiting on the service; None when it holds none.
type ConnectorCatalogReader = Callable[
    [ConfigOrchestrator[VibeConfigSchema]], Awaitable[ResolvedConnectorCatalog | None]
]


class LocalPluginsController:
    def __init__(
        self,
        session_files: SessionFiles,
        load_orchestrator: OrchestratorLoader,
        builtin_plugin_roots: Callable[[], Sequence[Path]],
        connector_catalog: ConnectorCatalogReader | None = None,
        credentials: PlatformCredentialFactory | None = None,
        workspace_assets: WorkspaceAssetsCache | None = None,
    ) -> None:
        """``session_files(None)`` is the user's own config, the one toggles write."""
        self._session_files = session_files
        self._load_orchestrator = load_orchestrator
        self._builtin_plugin_roots = builtin_plugin_roots
        self._connector_catalog = connector_catalog
        self._credentials = credentials
        self._workspace_assets = workspace_assets

    async def dispatch(
        self,
        method: str,
        raw_params: dict[str, Any],
        *,
        supported: AbstractSet[UnsupportedPart] = frozenset(),
    ) -> ProtocolModel:
        """``supported``: the parts the client runs, never reported unsupported.

        Dropped from every plugin the response carries, whether Vibe read it
        from its files or le-chat's library list (``unsupportedParts``).
        """
        match method:
            case "plugins/local/list":
                listed = await self._list(
                    validate_params(PluginsLocalListParams, raw_params)
                )
                return listed.model_copy(
                    update={
                        "plugins": [
                            _without_parts(plugin, supported)
                            for plugin in listed.plugins
                        ]
                    }
                )
            case "plugins/local/setEnabled":
                toggled = await self._set_enabled(
                    validate_params(PluginsLocalSetEnabledParams, raw_params)
                )
                return toggled.model_copy(
                    update={"plugin": _without_parts(toggled.plugin, supported)}
                )
            case "plugins/local/details":
                details = await self._details(
                    validate_params(PluginsLocalDetailsParams, raw_params)
                )
                if details.contents is None:
                    return details
                return details.model_copy(
                    update={"contents": _without_parts(details.contents, supported)}
                )
            case _:
                raise method_not_found(method)

    async def _list(self, params: PluginsLocalListParams) -> PluginsLocalListResponse:
        project_root = _project_root(params.project_root)
        user = await self._load_orchestrator(self._session_files(None))
        # Remote plugins are the user's, not a checkout's: synced once, on the
        # user's own listing. Not while a sync runs: the page polls the list
        # during a download, and each read must answer at once, not queue
        # another sync behind it.
        if project_root is None and not remote_plugins_syncing():
            await refresh_remote_plugins(
                user.config, self._credentials, trigger="plugins_page"
            )
        orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        toggles = _toggles(orchestrator)
        remote = current_remote_plugins_state(user.config, self._credentials)
        catalog = await self._read_connector_catalog(orchestrator)
        listed = _listed(resolution, project_root)
        resolved = (
            await self._resolve_linked(orchestrator, params.linked_project_roots)
            if project_root is None
            else []
        )
        linked = [p for p in resolved if isinstance(p, _LinkedProject)]
        unreadable = [p for p in resolved if isinstance(p, _UnreadableProject)]
        exceptions = _exceptions(resolution, linked)
        return PluginsLocalListResponse(
            remote_syncing=project_root is None and remote_plugins_syncing(),
            plugins=[
                *(
                    _summary(
                        plugin,
                        resolution,
                        toggles,
                        remote,
                        catalog,
                        exceptions.get(plugin.descriptor.name, []),
                    )
                    for plugin in listed
                ),
                *(
                    _unloaded_remote_summary(
                        plugin,
                        remote,
                        exceptions.get(plugin.name, []),
                        user.config,
                        catalog,
                    )
                    for plugin in _unloaded_remote(listed, remote, project_root)
                ),
                *(
                    _project_summary(project, plugin, remote, catalog)
                    for project in linked
                    for plugin in _project_plugins(project)
                ),
            ],
            issues=[
                *(
                    LocalPluginIssue(file=str(issue.file), message=issue.message)
                    for issue in user_facing_issues(resolution.issues)
                ),
                *(
                    LocalPluginIssue(
                        file=str(issue.file),
                        message=issue.message,
                        project_root=project.as_sent,
                    )
                    for project in linked
                    for issue in _project_issues(project)
                ),
                # A name means one plugin on the page, so a library plugin
                # another of its name hides is reported rather than listed.
                *(
                    LocalPluginIssue(
                        # Not a path: the library plugin's ID, unique per row.
                        file=f"remote:{plugin.id}",
                        message=(
                            f"{plugin.title or plugin.name} is not loaded: "
                            f"another plugin in your library is named "
                            f"{plugin.name!r}"
                        ),
                    )
                    for plugin in (remote.shadowed if project_root is None else [])
                ),
                *(
                    _library_read_issue(read_error)
                    for read_error in [
                        remote_plugins_read_error(user.config, self._credentials)
                    ]
                    if read_error is not None and project_root is None
                ),
            ],
            warnings=[
                LocalPluginWarning(project_root=project.as_sent)
                for project in unreadable
            ],
        )

    async def _details(
        self, params: PluginsLocalDetailsParams
    ) -> PluginsLocalDetailsResponse:
        """What a plugin's package brings, for its page (DSK-2542).

        Read from its folder when it is on this machine; for a library plugin
        that is not, from a preview copy of its package, read by the same
        resolver, so the page shows the same before and after a download.
        """
        project_root = _project_root(params.project_root)
        orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        catalog = await self._read_connector_catalog(orchestrator)
        listed = _listed(resolution, project_root)
        installed = next((p for p in listed if p.descriptor.name == params.name), None)
        if installed is not None:
            return PluginsLocalDetailsResponse(contents=_contents(installed, catalog))
        user = await self._load_orchestrator(self._session_files(None))
        remote = current_remote_plugins_state(user.config, self._credentials)
        library = next(
            (
                p
                for p in _unloaded_remote(listed, remote, project_root)
                if p.name == params.name
            ),
            None,
        )
        if library is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"No plugin named {params.name!r}"
            )
        # Resolved and read (Views, unsupported parts) with the preview's
        # lock held: no prune deletes it before the page is built.
        async with remote_plugin_preview(
            user.config, library, self._credentials
        ) as package:
            contents = (
                None
                if package is None
                else await asyncio.to_thread(_preview_contents, package, catalog)
            )
        return PluginsLocalDetailsResponse(contents=contents)

    async def _resolve_linked(
        self, default: ConfigOrchestrator[VibeConfigSchema], roots: Sequence[str]
    ) -> list[_LinkedProject | _UnreadableProject]:
        """Each linked project's plugins, as a session trusting it resolves them.

        The layers every project shares are the default listing's, built
        once: a project only adds its own ``.vibe/config.toml`` above the
        user's and its ``.vibe/plugins``. One that cannot be read is kept with
        no resolution (a warning); one that is not a folder any more is
        dropped, as a session cannot open there.
        """
        sent = list(dict.fromkeys(roots))
        builtin_roots = self._builtin_plugin_roots()
        return list(
            await asyncio.gather(
                *(
                    self._resolve_project(default, as_sent, folder, builtin_roots)
                    for as_sent in sent
                    if (folder := _linked_root(as_sent)) is not None
                )
            )
        )

    async def _resolve_project(
        self,
        default: ConfigOrchestrator[VibeConfigSchema],
        as_sent: str,
        root: Path,
        builtin_roots: Sequence[Path],
    ) -> _LinkedProject | _UnreadableProject:
        files = self._session_files(root).trusting(root)
        try:
            orchestrator = await with_project_layer(default, files)
        except (ConfigLayerError, ValueError, ValidationError) as exc:
            logger.warning(
                "Could not read the config of the linked project %s: %s", root, exc
            )
            return _UnreadableProject(as_sent=as_sent)

        effective_builtin_roots = session_builtin_plugin_roots(
            builtin_roots,
            minimal_harness_prompt=(
                orchestrator.config.experimental_minimal_harness_prompt
            ),
        )

        def resolve() -> ResolvedPluginSet:
            return PluginResolver.from_harness_files(
                files,
                builtin_roots=effective_builtin_roots,
                data_root_base=PLUGIN_DATA_DIR.path,
                config_orchestrator=orchestrator,
                credentials=self._credentials,
                asset_cache=self._workspace_assets,
            ).resolve()

        try:
            resolution = await asyncio.to_thread(resolve)
        except Exception:
            # One checkout must never take the whole list down: it is a warning.
            logger.warning(
                "Could not resolve the plugins of the linked project %s",
                root,
                exc_info=True,
            )
            return _UnreadableProject(as_sent=as_sent)
        return _LinkedProject(
            root=root, as_sent=as_sent, resolution=resolution, orchestrator=orchestrator
        )

    async def _set_enabled(
        self, params: PluginsLocalSetEnabledParams
    ) -> PluginsLocalSetEnabledResponse:
        project_root = _project_root(params.project_root)
        user = await self._load_orchestrator(self._session_files(None))
        remote = current_remote_plugins_state(user.config, self._credentials)
        remote_plugin = next((p for p in remote.plugins if p.name == params.name), None)
        if remote_plugin is not None and params.name in await self._builtin_names():
            # A built-in keeps its name: the switch is the built-in's.
            remote_plugin = None
        if remote_plugin is not None:
            if is_library_switch_locked(user.config, remote_plugin.name):
                raise RequestFailure(
                    ProtocolErrorCode.INVALID_PARAMS,
                    f"{remote_plugin.name!r} is turned off by configuration and "
                    "cannot be toggled here",
                    LocalSkillRefusalData(reason="locked").model_dump(mode="json"),
                )
            if params.enabled:
                await self._refuse_remote_collision(remote_plugin)
            return await self._set_remote_enabled(remote_plugin, params.enabled)
        orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        listed = _listed(resolution, project_root)
        plugin = next((p for p in listed if p.descriptor.name == params.name), None)
        if plugin is None:
            raise RequestFailure(
                ProtocolErrorCode.NOT_FOUND, f"No plugin named {params.name!r}"
            )
        toggles = _toggles(orchestrator)
        turn_off = (
            _rival_plugins(plugin, resolution, toggles)
            if params.enabled and params.turn_off_collisions
            else []
        )
        _refuse_toggle(
            plugin,
            params.enabled,
            toggles,
            resolution,
            turning_off={rival.descriptor.name for rival in turn_off},
        )
        try:
            mutation = await set_plugin_enabled(
                await self._load_orchestrator(self._session_files(None)),
                plugin.descriptor,
                params.enabled,
                turn_off=[rival.descriptor for rival in turn_off],
            )
        except PluginSwitchShadowedError as exc:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"{exc.name!r} is fixed by configuration and cannot be toggled here",
                LocalSkillRefusalData(reason="locked").model_dump(mode="json"),
            ) from exc
        if mutation.failures:
            raise RequestFailure(
                ProtocolErrorCode.INTERNAL_ERROR,
                f"Failed to update configuration: {mutation.failures[0]}",
            ) from mutation.failures[0]
        # The entry as it now is, read again rather than assumed.
        orchestrator, resolution = await self._read(
            project_root, params.trust_workspace
        )
        updated = next(
            (p for p in resolution.installed if p.descriptor.name == params.name),
            replace(plugin, status="loaded" if params.enabled else "disabled"),
        )
        catalog = await self._read_connector_catalog(orchestrator)
        return PluginsLocalSetEnabledResponse(
            plugin=_summary(
                updated, resolution, _toggles(orchestrator), remote, catalog, []
            ),
            turned_off=[rival.descriptor.name for rival in turn_off],
        )

    async def _builtin_names(self) -> set[str]:
        """The names Vibe's built-in plugins hold, which no library plugin takes."""
        _, resolution = await self._read(None, False)
        return {
            p.descriptor.name
            for p in resolution.installed
            if p.descriptor.scope is SkillScope.BUILTIN
        }

    async def _refuse_remote_collision(self, plugin: RemotePlugin) -> None:
        """Turning a library plugin on must not make a plugin that loads drop out.

        Its namespace is the one its name gives, unless its package (not on
        disk yet when it is off) names another: that rarer clash shows on its
        row once it is downloaded.
        """
        _, resolution = await self._read(None, False)
        namespace = typescript_identifier(plugin.name)
        rivals = sorted(
            other.descriptor.name
            for other in resolution.installed
            if other.descriptor.namespace == namespace
            and other.descriptor.name != plugin.name
            and other.status != "disabled"
        )
        if rivals:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"{plugin.name!r} shares the namespace {namespace!r} with "
                f"{rivals[0]!r}, which is on: turn {rivals[0]!r} off first",
                LocalSkillRefusalData(
                    reason="namespace_collision", collides_with=rivals
                ).model_dump(mode="json"),
            )

    async def _set_remote_enabled(
        self, plugin: RemotePlugin, enabled: bool
    ) -> PluginsLocalSetEnabledResponse:
        """Written to le-chat, then synced, so the download follows the switch."""
        if not plugin.can_toggle:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                f"{plugin.name!r} is turned on for everyone by a workspace admin",
                LocalSkillRefusalData(reason="locked").model_dump(mode="json"),
            )
        user = await self._load_orchestrator(self._session_files(None))
        try:
            state = await set_remote_plugin_enabled(
                user.config, plugin.id, enabled, self._credentials
            )
        except RemotePluginsError as exc:
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS
                if exc.status is None
                else ProtocolErrorCode.INTERNAL_ERROR,
                f"Could not turn {plugin.name!r} {'on' if enabled else 'off'}: "
                f"{exc.reason}",
                # No answer from le-chat: the switch, which lives there, is
                # left as it was.
                LocalSkillRefusalData(reason="registry_unreachable").model_dump(
                    mode="json"
                )
                if exc.status is None
                else None,
            ) from exc
        updated = next((p for p in state.plugins if p.id == plugin.id), None)
        if updated is None or updated.enabled != enabled:
            # le-chat took the write, but the list it gave back since says
            # otherwise (or failed): report what was asked.
            updated = plugin.model_copy(update={"enabled": enabled})
        _, resolution = await self._read(None, False)
        loaded = next(
            (
                p
                for p in resolution.installed
                if p.descriptor.scope is SkillScope.REMOTE
                and p.descriptor.name == updated.name
            ),
            None,
        )
        if loaded is not None:
            toggles = PluginToggles(config=user.config)
            catalog = await self._read_connector_catalog(user)
            return PluginsLocalSetEnabledResponse(
                plugin=_summary(loaded, resolution, toggles, state, catalog, [])
            )
        catalog = await self._read_connector_catalog(user)
        return PluginsLocalSetEnabledResponse(
            plugin=_unloaded_remote_summary(updated, state, [], user.config, catalog)
        )

    async def _read_connector_catalog(
        self, orchestrator: ConfigOrchestrator[VibeConfigSchema]
    ) -> ResolvedConnectorCatalog | None:
        """The catalog held for the account, or None.

        Never waits for a fetch: reading it starts a background refresh when
        the catalog is old or missing, which the next list shows. A failure to read it leaves
        every connector ``unknown`` rather than failing the list.
        """
        if self._connector_catalog is None:
            return None
        try:
            return await self._connector_catalog(orchestrator)
        except Exception:
            logger.exception(
                "Failed to read the connector catalog for the plugins list"
            )
            return None

    async def _read(
        self, project_root: Path | None, trust_workspace: bool
    ) -> tuple[ConfigOrchestrator[VibeConfigSchema], ResolvedPluginSet]:
        """For a project, the config and plugins a session there runs with."""
        files = self._session_files(project_root)
        if project_root is not None and trust_workspace:
            files = files.trusting(project_root)
        orchestrator = await self._load_orchestrator(files)
        builtin_roots = session_builtin_plugin_roots(
            self._builtin_plugin_roots(),
            minimal_harness_prompt=(
                orchestrator.config.experimental_minimal_harness_prompt
            ),
        )

        def resolve() -> ResolvedPluginSet:
            # Off the event loop: building the resolver checks every library
            # package's digest, which reads its whole tree.
            return PluginResolver.from_harness_files(
                files,
                builtin_roots=builtin_roots,
                data_root_base=PLUGIN_DATA_DIR.path,
                staging_root_base=PLUGIN_STAGING_DIR.path,
                # Each plugin's data folder is keyed by where it is installed.
                install_keys={},
                remote_data_root=library_plugin_data_root(
                    orchestrator.config, self._credentials
                ),
                config_orchestrator=orchestrator,
                credentials=self._credentials,
                asset_cache=self._workspace_assets,
            ).resolve()

        return orchestrator, await asyncio.to_thread(resolve)


def _rival_plugins(
    plugin: InstalledPlugin, resolution: ResolvedPluginSet, toggles: PluginToggles
) -> list[InstalledPlugin]:
    """The plugins on under its namespace that the user's switch can turn off.

    A locked one (Vibe's own, or one a layer above the user's keeps on) stays
    a rival, and the toggle is refused naming it. A library plugin is turned
    off in le-chat, not in config, so it stays a rival too: the user turns it
    off from its own row.
    """
    rivals = set(_namespace_rivals(plugin, resolution))
    return [
        p
        for p in resolution.installed
        if p.descriptor.name in rivals
        and not toggles.locked(p.descriptor)
        and p.descriptor.scope is not SkillScope.REMOTE
    ]


def _refuse_toggle(
    plugin: InstalledPlugin,
    enabled: bool,
    toggles: PluginToggles,
    resolution: ResolvedPluginSet,
    *,
    turning_off: AbstractSet[str] = frozenset(),
) -> None:
    name = plugin.descriptor.name
    if toggles.locked(plugin.descriptor):
        reason = (
            "is part of Vibe and cannot be turned off"
            if is_required_plugin(plugin.descriptor)
            else "is fixed by configuration and cannot be toggled here"
        )
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"{name!r} {reason}",
            LocalSkillRefusalData(reason="locked").model_dump(mode="json"),
        )
    rivals = [
        rival
        for rival in _namespace_rivals(plugin, resolution)
        if rival not in turning_off
    ]
    if enabled and rivals:
        namespace = plugin.descriptor.namespace
        rival = rivals[0]
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"{name!r} shares the namespace {namespace!r} with {rival!r}, which is "
            f"on: turn {rival!r} off first",
            LocalSkillRefusalData(
                reason="namespace_collision", collides_with=rivals
            ).model_dump(mode="json"),
        )


def _toggles(orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> PluginToggles:
    return PluginToggles(config=orchestrator.config)


@dataclass(frozen=True, slots=True)
class _LinkedProject:
    root: Path
    # The folder as the client named it, so it can match its answer to the
    # project it linked there (``root`` is resolved: symlinks, ``~``).
    as_sent: str
    resolution: ResolvedPluginSet
    orchestrator: ConfigOrchestrator[VibeConfigSchema]


@dataclass(frozen=True, slots=True)
class _UnreadableProject:
    """A linked project whose config could not be read: it says nothing about
    any plugin, and comes back as a warning.
    """

    as_sent: str


def _linked_root(value: str) -> Path | None:
    """A linked project's folder, or None once it is gone: no session opens there."""
    root = Path(value).expanduser()
    if not root.is_absolute() or not root.is_dir():
        return None
    return root.resolve()


def _project_plugins(project: _LinkedProject) -> list[InstalledPlugin]:
    """The plugins a linked project itself holds, in its ``.vibe/plugins``."""
    return sorted(
        (
            plugin
            for plugin in project.resolution.installed
            if plugin.descriptor.scope is SkillScope.PROJECT
        ),
        key=lambda plugin: plugin.descriptor.name,
    )


def _project_issues(project: _LinkedProject) -> list[PluginConfigIssue]:
    """Only those about the project's own files: the rest are the default's."""
    return [
        issue
        for issue in user_facing_issues(project.resolution.issues)
        if issue.file.resolve().is_relative_to(project.root)
    ]


def _project_summary(
    project: _LinkedProject,
    plugin: InstalledPlugin,
    remote: RemotePluginsState,
    catalog: ResolvedConnectorCatalog | None,
) -> LocalPluginSummary:
    summary = _summary(
        plugin, project.resolution, _toggles(project.orchestrator), remote, catalog, []
    )
    return summary.model_copy(update={"project_root": project.as_sent})


def _effective(plugin: InstalledPlugin) -> LocalPluginEffective:
    match plugin.status:
        case "disabled":
            return "off"
        case "collides":
            return "clash"
        case "loaded":
            return "on"


def _exceptions(
    default: ResolvedPluginSet, linked: Sequence[_LinkedProject]
) -> dict[str, list[LocalPluginException]]:
    """By plugin name, the linked projects where sessions get it another way.

    Only for the same plugin: a project's own plugin of that name replaces
    it there and is listed as a row of that project.
    """
    by_name = {p.descriptor.name: p for p in default.installed}
    found: dict[str, list[LocalPluginException]] = {}
    for project in linked:
        for plugin in project.resolution.installed:
            listed = by_name.get(plugin.descriptor.name)
            if listed is None or listed.descriptor.root != plugin.descriptor.root:
                continue
            effective = _effective(plugin)
            if effective == _effective(listed):
                continue
            found.setdefault(plugin.descriptor.name, []).append(
                LocalPluginException(
                    project_root=project.as_sent,
                    effective=effective,
                    collides_with=_namespace_rivals(plugin, project.resolution)
                    if effective == "clash"
                    else [],
                )
            )
    return found


def _library_read_issue(error: str) -> LocalPluginIssue:
    """The library could not be read: say so, not an empty library."""
    return LocalPluginIssue(
        # Not a path: one row for the library as a whole.
        file="remote:library",
        message=(
            f"Your plugin library could not be read ({error}). The plugins "
            "synced before, if any, still load; the list refreshes on its own."
        ),
    )


def _listed(
    resolution: ResolvedPluginSet, project_root: Path | None
) -> list[InstalledPlugin]:
    """Without a project, the user's own and built-in plugins only."""
    return sorted(
        (
            plugin
            for plugin in resolution.installed
            if project_root is not None
            or plugin.descriptor.scope is not SkillScope.PROJECT
        ),
        key=lambda plugin: plugin.descriptor.name,
    )


def _namespace_rivals(
    plugin: InstalledPlugin, resolution: ResolvedPluginSet
) -> list[str]:
    """The other plugins on under the same namespace: all would drop out of sessions."""
    return sorted(
        other.descriptor.name
        for other in resolution.installed
        if other.descriptor.namespace == plugin.descriptor.namespace
        and other.descriptor.name != plugin.descriptor.name
        and other.status != "disabled"
    )


def _summary(
    plugin: InstalledPlugin,
    resolution: ResolvedPluginSet,
    toggles: PluginToggles,
    remote: RemotePluginsState,
    catalog: ResolvedConnectorCatalog | None,
    exceptions: list[LocalPluginException],
) -> LocalPluginSummary:
    descriptor = plugin.descriptor
    if descriptor.scope is SkillScope.REMOTE:
        listed = remote_plugin_for_root(descriptor.root, remote)
        if listed is not None:
            return _remote_summary(
                plugin, resolution, toggles, listed, remote, catalog, exceptions
            )
    return LocalPluginSummary(
        name=descriptor.name,
        display_name=descriptor.display_name,
        description=descriptor.description,
        version=descriptor.version,
        author=descriptor.author,
        scope=cast(PluginScope, descriptor.scope.value),
        source_format=descriptor.source_format.value,
        root=str(descriptor.root),
        components=_components(plugin),
        icon=_icon(descriptor.root),
        unsupported_parts=unsupported_parts(descriptor),
        starter_prompt=_starter_prompt(descriptor),
        enabled=plugin.status != "disabled",
        locked=toggles.locked(descriptor),
        required=is_required_plugin(descriptor),
        collides_with=_namespace_rivals(plugin, resolution)
        if plugin.status == "collides"
        else [],
        connectors=_plugin_connectors(plugin, catalog),
        effective=_effective(plugin),
        exceptions=exceptions,
    )


def _without_parts[PluginT: LocalPluginSummary | LocalPluginContents](
    plugin: PluginT, supported: AbstractSet[UnsupportedPart]
) -> PluginT:
    parts = [part for part in plugin.unsupported_parts if part not in supported]
    return plugin.model_copy(update={"unsupported_parts": parts})


def _starter_prompt(descriptor: PluginDescriptor) -> LocalPluginStarterPrompt | None:
    declared = descriptor.starter_prompt
    if declared is None:
        return None
    return LocalPluginStarterPrompt(
        prompt=dict(declared.prompt) if declared.prompt is not None else None,
        submit=declared.submit,
    )


def _remote_summary(
    plugin: InstalledPlugin,
    resolution: ResolvedPluginSet,
    toggles: PluginToggles,
    listed: RemotePlugin,
    remote: RemotePluginsState,
    catalog: ResolvedConnectorCatalog | None,
    exceptions: list[LocalPluginException],
) -> LocalPluginSummary:
    """A downloaded remote plugin: on/off and its lock come from le-chat.

    Its row reads le-chat's list, as before the download
    (``_unloaded_remote_summary``), so downloading it changes nothing shown
    (DSK-2542); its page reads the package (``plugins/local/details``).
    """
    descriptor = plugin.descriptor
    return LocalPluginSummary(
        **_library_row(listed, catalog),
        author=descriptor.author,
        scope="remote",
        source_format=descriptor.source_format.value,
        root=str(descriptor.root),
        starter_prompt=_starter_prompt(descriptor),
        # On in le-chat and not turned off by a config layer: what sessions get.
        enabled=listed.enabled and plugin.status != "disabled",
        # An admin turns it on for everyone (le-chat), or a layer above the
        # user's config turns it off: the switch in le-chat cannot change it.
        locked=not listed.can_toggle or toggles.locked(descriptor),
        required=False,
        collides_with=_namespace_rivals(plugin, resolution)
        if plugin.status == "collides"
        else [],
        remote=_remote_ref(listed, remote),
        effective=_effective(plugin),
        exceptions=exceptions,
    )


def _unloaded_remote(
    listed: Sequence[InstalledPlugin],
    remote: RemotePluginsState,
    project_root: Path | None,
) -> list[RemotePlugin]:
    """Remote plugins with no download to resolve: those that are off, or failed."""
    if project_root is not None:
        return []
    # A library plugin named like one listed here that is not its own (a
    # built-in keeps its name) is not shown: the name is the other's row.
    taken = {p.descriptor.name for p in listed}
    return sorted(
        (p for p in remote.plugins if p.name not in taken), key=lambda p: p.name
    )


def _unloaded_remote_summary(
    plugin: RemotePlugin,
    remote: RemotePluginsState,
    exceptions: list[LocalPluginException],
    config: VibeConfigSchema,
    catalog: ResolvedConnectorCatalog | None,
) -> LocalPluginSummary:
    off_by_config = is_library_switch_locked(config, plugin.name)
    enabled = plugin.enabled and not off_by_config
    return LocalPluginSummary(
        **_library_row(plugin, catalog),
        author=None,
        scope="remote",
        source_format="agent_plugins_1_0",
        root="",
        # As for a downloaded one: a config layer's off wins over le-chat's on.
        enabled=enabled,
        locked=not plugin.can_toggle or off_by_config,
        required=False,
        remote=_remote_ref(plugin, remote),
        # Not on disk: off, or on with a package that failed to download.
        effective="unavailable" if enabled else "off",
        exceptions=exceptions,
    )


class _LibraryRow(TypedDict):
    name: str
    display_name: str | None
    description: str
    version: str | None
    components: list[LocalPluginComponent]
    icon: JsonValue
    unsupported_parts: list[PluginUnsupportedPart]
    connectors: list[LocalPluginConnector]


def _library_row(
    plugin: RemotePlugin, catalog: ResolvedConnectorCatalog | None
) -> _LibraryRow:
    """A library plugin's row, from le-chat's list whether its package is on
    this machine or not, so a download does not change it (DSK-2542). What
    le-chat did not read is not shown: no version, no parts, no connectors.
    Its components are on its page only (``plugins/local/details``).
    """
    return _LibraryRow(
        name=plugin.name,
        display_name=plugin.title,
        description=plugin.description or "",
        # plugin.json's, never AI Registry's revision (``remote.version``).
        version=plugin.manifest_version,
        components=[],
        icon=plugin.icon,
        unsupported_parts=plugin.unsupported_parts or [],
        connectors=_listed_connectors(plugin.connectors or [], catalog),
    )


def _contents(
    plugin: InstalledPlugin, catalog: ResolvedConnectorCatalog | None
) -> LocalPluginContents:
    descriptor = plugin.descriptor
    return LocalPluginContents(
        version=descriptor.version,
        author=descriptor.author,
        components=_components(plugin),
        connectors=_plugin_connectors(plugin, catalog),
        unsupported_parts=unsupported_parts(descriptor),
    )


def _read_preview(package: Path) -> InstalledPlugin | None:
    """A preview copy as the resolver reads an installed library plugin.

    What resolving stages (a generated skill) goes to a scratch folder,
    deleted after: no session data or staging folder is made for it.
    """
    with tempfile.TemporaryDirectory(prefix="vibe-plugin-preview-") as scratch:
        base = Path(scratch)
        resolution = PluginResolver(
            remote_dirs=[package],
            data_root_base=base,
            staging_root_base=base,
            remote_data_root=base,
        ).resolve()
    # The resolver keeps the real path: a symlinked ``~/.vibe`` must match.
    real = package.resolve()
    return next(
        (p for p in resolution.installed if p.descriptor.root.resolve() == real), None
    )


def _preview_contents(
    package: Path, catalog: ResolvedConnectorCatalog | None
) -> LocalPluginContents | None:
    """What a preview copy brings, every read of its folder in one go."""
    preview = _read_preview(package)
    return None if preview is None else _contents(preview, catalog)


def _remote_ref(
    plugin: RemotePlugin, remote: RemotePluginsState
) -> RemoteRegistryPluginRef:
    return RemoteRegistryPluginRef(
        plugin_id=plugin.id,
        version=plugin.version,
        title=plugin.title,
        owned_by_user=plugin.owned_by_user,
        sharing_scope=plugin.sharing_scope,
        error=remote.errors.get(plugin.id),
        pending=remote_plugin_pending(plugin.id),
        progress=remote_plugin_progress(plugin.id),
    )


def _plugin_connectors(
    plugin: InstalledPlugin, catalog: ResolvedConnectorCatalog | None
) -> list[LocalPluginConnector]:
    """The connectors its ``connectors.json`` on this machine needs."""
    return _connectors(
        [(definition.source_id, definition.tools) for definition in plugin.connectors],
        catalog,
    )


def _listed_connectors(
    connectors: Sequence[RemotePluginConnector],
    catalog: ResolvedConnectorCatalog | None,
) -> list[LocalPluginConnector]:
    """The connectors its ``connectors.json`` needs, as le-chat read it."""
    return _connectors(
        [(connector.id, connector.tools) for connector in connectors], catalog
    )


def _connectors(
    definitions: Sequence[tuple[str, Sequence[str]]],
    catalog: ResolvedConnectorCatalog | None,
) -> list[LocalPluginConnector]:
    """Matched by alias, as a session matches them (``RegistryConnectorCatalog``)."""
    by_alias = (
        {connector.alias: connector for connector in catalog.connectors}
        if catalog is not None
        else {}
    )
    return [
        LocalPluginConnector(
            id=source_id,
            display_name=found.display_name if found is not None else None,
            connector_id=found.raw_id if found is not None else None,
            status=("unknown" if catalog is None else _connector_status(found)),
            tools=list(tools),
        )
        for source_id, tools in definitions
        for found in (by_alias.get(source_id),)
    ]


def _connector_status(
    connector: ResolvedConnector | None,
) -> LocalPluginConnectorStatus:
    if connector is None:
        return "unavailable"
    match connector_readiness(connector):
        case "ready":
            return "connected"
        case "needs_auth" | "needs_setup" | "needs_connect":
            return "not_connected"
        case "unavailable":
            return "unavailable"


def _components(plugin: InstalledPlugin) -> list[LocalPluginComponent]:
    def component(
        kind: PluginComponentKind, label: str, description: str | None
    ) -> LocalPluginComponent:
        return LocalPluginComponent(
            kind=kind, name=label, description=(description or "").strip() or None
        )

    return [
        *(
            component("skill", name, skill.description)
            for name, skill in plugin.skills.items()
        ),
        *(
            component("knowledge", item.display_name or item.name, item.description)
            for item in plugin.knowledge
        ),
        *(
            component(
                "subagent" if agent.profile.agent_type.value == "subagent" else "agent",
                agent.name,
                agent.profile.description,
            )
            for agent in plugin.agents
        ),
        *(
            component("library", library.alias, library.language.capitalize())
            for library in plugin.libraries
        ),
        *(
            component(
                "hook", hook.declared_name or hook.config.name, hook.config.description
            )
            for hook in plugin.runtime_hooks
        ),
        *(
            component("mcp_server", server.source_id, _server_address(server.server))
            for server in plugin.mcp_servers
        ),
        *(
            component("connector", connector.source_id, ", ".join(connector.tools))
            for connector in plugin.connectors
        ),
        *(
            component("view", name, description)
            for name, description in plugin_views(plugin.descriptor.root)
        ),
    ]


_ICON_PATH = Path("ai.mistral.vibe") / "icon.json"
# As Le Chat caps it (`PLUGIN_ICON_MAX_BYTES`): a drawn icon is under 1 KiB.
_ICON_MAX_BYTES = 4 * 1024


def _icon(root: Path) -> JsonValue:
    """The plugin's ``icon.json``, or None. Only drawn: the page validates it."""
    try:
        path = root / _ICON_PATH
        if path.stat().st_size > _ICON_MAX_BYTES:
            return None
        return cast(JsonValue, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return None


def _server_address(server: MCPServer) -> str:
    """The program a local server runs, or the address of a remote one."""
    if not isinstance(server, MCPStdio):
        return server.url
    command = server.command if isinstance(server.command, str) else server.command[0]
    return Path(command).name


def _project_root(value: str | None) -> Path | None:
    if value is None:
        return None
    root = Path(value).expanduser()
    if not root.is_absolute() or not root.is_dir():
        raise RequestFailure(
            ProtocolErrorCode.INVALID_PARAMS,
            f"Not a project folder: {value!r}",
            LocalSkillRefusalData(reason="not_a_project_folder").model_dump(
                mode="json"
            ),
        )
    return root.resolve()
