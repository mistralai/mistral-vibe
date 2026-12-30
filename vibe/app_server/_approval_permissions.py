from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from pathlib import Path, PurePath
import unicodedata

from vibe.app_server._effect_models import ShellEffectInput, ToolEffectKind
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalDecision,
    ApprovalDecisionType,
    ApprovalGate,
    EffectDetail,
    GrantScope,
    GrantScopeKind,
)
from vibe.core.tools.builtins._shell_command_policy import runs_gh
from vibe.core.tools.builtins.bash import default_read_only_commands
from vibe.core.tools.models import ApprovedRule
from vibe.core.tools.secret_files import CREDENTIAL_STORES, FOLDS_CASE
from vibe.permissions import (
    PathGrantScope,
    PermissionScope,
    RequiredPermission,
    parse_path_grant_pattern,
    path_grant_pattern,
    path_grant_reads_only,
    path_pattern_matches,
    scope_required_permissions,
)

# Home directories that hold app data, cookies and keychains next to what a
# call may want to read: a grant never reaches into one.
_UNWIDENED_HOME_DIRS = ("AppData", "Library")

# ``/`` and a top-level directory such as ``/opt`` hold too much.
_SHALLOWEST_GRANT_PARTS = 3
# Top-level directories that hold system configuration, other users' homes, or
# whole disks: nothing under them is widened, except inside the user's own home.
_UNWIDENED_ROOTS = frozenset({
    "dev",
    "etc",
    "home",
    "Library",
    "media",
    "mnt",
    "private",
    "proc",
    "Program Files",
    "Program Files (x86)",
    "ProgramData",
    "root",
    "run",
    "sys",
    "System",
    "tmp",
    "Users",
    "var",
    "Volumes",
    "Windows",
})
_READ_TOOLS = frozenset({"file_system.read_file"})
_SHELL_TOOLS = frozenset({"file_system.bash", "process.start"})

_EDIT_TOOLS = frozenset({"file_system.edit", "file_system.write_file"})
_WEB_FETCH_TOOLS = frozenset({"web_fetch", "vibe.web_fetch"})
# Builtins whose answer with nothing attached the Host records nothing for.
UNRECORDED_WHEN_UNSCOPED = frozenset({
    "file_system.bash",
    "process.start",
    "process.write",
})
# Projected semantic effects put per-call arguments into ``display.summary``
# (e.g. ``"Searching the web: 'query'"``). Tool-wide grants use the tool's
# stable noun instead so ``every <subject> call`` reads naturally and accurately.
_TOOL_GRANT_SUBJECTS_BY_KIND: Mapping[ToolEffectKind, str] = {
    ToolEffectKind.WEB_SEARCH: "web search",
    ToolEffectKind.WEB_FETCH: "web fetch",
    ToolEffectKind.FILE_READ: "file read",
    ToolEffectKind.FILE_SEARCH: "file search",
    ToolEffectKind.SKILL: "skill",
    ToolEffectKind.TODO: "todo",
    ToolEffectKind.SCRATCHPAD: "scratchpad",
}
_TOOL_GRANT_SUBJECTS_BY_NAME: Mapping[str, str] = {
    "vibe.web_search": "web search",
    "web_search": "web search",
    "bash": "bash",
}


def available_path_scopes(
    required_permissions: Sequence[RequiredPermission],
) -> list[PathGrantScope]:
    outside_permissions = [
        permission
        for permission in required_permissions
        if permission.scope is PermissionScope.OUTSIDE_DIRECTORY
    ]
    if not outside_permissions:
        return []
    if all(
        permission.path_scope_root is not None
        and path_pattern_matches(
            permission.path_scope_root,
            path_grant_pattern(permission.invocation_pattern, PathGrantScope.EXACT),
        )
        for permission in outside_permissions
    ):
        return [PathGrantScope.DIRECTORY_RECURSIVE]
    return [PathGrantScope.EXACT]


def with_grant_scope(
    detail: ApprovalCallbackDetail,
    *,
    home: Path,
    fold_case: bool = FOLDS_CASE,
    call_scoped_tools: Collection[str] = (),
) -> ApprovalCallbackDetail:
    """Settle what remembering this approval covers, and say it.

    A smart approve prompt for a read widens a path outside the workdir to the
    directory holding it for this session, so the next read there is not asked
    about again. A read is a read-file call, or a shell call whose commands need
    no approval of their own. Writes, "always" answers, and prompts without the
    classifier behind them keep the exact path. A smart prompt that reaches a
    credential store, or any prompt naming a secret-bearing file, is answered
    for this call only; a command that may read secret files it never names, or
    an edit with nothing to scope it to, is never kept for good.
    """
    widens = _widens(detail)
    required = detail.required_permissions
    choices = detail.choices
    if widens:
        required = [_widened(permission, home, fold_case) for permission in required]
    smart = detail.gate in {ApprovalGate.CLASSIFY, ApprovalGate.GUARD}
    has_secret = any(
        permission.secret and permission.scope is not PermissionScope.COMMAND_PATTERN
        for permission in required
    )
    touches_creds = smart and any(
        _touches_credentials(permission, home, fold_case) for permission in required
    )
    unscoped_call_scoped = (
        detail.effect.tool_name in _WEB_FETCH_TOOLS
        or detail.effect.tool_name in call_scoped_tools
    ) and not required
    if (
        detail.gate is ApprovalGate.UNKNOWN
        or detail.outside_default_scope is True
        or unscoped_call_scoped
        or has_secret
        or touches_creds
    ):
        choices = [choice for choice in choices if not _remembers(choice)]
    elif any(permission.secret for permission in required):
        # A literal command grant replays only itself; "always" would keep it.
        choices = [
            choice
            for choice in choices
            if choice is not ApprovalDecisionType.APPROVE_PERMANENTLY
        ]
    unscoped_shell = detail.effect.tool_name in _SHELL_TOOLS and not required
    # Saved, an unscoped edit grant would be accept-edits in every project.
    never_saved = grants_every_workspace_edit(detail.effect.tool_name, required) or any(
        _unpersistable_command(permission) for permission in required
    )
    if never_saved or (
        smart
        and (
            _exact_call_only(detail)
            or unscoped_shell
            or any(_exact_only(permission) for permission in required)
        )
    ):
        # An allowlist entry is a prefix: it cannot hold "this exact command".
        choices = [
            choice
            for choice in choices
            if choice is not ApprovalDecisionType.APPROVE_PERMANENTLY
        ]
    path_scope_choices = (
        []
        if widens or detail.outside_default_scope is True
        else available_path_scopes(required)
    )
    scoped = detail.model_copy(
        update={
            "required_permissions": required,
            "choices": choices,
            "path_scope_choices": path_scope_choices,
        }
    )
    grant_scopes = {
        choice: _answer_scopes(scoped, ApprovalDecision(type=choice), home=home)
        for choice in choices
        if _remembers(choice)
    }
    if scoped == detail and grant_scopes == detail.grant_scopes:
        return detail
    return scoped.model_copy(update={"grant_scopes": grant_scopes})


def approval_grant_permissions(
    detail: ApprovalCallbackDetail, decision: ApprovalDecision
) -> list[RequiredPermission]:
    """Validate the client's choice and derive the grant on the server.

    Only a session answer to a smart prompt widens; an "always" answer is
    written to the user's config and keeps the exact path.
    """
    offered = detail.path_scope_choices
    selected = decision.path_scope
    if not offered:
        if selected is not None:
            raise ValueError("A path scope was selected for an approval without paths")
        if _widens(detail):
            granted = _read_grants(
                detail.required_permissions,
                session=decision.type is ApprovalDecisionType.APPROVE_FOR_SESSION,
            )
        else:
            granted = list(detail.required_permissions)
    else:
        if selected is None:
            selected = PathGrantScope.EXACT
        elif selected not in offered:
            raise ValueError(f"Path scope {selected.value!r} was not offered")
        granted = scope_required_permissions(detail.required_permissions, selected)
    if detail.gate is ApprovalGate.CLASSIFY:
        granted = [_exact_if_open_ended(permission) for permission in granted]
    return granted


def granted_scope_kinds(
    detail: ApprovalCallbackDetail,
    decision: ApprovalDecision,
    *,
    call_scoped_tools: Collection[str] = (),
) -> list[GrantScopeKind]:
    """The kinds of call a remembering answer granted, as the prompt words them.

    A guard prompt's answer is kept by the app server as that exact call, which
    is how it names the later runs the answer clears; a plain ask's with nothing
    to record is kept nowhere, so it granted nothing.
    """
    if not _remembers(decision.type):
        return []
    if _exact_call_only(detail):
        return [GrantScopeKind.EXACT_CALL]
    if (
        detail.effect.tool_name in (UNRECORDED_WHEN_UNSCOPED | _WEB_FETCH_TOOLS)
        or detail.effect.tool_name in call_scoped_tools
    ) and not approval_grant_permissions(detail, decision):
        if detail.gate is ApprovalGate.CLASSIFY:
            return [GrantScopeKind.EXACT_CALL]
        return []
    scopes = _answer_scopes(detail, decision, home=Path.home())
    return sorted({scope.kind for scope in scopes})


def _answer_scopes(
    detail: ApprovalCallbackDetail, decision: ApprovalDecision, *, home: Path
) -> list[GrantScope]:
    session = decision.type is ApprovalDecisionType.APPROVE_FOR_SESSION
    return _grant_scopes(
        detail,
        approval_grant_permissions(detail, decision),
        reads=session and _widens(detail),
        home=home,
    )


def _read_grants(
    required_permissions: Sequence[RequiredPermission], *, session: bool
) -> list[RequiredPermission]:
    """A session answer covers reads under the widened folder; "always" stays exact."""
    granted: list[RequiredPermission] = []
    for permission in required_permissions:
        recursive = session and permission.path_scope_root is not None
        granted.extend(
            scope_required_permissions(
                [permission],
                PathGrantScope.DIRECTORY_RECURSIVE
                if recursive
                else PathGrantScope.EXACT,
                reads_only=session,
            )
        )
    return granted


def _widens(detail: ApprovalCallbackDetail) -> bool:
    """Whether this is a smart approve prompt for a read."""
    if detail.gate is not ApprovalGate.CLASSIFY:
        return False
    tool_name = detail.effect.tool_name
    if tool_name in _READ_TOOLS:
        return True
    if tool_name not in _SHELL_TOOLS:
        return False
    return bool(detail.required_permissions) and all(
        permission.scope is PermissionScope.OUTSIDE_DIRECTORY and permission.reads_only
        for permission in detail.required_permissions
    )


def _exact_only(permission: RequiredPermission) -> bool:
    if permission.scope is not PermissionScope.COMMAND_PATTERN:
        return False
    if permission.literal:
        return True
    if permission.reads_only:
        return False
    prefix = _command_prefix(permission.session_pattern)
    return prefix is None or not _reads(prefix)


def _unpersistable_command(permission: RequiredPermission) -> bool:
    # An allowlist entry cannot say "only its reads", and a prefix entry on a
    # gh write would also cover that call with arguments appended.
    if permission.scope is not PermissionScope.COMMAND_PATTERN:
        return False
    return permission.reads_only or runs_gh(permission.session_pattern)


def _reads(prefix: str) -> bool:
    words = prefix.split()
    return bool(words) and words[0] in default_read_only_commands()


def _exact_if_open_ended(permission: RequiredPermission) -> RequiredPermission:
    if not _exact_only(permission) or permission.literal:
        return permission
    return permission.model_copy(
        update={"session_pattern": permission.invocation_pattern, "literal": True}
    )


def _command_prefix(pattern: str) -> str | None:
    if not pattern.endswith(" *") or "\n" in pattern:
        return None
    return pattern.removesuffix(" *")


def records_grant(detail: ApprovalCallbackDetail) -> bool:
    """Whether an answer to this prompt is recorded as a permission grant.

    A call the guard held is remembered as that exact call only, by the app
    server's call memory: whatever the prompt carries, a grant would cover
    more, and an empty one would allow every later call of the tool.
    """
    return not _exact_call_only(detail)


def _exact_call_only(detail: ApprovalCallbackDetail) -> bool:
    # A gate this build does not know is treated as a guard.
    return detail.gate in {ApprovalGate.GUARD, ApprovalGate.UNKNOWN}


def _file_path(effect_input: object) -> str | None:
    if isinstance(effect_input, dict):
        path = effect_input.get("file_path", effect_input.get("path"))
    else:
        path = getattr(effect_input, "file_path", None)
    return path if isinstance(path, str) else None


def _shell_command(effect_input: object) -> str | None:
    if isinstance(effect_input, ShellEffectInput):
        return effect_input.command
    if isinstance(effect_input, dict):
        command = effect_input.get("command")
        return command if isinstance(command, str) else None
    return None


def _remembers(choice: ApprovalDecisionType) -> bool:
    return choice in {
        ApprovalDecisionType.APPROVE_FOR_SESSION,
        ApprovalDecisionType.APPROVE_PERMANENTLY,
    }


def _widened(
    permission: RequiredPermission, home: Path, fold_case: bool
) -> RequiredPermission:
    if permission.scope is not PermissionScope.OUTSIDE_DIRECTORY:
        return permission
    target = PurePath(permission.invocation_pattern)
    holder = (
        target
        if permission.path_scope_root is not None
        and PurePath(permission.path_scope_root) == target
        else target.parent
    )
    root = None if _too_broad(holder, home, fold_case) else str(holder)
    if root == permission.path_scope_root:
        return permission
    return permission.model_copy(update={"path_scope_root": root})


def _too_broad(directory: PurePath, home: PurePath, fold_case: bool) -> bool:
    directory = _folded(directory, fold_case)
    home_dir = _folded(PurePath(home), fold_case)
    if directory == home_dir or directory in home_dir.parents:
        return True
    if home_dir not in directory.parents:
        top = directory.parts[1] if len(directory.parts) > 1 else ""
        return len(directory.parts) < _SHALLOWEST_GRANT_PARTS or any(
            top == str(_folded(PurePath(root), fold_case)) for root in _UNWIDENED_ROOTS
        )
    return any(
        directory == kept or kept in directory.parents or directory in kept.parents
        for kept in _unwidened_home_dirs(home_dir, fold_case)
    )


def _unwidened_home_dirs(home: PurePath, fold_case: bool) -> list[PurePath]:
    return [
        _folded(PurePath(home, name), fold_case)
        for name in (*_UNWIDENED_HOME_DIRS, *CREDENTIAL_STORES)
    ]


def _touches_credentials(
    permission: RequiredPermission, home: Path, fold_case: bool
) -> bool:
    if permission.scope is not PermissionScope.OUTSIDE_DIRECTORY:
        return False
    target = _folded(PurePath(permission.invocation_pattern), fold_case)
    home_dir = _folded(PurePath(home), fold_case)
    return any(
        target == store or store in target.parents or target in store.parents
        for store in (
            _folded(PurePath(home_dir, name), fold_case) for name in CREDENTIAL_STORES
        )
    )


def _folded(path: PurePath, fold_case: bool) -> PurePath:
    return PurePath(str(path).casefold()) if fold_case else path


def _grant_scopes(
    detail: ApprovalCallbackDetail,
    granted: Sequence[RequiredPermission],
    *,
    reads: bool,
    home: Path,
) -> list[GrantScope]:
    path = _file_path(detail.effect.input)
    if (
        _exact_call_only(detail)
        and detail.effect.tool_name in _EDIT_TOOLS
        and path is not None
    ):
        return [
            GrantScope(
                kind=GrantScopeKind.EXACT_CALL,
                subject=escaped_subject(_display(path, home)),
            )
        ]
    if _exact_call_only(detail) or not granted:
        command = _shell_command(detail.effect.input)
        if detail.effect.tool_name in _SHELL_TOOLS and command is not None:
            # A shell call no rule scopes, such as an allowed push the guard
            # holds, is remembered as the exact call it was.
            return [
                GrantScope(
                    kind=GrantScopeKind.EXACT_COMMAND, subject=escaped_subject(command)
                )
            ]
        kind = (
            GrantScopeKind.TOOL
            if _exact_call_only(detail)
            else tool_grant_kind(detail.effect.tool_name)
        )
        if kind is GrantScopeKind.WORKSPACE_EDITS:
            return [GrantScope(kind=kind)]
        return [
            GrantScope(
                kind=kind, subject=escaped_subject(_tool_grant_subject(detail.effect))
            )
        ]
    scopes: list[GrantScope] = []
    command = _shell_command(detail.effect.input)
    for permission in granted:
        scope = _permission_scope(permission, reads=reads, home=home)
        if scope.kind is GrantScopeKind.EXACT_COMMAND:
            exact = next(
                (i for i, s in enumerate(scopes) if s.kind is scope.kind), None
            )
            if exact is not None:
                # Clients word every exact command alike: list the call's
                # command once.
                if command is not None:
                    scopes[exact] = GrantScope(
                        kind=scope.kind, subject=escaped_subject(command)
                    )
                continue
        if scope not in scopes:
            scopes.append(scope)
    return scopes


def _permission_scope(
    permission: RequiredPermission, *, reads: bool, home: Path
) -> GrantScope:
    match permission.scope:
        case PermissionScope.OUTSIDE_DIRECTORY:
            parsed = parse_path_grant_pattern(permission.session_pattern)
            if parsed is not None and parsed[0] is PathGrantScope.DIRECTORY_RECURSIVE:
                directory = escaped_subject(_display(parsed[1], home))
                if reads:
                    return GrantScope(
                        kind=GrantScopeKind.READS_UNDER, subject=directory
                    )
                return GrantScope(kind=GrantScopeKind.PATHS_UNDER, subject=directory)
            return GrantScope(
                kind=GrantScopeKind.PATH,
                subject=escaped_subject(_display(permission.invocation_pattern, home)),
            )
        case PermissionScope.COMMAND_PATTERN:
            prefix = (
                None
                if permission.literal
                else _command_prefix(permission.session_pattern)
            )
            if prefix is not None:
                return GrantScope(
                    kind=GrantScopeKind.COMMAND_PREFIX, subject=escaped_subject(prefix)
                )
            return GrantScope(
                kind=GrantScopeKind.EXACT_COMMAND,
                subject=escaped_subject(permission.invocation_pattern),
            )
        case _:
            return GrantScope(
                kind=GrantScopeKind.PERMISSION,
                subject=escaped_subject(permission.label),
            )


def exact_call_scopes(
    tool_name: str, arguments: Mapping[str, object], *, home: Path
) -> list[GrantScope]:
    """How a remembered exact call is listed: its command, its file, or its tool."""
    arguments = dict(arguments)
    command = _shell_command(arguments)
    if tool_name in _SHELL_TOOLS and command is not None:
        return [
            GrantScope(
                kind=GrantScopeKind.EXACT_COMMAND, subject=escaped_subject(command)
            )
        ]
    path = _file_path(arguments)
    if tool_name in _EDIT_TOOLS and path is not None:
        return [
            GrantScope(
                kind=GrantScopeKind.EXACT_CALL,
                subject=escaped_subject(_display(path, home)),
            )
        ]
    return [GrantScope(kind=GrantScopeKind.TOOL)]


def grants_every_workspace_edit(
    tool_name: str, granted: Sequence[RequiredPermission]
) -> bool:
    """Whether a grant covers every workspace edit: saved, it is accept-edits."""
    return tool_name in _EDIT_TOOLS and not granted


def tool_grant_kind(tool_name: str) -> GrantScopeKind:
    """The kind of call a tool-wide grant covers, as its prompt worded it."""
    if tool_name in _EDIT_TOOLS:
        return GrantScopeKind.WORKSPACE_EDITS
    return GrantScopeKind.TOOL


def _tool_grant_subject(effect: EffectDetail) -> str:
    if subject := _TOOL_GRANT_SUBJECTS_BY_KIND.get(effect.kind):
        return subject
    if subject := _TOOL_GRANT_SUBJECTS_BY_NAME.get(effect.tool_name):
        return subject
    return effect.display.summary or effect.tool_name


def remembered_scope_kind(rule: ApprovedRule) -> GrantScopeKind:
    """The kind of call a remembered rule covers, as its prompt worded it."""
    match rule.scope:
        case PermissionScope.OUTSIDE_DIRECTORY:
            parsed = parse_path_grant_pattern(rule.session_pattern)
            if parsed is None or parsed[0] is not PathGrantScope.DIRECTORY_RECURSIVE:
                return GrantScopeKind.PATH
            if path_grant_reads_only(rule.session_pattern):
                return GrantScopeKind.READS_UNDER
            return GrantScopeKind.PATHS_UNDER
        case PermissionScope.COMMAND_PATTERN:
            if rule.literal or _command_prefix(rule.session_pattern) is None:
                return GrantScopeKind.EXACT_COMMAND
            return GrantScopeKind.COMMAND_PREFIX
        case _:
            return GrantScopeKind.PERMISSION


def escaped_subject(text: str) -> str:
    return "".join(
        char.encode("unicode_escape").decode("ascii")
        if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}
        else char
        for char in text
    )


def _display(path: str, home: Path) -> str:
    target = PurePath(path)
    if target == home:
        return "~"
    if home in target.parents:
        return str(PurePath("~", target.relative_to(home)))
    return path
