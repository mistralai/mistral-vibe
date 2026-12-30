"""Scope a Unified Harness approval to the call rather than the tool.

The Runtime gates builtin tools with ``tool_modes``: one ``allow``/``ask``/
``deny`` per builtin name. That is the right grain for "may this session run
commands at all" and the wrong grain for "may it run *this* command" —
``file_system.bash`` is one mode covering ``npm test`` and ``rm -rf /`` alike,
so a grant recorded against it is a grant against every command.

Vibe already answers the finer question for the legacy backend: every tool has
a ``resolve_permission`` that turns one call into the
:class:`~vibe.permissions.RequiredPermission` values it needs, and
:class:`PermissionStore` remembers which of those the user granted. This module
binds that machinery to the Runtime's resolver seam so both backends decide
approvals the same way, off the same code.

The translation each builtin needs is only its permission-relevant arguments:
the path a file tool touches, the command a shell runs. Forwarding the rest
would mean reconciling two argument schemas that already disagree (the Runtime
reads from offset 0, Vibe's ``read_file`` from line 1) to feed fields no
permission rule reads.
"""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
import glob
import os
from pathlib import Path, PureWindowsPath
import re
import shlex
import tempfile
import time
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, JsonValue, ValidationError

from mistralai_vibe_local_harness.protocol import RustRuntimeBuiltinToolName
from mistralai_vibe_local_harness.vibe import PathSpace, sandbox_path
from mistralai_vibe_local_harness.vibe._permissions import (
    GitHold,
    PermissionOutcome,
    exact_call_key,
)
from vibe.app_server._approval_permissions import (
    escaped_subject,
    grants_every_workspace_edit,
    remembered_scope_kind,
    tool_grant_kind,
)
from vibe.app_server._client_provided_tools import (
    ClientToolCaller,
    ClientToolPermissionContext,
)
from vibe.app_server._cron import CRON_TOOL_NAME
from vibe.app_server._git_hold import git_hold
from vibe.app_server._pr_archive_on_merge import SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME
from vibe.app_server._pr_attach import (
    ATTACH_PULL_REQUEST_TOOL_NAME,
    DETACH_PULL_REQUEST_TOOL_NAME,
)
from vibe.app_server._pr_auto_fix import (
    SET_PR_AUTO_FIX_TOOL_NAME,
    authored_by_gh_account,
)
from vibe.app_server._pr_auto_merge import SET_PR_AUTO_MERGE_TOOL_NAME
from vibe.app_server._project_moves import (
    LIST_PROJECTS_TOOL_NAME,
    MOVE_TO_PROJECT_TOOL_NAME,
    move_skips_approval,
)
from vibe.app_server._provided_tools import (
    USER_QUESTION,
    VIBE_PROVIDED_TOOL_MODES,
    VIBE_TOOL_GROUP,
    WEB_FETCH_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
    effective_web_search_permission,
)
from vibe.app_server._session_peers import (
    LIST_SESSIONS_TOOL_NAME,
    MARK_SESSIONS_SEEN_TOOL_NAME,
    PIN_SESSIONS_TOOL_NAME,
    READ_SESSION_TOOL_NAME,
    RENAME_SESSION_TOOL_NAME,
)
from vibe.app_server.models import GrantScopeKind
from vibe.core.config import VibeConfigSchema
from vibe.core.config._setting_keys import UnusedConfigKeysError
from vibe.core.config.builder import ConfigMergeError, InvalidConfigError
from vibe.core.config.layers._base import BaseTomlConfigLayer
from vibe.core.config.layers.fragments import UserConfigFragmentsLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.types import MISSING_BACKING_STORE_DATA_FINGERPRINT
from vibe.core.config.vibe_schema import stored_tool_allowlist_patterns
from vibe.core.scratchpad import is_scratchpad_path
from vibe.core.tools.base import BaseTool, BaseToolConfig
from vibe.core.tools.builtins._shell_command_policy import (
    gh_reads,
    plain_shell_words,
    runs_gh,
)
from vibe.core.tools.builtins._shell_permission_analysis import redirect_writes
from vibe.core.tools.builtins._shell_read_allowlist import (
    shell_line_reads_only,
    shell_line_writes_nothing,
)
from vibe.core.tools.builtins._shell_secret_dumps import (
    file_read_secret_dump,
    powershell_secret_dump,
    shell_secret_dump,
)
from vibe.core.tools.builtins.bash import (
    UNCHECKED_PASSWORD_REFUSAL,
    BashToolConfig,
    environment_password_handoff,
    sudo_password_handoff,
    sudo_password_refusal,
    terminal_password_prompt,
    terminal_password_refusal,
)
from vibe.core.tools.builtins.web_fetch import (
    WebFetch,
    WebFetchArgs,
    WebFetchConfig,
    parse_and_validate_url,
    parse_ip_literal,
    parse_web_fetch_config,
)
from vibe.core.tools.manager import NoSuchToolError, ToolManager
from vibe.core.tools.models import (
    ApprovedRule,
    PermissionContext,
    PermissionScope,
    ToolPermission,
)
from vibe.core.tools.permissions import ApprovedCall, PermissionStore, wildcard_match
from vibe.core.tools.secret_files import in_credential_store, is_secret_file
from vibe.core.tools.utils import (
    is_path_within_workdir,
    resolve_tool_path,
    ungranted_paths,
)
from vibe.observability.logging import logger
from vibe.permissions import OutsideWorkdirPolicy, RequiredPermission

# The Rust Runtime's builtin tools and Vibe's tool catalogue are separate
# namespaces; this is the only overlap the local adapter can currently execute.
# The process family rides the shell tools: a background start runs
# ``[shell, "-c", command]``, and the family only exists where a shell does, so
# a shell denied at the catalogue level takes the process tools down with it.
_SHELL_TOOL_SOURCES = frozenset({"bash", "powershell", "git_bash"})
"""The shell tools: everything a foreground shell call and a background start do."""

# Cron schedules this session's own prompts; session/project reads change
# nothing. Marking seen, renaming and pinning only update session metadata. These tools
# are allowed by default; explicit per-tool permissions still take precedence.
_ALLOWED_BY_DEFAULT = frozenset({
    ATTACH_PULL_REQUEST_TOOL_NAME,
    CRON_TOOL_NAME,
    DETACH_PULL_REQUEST_TOOL_NAME,
    LIST_PROJECTS_TOOL_NAME,
    LIST_SESSIONS_TOOL_NAME,
    MARK_SESSIONS_SEEN_TOOL_NAME,
    PIN_SESSIONS_TOOL_NAME,
    READ_SESSION_TOOL_NAME,
    RENAME_SESSION_TOOL_NAME,
    SET_PR_ARCHIVE_ON_MERGE_TOOL_NAME,
    WEB_SEARCH_TOOL_NAME,
})
# Tools whose card is answered for that one call: no answer carries over.
_ASKED_ON_OTHERS_PULL_REQUESTS = frozenset({
    SET_PR_AUTO_FIX_TOOL_NAME,
    SET_PR_AUTO_MERGE_TOOL_NAME,
})
_NEVER_REMEMBERED = _ASKED_ON_OTHERS_PULL_REQUESTS

# Provided tools whose approvals are scoped to each call's URL/origin rather than
# the whole tool: approving one origin must never grant every later call.
_WEB_FETCH_ROUTE = f"{VIBE_TOOL_GROUP}.{WEB_FETCH_TOOL_NAME}"
_CALL_SCOPED_PROVIDED_TOOLS = frozenset({_WEB_FETCH_ROUTE})

# The routes of Vibe's tools pinned allowed: the direct path registers them on
# the Host with mode `allow`, or never gates them (the question to the user),
# which never asks the resolver, so the Session API path, which asks it for
# every declared tool, allows them without reading the user's settings either.
_PINNED_ALLOWED = frozenset({
    USER_QUESTION,
    *(
        f"{VIBE_TOOL_GROUP}.{name}"
        for name, mode in VIBE_PROVIDED_TOOL_MODES.items()
        if mode == "allow"
    ),
})

RUST_BUILTIN_TOOL_SOURCES: dict[RustRuntimeBuiltinToolName, frozenset[str]] = {
    "file_system.read_file": frozenset({"read_file"}),
    "file_system.write_file": frozenset({"write_file"}),
    "file_system.edit": frozenset({"edit"}),
    "file_system.bash": _SHELL_TOOL_SOURCES,
    "skill.read": frozenset({"skill"}),
    "process.start": _SHELL_TOOL_SOURCES,
    "process.output": _SHELL_TOOL_SOURCES,
    "process.write": _SHELL_TOOL_SOURCES,
    "process.list": _SHELL_TOOL_SOURCES,
    "process.stop": _SHELL_TOOL_SOURCES,
}

# Builtins that run a shell command, whose redirects can write files.
_SHELL_COMMAND_BUILTINS: frozenset[RustRuntimeBuiltinToolName] = frozenset({
    "file_system.bash",
    "process.start",
})
_PASSWORD_CHECKED_BUILTINS: frozenset[RustRuntimeBuiltinToolName] = frozenset({
    *_SHELL_COMMAND_BUILTINS,
    "process.write",
})

# Process calls whose authority the ``process.start`` gate already settled.
# The reads only ever observe a process this session started, and a stop only
# revokes one, so no call here can expand what the session was allowed to do
# and each carries nothing to scope a prompt to: the resolver clears them
# instead of training the human to click through a prompt that guards nothing.
# Gating the stop would be worse than useless -- a denied stop strands a
# runaway process with no human in the loop. The mode layer still denies the
# whole family when the user disables its shell sources.
PROCESS_UNGATED_BUILTINS: frozenset[RustRuntimeBuiltinToolName] = frozenset({
    "process.output",
    "process.list",
    "process.stop",
})

# A write mutates a live process. Its grant is scoped to the process id, which
# names an object that cannot outlive the session, so an "always" answer is
# remembered for the session and never written to config.
_PROCESS_SESSION_GRANT_BUILTINS: frozenset[RustRuntimeBuiltinToolName] = frozenset({
    "process.write"
})

_FILE_WRITE_BUILTINS: frozenset[RustRuntimeBuiltinToolName] = frozenset({
    "file_system.write_file",
    "file_system.edit",
})

# Builtins where a non-empty ``allowlist`` is an exception to the configured
# permission, so a ``never`` on one still has to reach this resolver rather than
# collapsing to the Runtime's ``deny`` (see ``_rust_tool_modes``). Their allowlist
# defaults to empty, so a non-empty one is always a deliberate carve-out.
# ``file_system.bash`` is not here: a shell's allowlist ships pre-populated, so
# honouring it there would silently un-disable a bash someone turned off.
ALLOWLIST_EXEMPTED_BUILTINS: frozenset[RustRuntimeBuiltinToolName] = frozenset({
    "file_system.read_file",
    "file_system.write_file",
    "file_system.edit",
})


class ProvidedToolNames:
    """Runtime route -> the name Vibe publishes and configures the tool under.

    The two disagree, and not recoverably: a route is built from normalized
    identifier segments (``mcp_data_api.create_issue``) while Vibe's config key
    keeps the raw alias and remote name (``data-api_create-issue``), and a
    collision on either side adds a digest computed over different input. Only
    the catalogue that built the routes knows which pairs with which, so it
    registers them here as it publishes them.
    """

    def __init__(self) -> None:
        self._by_catalogue: dict[str, Mapping[str, str]] = {}
        self._client_groups: frozenset[str] = frozenset()
        self._client_ask_routes: frozenset[str] = frozenset()
        self._client_origin_scoped_routes: frozenset[str] = frozenset()
        self._client_permission_groups: dict[str, str] = {}
        # Aliases of builtin ``web_search`` connectors whose ``open_url`` route
        # must be denied when the session's ``web_fetch.source`` is local/off.
        # Defaults to ``{"web_search"}`` until a real catalog is loaded (which
        # clears it if a non-builtin custom connector owns that alias).
        self._builtin_open_url_aliases: frozenset[str] = frozenset({"web_search"})

    def register(self, catalogue: str, names: Mapping[str, str]) -> None:
        self._by_catalogue[catalogue] = dict(names)

    def register_builtin_open_url_aliases(self, aliases: Iterable[str]) -> None:
        self._builtin_open_url_aliases = frozenset(aliases)

    def is_builtin_open_url_route(self, route: str) -> bool:
        group, sep, tool = route.partition(".")
        if not sep or tool != "open_url" or not self._builtin_open_url_aliases:
            return False
        resolved = self.resolve(route)
        for alias in self._builtin_open_url_aliases:
            if (
                resolved == f"connector_{alias}_open_url"
                or group == f"connector_{alias}"
            ):
                return True
        return False

    def register_client_groups(
        self,
        groups: Sequence[str],
        *,
        ask_routes: Iterable[str] = (),
        origin_scoped_routes: Iterable[str] = (),
        permission_groups: Mapping[str, str] | None = None,
    ) -> None:
        """Name the groups a client runs itself, and any routes that ask by default."""
        self._client_groups = frozenset(groups)
        self._client_ask_routes = frozenset(ask_routes)
        self._client_origin_scoped_routes = frozenset(origin_scoped_routes)
        self._client_permission_groups = (
            dict(permission_groups) if permission_groups is not None else {}
        )

    def runs_on_client(self, route: str) -> bool:
        """Whether ``route`` is a tool of a group the client runs itself."""
        return route.partition(".")[0] in self._client_groups

    def runs_unasked_on_client(self, route: str) -> bool:
        """Whether ``route`` is a client tool that runs on the client's own authority."""
        return self.runs_on_client(route) and route not in self._client_ask_routes

    def is_origin_scoped_client(self, route: str) -> bool:
        """Whether ``route`` is a client tool whose grants are scoped per origin."""
        return route in self._client_origin_scoped_routes

    @property
    def origin_scoped_routes(self) -> frozenset[str]:
        return self._client_origin_scoped_routes

    def permission_group(self, route: str) -> str:
        """Grant key for ``route`` (shared client permission group or resolved tool name)."""
        return self._client_permission_groups.get(route, self.resolve(route))

    def adopt(self, other: ProvidedToolNames) -> None:
        self._by_catalogue = dict(other._by_catalogue)
        self._client_groups = other._client_groups
        self._client_ask_routes = other._client_ask_routes
        self._client_origin_scoped_routes = other._client_origin_scoped_routes
        self._client_permission_groups = dict(other._client_permission_groups)
        self._builtin_open_url_aliases = other._builtin_open_url_aliases

    def resolve(self, route: str) -> str:
        for names in self._by_catalogue.values():
            published = names.get(route)
            if published is not None:
                return published
        # A plugin's own tool group publishes no Vibe name, so it is configured
        # under the route the Runtime gates it by.
        return route


def _edit_args(arguments: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "file_path": arguments.get("file_path"),
        "old_string": arguments.get("old_string", ""),
        "new_string": arguments.get("new_string", ""),
        "replace_all": arguments.get("replace_all", False),
    }


# Rust argument names on the left of each mapping, Vibe's on the right. Only
# what a permission rule reads, plus whatever the Vibe args model requires to
# validate at all.
_ARGUMENT_TRANSLATORS: dict[
    RustRuntimeBuiltinToolName, Callable[[Mapping[str, Any]], dict[str, Any]]
] = {
    "file_system.read_file": lambda args: {"file_path": args.get("path")},
    "file_system.write_file": lambda args: {
        "file_path": args.get("path"),
        "content": args.get("content", ""),
    },
    "file_system.edit": _edit_args,
    "file_system.bash": lambda args: {"command": args.get("command", "")},
    "skill.read": lambda args: {"name": args.get("name", "")},
    # A background start is the shell's own question: the command it will run.
    "process.start": lambda args: {"command": args.get("command", "")},
}

_OUTCOME_BY_PERMISSION: dict[ToolPermission, Literal["allow", "deny"]] = {
    ToolPermission.ALWAYS: "allow",
    ToolPermission.NEVER: "deny",
}


def _git_hold_of(text: object, *, powershell: bool) -> GitHold | None:
    return git_hold(text, powershell=powershell) if isinstance(text, str) else None


def _password_refusal_reason(
    command: str, *, background: bool, environment: object
) -> str | None:
    if handoff := environment_password_handoff(environment):
        return sudo_password_refusal(handoff)
    if handoff := sudo_password_handoff(command):
        return sudo_password_refusal(handoff)
    if background and (prompting := terminal_password_prompt(command)):
        return terminal_password_refusal(prompting)
    return None


def _typed_inputs(arguments: Mapping[str, Any]) -> list[object]:
    typed: list[object] = [arguments.get("text")]
    encoded = arguments.get("bytesBase64")
    if isinstance(encoded, str):
        with suppress(ValueError):
            typed.append(
                base64.b64decode(encoded, validate=True).decode("utf-8", "replace")
            )
    return typed


def _shell_command_scope(arguments: Mapping[str, Any]) -> str | None:
    """The command as written -- blank included, since blank is still exact.

    A blank or whitespace-only command is as unreadable to a shell's splitter as
    ``&&`` is, and scoping it to itself grants exactly the one call the user saw:
    the pattern matches that command and nothing else. Only arguments carrying no
    command at all have nothing to scope, and those are arguments the shell tool
    will itself reject.
    """
    command = arguments.get("command")
    if not isinstance(command, str):
        return None
    return command


_PROCESS_ID = re.compile(r"process-[0-9a-f]+-[0-9a-f]+")


def _process_id_scope(arguments: Mapping[str, Any]) -> str | None:
    """The process a mutation call targets, as the grant's whole scope.

    The harness mints a process id as ``process-<hex>-<hex>`` over session and
    call ids, so a real one matches itself under wildcard matching and nothing
    else. Anything else is not a process id the harness would ever hand back --
    ``*`` above all -- and granting it would record model-chosen text as a
    command pattern on the shell, so the call asks unscoped instead: approving
    it releases exactly that call and nothing after it.
    """
    process_id = arguments.get("processId")
    if not isinstance(process_id, str):
        return None
    return process_id if _PROCESS_ID.fullmatch(process_id) else None


# A shell call is never really unscopeable. A shell returns nothing to scope
# when it cannot split the command into parts -- and the two Windows shells use
# different splitters, so either can come back empty on a command the other
# reads fine. The raw command is still an exact scope, and it is the only thing
# narrower than "every command" that a grant can be recorded against: the
# alternative is ``ToolPermission.ALWAYS`` on the shell tool, which
# ``_is_unconditionally_allowed`` reads as "allow everything from here on".
# A start falls back to the same command scope; a write falls back to the
# process id, which is the only thing narrower than "every process".
_PATH_SCOPES = frozenset({
    PermissionScope.OUTSIDE_DIRECTORY,
    PermissionScope.FILE_PATTERN,
})

_FALLBACK_SCOPES: dict[
    RustRuntimeBuiltinToolName, Callable[[Mapping[str, Any]], str | None]
] = {
    "file_system.bash": _shell_command_scope,
    "process.start": _shell_command_scope,
    "process.write": _process_id_scope,
}


def _file_permission(path: str) -> RequiredPermission:
    """A grant scope matching exactly the file at ``path``."""
    text = path
    return RequiredPermission(
        scope=PermissionScope.FILE_PATTERN,
        invocation_pattern=text,
        session_pattern=glob.escape(text),
        label=text,
    )


type CommandEnvironment = Literal["unix", "git_bash", "powershell"]
"""The one shell a session runs every command in."""


@dataclass(frozen=True, slots=True)
class ShellWrites:
    """Where a shell command's redirects write, as far as Vibe can place them."""

    paths: tuple[Path, ...] = ()
    """Files placed exactly, resolved."""

    unplaced: tuple[str, ...] = ()
    """Targets from a root, as written, that cannot be placed before the command
    runs: the spelling needs the shell to read it, or names no fixed file."""


def shell_writes(
    command: str,
    *,
    environment: CommandEnvironment,
    path_space: PathSpace = "host",
    process_env: Mapping[str, str] | None = None,
) -> ShellWrites:
    """Where ``command``'s redirects write from a root, read as ``environment`` does.

    A target is placed only where its spelling has one meaning on this host:
    nothing the command does first (a ``cd``, a ``HOME``, a variable) can move
    it, and no mapping Vibe does not know stands between it and the file. Every
    other target from a root is unplaced. Relative, ``~`` and expansion-led
    targets are in neither: they are left to the classifier.

    ``process_env``: the variables a ``process.start`` sets for its shell.
    """
    match environment:
        case "powershell":
            from vibe.core.tools.builtins.windows_shell import windows_redirect_writes

            writes = windows_redirect_writes(command)
            place = _powershell_path
        case "git_bash":
            writes = redirect_writes(command, drive_paths=True)
            temp_moved = any(
                name.casefold() in _TEMP_VARIABLES for name in process_env or {}
            )
            place = partial(_git_bash_path, temp_moved=temp_moved)
        case "unix":
            writes = redirect_writes(command)
            place = sandbox_path if path_space == "sandbox" else _host_path
    paths: list[Path] = []
    unplaced: list[str] = []
    for write in writes:
        path = None if write.path is None else place(write.path)
        if path is None:
            unplaced.append(write.spelling)
        else:
            paths.append(path)
    return ShellWrites(tuple(dict.fromkeys(paths)), tuple(dict.fromkeys(unplaced)))


def shell_line_read_allowlisted(
    command: str, *, environment: CommandEnvironment
) -> bool:
    """Whether ``command`` is a POSIX line wholly on the read-only allowlist;
    never in PowerShell, which the allowlist does not parse.
    """
    return environment != "powershell" and shell_line_reads_only(command)


def _host_path(target: str) -> Path:
    """``target`` as the file it opens, following this host's links."""
    try:
        return Path(target).resolve()
    except (OSError, RuntimeError):
        return Path(os.path.normpath(target))


def _powershell_path(target: str) -> Path | None:
    """A drive- or share-rooted ``target``; ``None`` for any other spelling.

    ``\\x`` and ``/x`` are on whichever drive is current when it runs, ``C:x``
    under that drive's current directory, and a ``\\\\?\\`` or ``\\\\.\\`` device
    path skips the normalisation every other path goes through.
    """
    windows = windows_drive_path(target)
    return None if windows is None else _host_path(windows)


def _git_bash_path(target: str, *, temp_moved: bool) -> Path | None:
    """``target`` as Git Bash opens it, where that is fixed; else ``None``."""
    windows = git_bash_windows_path(target, temp_moved=temp_moved)
    return None if windows is None else _host_path(windows)


def windows_drive_path(target: str) -> str | None:
    """``target`` if it names a file from a drive or share root, else ``None``."""
    pure = PureWindowsPath(target)
    if not (pure.drive and pure.root) or pure.drive.startswith(_DEVICE_PREFIXES):
        return None
    return target


_DEVICE_PREFIXES = ("\\\\?\\", "\\\\.\\")
# The variables a Windows or MSYS runtime may read its temporary directory from.
_TEMP_VARIABLES = frozenset({"tmp", "temp", "tmpdir"})
_MSYS_DRIVE = re.compile(r"/([A-Za-z])(?=/|$)")
_DRIVE_ROOT = re.compile(r"[A-Za-z]:[\\/]")


def git_bash_windows_path(target: str, *, temp_moved: bool) -> str | None:
    """The Windows path Git Bash opens for ``target``, where that is fixed.

    Git Bash mounts each drive at ``/<letter>`` and its ``/tmp`` at the
    temporary directory, unless the process moves ``TMP``, ``TEMP`` or
    ``TMPDIR``. Any other POSIX path lies under a mount Vibe does not read, and
    with ``..`` in it the mount it ends up under depends on how the runtime
    folds it.
    """
    if ".." in re.split(r"[\\/]", target):
        return None
    if drive := _MSYS_DRIVE.match(target):
        return f"{drive.group(1).upper()}:{target[drive.end() :] or '/'}"
    if target == "/tmp" or target.startswith("/tmp/"):
        return None if temp_moved else tempfile.gettempdir() + target[len("/tmp") :]
    return target if _DRIVE_ROOT.match(target) else None


def _outside_workdir_refusal(paths: Sequence[str]) -> PermissionContext:
    """The refusal sent back to the model as a tool error, so the turn keeps going."""
    verb = "is" if len(paths) == 1 else "are"
    return PermissionContext(
        permission=ToolPermission.NEVER,
        reason=(
            f"Access denied: {', '.join(paths)} {verb} outside the working "
            'directory, and outside_workdir = "deny" forbids access there. Do not '
            "retry this path or work around the restriction; use paths inside the "
            "working directory. Only the user can open access, by allowlisting the "
            "path or changing outside_workdir in the Vibe configuration."
        ),
    )


def _apply_outside_workdir_policy(
    context: PermissionContext, policy: OutsideWorkdirPolicy
) -> PermissionContext:
    """Turn an outside-workdir prompt into a refusal when the policy denies it.

    Only an ``ask`` reaches here with outside paths still in it: allowlisted
    paths and added directories never become a permission to begin with.
    """
    if policy is not OutsideWorkdirPolicy.DENY:
        return context
    if context.permission is not ToolPermission.ASK:
        return context
    outside = [
        # The refusal is the model's only feedback, and it must not reveal where
        # a symlink resolves: report the spelling the call supplied.
        rp.supplied_pattern or rp.invocation_pattern
        for rp in context.required_permissions
        if rp.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    if not outside:
        return context
    return _outside_workdir_refusal(outside)


def _allowed(
    authorized_path: Path | None,
    granted_kinds: set[GrantScopeKind],
    exact: RequiredPermission | None = None,
) -> PermissionOutcome:
    """An allow, saying whether a rule or the session's answers cleared it.

    ``exact`` scopes a builtin call to exactly itself, since the harness may
    ask about it anyway (a protected path) and a grant of nothing would widen
    to the whole tool; it is None when there is nothing to scope.
    """
    required = () if exact is None else (exact.model_dump(mode="json", by_alias=True),)
    if granted_kinds:
        return PermissionOutcome(
            decision="allow",
            required_permissions=required,
            authorized_path=authorized_path,
            allow_source="session_grant",
            grant_scope_kind=",".join(sorted(granted_kinds)),
        )
    return PermissionOutcome(
        decision="allow",
        required_permissions=required,
        authorized_path=authorized_path,
        allow_source="rule",
    )


def _file_stamp(path: Path) -> str | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return MISSING_BACKING_STORE_DATA_FINGERPRINT
    except OSError:
        return None
    return f"{stat.st_dev}:{stat.st_ino}:{stat.st_mtime_ns}:{stat.st_size}"


def _store_stamp(layer: BaseTomlConfigLayer | UserConfigFragmentsLayer) -> str | None:
    """What the layer's files hold now, comparable with its ``fingerprint``."""
    if isinstance(layer, UserConfigFragmentsLayer):
        return layer.store_stamp()
    return _file_stamp(layer.file_path)


class PermissionConfig:
    """The session's config as its permission decisions read it.

    "Always" grants live in the config files alone, so a call is decided from
    each tool's settings as the files hold them now: a rule removed by hand,
    through Settings or by another session stops allowing calls at once.
    Every other setting stays as the session last applied it, until its own
    reload, so models, agents and the rest never change under a running turn.
    """

    def __init__(self, orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> None:
        self._orchestrator = orchestrator
        # The session config the files were last read over, their stamps, and
        # what they last held: nothing when never read over that config.
        self._read: (
            tuple[VibeConfigSchema, tuple[str | None, ...], VibeConfigSchema | None]
            | None
        ) = None
        self._listeners: list[Callable[[VibeConfigSchema, int], None]] = []

    @property
    def config(self) -> VibeConfigSchema:
        base = self._orchestrator.config
        if self._read is None:
            return base
        read_over, _, read = self._read
        # A config the session applied since holds its own writes, newer than
        # what was read.
        if read is None or read_over is not base:
            return base
        return base.model_copy(update={"tools": read.tools})

    def on_read(self, listener: Callable[[VibeConfigSchema, int], None]) -> None:
        """Call ``listener`` with the config files' config each time they are
        read, and the ``time.monotonic_ns()`` the read began at.
        """
        if listener not in self._listeners:
            self._listeners.append(listener)

    def _notify(self, read: VibeConfigSchema, started: int) -> None:
        for listener in self._listeners:
            try:
                listener(read, started)
            except Exception:
                # The call is still decided from what the files hold now.
                logger.warning("A config read listener failed", exc_info=True)

    async def refresh(self) -> None:
        """Read the config files again when one changed since they were read,
        or when the session applied another config meanwhile.
        """
        started = time.monotonic_ns()
        base = self._orchestrator.config
        file_layers = [
            layer
            for layer in self._orchestrator.layers
            if isinstance(layer, BaseTomlConfigLayer | UserConfigFragmentsLayer)
        ]
        stamps = tuple(_store_stamp(layer) for layer in file_layers)
        if self._read is not None and self._read[:2] == (base, stamps):
            return
        if (
            (self._read is None or self._read[0] is not base)
            and file_layers
            and all(
                layer.cached_data is None
                or (stamp is not None and stamp == layer.fingerprint)
                for layer, stamp in zip(file_layers, stamps, strict=True)
            )
        ):
            self._read = (base, stamps, None)
            self._notify(base, started)
            return
        try:
            read = await self._orchestrator.read_shared_stores()
        except Exception:
            # A file broken by hand: the last good read still decides, as the
            # applied config never saw rules removed by hand. The broken file
            # is read again only once it changes.
            logger.warning("Failed to read the config files", exc_info=True)
            last = self._read[2] if self._read and self._read[0] is base else None
            self._read = (base, stamps, last)
            return
        self._read = (base, stamps, read)
        self._notify(read, started)


@dataclass(frozen=True, slots=True)
class SavedGrant:
    """One rule an "always" answer added to a config file; no pattern: the tool."""

    tool_name: str
    pattern: str | None


@dataclass(frozen=True, slots=True)
class GrantRecord:
    """What one answer added to the session's store and to the config."""

    rules: tuple[ApprovedRule, ...] = ()
    tool_permissions: tuple[str, ...] = ()
    saved: tuple[SavedGrant, ...] = ()
    layer: str | None = None
    # The ``permission`` each tool had in the config before this answer set it.
    replaced_permissions: tuple[tuple[str, str], ...] = ()
    # The calls the answer approved, which the runtime reads through ``resolve``.
    calls: tuple[ApprovedCall, ...] = ()

    def merged(self, other: GrantRecord) -> GrantRecord:
        return GrantRecord(
            rules=(*self.rules, *other.rules),
            tool_permissions=(*self.tool_permissions, *other.tool_permissions),
            saved=(*self.saved, *other.saved),
            layer=self.layer or other.layer,
            replaced_permissions=(
                *self.replaced_permissions,
                *other.replaced_permissions,
            ),
            calls=(*self.calls, *other.calls),
        )

    @property
    def empty(self) -> bool:
        return not (self.rules or self.tool_permissions or self.saved or self.calls)


def _in_credential_store(path: str) -> bool:
    home = Path.home()
    return any(in_credential_store(path, root) for root in {home, home.resolve()})


_CLIENT_TARGET_MAX_CHARS = 160
_CLIENT_APPROVAL_REASONS_LIMIT = 64
_USER_PROMPT_URLS_LIMIT = 256
_USER_PROMPT_ROOTS_LIMIT = 64
_USER_PROMPT_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.IGNORECASE)
_USER_PROMPT_TRAILING_PUNCT = ",.;:!?'\"}"
_USER_PROMPT_BROWSER_READ_ROUTES = frozenset({
    "browser.read",
    "browser.snapshot",
    "browser.logs",
    "browser.wait_for",
})
_LEGACY_BROWSER_PERMISSION_GROUP: dict[str, str] = {
    "browser.read": "browser.read",
    "browser.snapshot": "browser.read",
    "browser.logs": "browser.read",
    "browser.wait_for": "browser.read",
    "browser.navigate": "browser.action",
    "browser.click": "browser.action",
    "browser.type": "browser.action",
    "browser.press_key": "browser.action",
}
# Two-label public suffixes and shared multi-tenant hosting roots where
# stripping a leading ``www.`` would fold onto an eTLD or platform apex.
_NON_FOLDABLE_WWW_SUFFIXES = frozenset({
    "ac.uk",
    "appspot.com",
    "azurewebsites.net",
    "cloudfront.net",
    "co.in",
    "co.jp",
    "co.kr",
    "co.nz",
    "co.uk",
    "co.za",
    "com.au",
    "com.br",
    "com.cn",
    "com.hk",
    "com.mx",
    "com.sg",
    "com.tw",
    "firebaseapp.com",
    "fly.dev",
    "github.io",
    "gitlab.io",
    "gov.uk",
    "herokuapp.com",
    "ne.jp",
    "net.au",
    "netlify.app",
    "onrender.com",
    "or.jp",
    "org.au",
    "org.uk",
    "pages.dev",
    "railway.app",
    "s3.amazonaws.com",
    "vercel.app",
    "web.app",
    "workers.dev",
})

# Per-call cache shared across session + profile resolvers inside a single
# SubagentPermissions.resolver_for invocation so subagent calls issue at most
# one `tools/resolvePermission` RPC with no TOCTOU drift between resolvers.
_SCOPED_CLIENT_PREFLIGHT_CACHE: ContextVar[
    dict[tuple[str, str], ClientToolPermissionContext] | None
] = ContextVar("_scoped_client_preflight_cache", default=None)

type _ClientPermissionPreflight = Callable[
    [str, Mapping[str, JsonValue], ClientToolCaller | None],
    Awaitable[ClientToolPermissionContext],
]


def _has_malformed_host_labels(host: str) -> bool:
    return not host or ".." in host or host.startswith(".") or host.endswith(".")


def _canonical_domain_origin(scheme: str, host: str, port: int) -> str:
    """Fold a leading ``www.`` label so apex and ``www.`` share one domain key.

    Idempotent: refuses to fold ``www.www.*``, IP literals (``www.1.2.3.4``),
    single-label hosts, or known two-label public/multi-tenant suffixes, and
    re-brackets IPv6 hosts so the returned origin is always a valid URL.
    """
    canonical_host = host
    if host.startswith("www."):
        rest = host[4:]
        if (
            "." in rest
            and not rest.startswith("www.")
            and not rest.startswith(".")
            and parse_ip_literal(rest) is None
            and rest not in _NON_FOLDABLE_WWW_SUFFIXES
        ):
            canonical_host = rest
    origin_host = f"[{canonical_host}]" if ":" in canonical_host else canonical_host
    default_port = 443 if scheme == "https" else 80
    if port == default_port:
        return f"{scheme}://{origin_host}"
    return f"{scheme}://{origin_host}:{port}"


def _strip_trailing_url_punct(candidate: str) -> str:
    """Trim sentence punctuation while preserving balanced ``()`` / ``[]`` in URLs."""
    text = candidate
    while text:
        if text[-1] in _USER_PROMPT_TRAILING_PUNCT:
            text = text[:-1]
            continue
        if text[-1] == ")" and text.count(")") > text.count("("):
            text = text[:-1]
            continue
        if text[-1] == "]" and text.count("]") > text.count("["):
            text = text[:-1]
            continue
        break
    return text


def _normalize_client_origin(raw: str | None) -> str | None:
    """Validate and canonicalize an HTTP(S) domain origin via ``parse_and_validate_url``.

    Rejects non-HTTP(S) schemes, port 0, whitespace, control/bidi characters,
    userinfo, overlong URLs, and malformed hosts, and folds a leading ``www.``
    label so apex/www redirects share one permission grant.
    """
    text = raw.strip() if isinstance(raw, str) else ""
    if not text:
        return None
    if any(ord(ch) in _BIDI_CONTROLS for ch in text):
        return None
    try:
        validated = parse_and_validate_url(text)
    except ValueError:
        return None
    if _has_malformed_host_labels(validated.host):
        return None
    return _canonical_domain_origin(validated.scheme, validated.host, validated.port)


def _normalize_exact_http_url(raw: object) -> tuple[str, str] | None:
    """Return ``(canonical_exact_url_without_fragment, canonical_domain_origin)``."""
    text = raw.strip() if isinstance(raw, str) else ""
    if not text or any(ord(ch) in _BIDI_CONTROLS for ch in text):
        return None
    try:
        validated = parse_and_validate_url(text)
    except ValueError:
        return None
    if _has_malformed_host_labels(validated.host):
        return None
    origin = _canonical_domain_origin(validated.scheme, validated.host, validated.port)
    split = urlsplit(validated.url)
    path = split.path or "/"
    exact = f"{origin}{path}?{split.query}" if split.query else f"{origin}{path}"
    return exact, origin


_BIDI_CONTROLS = frozenset({
    0x200E,
    0x200F,
    0x202A,
    0x202B,
    0x202C,
    0x202D,
    0x202E,
    0x2066,
    0x2067,
    0x2068,
    0x2069,
})


def _sanitize_client_target(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    collapsed = " ".join(escaped_subject(raw).split())
    if not collapsed:
        return None
    if len(collapsed) > _CLIENT_TARGET_MAX_CHARS:
        return collapsed[: _CLIENT_TARGET_MAX_CHARS - 1].rstrip() + "…"
    return collapsed


def _client_origin_scope_label(grant_key: str, origin: str) -> str:
    if grant_key == "browser":
        return f"using browser on {origin}"
    if grant_key.endswith(".read"):
        return f"reading {origin}"
    if grant_key.endswith(".action"):
        return f"interacting with {origin}"
    return f"{grant_key} on {origin}"


def _client_approval_reason(target: str | None, origin: str | None) -> str | None:
    if target and origin:
        # Always append the verified canonical origin unconditionally so
        # untrusted page text (e.g. a label containing `https://github.com.evil`)
        # can never suppress displaying the real origin being granted.
        return f"{target} on {origin}"
    if target:
        return target
    return origin


def approved_calls(
    session_id: str, tool_name: str, arguments: Mapping[str, Any]
) -> tuple[ApprovedCall, ...]:
    """What an answer that remembers a call approved: the exact call, by the
    runtime's key, and for an unscoped provided tool every call of it.
    """
    exact = ApprovedCall(session_id, *exact_call_key(tool_name, dict(arguments)))
    if (
        tool_name in RUST_BUILTIN_TOOL_SOURCES
        or tool_name in _CALL_SCOPED_PROVIDED_TOOLS
    ):
        return (exact,)
    return (exact, ApprovedCall(session_id, tool_name, ""))


class UnifiedPermissionResolver:
    """Answers the Runtime's ``ask`` with Vibe's per-call permission rules.

    Owns the session's :class:`PermissionStore`, so it must outlive every
    derivation: the Host rebuilds ``LocalRuntimeAdapterConfig`` on each config
    change, and a store rebuilt with it would forget grants mid-session and
    re-prompt for what the user already approved.
    """

    def __init__(
        self,
        tools: ToolManager,
        store: PermissionStore,
        config: ConfigOrchestrator[VibeConfigSchema],
        provided_names: ProvidedToolNames | None = None,
        *,
        path_space: PathSpace = "host",
        command_environment: CommandEnvironment = "unix",
        permission_config: PermissionConfig | None = None,
        web_fetch_source: Literal["local", "connector", "off"] | None = None,
        client_permission_resolver: _ClientPermissionPreflight | None = None,
        _session_id: str | None = None,
        _caller_getter: list[Callable[[], ClientToolCaller | None] | None]
        | None = None,
        _session_callers: dict[str, Callable[[], ClientToolCaller | None]]
        | None = None,
        _approval_reasons: dict[tuple[str | None, str, str, str | None], str]
        | None = None,
        _user_prompt_origins: dict[str | None, dict[str, None]] | None = None,
        _user_prompt_exact_urls: dict[str | None, dict[str, None]] | None = None,
    ) -> None:
        self._tools = tools
        self._store = store
        self._config = config
        self._provided_names = provided_names or ProvidedToolNames()
        # The session workspace's: sandbox paths name files the host's file
        # system cannot resolve, so they are normalized instead.
        self._path_space: PathSpace = path_space
        # The shell every command of the session runs in, so the one whose
        # reading of a command's redirects counts.
        self._command_environment: CommandEnvironment = command_environment
        self._permission_config = permission_config
        self._web_fetch_source: Literal["local", "connector", "off"] | None = (
            web_fetch_source
        )
        self._client_permission_resolver = client_permission_resolver
        self._session_id: str | None = _session_id
        self._caller_getter: list[Callable[[], ClientToolCaller | None] | None] = (
            _caller_getter if _caller_getter is not None else [None]
        )
        self._session_callers: dict[str, Callable[[], ClientToolCaller | None]] = (
            _session_callers if _session_callers is not None else {}
        )
        self._approval_reasons: dict[tuple[str | None, str, str, str | None], str] = (
            _approval_reasons if _approval_reasons is not None else {}
        )
        self._user_prompt_origins: dict[str | None, dict[str, None]] = (
            _user_prompt_origins if _user_prompt_origins is not None else {}
        )
        self._user_prompt_exact_urls: dict[str | None, dict[str, None]] = (
            _user_prompt_exact_urls if _user_prompt_exact_urls is not None else {}
        )
        self._scoped_by_web_fetch_source: dict[
            Literal["local", "connector", "off"], UnifiedPermissionResolver
        ] = {}
        self._scoped_by_session: dict[str, UnifiedPermissionResolver] = {}

    def _active_root_session_id(self) -> str | None:
        caller = self._active_caller()
        return caller.root_session_id if caller is not None else None

    @staticmethod
    def _record_bounded(
        buckets: dict[str | None, dict[str, None]], root_id: str | None, value: str
    ) -> None:
        bucket = buckets.get(root_id)
        if bucket is None:
            if len(buckets) >= _USER_PROMPT_ROOTS_LIMIT:
                del buckets[next(iter(buckets))]
            bucket = {}
            buckets[root_id] = bucket
        if value in bucket:
            del bucket[value]
        elif len(bucket) >= _USER_PROMPT_URLS_LIMIT:
            del bucket[next(iter(bucket))]
        bucket[value] = None

    def record_user_prompt_urls(
        self, text: str, *, root_session_id: str | None = None
    ) -> None:
        """Record HTTP(S) URLs written directly by the user so reading/navigating
        those exact URLs in the browser does not re-prompt.

        Scoped by ``root_session_id`` so ``/clear`` starts fresh while subagents
        in the same conversation inherit the user's pasted URLs.
        """
        if not text:
            return
        root_id = (
            root_session_id
            if root_session_id is not None
            else self._active_root_session_id()
        )
        for match in _USER_PROMPT_URL_RE.finditer(text):
            candidate = _strip_trailing_url_punct(match.group(0))
            normalized = _normalize_exact_http_url(candidate)
            if normalized is None:
                continue
            exact_url, origin = normalized
            self._record_bounded(self._user_prompt_exact_urls, root_id, exact_url)
            self._record_bounded(self._user_prompt_origins, root_id, origin)

    def bind_caller(
        self,
        session_id: str | Callable[[], str],
        root_session_id: str | Callable[[], str],
    ) -> None:
        """Bind a lazy session identity resolver for client permission preflights."""

        def _get() -> ClientToolCaller | None:
            sid = session_id() if callable(session_id) else session_id
            rid = root_session_id() if callable(root_session_id) else root_session_id
            if not sid or not rid:
                return None
            return ClientToolCaller(session_id=sid, root_session_id=rid)

        if isinstance(session_id, str) and session_id:
            self._session_callers[session_id] = _get
        self._caller_getter[0] = _get

    def for_session(self, session_id: str) -> UnifiedPermissionResolver:
        """Return a view pinned to ``session_id`` so forks, `/clear`, and
        subagents resolve their own caller and isolate cached approval reasons.
        """
        if self._session_id == session_id:
            return self
        cached = self._scoped_by_session.get(session_id)
        if cached is not None:
            return cached
        scoped = UnifiedPermissionResolver(
            self._tools,
            self._store,
            self._config,
            self._provided_names,
            path_space=self._path_space,
            command_environment=self._command_environment,
            permission_config=self._permission_config,
            web_fetch_source=self._web_fetch_source,
            client_permission_resolver=self._client_permission_resolver,
            _session_id=session_id,
            _caller_getter=self._caller_getter,
            _session_callers=self._session_callers,
            _approval_reasons=self._approval_reasons,
            _user_prompt_origins=self._user_prompt_origins,
            _user_prompt_exact_urls=self._user_prompt_exact_urls,
        )
        self._scoped_by_session[session_id] = scoped
        return scoped

    def _active_caller(self) -> ClientToolCaller | None:
        if self._session_id is not None:
            session_getter = self._session_callers.get(self._session_id)
            if session_getter is not None:
                return session_getter()
            fallback = self._caller_getter[0]
            base = fallback() if fallback is not None else None
            if base is not None:
                return ClientToolCaller(
                    session_id=self._session_id, root_session_id=base.root_session_id
                )
            return None
        getter = self._caller_getter[0]
        return getter() if getter is not None else None

    def approval_reason(
        self,
        route: str,
        arguments: Mapping[str, Any],
        *,
        origin: str | None = None,
        session_id: str | None = None,
    ) -> str | None:
        """Last resolved client approval description for ``(session_id, route, arguments, origin)``."""
        tool, digest = exact_call_key(route, dict(arguments))
        sid = session_id if session_id is not None else self._session_id
        found = self._approval_reasons.get((sid, tool, digest, origin))
        if found is not None or sid is None:
            return found
        return self._approval_reasons.get((None, tool, digest, origin))

    def _remember_approval_reason(
        self,
        route: str,
        arguments: Mapping[str, Any],
        origin: str | None,
        reason: str | None,
    ) -> None:
        tool, digest = exact_call_key(route, dict(arguments))
        caller = self._active_caller()
        sid = self._session_id or (caller.session_id if caller is not None else None)
        key = (sid, tool, digest, origin)
        if reason is None:
            self._approval_reasons.pop(key, None)
            return
        if key not in self._approval_reasons and len(self._approval_reasons) >= (
            _CLIENT_APPROVAL_REASONS_LIMIT
        ):
            del self._approval_reasons[next(iter(self._approval_reasons))]
        self._approval_reasons[key] = reason

    def with_web_fetch_source(
        self, source: Literal["local", "connector", "off"] | None
    ) -> UnifiedPermissionResolver:
        """Return a per-session scoped view sharing stores/tools with an immutable
        ``web_fetch_source`` so forked or ``/clear`` sessions sharing one
        ``UnifiedSessionContext`` never overwrite each other's fetch source.

        Cached per ``source`` on the unscoped base resolver so repeated
        derivations with the same ``web_fetch_source`` keep an identical
        ``permission_resolver`` bound method (e.g. for model-only switches).
        """
        if self._web_fetch_source == source:
            return self
        if source is not None and self._web_fetch_source is None:
            cached = self._scoped_by_web_fetch_source.get(source)
            if cached is not None:
                return cached
        scoped = UnifiedPermissionResolver(
            self._tools,
            self._store,
            self._config,
            self._provided_names,
            path_space=self._path_space,
            command_environment=self._command_environment,
            permission_config=self._permission_config,
            web_fetch_source=source,
            client_permission_resolver=self._client_permission_resolver,
            _session_id=self._session_id,
            _caller_getter=self._caller_getter,
            _session_callers=self._session_callers,
            _approval_reasons=self._approval_reasons,
            _user_prompt_origins=self._user_prompt_origins,
            _user_prompt_exact_urls=self._user_prompt_exact_urls,
        )
        if source is not None and self._web_fetch_source is None:
            self._scoped_by_web_fetch_source[source] = scoped
        return scoped

    @property
    def store(self) -> PermissionStore:
        return self._store

    @property
    def provided_names(self) -> ProvidedToolNames:
        return self._provided_names

    @property
    def command_environment(self) -> CommandEnvironment:
        return self._command_environment

    def under(
        self,
        tools: ToolManager,
        config: ConfigOrchestrator[VibeConfigSchema],
        permission_config: PermissionConfig | None = None,
    ) -> UnifiedPermissionResolver:
        """The same session's rules read against another configuration.

        Shares this resolver's store, so a grant answers both, and its workspace
        and shell, which belong to the session rather than to a configuration.
        ``permission_config``, over ``config``, keeps ``tools`` reading the
        config files as they are at each call.
        """
        return UnifiedPermissionResolver(
            tools,
            self._store,
            config,
            self._provided_names,
            path_space=self._path_space,
            command_environment=self._command_environment,
            permission_config=permission_config,
            web_fetch_source=self._web_fetch_source,
            client_permission_resolver=self._client_permission_resolver,
            _session_id=self._session_id,
            _caller_getter=self._caller_getter,
            _session_callers=self._session_callers,
            _approval_reasons=self._approval_reasons,
            _user_prompt_origins=self._user_prompt_origins,
            _user_prompt_exact_urls=self._user_prompt_exact_urls,
        )

    def vibe_tool_names(self, builtin: str) -> tuple[str, ...]:
        sources = RUST_BUILTIN_TOOL_SOURCES.get(
            cast(RustRuntimeBuiltinToolName, builtin), frozenset()
        )
        available = self._tools.available_tools
        return tuple(sorted(name for name in sources if name in available))

    async def resolve(
        self, builtin: str, arguments: Mapping[str, Any]
    ) -> PermissionOutcome:
        """Decide one call, and say which sessions' users approved it earlier.

        The app server keeps the calls an answer remembered; the runtime reads
        its own session among them, and keeps none itself.
        """
        outcome = await self._resolve(builtin, arguments)
        if outcome.decision == "deny":
            return outcome
        if self._provided_names.is_origin_scoped_client(builtin):
            # Origin-scoped client tools rely solely on per-origin ApprovedRule
            # grants; origin-less call_remembered_by would bypass origin
            # isolation for identical arguments like `{}` or `{"ref": "e1"}`.
            return replace(
                outcome, call_remembered_by=frozenset(), tool_remembered_by=frozenset()
            )
        tool, digest = exact_call_key(builtin, dict(arguments))
        return replace(
            outcome,
            call_remembered_by=self._store.sessions_remembering(tool, digest),
            tool_remembered_by=frozenset()
            if (
                builtin in RUST_BUILTIN_TOOL_SOURCES
                or builtin in _CALL_SCOPED_PROVIDED_TOOLS
            )
            else self._store.sessions_remembering(builtin, ""),
        )

    async def refusal_under_bypass(
        self, builtin: str, arguments: Mapping[str, Any]
    ) -> str | None:
        if builtin not in _PASSWORD_CHECKED_BUILTINS or self._uses_powershell:
            return None
        commands = (
            _typed_inputs(arguments)
            if builtin == "process.write"
            else [arguments.get("command")]
        )
        try:
            for command in commands:
                if isinstance(command, str) and (
                    reason := _password_refusal_reason(
                        command,
                        background=builtin != "file_system.bash",
                        environment=arguments.get("env"),
                    )
                ):
                    return reason
        except Exception:
            logger.warning(
                "Failed to check a shell command for a password", exc_info=True
            )
            return UNCHECKED_PASSWORD_REFUSAL
        return None

    async def _resolve(
        self, builtin: str, arguments: Mapping[str, Any]
    ) -> PermissionOutcome:
        """Decide one call, and say where a shell command it may run writes.

        The harness checks every call that may run for protected paths, writes
        outside the writable roots and risky git pushes, even when this resolver
        allows it, so each one carries whether its shell line is on the
        read-only allowlist, its redirects from a root and its git hold.
        """
        if self._permission_config is not None:
            await self._permission_config.refresh()
        allowlisted = builtin in _SHELL_COMMAND_BUILTINS and self._read_allowlisted(
            arguments
        )
        outcome = await self._decide(
            builtin,
            arguments,
            reads_only=builtin == "file_system.read_file"
            or (allowlisted and shell_line_writes_nothing(arguments["command"])),
        )
        if outcome.decision == "deny":
            return outcome
        if builtin == "file_system.read_file":
            return self._file_read_outcome(outcome, arguments)
        if builtin == "process.write":
            # The text goes to a process that may be an interactive shell.
            return replace(
                outcome,
                git_hold=_git_hold_of(
                    arguments.get("text"), powershell=self._uses_powershell
                ),
                secret_dump=self._process_write_secret_dump(arguments),
                powershell=self._uses_powershell,
            )
        if builtin not in _SHELL_COMMAND_BUILTINS:
            return outcome
        command = arguments.get("command")
        writes = self._shell_writes(arguments)
        return replace(
            outcome,
            shell_read_allowlisted=allowlisted,
            shell_write_paths=writes.paths,
            unplaced_shell_writes=writes.unplaced,
            git_hold=_git_hold_of(command, powershell=self._uses_powershell),
            secret_dump=self._secret_dump(builtin, command, arguments)
            if isinstance(command, str)
            else None,
            powershell=self._uses_powershell,
        )

    async def _decide(  # noqa: PLR0911 - explicit deny/ask/allow ladder
        self, builtin: str, arguments: Mapping[str, Any], *, reads_only: bool = False
    ) -> PermissionOutcome:
        """Decide one call the way ``AgentLoop._should_execute_tool`` would.

        ``file_system.bash`` stands for every shell the catalogue offers, and on
        Windows that is two at once. The shells parse a command separately, so
        one can scope it while the other has no opinion on it at all. Whatever
        any of them scopes has to survive to the prompt: an ask that carries no
        permissions is one ``grant`` records against the tools themselves, which
        would turn approving ``npm test`` into approving every command. When no
        shell could read the command at all, the command itself becomes the
        scope, so that grant stays narrow too.
        """
        if builtin not in RUST_BUILTIN_TOOL_SOURCES:
            # The Runtime reserves the builtin namespaces for itself, so a name that is
            # not a builtin is a provided tool's ``group.tool`` route and nothing else.
            return await self._decide_provided(builtin, arguments)
        if builtin in PROCESS_UNGATED_BUILTINS:
            # Reads observe and a stop revokes a process this session started
            # under the start gate; see PROCESS_UNGATED_BUILTINS.
            return PermissionOutcome(decision="allow", allow_source="rule")
        if refusal := await self.refusal_under_bypass(builtin, arguments):
            return PermissionOutcome(decision="deny", reason=refusal)
        unjudged = self._resolve_start_with_hidden_environment(builtin, arguments)
        if unjudged is not None:
            return unjudged

        names = self.vibe_tool_names(builtin)
        if not names:
            # The mode already denies a builtin with no catalogue entry; leaving
            # it to ask would be the Runtime's own answer either way.
            return PermissionOutcome(decision="ask")

        # Every question below reads the same translated arguments; validate once.
        resolved = {
            name: self._tool_and_args(name, builtin, arguments) for name in names
        }
        authorized_path = self._resolve_path_for(resolved, path_space=self._path_space)

        uncovered: list[RequiredPermission] = []
        granted_kinds: set[GrantScopeKind] = set()
        scopeable = False
        unscoped = False
        allowed = False
        async with self._store.lock:
            for name in names:
                # A tool's rules can read files (a shell command's git config).
                context = await asyncio.to_thread(
                    self._context_for, name, resolved[name]
                )
                fixed = _OUTCOME_BY_PERMISSION.get(context.permission)
                if fixed == "deny":
                    return PermissionOutcome(decision="deny", reason=context.reason)
                if fixed == "allow":
                    allowed = True
                    granted_kinds.update(
                        self._session_tool_grant(name, gated_as=builtin)
                    )
                    continue
                if not context.required_permissions:
                    # This tool has nothing to say about this call. Record that
                    # and keep going: a sibling that does scope the call answers
                    # for the builtin, and letting this one force the unscoped
                    # branch below would discard that scope.
                    unscoped = True
                    continue
                scopeable = True
                sensitive = self._sensitive_file_patterns(builtin)
                marked = [
                    rp.model_copy(
                        update={
                            "reads_only": reads_only
                            and rp.scope is PermissionScope.OUTSIDE_DIRECTORY,
                            # A credential store is a secret wherever a read
                            # grant reaches it, not only where one widens.
                            "secret": is_secret_file(rp.invocation_pattern, sensitive)
                            or (
                                rp.scope is PermissionScope.OUTSIDE_DIRECTORY
                                and _in_credential_store(rp.invocation_pattern)
                            ),
                        }
                    )
                    if rp.scope in _PATH_SCOPES
                    else self._marked_command(rp)
                    for rp in context.required_permissions
                ]
                uncovered.extend(
                    rp for rp in marked if not self._granted(name, rp, granted_kinds)
                )

            if unscoped and not scopeable and not allowed:
                # `allowed` keeps a tool that positively cleared this call out of
                # here. A tool that abstains is not a tool that asks, and letting
                # it through would offer a prompt granting more than the call a
                # sibling had already cleared.
                fallback = self._fallback_permission(builtin, arguments)
                if fallback is None:
                    # Nothing anywhere in the builtin to scope a grant to and no
                    # argument to fall back on, so the tool itself is the only
                    # thing that can be granted. Legacy says the same.
                    return PermissionOutcome(
                        decision="ask", authorized_path=authorized_path
                    )
                if any(not self._covered(name, fallback) for name in names):
                    uncovered.append(fallback)
                for name in names:
                    self._granted(name, fallback, granted_kinds)

        if uncovered:
            return PermissionOutcome(
                decision="ask",
                required_permissions=tuple(
                    rp.model_dump(mode="json", by_alias=True) for rp in uncovered
                ),
                authorized_path=authorized_path,
            )
        return _allowed(
            authorized_path,
            granted_kinds,
            self._exact_call_permission(builtin, arguments, authorized_path),
        )

    def _exact_call_permission(
        self, builtin: str, arguments: Mapping[str, Any], authorized_path: Path | None
    ) -> RequiredPermission | None:
        if builtin not in _FILE_WRITE_BUILTINS:
            return self._fallback_permission(builtin, arguments)
        if authorized_path is None:
            return None
        return _file_permission(str(authorized_path))

    def _file_read_outcome(
        self, outcome: PermissionOutcome, arguments: Mapping[str, Any]
    ) -> PermissionOutcome:
        """A file read, with what it returns whole that holds secrets. Held for
        that, it carries a scope for the one file, or approving it "always"
        would set the whole tool to always.
        """
        dump = self._file_read_secret_dump(arguments)
        if dump is None or outcome.required_permissions:
            return replace(outcome, secret_dump=dump)
        path = arguments.get("path")
        raw = path if isinstance(path, str) else ""
        resolved = self._tool_path("file_system.read_file", raw)
        # A path no tool resolves is still scoped to itself, as written.
        scope = _file_permission(raw if resolved is None else str(resolved))
        return replace(
            outcome,
            secret_dump=dump,
            required_permissions=(scope.model_dump(mode="json", by_alias=True),),
        )

    def _granted(
        self, name: str, rp: RequiredPermission, kinds: set[GrantScopeKind]
    ) -> bool:
        """Whether a session answer covers ``rp``, adding that answer's kind."""
        rule = self._store.covering_rule(name, rp)
        if rule is None:
            return False
        kinds.add(remembered_scope_kind(rule))
        return True

    def _session_tool_grant(self, name: str, *, gated_as: str) -> set[GrantScopeKind]:
        if self._store.get_tool_permission(name) is ToolPermission.ALWAYS:
            return {tool_grant_kind(gated_as)}
        return set()

    def _builtin_open_url_denial(self, route: str) -> PermissionOutcome | None:
        source = self._web_fetch_source
        if source is None or not self._provided_names.is_builtin_open_url_route(route):
            return None
        if source == "off":
            return PermissionOutcome(
                decision="deny",
                reason='Web fetch is disabled (`tools.web_fetch.source = "off"`).',
            )
        if source == "local":
            return PermissionOutcome(
                decision="deny",
                reason=(
                    "Local `web_fetch` is active; use `web_fetch` instead of"
                    " `connector_web_search.open_url`."
                ),
            )
        return None

    async def _decide_provided(  # noqa: PLR0911 - one return per provided-tool branch
        self, route: str, arguments: Mapping[str, Any]
    ) -> PermissionOutcome:
        if route == _WEB_FETCH_ROUTE:
            return await self._decide_web_fetch(arguments)
        if (open_url_denial := self._builtin_open_url_denial(route)) is not None:
            return open_url_denial
        if self._provided_names.is_origin_scoped_client(route):
            return await self._decide_client_origin_tool(route, arguments)
        outcome = self._resolve_provided_tool(route)
        name = self._provided_names.resolve(route)
        if (
            outcome.decision == "ask"
            and name == MOVE_TO_PROJECT_TOOL_NAME
            # A configured `ask` asks even for a trusted folder.
            and "permission" not in self._config.config.tools.get(name, {})
            and await asyncio.to_thread(
                move_skips_approval, arguments.get("project_id")
            )
        ):
            return PermissionOutcome(decision="allow", allow_source="rule")
        if name in _ASKED_ON_OTHERS_PULL_REQUESTS and outcome.decision != "deny":
            return await self._decide_pull_request_switch(name, arguments)
        if outcome.decision != "allow":
            return outcome
        return _allowed(
            outcome.authorized_path, self._session_tool_grant(name, gated_as=route)
        )

    def _web_fetch_config(self) -> WebFetchConfig:
        raw = dict(self._tools._config.tools.get(WEB_FETCH_TOOL_NAME) or {})
        permission_override = (
            self._tools._permission_getter(WEB_FETCH_TOOL_NAME)
            if self._tools._permission_getter
            else None
        )
        if permission_override is not None:
            raw["permission"] = permission_override.value
        if "allowlist_extra" in raw:
            extra = raw["allowlist_extra"]
            base = raw.get("allowlist", [])
            if not isinstance(extra, list):
                return WebFetchConfig(source="off", permission=ToolPermission.NEVER)
            if isinstance(base, list):
                raw["allowlist"] = list(dict.fromkeys([*base, *extra]))
        return parse_web_fetch_config(raw)

    async def _decide_web_fetch(
        self, arguments: Mapping[str, Any]
    ) -> PermissionOutcome:
        """Resolve ``vibe.web_fetch`` permissions purely syntactically (never DNS)."""
        tool_config = self._web_fetch_config()
        tool = self._web_fetch_tool(tool_config)
        if tool_config.permission is ToolPermission.NEVER:
            return PermissionOutcome(
                decision="deny", reason="Tool 'web_fetch' is disabled."
            )
        try:
            args = WebFetchArgs.model_validate(arguments)
        except ValidationError:
            return PermissionOutcome(decision="ask")

        context = tool.resolve_permission(args)
        if context is None:
            # Malformed URL: ask unscoped so execution reports the error; grant()
            # refuses to persist a global tool permission when unscoped.
            return PermissionOutcome(decision="ask")

        fixed = _OUTCOME_BY_PERMISSION.get(context.permission)
        if fixed is not None:
            if fixed == "deny":
                return PermissionOutcome(decision="deny", reason=context.reason)
            return _allowed(
                None,
                self._session_tool_grant(
                    WEB_FETCH_TOOL_NAME, gated_as=_WEB_FETCH_ROUTE
                ),
            )
        return await self._check_web_fetch_store(context)

    def _web_fetch_tool(self, config: WebFetchConfig) -> BaseTool:
        return WebFetch.from_config(lambda: config)

    async def _check_web_fetch_store(
        self, context: PermissionContext
    ) -> PermissionOutcome:
        if not context.required_permissions:
            return PermissionOutcome(decision="ask", reason=context.reason)
        granted_kinds: set[GrantScopeKind] = set()
        async with self._store.lock:
            uncovered = [
                rp
                for rp in context.required_permissions
                if not self._granted(WEB_FETCH_TOOL_NAME, rp, granted_kinds)
            ]
        if uncovered:
            return PermissionOutcome(
                decision="ask",
                required_permissions=tuple(
                    rp.model_dump(mode="json", by_alias=True) for rp in uncovered
                ),
                reason=context.reason,
            )
        return _allowed(None, granted_kinds)

    async def _decide_client_origin_tool(
        self, route: str, arguments: Mapping[str, Any]
    ) -> PermissionOutcome:
        """Resolve an origin-scoped client tool via client preflight context.

        Tool- or group-level ``never``/``always`` configuration settles before
        contacting the client. Otherwise the client provides factual
        ``(origin, target)`` metadata; missing or non-HTTP(S) origins fail
        closed to an unscoped one-time prompt that can never grant globally.
        """
        tool_name = self._provided_names.resolve(route)
        grant_key = self._provided_names.permission_group(route)
        legacy_group = (
            _LEGACY_BROWSER_PERMISSION_GROUP.get(route)
            if grant_key == "browser"
            else ("browser" if route in _LEGACY_BROWSER_PERMISSION_GROUP else None)
        )
        tool_cfg = self._tools.get_tool_config(
            tool_name, default_permission=ToolPermission.ASK
        )
        group_cfg = (
            self._tools.get_tool_config(
                grant_key, default_permission=ToolPermission.ASK
            )
            if grant_key != tool_name
            else tool_cfg
        )
        legacy_group_cfg = (
            self._tools.get_tool_config(
                legacy_group, default_permission=ToolPermission.ASK
            )
            if legacy_group is not None and legacy_group not in {tool_name, grant_key}
            else None
        )
        if (
            tool_cfg.permission is ToolPermission.NEVER
            or group_cfg.permission is ToolPermission.NEVER
            or (
                legacy_group_cfg is not None
                and legacy_group_cfg.permission is ToolPermission.NEVER
            )
        ):
            return PermissionOutcome(
                decision="deny", reason=f"Tool '{tool_name}' is permanently disabled"
            )
        if (
            tool_cfg.permission is ToolPermission.ALWAYS
            or group_cfg.permission is ToolPermission.ALWAYS
            or (
                legacy_group_cfg is not None
                and legacy_group_cfg.permission is ToolPermission.ALWAYS
            )
        ):
            legacy_grant = (
                self._session_tool_grant(legacy_group, gated_as=route)
                if legacy_group is not None
                else set()
            )
            return _allowed(
                None,
                self._session_tool_grant(tool_name, gated_as=route)
                | self._session_tool_grant(grant_key, gated_as=route)
                | legacy_grant,
            )
        ctx = await self._preflight_client_permission(route, arguments)
        origin = _normalize_client_origin(ctx.origin)
        target = _sanitize_client_target(ctx.target)
        reason = _client_approval_reason(target, origin)
        if origin is None:
            self._remember_approval_reason(route, arguments, None, reason)
            return PermissionOutcome(decision="ask", reason=reason)
        allowlist = {
            *tool_cfg.allowlist,
            *(group_cfg.allowlist if grant_key != tool_name else ()),
            *(legacy_group_cfg.allowlist if legacy_group_cfg is not None else ()),
        }
        if any(
            _normalize_client_origin(entry) == origin for entry in allowlist
        ) or self._is_user_prompt_browser_read_allowed(route, arguments, origin):
            return PermissionOutcome(decision="allow", allow_source="rule")
        rp = RequiredPermission(
            scope=PermissionScope.URL_PATTERN,
            invocation_pattern=origin,
            session_pattern=origin,
            label=_client_origin_scope_label(grant_key, origin),
            literal=True,
        )
        granted_kinds: set[GrantScopeKind] = set()
        async with self._store.lock:
            covered = (
                self._granted(grant_key, rp, granted_kinds)
                or (
                    grant_key != tool_name
                    and self._granted(tool_name, rp, granted_kinds)
                )
                or (
                    legacy_group is not None
                    and legacy_group not in {tool_name, grant_key}
                    and self._granted(legacy_group, rp, granted_kinds)
                )
            )
        if covered:
            return _allowed(None, granted_kinds)
        self._remember_approval_reason(route, arguments, origin, reason)
        return PermissionOutcome(
            decision="ask",
            required_permissions=(rp.model_dump(mode="json", by_alias=True),),
            reason=reason,
        )

    def _is_user_prompt_browser_read_allowed(
        self, route: str, arguments: Mapping[str, Any], origin: str
    ) -> bool:
        """Auto-allow passive browser reads on domains the user pasted in their
        prompt, and exact-URL ``browser.navigate`` to URLs they pasted.

        Interactive mutations (``click``, ``type``, ``press_key``) still prompt
        once per domain so prompt injection on a pasted page cannot act.
        """
        root_id = self._active_root_session_id()
        origins = self._user_prompt_origins.get(root_id)
        if not origins:
            return False
        if route in _USER_PROMPT_BROWSER_READ_ROUTES:
            return origin in origins
        if route == "browser.navigate":
            action = arguments.get("action")
            if action == "goto":
                exact_urls = self._user_prompt_exact_urls.get(root_id)
                normalized = _normalize_exact_http_url(arguments.get("url"))
                return (
                    exact_urls is not None
                    and normalized is not None
                    and normalized[1] == origin
                    and normalized[0] in exact_urls
                )
            if action in {"reload", "back", "forward"}:
                return origin in origins
        return False

    async def _preflight_client_permission(
        self, route: str, arguments: Mapping[str, Any]
    ) -> ClientToolPermissionContext:
        if self._client_permission_resolver is None:
            return ClientToolPermissionContext()
        cache = _SCOPED_CLIENT_PREFLIGHT_CACHE.get()
        cache_key = (
            exact_call_key(route, dict(arguments)) if cache is not None else None
        )
        if cache is not None and cache_key is not None and cache_key in cache:
            return cache[cache_key]
        caller = self._active_caller()
        try:
            ctx = await self._client_permission_resolver(
                route, cast(Mapping[str, JsonValue], arguments), caller
            )
        except Exception:
            logger.warning(
                "Client permission resolver for %s raised; failing closed",
                route,
                exc_info=True,
            )
            ctx = ClientToolPermissionContext()
        if cache is not None and cache_key is not None:
            cache[cache_key] = ctx
        return ctx

    async def _decide_pull_request_switch(
        self, name: str, arguments: Mapping[str, Any]
    ) -> PermissionOutcome:
        # Asking in the conversation approves auto-fix or auto-merge on the
        # user's own pull request, as the Desktop switches do. On one someone
        # else opened, the session would push to their branch, merge it once
        # approved, or cancel their auto-merge: that is asked on every call,
        # whatever was configured or answered before.
        configured = self._config.config.tools.get(name, {}).get("permission")
        if configured == ToolPermission.ASK.value:
            return PermissionOutcome(decision="ask")
        if name == SET_PR_AUTO_FIX_TOOL_NAME and (
            arguments.get("enabled", True) is False
            or arguments.get("pull_request") is None
        ):
            # Auto-fix off only changes this session. Without a pull request,
            # the call picks the session's and turns auto-fix on only if the
            # user opened it.
            return PermissionOutcome(decision="allow", allow_source="rule")
        cwd = self._tool_path("file_system.read_file", None)
        if await asyncio.to_thread(
            authored_by_gh_account, arguments.get("pull_request"), cwd
        ):
            return PermissionOutcome(decision="allow", allow_source="rule")
        return PermissionOutcome(decision="ask")

    def _secret_dump(
        self, builtin: str, command: str, arguments: Mapping[str, Any]
    ) -> str | None:
        cwd = self._shell_cwd(builtin, arguments)
        patterns = self._sensitive_file_patterns(builtin)
        if self._uses_powershell:
            return powershell_secret_dump(command, cwd=cwd, sensitive_patterns=patterns)
        return shell_secret_dump(
            command,
            cwd=cwd,
            sensitive_patterns=patterns,
            tool_results=self._saved_outputs(),
        )

    def _saved_outputs(self) -> Path | None:
        """Where this session's tool outputs are saved: its parent resolved,
        as the guards compare paths, but not the folder itself, so a folder
        replaced by a link fails their link check.
        """
        directory = self._tools.saved_outputs_dir
        return (
            None if directory is None else directory.parent.resolve() / directory.name
        )

    def _shell_cwd(self, builtin: str, arguments: Mapping[str, Any]) -> Path | None:
        """Where a shell call runs: its tool's directory, moved by a start's
        ``cwd``; ``None`` when no tool says.
        """
        start_cwd = arguments.get("cwd")
        return self._tool_path(
            builtin, start_cwd if isinstance(start_cwd, str) else None
        )

    @property
    def _uses_powershell(self) -> bool:
        return self._command_environment == "powershell"

    def _process_write_secret_dump(self, arguments: Mapping[str, Any]) -> str | None:
        """What text typed into a live shell prints whole; where that shell
        stands is unknown.
        """
        text = arguments.get("text")
        if not isinstance(text, str):
            return None
        read = powershell_secret_dump if self._uses_powershell else shell_secret_dump
        return read(
            text,
            cwd=None,
            sensitive_patterns=self._sensitive_file_patterns("process.write"),
        )

    def _file_read_secret_dump(self, arguments: Mapping[str, Any]) -> str | None:
        path = arguments.get("path")
        if not isinstance(path, str):
            return None
        return file_read_secret_dump(
            path,
            limit=arguments.get("limit", "default"),
            resolved=self._tool_path("file_system.read_file", path),
            sensitive_patterns=self._sensitive_file_patterns("file_system.read_file"),
            tool_results=self._saved_outputs(),
        )

    def _tool_path(self, builtin: str, raw: str | None) -> Path | None:
        """``raw`` resolved against the directory of the tool behind
        ``builtin``; ``None`` when no tool says.
        """
        for name in self.vibe_tool_names(builtin):
            try:
                return resolve_tool_path(raw, self._tools.get(name).cwd)
            except (NoSuchToolError, ValueError, OSError):
                continue
        return None

    def _read_allowlisted(self, arguments: Mapping[str, Any]) -> bool:
        command = arguments.get("command")
        return isinstance(command, str) and shell_line_read_allowlisted(
            command, environment=self._command_environment
        )

    def _marked_command(self, rp: RequiredPermission) -> RequiredPermission:
        """A ``gh`` call scoped by what it does to GitHub: a read is marked so its
        grant covers the same command's later reads, never its writes; any other
        ``gh`` call is granted only as written, since a prefix such as
        ``gh api -X *`` would cover every method on every endpoint.
        """
        if (
            rp.scope is not PermissionScope.COMMAND_PATTERN
            or rp.literal
            or self._command_environment == "powershell"
        ):
            return rp
        if not runs_gh(rp.invocation_pattern):
            return rp
        tokens: list[str] = []
        if plain_shell_words(rp.invocation_pattern):
            with suppress(ValueError):
                tokens = shlex.split(rp.invocation_pattern)
        if not tokens or not gh_reads(tokens[1:]):
            exact = rp.invocation_pattern
            return rp.model_copy(
                update={"session_pattern": exact, "label": exact, "literal": True}
            )
        words = 2 if tokens[1] == "api" else 3
        pattern = glob.escape(shlex.join(tokens[:words])) + " *"
        return rp.model_copy(
            update={"reads_only": True, "session_pattern": pattern, "label": pattern}
        )

    def _sensitive_file_patterns(self, builtin: str) -> tuple[str, ...]:
        """The file globs the user marks sensitive for the tools behind
        ``builtin``: a shell's ``sensitive_file_patterns`` (its
        ``sensitive_patterns`` are command prefixes), a file tool's
        ``sensitive_patterns``.
        """
        patterns: list[str] = []
        for name in self.vibe_tool_names(builtin):
            config = self._tools.get_tool_config(name)
            if isinstance(config, BashToolConfig):
                patterns.extend(config.sensitive_file_patterns)
            else:
                patterns.extend(config.sensitive_patterns)
        return tuple(dict.fromkeys(patterns))

    def _shell_writes(self, arguments: Mapping[str, Any]) -> ShellWrites:
        """Where the command's redirects write, read by the shell that runs it."""
        command = arguments.get("command")
        if not isinstance(command, str):
            return ShellWrites()
        env = arguments.get("env")
        return shell_writes(
            command,
            environment=self._command_environment,
            path_space=self._path_space,
            process_env=env if isinstance(env, Mapping) else None,
        )

    def _resolve_provided_tool(self, route: str) -> PermissionOutcome:
        """A provided tool has no call-scoped rules, so its permission is the verdict.

        Client tools default to running on the client's own authority unless they
        declare ``default_permission="ask"``, in which case they go through Vibe's
        ordinary per-tool permission resolution and grants.
        """
        if (
            self._provided_names.runs_unasked_on_client(route)
            or route in _PINNED_ALLOWED
        ):
            return PermissionOutcome(decision="allow")
        return self.resolve_provided_tool_name(self._provided_names.resolve(route))

    def resolve_provided_tool_name(self, name: str) -> PermissionOutcome:
        """The verdict on a provided tool named as Vibe configures it.

        For a tool that has no route to resolve, such as an MCP tool only its
        MCP App may call: its name follows the scheme its routed siblings use.
        """
        if name == WEB_SEARCH_TOOL_NAME:
            live_config = (
                self._permission_config.config
                if self._permission_config is not None
                else self._config.config
            )
            permission = effective_web_search_permission(
                live_config, session_permission=self._store.get_tool_permission(name)
            )
        else:
            permission = self._tools.get_tool_config(
                name,
                default_permission=(
                    ToolPermission.ALWAYS
                    if name in _ALLOWED_BY_DEFAULT
                    else ToolPermission.ASK
                ),
            ).permission
        match permission:
            case ToolPermission.ALWAYS:
                return PermissionOutcome(decision="allow")
            case ToolPermission.NEVER:
                return PermissionOutcome(
                    decision="deny", reason=f"Tool '{name}' is permanently disabled"
                )
            case _:
                return PermissionOutcome(decision="ask")

    def _resolve_start_with_hidden_environment(
        self, builtin: str, arguments: Mapping[str, Any]
    ) -> PermissionOutcome | None:
        """A start that also picks its env or working directory, or ``None``.

        Those parts reach the tool unseen by any command rule, so no
        command-pattern grant or allowlist entry can honestly speak for them:
        ask unscoped instead of running the call off the command alone. A
        working directory that is the shell's own adds nothing the tool does
        not already run in, so only a start run from somewhere else counts as
        hidden. A configured deny of the command still denies, as does a working
        directory outside the workdir under ``outside_workdir = "deny"``, and the
        ask carrying no permissions means ``grant`` records nothing -- the answer
        releases exactly this call.
        """
        if builtin != "process.start":
            return None
        if not arguments.get("env"):
            cwd = arguments.get("cwd")
            if not isinstance(cwd, str):
                return PermissionOutcome(decision="ask") if cwd else None
            for name in self.vibe_tool_names(builtin):
                try:
                    tool = self._tools.get(name)
                    tool_cwd = Path(tool.cwd).resolve()
                except (NoSuchToolError, ValueError, OSError):
                    continue
                try:
                    cwd_path = Path(cwd).expanduser()
                    if not cwd_path.is_absolute():
                        cwd_path = tool_cwd / cwd_path
                    if cwd_path.resolve() == tool_cwd:
                        return None
                except (ValueError, OSError):
                    continue
        for name in self.vibe_tool_names(builtin):
            context = self._context_for(
                name, self._tool_and_args(name, builtin, arguments)
            )
            if _OUTCOME_BY_PERMISSION.get(context.permission) == "deny":
                return PermissionOutcome(decision="deny", reason=context.reason)
            if refusal := self._start_cwd_refusal(name, arguments.get("cwd")):
                return PermissionOutcome(decision="deny", reason=refusal.reason)
        return PermissionOutcome(decision="ask")

    def move_to(self, cwd: Path, workspace_roots: Sequence[Path]) -> None:
        self._tools.move_to(cwd, workspace_roots)

    def follow_widened_roots(self, roots: Callable[[], Sequence[Path]]) -> None:
        self._tools.follow_widened_roots(roots)

    def read_saved_outputs(self, directory: Path) -> None:
        self._tools.read_saved_outputs(directory)

    def _start_cwd_refusal(self, name: str, cwd: object) -> PermissionContext | None:
        """Refuse a start run from outside the working directory, if the policy does.

        The tool reads the command's paths from its own directory, so a working
        directory elsewhere is an outside access no command rule sees.
        """
        tool_config = self._tools.get_tool_config(name)
        if not isinstance(cwd, str) or (
            self._outside_workdir_policy(tool_config) is not OutsideWorkdirPolicy.DENY
        ):
            return None
        try:
            tool = self._tools.get(name)
            target = str(resolve_tool_path(cwd, tool.cwd))
        except (NoSuchToolError, ValueError, OSError):
            return None
        if (
            is_path_within_workdir(target, workspace=tool.workspace)
            or is_scratchpad_path(target, scratchpad_dir=tool.scratchpad_dir)
            or not ungranted_paths({target: cwd}, tool_config.allowlist, tool.workspace)
        ):
            return None
        return _outside_workdir_refusal([cwd])

    def _fallback_permission(
        self, builtin: str, arguments: Mapping[str, Any]
    ) -> RequiredPermission | None:
        """A scope for a call no tool could read, so the grant is not tool-wide."""
        build = _FALLBACK_SCOPES.get(cast(RustRuntimeBuiltinToolName, builtin))
        if build is None:
            return None
        command = build(arguments)
        if command is None:
            return None
        return RequiredPermission(
            scope=PermissionScope.COMMAND_PATTERN,
            invocation_pattern=command,
            session_pattern=command,
            label=command,
            literal=True,
        )

    def _covered(self, name: str, fallback: RequiredPermission) -> bool:
        """Whether this call was already granted, for the session or for good.

        The tools match their own allowlists only against a parsed command, and
        a call reaches the fallback precisely because parsing produced nothing.
        So the resolver has to read back the entry it persisted itself, or
        "always" would prompt again in every later session.
        """
        if self._store.covers(name, fallback):
            return True
        # A process id is not a command; only wildcard-match command patterns
        # against the shell allowlist. Process ids must match exactly via the
        # session store above.
        if _PROCESS_ID.fullmatch(fallback.invocation_pattern):
            return False
        return any(
            wildcard_match(fallback.invocation_pattern, pattern)
            for pattern in self._tools.get_tool_config(name).allowlist
        )

    def _tool_and_args(
        self, name: str, builtin: str, arguments: Mapping[str, Any]
    ) -> tuple[BaseTool, BaseModel] | None:
        """The Vibe tool for this builtin, and the call in its own argument shape."""
        translate = _ARGUMENT_TRANSLATORS.get(cast(RustRuntimeBuiltinToolName, builtin))
        if translate is None:
            return None
        try:
            tool = self._tools.get(name)
            return tool, type(tool).validate_arguments(translate(arguments))
        except (NoSuchToolError, ValueError):
            # Arguments the tool would itself reject. Its own validation will
            # fail the call; deciding permission off a guess would be worse.
            return None

    @staticmethod
    def _resolve_path_for(
        resolved: Mapping[str, tuple[BaseTool, BaseModel] | None],
        *,
        path_space: PathSpace,
    ) -> Path | None:
        """Resolve this call's path, so the file tool acts on the same one.

        The outcome carries it to the harness, so both agree on the path —
        including an approved path outside the workspace roots.
        """
        for pair in resolved.values():
            if pair is None:
                continue
            tool, args = pair
            raw = getattr(args, "file_path", None)
            if raw is None:
                continue
            try:
                if path_space == "sandbox":
                    return sandbox_path(str(raw), cwd=tool.cwd)
                path = Path(str(raw)).expanduser()
                if not path.is_absolute():
                    path = tool.cwd / path
                return path.resolve()
            except (ValueError, OSError):
                return None
        return None

    def _context_for(
        self, name: str, pair: tuple[BaseTool, BaseModel] | None
    ) -> PermissionContext:
        """One Vibe tool's verdict on this call, falling back to its config."""
        tool_config = self._tools.get_tool_config(name)
        configured = PermissionContext(permission=tool_config.permission)
        if pair is None:
            return configured
        tool, args = pair
        try:
            resolved = tool.resolve_permission(args) or configured
        except Exception:
            # The path rules raise on a path the OS cannot even stat (an embedded
            # NUL, an over-long name), and the Harness answers a resolver that
            # raised with a prompt -- which under a `never` is the refusal offered
            # back to the user as an approvable question. Decide it here instead.
            # Anything else keeps the Harness's fallback: for an `always` tool a
            # prompt is the safe answer, and `configured` would auto-allow the very
            # call whose rules failed to run.
            if configured.permission is not ToolPermission.NEVER:
                raise
            return configured
        if (
            configured.permission is ToolPermission.NEVER
            and resolved.permission is not ToolPermission.ALWAYS
        ):
            # A `never` tool reaches the resolver at all only because an allowlist
            # might excuse this call (``ALLOWLIST_EXEMPTED_BUILTINS``), and a match
            # is the one thing that can. Letting a sensitive-path or outside-workdir
            # `ask` through would turn a configured refusal into a prompt nobody
            # authorised -- legacy prompts there, this is deliberately stricter.
            return configured
        return _apply_outside_workdir_policy(
            resolved, self._outside_workdir_policy(tool_config)
        )

    def _outside_workdir_policy(
        self, tool_config: BaseToolConfig
    ) -> OutsideWorkdirPolicy:
        return tool_config.outside_workdir or self._config.config.outside_workdir

    async def grant(
        self,
        builtin: str,
        required_permissions: Sequence[RequiredPermission],
        *,
        permanent: bool,
    ) -> GrantRecord:
        """Record what the user approved, scoped the way legacy scopes it."""
        record = GrantRecord()
        if builtin not in RUST_BUILTIN_TOOL_SOURCES:
            name = self._provided_names.resolve(builtin)
            if name in _NEVER_REMEMBERED:
                return record
            origin_scoped = self._provided_names.is_origin_scoped_client(builtin)
            if (
                origin_scoped
                or builtin in _CALL_SCOPED_PROVIDED_TOOLS
                or name == MOVE_TO_PROJECT_TOOL_NAME
            ) and not required_permissions:
                # Approving an unscoped call (e.g. malformed web_fetch URL,
                # blank/unverified client origin, or untrusted folder move)
                # must never grant the whole tool globally.
                return record
            grant_key = (
                self._provided_names.permission_group(builtin)
                if origin_scoped
                else name
            )
            return await self._record_grant(
                grant_key, required_permissions, permanent=permanent
            )
        if not required_permissions and (
            builtin in _FALLBACK_SCOPES or builtin in PROCESS_UNGATED_BUILTINS
        ):
            # A builtin that can always scope a call it can read has no honest
            # tool-wide grant. What still arrives here with nothing attached is a
            # call no resolver could read at all -- arguments the tool will itself
            # reject, or a resolver that raised and left the Runtime asking on its
            # own ``ALWAYS_ASK``, which carries no permissions either. Recording
            # ``ToolPermission.ALWAYS`` off one of those would buy "allow every
            # command" from a call that ran none, and persist it to the user's
            # config if they answered "always". Remember nothing instead: the
            # answer releases the call it was asked about, and only that one.
            return record
        # A process id dies with the session; a saved unscoped edit is accept-edits.
        session_only = (
            builtin in _PROCESS_SESSION_GRANT_BUILTINS
            or grants_every_workspace_edit(builtin, required_permissions)
        )
        for name in self.vibe_tool_names(builtin):
            record = record.merged(
                await self._record_grant(
                    name, required_permissions, permanent=permanent and not session_only
                )
            )
        return record

    async def _record_grant(
        self,
        name: str,
        required_permissions: Sequence[RequiredPermission],
        *,
        permanent: bool,
    ) -> GrantRecord:
        """An "always" grant lives in the config alone, so an edit there is the
        whole truth; the store keeps only what the config could not take.
        """
        if not permanent:
            return self._remember(name, required_permissions)
        try:
            saved, left = await self._persist(name, required_permissions)
        except (ConfigMergeError, InvalidConfigError, UnusedConfigKeysError) as exc:
            # The config no longer loads: keep the grant for the session only.
            logger.warning("Failed to persist the grant for %s: %s", name, exc)
            return self._remember(name, required_permissions)
        if left is None:
            return saved
        return saved.merged(self._remember(name, left))

    def _remember(
        self, name: str, required_permissions: Sequence[RequiredPermission]
    ) -> GrantRecord:
        if not required_permissions:
            self._store.set_tool_permission(name, ToolPermission.ALWAYS)
            return GrantRecord(tool_permissions=(name,))
        rules = tuple(
            ApprovedRule(
                tool_name=name,
                scope=rp.scope,
                session_pattern=rp.session_pattern,
                literal=rp.literal,
                reads_only=rp.reads_only
                and rp.scope is PermissionScope.COMMAND_PATTERN,
            )
            for rp in required_permissions
        )
        for rule in rules:
            self._store.add_rule(rule)
        return GrantRecord(rules=rules)

    def on_config_read(self, listener: Callable[[VibeConfigSchema, int], None]) -> None:
        """Call ``listener`` with the config files each time a call reads them."""
        if self._permission_config is not None:
            self._permission_config.on_read(listener)

    def default_tool_config(self, name: str) -> BaseToolConfig:
        """The tool's own defaults, read from its class alone.

        The user's section is not read: a stale or broken one, say under an MCP
        tool that is gone, must not stop the remembered approvals from listing.
        """
        tool_class = self._tools.registered_tools.get(name)
        if tool_class is None:
            return BaseToolConfig()
        return tool_class._get_tool_config_class()()

    def _allowlist_scopes(self, name: str) -> frozenset[PermissionScope]:
        tool_class = self._tools.available_tools.get(name)
        if tool_class is None:
            # A provided tool has no class here to ask, and its allowlist is read
            # by whichever catalogue published it. Persist as before.
            return frozenset(PermissionScope)
        return tool_class.allowlist_scopes

    async def _persist(
        self, name: str, required_permissions: Sequence[RequiredPermission]
    ) -> tuple[GrantRecord, Sequence[RequiredPermission] | None]:
        """Write an "always" grant to the config layer that outlives the session.

        Also returns what the config does not cover, to remember for the session
        only; ``None`` when it covers everything. The record holds only what the
        write added: a rule the file already had is not this answer's.
        """
        layer = self._config.writable_layer_name
        if not required_permissions:
            path = f"/tools/{name}/permission"
            mutation = await self._config.mutate_field(
                path, lambda _: ToolPermission.ALWAYS.value
            )
            if mutation.failures:
                logger.warning("Failed to persist %s: %s", path, mutation.failures[0])
                return GrantRecord(), ()
            previous = mutation.previous
            if previous == ToolPermission.ALWAYS.value:
                return GrantRecord(), None
            return GrantRecord(
                saved=(SavedGrant(name, None),),
                layer=layer,
                replaced_permissions=(
                    ((name, previous),) if isinstance(previous, str) else ()
                ),
            ), None
        scopes = self._allowlist_scopes(name)
        patterns: list[str] = []
        dropped: list[RequiredPermission] = []
        for rp in required_permissions:
            # A blank entry in a shell's prefix-matched allowlist is junk that
            # matches the empty command and anything the tool later hands it with
            # a leading space.
            if rp.session_pattern.strip() and rp.scope in scopes:
                patterns.append(rp.session_pattern)
            else:
                dropped.append(rp)
        if dropped:
            # Warned per scope rather than only when nothing survives: a grant
            # half-written is still a grant the next session re-prompts for, and
            # silence there reads as "persisted".
            logger.warning(
                "Permanent grant for %s keeps scopes %s to this session: the tool's "
                "allowlist holds only %s",
                name,
                sorted({rp.scope.value for rp in dropped}),
                sorted(scope.value for scope in scopes),
            )
        if not patterns:
            return GrantRecord(), dropped
        stored = stored_tool_allowlist_patterns(name, patterns)
        # Additions, not ``allowlist``: a stored ``allowlist`` replaces the
        # tool's defaults, so writing them back would freeze today's list.
        path = f"/tools/{name}/allowlist_extra"
        mutation = await self._config.mutate_field(
            path,
            lambda persisted: (
                persisted
                if set(stored) <= set(persisted)
                else sorted({*persisted, *stored})
            ),
            default=[],
        )
        if mutation.failures:
            logger.warning("Failed to persist %s: %s", path, mutation.failures[0])
            return GrantRecord(), required_permissions
        previous = set(mutation.previous or ())
        added = tuple(
            SavedGrant(name, pattern) for pattern in stored if pattern not in previous
        )
        return (
            GrantRecord(saved=added, layer=layer if added else None),
            dropped or None,
        )


normalize_client_origin = _normalize_client_origin

__all__ = [
    "ALLOWLIST_EXEMPTED_BUILTINS",
    "PROCESS_UNGATED_BUILTINS",
    "RUST_BUILTIN_TOOL_SOURCES",
    "CommandEnvironment",
    "GrantRecord",
    "PermissionConfig",
    "ProvidedToolNames",
    "SavedGrant",
    "ShellWrites",
    "UnifiedPermissionResolver",
    "normalize_client_origin",
    "shell_line_read_allowlisted",
    "shell_writes",
]
