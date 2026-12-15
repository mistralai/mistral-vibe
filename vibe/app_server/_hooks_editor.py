"""The ``hooks/*`` RPCs: list, add, edit and delete the hooks a session reads.

A session binds its hooks when it starts, so a change applies to the sessions
started after it (``/clear`` starts one), never to those already running.
Only the ``hooks.toml`` files a session in the given folder reads can be
written; plugin hooks are listed read-only.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import (
    HookEntry,
    HookFileScope,
    HookFileView,
    HooksDeleteParams,
    HooksListParams,
    HooksListResponse,
    HooksSaveParams,
    ProtocolErrorCode,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.hooks.config import load_hooks_file
from vibe.core.hooks.edit import (
    HookEditError,
    HookVersionConflict,
    delete_hook,
    read_hook_file,
    save_hook,
)
from vibe.core.hooks.models import (
    HookConfig,
    HookProtocol,
    HookSource,
    RuntimeHookDefinition,
)
from vibe.observability.logging import logger
from vibe.utils.session_environment import fallback_cwd

HOOKS_METHODS = frozenset({"hooks/delete", "hooks/list", "hooks/save"})

type SessionFiles = Callable[[Path], HarnessFilesManager]
# The plugin hooks a session with these files runs, Vibe-protocol or not.
type PluginHooks = Callable[
    [HarnessFilesManager], Awaitable[Sequence[RuntimeHookDefinition]]
]


class HooksEditor:
    def __init__(self, session_files: SessionFiles, plugin_hooks: PluginHooks) -> None:
        self._session_files = session_files
        self._plugin_hooks = plugin_hooks

    async def dispatch(self, method: str, raw_params: dict[str, Any]) -> ProtocolModel:
        try:
            match method:
                case "hooks/list":
                    params = validate_params(HooksListParams, raw_params)
                    return await self._list(_cwd(params.cwd))
                case "hooks/save":
                    save = validate_params(HooksSaveParams, raw_params)
                    await asyncio.to_thread(self._save, save)
                    return await self._list_after_write(_cwd(save.cwd))
                case "hooks/delete":
                    delete = validate_params(HooksDeleteParams, raw_params)
                    await asyncio.to_thread(self._delete, delete)
                    return await self._list_after_write(_cwd(delete.cwd))
                case _:
                    raise method_not_found(method)
        except HookVersionConflict as exc:
            raise RequestFailure(ProtocolErrorCode.CONFLICT, str(exc)) from exc
        except HookEditError as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from exc

    async def _list(self, cwd: Path) -> HooksListResponse:
        files = self._session_files(cwd)
        plugin_views = _plugin_views(await self._plugin_hooks(files))
        return await asyncio.to_thread(_list, cwd, files, plugin_views)

    async def _list_after_write(self, cwd: Path) -> HooksListResponse:
        """The listing once the file changed: an error here would report a stored change as failed."""
        files = self._session_files(cwd)
        try:
            plugin_views = _plugin_views(await self._plugin_hooks(files))
        except Exception:
            logger.warning(
                "Could not list plugin hooks after a hooks file change", exc_info=True
            )
            plugin_views = []
        return await asyncio.to_thread(_list, cwd, files, plugin_views)

    def _save(self, params: HooksSaveParams) -> None:
        cwd = _cwd(params.cwd)
        path = self._editable(cwd, params.path)
        entry = _written(params.hook)
        if params.original_name != params.hook.name:
            self._refuse_shadowing(cwd, path, params.hook.name)
        save_hook(
            path,
            entry,
            expected_version=params.expected_version,
            original_name=params.original_name,
        )

    def _delete(self, params: HooksDeleteParams) -> None:
        path = self._editable(_cwd(params.cwd), params.path)
        delete_hook(path, params.name, expected_version=params.expected_version)

    def _editable(self, cwd: Path, requested: str) -> Path:
        """*requested* when it is one of the editable hooks files a session in *cwd* reads."""
        wanted = Path(requested).expanduser()
        files = self._session_files(cwd)
        editable = [
            *files.project_hook_files,
            *([files.user_hook_file] if files.user_hook_file is not None else []),
        ]
        for path in editable:
            if _same(path, wanted):
                return path
        for path in files.managed_hook_files:
            if _same(path, wanted):
                raise HookEditError(f"{requested} is a read-only managed hooks file.")
        raise HookEditError(f"{requested} is not a hooks file this session reads.")

    def _refuse_shadowing(self, cwd: Path, path: Path, name: str) -> None:
        """A name another file already declares would be dropped when hooks load."""
        files = self._session_files(cwd)
        managed = files.managed_hook_files
        for other in files.hook_files:
            if _same(other, path):
                continue
            # A managed file the user cannot read must not block every save.
            hooks = (
                load_hooks_file(other).hooks
                if other in managed
                else read_hook_file(other).hooks
            )
            if any(hook.name == name for hook in hooks):
                raise HookEditError(
                    f"{other} already declares a hook named {name!r}. Pick another name."
                )


def _list(
    cwd: Path, files: HarnessFilesManager, plugin_views: list[HookFileView]
) -> HooksListResponse:
    """Managed files, project files, project plugins, the user file, user plugins: the order hooks run."""
    managed_files = files.managed_hook_files
    project_files = files.project_hook_files
    user_files = [files.user_hook_file] if files.user_hook_file is not None else []
    return HooksListResponse(
        files=[
            *(_managed_file_view(path) for path in managed_files),
            *(_file_view(path, "project") for path in project_files),
            *(v for v in plugin_views if v.scope == "project_plugin"),
            *(_file_view(path, "user") for path in user_files),
            *(v for v in plugin_views if v.scope == "user_plugin"),
        ],
        untrusted_project_file=_untrusted_project_file(cwd, files),
    )


def _written(hook: HookEntry) -> dict[str, Any]:
    """The entry as `hooks.toml` stores it: unset and blank optional fields left out."""
    entry = hook.model_dump(mode="json", by_alias=False, exclude_none=True)
    for key in ("match", "description"):
        if not str(entry.get(key, "")).strip():
            entry.pop(key, None)
    if not entry.get("strict"):
        entry.pop("strict", None)
    timeout = entry.get("timeout")
    # A whole number of seconds stays as it is written, `30` rather than `30.0`.
    if isinstance(timeout, float) and timeout.is_integer():
        entry["timeout"] = int(timeout)
    return entry


def _cwd(value: str | None) -> Path:
    return Path(value or fallback_cwd()).expanduser().resolve()


def _same(path: Path, other: Path) -> bool:
    return path.resolve() == other.resolve()


def _untrusted_project_file(cwd: Path, files: HarnessFilesManager) -> str | None:
    """The cwd's own hooks file when no session here reads it, the folder not being trusted."""
    candidate = cwd / ".vibe" / "hooks.toml"
    if not candidate.is_file() or files.cwd_is_user_config_home:
        return None
    if any(_same(candidate, path) for path in files.hook_files):
        return None
    return str(candidate)


def _managed_file_view(path: Path) -> HookFileView:
    """Read-only, so loaded as the runtime loads it: editor layout rules do not apply."""
    result = load_hooks_file(path)
    return HookFileView(
        scope="managed",
        path=str(path),
        exists=path.is_file(),
        version="",
        editable=False,
        problem="; ".join(issue.message for issue in result.issues) or None,
        hooks=[_entry(hook) for hook in result.hooks],
    )


def _file_view(path: Path, scope: HookFileScope) -> HookFileView:
    try:
        content = read_hook_file(path)
    except HookEditError as exc:
        return HookFileView(
            scope=scope,
            path=str(path),
            exists=True,
            version="",
            editable=False,
            problem=str(exc),
        )
    return HookFileView(
        scope=scope,
        path=str(path),
        exists=content.exists,
        version=content.version,
        editable=content.problem is None,
        problem=content.problem or "; ".join(content.issues) or None,
        hooks=[_entry(hook) for hook in content.hooks],
    )


def _plugin_views(hooks: Sequence[RuntimeHookDefinition]) -> list[HookFileView]:
    """One read-only view per plugin hooks file, in the order hooks run."""
    views: dict[tuple[str, str], HookFileView] = {}
    timeouts = _written_timeouts({str(h.config_file) for h in hooks if h.config_file})
    for hook in hooks:
        scope: HookFileScope = (
            "project_plugin"
            if hook.source is HookSource.PROJECT_PLUGIN
            else "user_plugin"
        )
        plugin = hook.plugin_name or ""
        path = str(hook.config_file or "")
        view = views.setdefault(
            (plugin, path),
            HookFileView(
                scope=scope,
                path=path,
                exists=True,
                version="",
                editable=False,
                plugin=plugin,
            ),
        )
        if hook.protocol is not HookProtocol.VIBE:
            view.problem = "Hooks written for another tool do not run in Vibe yet."
            continue
        written = timeouts.get((path, hook.declared_name or hook.config.name))
        view.hooks.append(_entry(hook.config).model_copy(update={"timeout": written}))
    return list(views.values())


def _written_timeouts(paths: set[str]) -> dict[tuple[str, str], float | None]:
    """Each plugin hook's timeout as its file writes it, by file and declared name: the loader fills in the default."""
    timeouts: dict[tuple[str, str], float | None] = {}
    for path in paths:
        try:
            content = read_hook_file(Path(path))
        except HookEditError:
            continue
        for hook in content.hooks:
            timeouts[(path, hook.name)] = hook.timeout
    return timeouts


def _entry(hook: HookConfig) -> HookEntry:
    return HookEntry.model_validate(hook.model_dump(mode="json"))
