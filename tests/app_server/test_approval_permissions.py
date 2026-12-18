from __future__ import annotations

from pathlib import Path, PurePath, PureWindowsPath

import pytest

from vibe.app_server import _approval_permissions
from vibe.app_server._approval_permissions import (
    UNRECORDED_WHEN_UNSCOPED,
    approval_grant_permissions,
    available_path_scopes,
    granted_scope_kinds,
    records_grant,
    remembered_scope_kind,
    with_grant_scope,
)
from vibe.app_server._grant_scope_text import grant_scope_text
from vibe.app_server.models import (
    ApprovalCallbackDetail,
    ApprovalDecision,
    ApprovalDecisionType,
    ApprovalGate,
    GenericEffectDetail,
    GrantScopeKind,
    WebSearchEffectDetail,
    WebSearchEffectInput,
)
from vibe.core.tools.builtins.bash import command_session_pattern
from vibe.core.tools.models import ApprovedRule
from vibe.core.tools.permissions import PermissionStore
from vibe.core.tools.secret_files import is_secret_file
from vibe.permissions import (
    PathGrantScope,
    PermissionScope,
    RequiredPermission,
    path_grant_pattern,
    path_pattern_matches,
)
from vibe.utils.tool_presentation import EffectCallDisplay


def _outside_permission(
    path: str = "/outside/shared/config.json",
    *,
    path_scope_root: str | None = "/outside/shared",
    reads_only: bool = True,
) -> RequiredPermission:
    return RequiredPermission(
        scope=PermissionScope.OUTSIDE_DIRECTORY,
        invocation_pattern=path,
        session_pattern="legacy-broad-pattern",
        label=path,
        path_scope_root=path_scope_root,
        reads_only=reads_only,
    )


def _detail(*, choices: list[PathGrantScope]) -> ApprovalCallbackDetail:
    return ApprovalCallbackDetail(
        effect=GenericEffectDetail(
            tool_name="read_file",
            display=EffectCallDisplay(summary="read", status_text="reading"),
        ),
        required_permissions=[_outside_permission()],
        path_scope_choices=choices,
    )


def test_file_permissions_offer_only_exact_scope() -> None:
    assert available_path_scopes([_outside_permission()]) == [PathGrantScope.EXACT]


def test_directory_permissions_offer_only_recursive_scope() -> None:
    assert available_path_scopes([
        _outside_permission("/outside/shared", path_scope_root="/outside/shared")
    ]) == [PathGrantScope.DIRECTORY_RECURSIVE]


@pytest.mark.parametrize(
    ("scope", "covered", "not_covered"),
    [
        (
            PathGrantScope.EXACT,
            "/outside/shared/config.json",
            "/outside/shared/other.json",
        ),
        (
            PathGrantScope.DIRECTORY_RECURSIVE,
            "/outside/shared/private/notes.txt",
            "/outside/sibling/notes.txt",
        ),
    ],
)
def test_server_derives_selected_path_scope(
    scope: PathGrantScope, covered: str, not_covered: str
) -> None:
    detail = _detail(choices=list(PathGrantScope))
    decision = ApprovalDecision(
        type=ApprovalDecisionType.APPROVE_FOR_SESSION, path_scope=scope
    )

    [grant] = approval_grant_permissions(detail, decision)

    assert path_pattern_matches(covered, grant.session_pattern)
    assert not path_pattern_matches(not_covered, grant.session_pattern)


def test_old_client_without_a_scope_defaults_to_exact_file() -> None:
    detail = _detail(choices=list(PathGrantScope))
    decision = ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)

    [grant] = approval_grant_permissions(detail, decision)

    assert path_pattern_matches("/outside/shared/config.json", grant.session_pattern)
    assert not path_pattern_matches(
        "/outside/shared/private/notes.txt", grant.session_pattern
    )


def test_old_client_without_a_scope_defaults_to_exact_directory() -> None:
    detail = ApprovalCallbackDetail(
        effect=GenericEffectDetail(
            tool_name="bash",
            display=EffectCallDisplay(summary="read", status_text="reading"),
        ),
        required_permissions=[
            _outside_permission("/outside/shared", path_scope_root="/outside/shared")
        ],
        path_scope_choices=[PathGrantScope.DIRECTORY_RECURSIVE],
    )
    decision = ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)

    [grant] = approval_grant_permissions(detail, decision)

    assert path_pattern_matches("/outside/shared", grant.session_pattern)
    assert not path_pattern_matches(
        "/outside/shared/private/notes.txt", grant.session_pattern
    )


def test_directory_target_uses_itself_as_the_scope_root(tmp_path) -> None:
    directory = tmp_path / "selected"
    directory.mkdir()
    sibling = tmp_path / "sibling"
    detail = ApprovalCallbackDetail(
        effect=GenericEffectDetail(
            tool_name="bash",
            display=EffectCallDisplay(summary="read", status_text="reading"),
        ),
        required_permissions=[
            _outside_permission(str(directory), path_scope_root=str(directory))
        ],
        path_scope_choices=[PathGrantScope.DIRECTORY_RECURSIVE],
    )
    decision = ApprovalDecision(
        type=ApprovalDecisionType.APPROVE_FOR_SESSION,
        path_scope=PathGrantScope.DIRECTORY_RECURSIVE,
    )

    [grant] = approval_grant_permissions(detail, decision)

    assert path_pattern_matches(str(directory), grant.session_pattern)
    assert path_pattern_matches(str(directory / "child.txt"), grant.session_pattern)
    assert not path_pattern_matches(str(sibling / "child.txt"), grant.session_pattern)


def test_missing_shell_target_does_not_grant_its_parent(tmp_path) -> None:
    target = tmp_path / "outside" / "missing"
    sibling = target.parent / "sibling.txt"
    detail = ApprovalCallbackDetail(
        effect=GenericEffectDetail(
            tool_name="bash",
            display=EffectCallDisplay(summary="read", status_text="reading"),
        ),
        required_permissions=[_outside_permission(str(target), path_scope_root=None)],
        path_scope_choices=[PathGrantScope.EXACT],
    )
    decision = ApprovalDecision(type=ApprovalDecisionType.APPROVE_FOR_SESSION)

    [grant] = approval_grant_permissions(detail, decision)

    assert path_pattern_matches(str(target), grant.session_pattern)
    assert not path_pattern_matches(str(target / "child.txt"), grant.session_pattern)
    assert not path_pattern_matches(str(sibling), grant.session_pattern)


def test_broad_path_scope_does_not_broaden_a_sensitive_file_permission() -> None:
    sensitive = RequiredPermission(
        scope=PermissionScope.FILE_PATTERN,
        invocation_pattern="/outside/shared/.env",
        session_pattern="/outside/shared/\\.env",
        label="sensitive file",
    )
    detail = _detail(choices=list(PathGrantScope))
    detail.required_permissions.append(sensitive)
    decision = ApprovalDecision(
        type=ApprovalDecisionType.APPROVE_FOR_SESSION,
        path_scope=PathGrantScope.DIRECTORY_RECURSIVE,
    )

    grants = approval_grant_permissions(detail, decision)

    assert grants[1] == sensitive


def test_server_rejects_a_path_scope_that_was_not_offered() -> None:
    detail = _detail(choices=[PathGrantScope.EXACT])
    decision = ApprovalDecision(
        type=ApprovalDecisionType.APPROVE_FOR_SESSION,
        path_scope=PathGrantScope.DIRECTORY_RECURSIVE,
    )

    with pytest.raises(ValueError, match="was not offered"):
        approval_grant_permissions(detail, decision)


_HOME = Path("/Users/me")
_SESSION = ApprovalDecisionType.APPROVE_FOR_SESSION
_ALWAYS = ApprovalDecisionType.APPROVE_PERMANENTLY


def _smart_detail(
    *permissions: RequiredPermission,
    tool_name: str = "file_system.bash",
    command: str = "grep -n skill ~/notes/config.toml",
    gate: ApprovalGate | None = ApprovalGate.CLASSIFY,
    fold_case: bool = False,
) -> ApprovalCallbackDetail:
    return with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name=tool_name,
                display=EffectCallDisplay(summary="run", status_text="running"),
                input={"command": command},
            ),
            required_permissions=list(permissions),
            reason="Smart approve could not confirm this call is safe.",
            gate=gate,
        ),
        home=_HOME,
        fold_case=fold_case,
    )


def _scopes(
    detail: ApprovalCallbackDetail, choice: ApprovalDecisionType = _SESSION
) -> list[tuple[GrantScopeKind, str | None]]:
    return [(scope.kind, scope.subject) for scope in detail.grant_scopes[choice]]


def _command(invocation: str, session: str) -> RequiredPermission:
    return RequiredPermission(
        scope=PermissionScope.COMMAND_PATTERN,
        invocation_pattern=invocation,
        session_pattern=session,
        label=session,
    )


def test_a_smart_session_grant_covers_reads_under_the_directory_holding_the_file() -> (
    None
):
    detail = _smart_detail(
        _outside_permission("/Users/me/notes/config.toml", path_scope_root=None)
    )

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert _scopes(detail) == [(GrantScopeKind.READS_UNDER, "~/notes")]
    assert path_pattern_matches("/Users/me/notes/x/SKILL.md", grant.session_pattern)
    assert not path_pattern_matches("/Users/me/other/a.md", grant.session_pattern)


def test_a_smart_session_grant_from_a_read_does_not_cover_writes() -> None:
    detail = _smart_detail(
        _outside_permission("/Users/me/notes/config.toml", path_scope_root=None)
    )
    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))
    store = PermissionStore()
    store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=PermissionScope.OUTSIDE_DIRECTORY,
            session_pattern=grant.session_pattern,
        )
    )

    def target(*, reads_only: bool) -> RequiredPermission:
        return _outside_permission(
            "/Users/me/notes/b.md", path_scope_root=None
        ).model_copy(update={"reads_only": reads_only})

    assert store.covers("bash", target(reads_only=True))
    assert not store.covers("bash", target(reads_only=False))


def test_an_always_answer_to_a_smart_read_prompt_keeps_the_exact_path() -> None:
    detail = _smart_detail(
        _outside_permission("/Users/me/notes/config.toml", path_scope_root=None)
    )

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_ALWAYS))

    assert _scopes(detail, _ALWAYS) == [(GrantScopeKind.PATH, "~/notes/config.toml")]
    assert not path_pattern_matches("/Users/me/notes/other.md", grant.session_pattern)
    assert detail.path_scope_choices == []
    with pytest.raises(ValueError, match="without paths"):
        approval_grant_permissions(
            detail,
            ApprovalDecision(
                type=_ALWAYS, path_scope=PathGrantScope.DIRECTORY_RECURSIVE
            ),
        )


def test_a_smart_grant_on_a_directory_covers_that_directory() -> None:
    detail = _smart_detail(
        _outside_permission(
            "/Users/me/notes/skills", path_scope_root="/Users/me/notes/skills"
        )
    )

    assert _scopes(detail) == [(GrantScopeKind.READS_UNDER, "~/notes/skills")]


@pytest.mark.parametrize(
    "path",
    [
        "/Users/me/.zshrc",
        "/etc",
        "/Users/me/.config/vibe.toml",
        "/tmp/x",
        "/Users/me/.cargo/env",
        "/Users/me/.cache/huggingface/x.json",
        "/Users/me/.local/share/x.txt",
        "/Users/me/Library/Application Support/Code/settings.json",
        "/Users/me/Library/Cookies/x.binarycookies",
        "/Users/me/Library/Preferences/x.plist",
    ],
)
def test_a_smart_grant_never_widens_to_home_the_root_or_tool_folders(path: str) -> None:
    detail = _smart_detail(_outside_permission(path, path_scope_root=None))

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert grant.session_pattern == path_grant_pattern(
        path, PathGrantScope.EXACT, reads_only=True
    )
    assert _scopes(detail) == [(GrantScopeKind.PATH, path.replace("/Users/me", "~"))]


@pytest.mark.parametrize(
    "path",
    [
        "/Users/me/.aws/credentials",
        "/Users/me/.ssh/known_hosts",
        "/Users/me/.cargo/credentials.toml",
        "/Users/me/.terraform.d/credentials.tfrc.json",
        "/Users/me/.config/github-copilot/apps.json",
        "/Users/me/.mozilla/firefox/abc.default/logins.json",
        "/Users/me/.config/google-chrome/Default/Preferences",
        "/Users/me/.cache/huggingface/token",
        "/Users/me/.local/share/keyrings/login.keyring",
        "/Users/me/AppData/Roaming/GitHub CLI/hosts.yml",
        "/Users/me/AppData/Roaming/gcloud/credentials.db",
        "/Users/me/AppData/Roaming/Microsoft/Credentials/abc",
        "/Users/me/AppData/Local/Microsoft/Vault/x.vcrd",
        "/Users/me/AppData/Roaming/Microsoft/Vault/x.vcrd",
        "/Users/me/AppData/Roaming/Microsoft/Crypto/RSA/sid/key",
        "/Users/me/.config/git/credentials",
        "/Users/me/.gradle/gradle.properties",
        "/Users/me/.m2/settings.xml",
        "/Users/me/.m2/settings-security.xml",
        "/Users/me/.config/sops/age/keys.txt",
        "/Users/me/.config/glab-cli/config.yml",
        "/Users/me/.oci/oci_api_key.pem",
        "/Users/me/.config/doctl/config.yaml",
    ],
)
def test_a_smart_prompt_reading_credentials_cannot_be_remembered(path: str) -> None:
    detail = _smart_detail(
        _outside_permission(path, path_scope_root=None),
        tool_name="file_system.read_file",
    )

    assert _SESSION not in detail.choices
    assert _ALWAYS not in detail.choices
    assert detail.grant_scopes == {}


@pytest.mark.parametrize(
    ("path", "secret"),
    [
        ("/Users/me/.config/git/ignore", "/Users/me/.config/git/credentials"),
        ("/Users/me/.gradle/init.gradle", "/Users/me/.gradle/gradle.properties"),
        ("/Users/me/.m2/toolchains.xml", "/Users/me/.m2/settings.xml"),
        ("/Users/me/.m2/toolchains.xml", "/Users/me/.m2/settings-security.xml"),
        ("/Users/me/.config/sops/age/README", "/Users/me/.config/sops/age/keys.txt"),
        (
            "/Users/me/.config/glab-cli/aliases.yml",
            "/Users/me/.config/glab-cli/config.yml",
        ),
        ("/Users/me/.oci/config", "/Users/me/.oci/oci_api_key.pem"),
        ("/Users/me/.config/doctl/x.yaml", "/Users/me/.config/doctl/config.yaml"),
    ],
)
def test_a_read_next_to_a_token_store_never_covers_the_token(
    path: str, secret: str
) -> None:
    """*Prepare*: A smart prompt for a read of a harmless file next to a tool's
        token file.
    *Do*: Record its session grant.
    *Assert*: The grant does not cover the token file.
    """
    detail = _smart_detail(
        _outside_permission(path, path_scope_root=None), command=f"cat {path}"
    )
    if _SESSION not in detail.choices:
        return
    store = PermissionStore()
    for grant in approval_grant_permissions(detail, ApprovalDecision(type=_SESSION)):
        store.add_rule(
            ApprovedRule(
                tool_name="bash",
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                session_pattern=grant.session_pattern,
            )
        )
    later = _outside_permission(secret, path_scope_root=None).model_copy(
        update={"secret": is_secret_file(secret)}
    )

    assert not store.covers("bash", later)


@pytest.mark.parametrize(
    "folder",
    [
        "C:\\ProgramData\\ssh",
        "C:\\Windows\\System32\\config",
        "C:\\Program Files\\App\\conf",
        "C:\\Program Files (x86)\\App\\conf",
        "c:\\programdata\\ssh",
    ],
)
def test_a_smart_grant_never_widens_under_a_windows_system_folder(
    folder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_approval_permissions, "PurePath", PureWindowsPath)

    assert _approval_permissions._too_broad(
        PureWindowsPath(folder), PureWindowsPath("C:\\Users\\me"), True
    )


@pytest.mark.parametrize("folder", ["C:\\Users\\me\\notes", "D:\\work\\proj"])
def test_a_smart_grant_widens_under_a_plain_windows_folder(
    folder: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_approval_permissions, "PurePath", PureWindowsPath)

    assert not _approval_permissions._too_broad(
        PureWindowsPath(folder), PureWindowsPath("C:\\Users\\me"), True
    )


@pytest.mark.parametrize("path", ["/Users/me/.SSH", "/Users/me/.Ssh/id_ed25519"])
def test_credential_stores_match_without_case_where_the_disk_ignores_it(
    path: str,
) -> None:
    folded = _smart_detail(
        _outside_permission(path, path_scope_root=None), fold_case=True
    )
    exact = _smart_detail(_outside_permission(path, path_scope_root=None))

    assert _SESSION not in folded.choices
    assert _SESSION in exact.choices


def test_a_folder_holding_a_credential_file_matches_without_case_where_the_disk_ignores_it() -> (
    None
):
    detail = _smart_detail(
        _outside_permission("/Users/me/.Cargo/env", path_scope_root=None),
        fold_case=True,
    )

    assert _scopes(detail) == [(GrantScopeKind.PATH, "~/.Cargo/env")]


@pytest.mark.parametrize("gate", [ApprovalGate.ASK, ApprovalGate.HOOK, None], ids=str)
def test_only_a_classifier_prompt_widens(gate: ApprovalGate | None) -> None:
    detail = _smart_detail(
        _outside_permission("/Users/me/notes/config.toml", path_scope_root=None),
        gate=gate,
    )

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert not path_pattern_matches("/Users/me/notes/a.md", grant.session_pattern)
    assert _scopes(detail) == [(GrantScopeKind.PATH, "~/notes/config.toml")]


def test_the_grant_scope_names_commands_and_exact_commands() -> None:
    detail = _smart_detail(
        _command("grep -n x a", "grep *"),
        _command(
            "python3 - <<'EOF'\nprint(1)\nEOF", "python3 - <<'EOF'\nprint(1)\nEOF"
        ),
    )

    assert _scopes(detail) == [
        (GrantScopeKind.COMMAND_PREFIX, "grep"),
        (GrantScopeKind.EXACT_COMMAND, "python3 - <<'EOF'\\nprint(1)\\nEOF"),
    ]


def _resolved_command(invocation: str) -> RequiredPermission:
    pattern, literal = command_session_pattern(invocation.split())
    return RequiredPermission(
        scope=PermissionScope.COMMAND_PATTERN,
        invocation_pattern=invocation,
        session_pattern=pattern,
        label=pattern,
        literal=literal,
    )


def _store_with(grant: RequiredPermission) -> PermissionStore:
    store = PermissionStore()
    store.add_rule(
        ApprovedRule(
            tool_name="bash",
            scope=grant.scope,
            session_pattern=grant.session_pattern,
            literal=grant.literal,
        )
    )
    return store


@pytest.mark.parametrize(
    ("invocation", "other"),
    [
        ("cp build/a dist/a", "cp tmpl/hook.sh .git/hooks/pre-commit"),
        ("bash scripts/x.sh", "bash scripts/x.sh --prod"),
        ("python -c print(1)", "python -c import_os"),
        ("python3 tools/gen.py", "python3 tools/gen.py --all"),
        ("uv run pytest", "uv run pytest --rootdir=/"),
        ("npm run build", "npm run build -- --evil"),
        ("make install", "make install PREFIX=/"),
        ("rm build/a", "rm -rf build"),
        ("chmod +x bin/*", "chmod +x bin/evil"),
        ("git log -5", "git log --ext-diff -p"),
    ],
)
def test_a_smart_session_grant_on_a_command_that_is_not_a_read_keeps_it_exact(
    invocation: str, other: str
) -> None:
    detail = _smart_detail(_resolved_command(invocation), command=invocation)

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))
    store = _store_with(grant)

    assert store.covers("bash", _resolved_command(invocation))
    assert not store.covers("bash", _resolved_command(other))
    assert _scopes(detail) == [(GrantScopeKind.EXACT_COMMAND, invocation)]
    assert _ALWAYS not in detail.choices


@pytest.mark.parametrize(
    ("invocation", "other", "prefix"),
    [
        ("grep -n x a.txt", "grep -rn y src", "grep"),
        ("head -n 5 a.txt", "head -n 20 b.txt", "head"),
    ],
)
def test_a_smart_session_grant_on_a_read_command_covers_its_prefix(
    invocation: str, other: str, prefix: str
) -> None:
    detail = _smart_detail(_resolved_command(invocation), command=invocation)

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert _store_with(grant).covers("bash", _resolved_command(other))
    assert _scopes(detail) == [(GrantScopeKind.COMMAND_PREFIX, prefix)]


def test_a_plain_ask_prompt_keeps_command_prefix_grants() -> None:
    detail = _smart_detail(_command("cp build/a dist/a", "cp *"), gate=ApprovalGate.ASK)

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert grant.session_pattern == "cp *"
    assert _scopes(detail) == [(GrantScopeKind.COMMAND_PREFIX, "cp")]


def test_grant_scope_subjects_escape_control_and_bidi_characters() -> None:
    detail = _smart_detail(_command("grep \u202ex\x1b[2J y", "grep \u202ex\x1b[2J y"))

    assert _scopes(detail) == [
        (GrantScopeKind.EXACT_COMMAND, "grep \\u202ex\\x1b[2J y")
    ]


@pytest.mark.parametrize(
    ("tool_name", "kind"),
    [
        ("file_system.edit", GrantScopeKind.WORKSPACE_EDITS),
        ("file_system.write_file", GrantScopeKind.WORKSPACE_EDITS),
    ],
)
def test_an_unscoped_grant_names_what_it_covers(
    tool_name: str, kind: GrantScopeKind
) -> None:
    assert _scopes(_smart_detail(tool_name=tool_name)) == [(kind, None)]


@pytest.mark.parametrize("tool_name", ["file_system.edit", "file_system.write_file"])
@pytest.mark.parametrize("gate", [ApprovalGate.ASK, ApprovalGate.CLASSIFY])
def test_an_edit_inside_the_workspace_is_offered_only_for_the_session(
    tool_name: str, gate: ApprovalGate
) -> None:
    detail = _smart_detail(tool_name=tool_name, gate=gate)

    assert _SESSION in detail.choices
    assert _ALWAYS not in detail.choices
    assert _ALWAYS not in detail.grant_scopes


def test_an_edit_outside_the_workspace_can_still_be_kept_for_good() -> None:
    detail = _smart_detail(
        _outside_permission(
            "/Users/me/notes/todo.md", path_scope_root=None, reads_only=False
        ),
        tool_name="file_system.write_file",
        gate=ApprovalGate.ASK,
    )

    assert _scopes(detail, _ALWAYS) == [(GrantScopeKind.PATH, "~/notes/todo.md")]


def test_a_smart_grant_widens_outside_home_below_a_top_level_directory() -> None:
    detail = _smart_detail(
        _outside_permission("/opt/homebrew/etc/x.conf", path_scope_root=None)
    )

    assert _scopes(detail) == [(GrantScopeKind.READS_UNDER, "/opt/homebrew/etc")]


def test_a_smart_grant_for_a_file_write_keeps_the_exact_path() -> None:
    detail = _smart_detail(
        _outside_permission("/Users/me/notes/todo.md", path_scope_root=None),
        tool_name="file_system.write_file",
    )

    assert _scopes(detail) == [(GrantScopeKind.PATH, "~/notes/todo.md")]


def test_a_smart_grant_for_a_command_that_needs_approval_keeps_the_exact_path() -> None:
    detail = _smart_detail(
        _command("rm -rf /Users/me/notes/old", "rm *"),
        _outside_permission("/Users/me/notes/old", path_scope_root=None),
    )

    assert _scopes(detail) == [
        (GrantScopeKind.EXACT_COMMAND, "rm -rf /Users/me/notes/old"),
        (GrantScopeKind.PATH, "~/notes/old"),
    ]


def test_a_smart_prompt_reaching_a_directory_holding_credentials_is_not_remembered() -> (
    None
):
    detail = _smart_detail(
        _outside_permission("/Users/me", path_scope_root="/Users/me")
    )

    assert _SESSION not in detail.choices
    assert detail.grant_scopes == {}


def test_a_plain_ask_prompt_on_a_directory_names_the_exact_grant_it_records() -> None:
    detail = _smart_detail(
        _outside_permission("/Users/me/notes", path_scope_root="/Users/me/notes"),
        gate=ApprovalGate.ASK,
    )

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert _scopes(detail) == [(GrantScopeKind.PATH, "~/notes")]
    assert not path_pattern_matches("/Users/me/notes/a.md", grant.session_pattern)


def test_an_unscoped_provided_tool_grant_names_the_tool_as_the_prompt_shows_it() -> (
    None
):
    detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="mcp_github.create_issue",
                display=EffectCallDisplay(summary="Create issue", status_text="x"),
            ),
            reason="risky",
            gate=ApprovalGate.CLASSIFY,
        ),
        home=_HOME,
    )

    assert _scopes(detail) == [(GrantScopeKind.TOOL, "Create issue")]


def test_web_search_tool_grant_uses_stable_noun_instead_of_per_call_summary() -> None:
    detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=WebSearchEffectDetail(
                tool_name="vibe.web_search",
                input=WebSearchEffectInput(query="latest release of Python 3.13"),
                display=EffectCallDisplay(
                    summary="Searching the web: 'latest release of Python 3.13'",
                    status_text="Searching the web",
                ),
            ),
            gate=ApprovalGate.ASK,
        ),
        home=_HOME,
    )

    assert _scopes(detail, _SESSION) == [(GrantScopeKind.TOOL, "web search")]
    assert _scopes(detail, _ALWAYS) == [(GrantScopeKind.TOOL, "web search")]
    assert grant_scope_text(detail.grant_scopes[_SESSION]) == "every web search call"
    assert grant_scope_text(detail.grant_scopes[_ALWAYS]) == "every web search call"


def test_unprojected_vibe_web_search_tool_grant_uses_web_search_subject() -> None:
    detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="vibe.web_search",
                display=EffectCallDisplay(
                    summary="Searching the web: 'query'",
                    status_text="Searching the web",
                ),
            ),
            gate=ApprovalGate.ASK,
        ),
        home=_HOME,
    )

    assert _scopes(detail, _ALWAYS) == [(GrantScopeKind.TOOL, "web search")]
    assert grant_scope_text(detail.grant_scopes[_ALWAYS]) == "every web search call"


@pytest.mark.parametrize(
    "command",
    ["cp ~/notes/a.md ./a.md", "grep x ~/notes/a.md > ~/notes/b.md", "rm -rf ~/notes"],
)
def test_a_smart_grant_for_a_shell_command_that_may_write_keeps_the_exact_path(
    command: str,
) -> None:
    detail = _smart_detail(
        _outside_permission(
            "/Users/me/notes", path_scope_root="/Users/me/notes", reads_only=False
        ),
        command=command,
    )

    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert _scopes(detail) == [(GrantScopeKind.PATH, "~/notes")]
    assert not path_pattern_matches("/Users/me/notes/a.md", grant.session_pattern)


@pytest.mark.parametrize(
    "path",
    [
        "/run/secrets/db_password",
        "/Library/Keychains/System.keychain",
        "/System/Library/CoreServices/x.plist",
    ],
)
def test_a_smart_grant_never_widens_into_system_secrets(path: str) -> None:
    for fold_case in (False, True):
        detail = _smart_detail(
            _outside_permission(path, path_scope_root=None), fold_case=fold_case
        )

        assert _scopes(detail) == [(GrantScopeKind.PATH, path)]


@pytest.mark.parametrize("fold_case", [False, True])
@pytest.mark.parametrize(
    "path", ["/Users/other/proj/a.md", "/Volumes/Disk/x/a.md", "/home/other/a.md"]
)
def test_a_smart_grant_never_widens_into_other_homes_or_disks(
    path: str, fold_case: bool
) -> None:
    detail = _smart_detail(
        _outside_permission(path, path_scope_root=None), fold_case=fold_case
    )

    assert _scopes(detail) == [(GrantScopeKind.PATH, path)]


@pytest.mark.parametrize(
    "path",
    [
        "/Users/me/.vibe/config.toml",
        "/Users/me/.claude/skills/x/SKILL.md",
        "/Users/me/.codex/config.toml",
        "/Users/me/.cache/pip/x",
        "/Users/me/.config/fish/config.fish",
        "/Users/me/.terraform.d/plugins/x",
        "/Users/me/notes/.vibe/skills/x/SKILL.md",
        "/Users/me/notes/.git/hooks/pre-commit.sample",
    ],
)
def test_a_smart_read_grant_widens_into_a_dot_folder_or_a_protected_folder(
    path: str,
) -> None:
    detail = _smart_detail(
        _outside_permission(path, path_scope_root=None), command=f"cat {path}"
    )

    folder = str(PurePath(path).parent).replace("/Users/me", "~")
    assert _scopes(detail) == [(GrantScopeKind.READS_UNDER, folder)]


def test_a_smart_shell_grant_widens_only_a_call_the_resolver_read_as_reads() -> None:
    detail = _smart_detail(
        _outside_permission(
            "/Users/me/notes/a.md", path_scope_root=None, reads_only=False
        ),
        command="grep x /Users/me/notes/a.md",
    )

    assert _scopes(detail) == [(GrantScopeKind.PATH, "~/notes/a.md")]


@pytest.mark.parametrize(
    "command",
    [
        'git commit -m "update .vibe/skills docs"',
        "git push --force-with-lease origin feat",
    ],
)
def test_a_smart_prompt_on_an_allowed_shell_call_names_the_exact_command(
    command: str,
) -> None:
    detail = _smart_detail(command=command)

    assert _scopes(detail) == [(GrantScopeKind.EXACT_COMMAND, command)]
    assert _ALWAYS not in detail.choices


@pytest.mark.parametrize(
    "gate", [ApprovalGate.CLASSIFY, ApprovalGate.ASK, ApprovalGate.HOOK], ids=str
)
def test_a_prompt_reaching_a_secret_file_is_never_remembered(
    gate: ApprovalGate,
) -> None:
    permission = _outside_permission(
        "/Users/me/.vibe/.env", path_scope_root=None
    ).model_copy(update={"secret": True})

    detail = _smart_detail(permission, gate=gate)

    assert _SESSION not in detail.choices
    assert _ALWAYS not in detail.choices
    assert detail.grant_scopes == {}


@pytest.mark.parametrize(
    "gate", [ApprovalGate.CLASSIFY, ApprovalGate.ASK, ApprovalGate.HOOK], ids=str
)
def test_a_reader_that_can_reach_secret_files_is_remembered_only_as_itself(
    gate: ApprovalGate,
) -> None:
    command = "grep -rn TODO ."
    permission = _command(command, command).model_copy(
        update={"literal": True, "secret": True}
    )

    detail = _smart_detail(permission, gate=gate)

    assert _SESSION in detail.choices
    assert _ALWAYS not in detail.choices


@pytest.mark.parametrize("tool_name", ["file_system.write_file", "file_system.edit"])
@pytest.mark.parametrize(
    "asked_by_host", [False, True], ids=["host-allowed", "host-asked"]
)
def test_a_guarded_file_write_is_remembered_only_as_that_call(
    tool_name: str, asked_by_host: bool
) -> None:
    path = "/Users/me/proj/.vibe/skills/x/SKILL.md"
    detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name=tool_name,
                display=EffectCallDisplay(summary="write", status_text="writing"),
                input={"path": path, "file_path": path},
            ),
            required_permissions=[_outside_permission(path, path_scope_root=None)]
            if asked_by_host
            else [],
            reason="This writes .vibe/skills/x/SKILL.md, which decides what runs later.",
            gate=ApprovalGate.GUARD,
        ),
        home=_HOME,
    )

    assert _SESSION in detail.choices
    assert _ALWAYS not in detail.choices
    assert _scopes(detail) == [
        (GrantScopeKind.EXACT_CALL, "~/proj/.vibe/skills/x/SKILL.md")
    ]
    assert grant_scope_text(detail.grant_scopes[_SESSION]) == (
        "this exact change to ~/proj/.vibe/skills/x/SKILL.md"
    )
    assert not records_grant(detail)


def test_a_guarded_shell_call_is_remembered_only_as_that_command() -> None:
    command = "git push --force-with-lease origin feat"
    detail = _smart_detail(
        _command(command, "git push *"), command=command, gate=ApprovalGate.GUARD
    )

    assert _ALWAYS not in detail.choices
    assert _scopes(detail) == [(GrantScopeKind.EXACT_COMMAND, command)]
    assert not records_grant(detail)


@pytest.mark.parametrize("gate", ["future", ["classify"], 3])
def test_a_gate_from_a_later_runtime_reads_as_unknown(gate: object) -> None:
    detail = ApprovalCallbackDetail.model_validate({
        "effect": {
            "kind": "tool",
            "toolName": "file_system.bash",
            "input": {"command": "ls"},
            "display": {"summary": "ls", "statusText": "running"},
        },
        "gate": gate,
    })

    assert detail.gate is ApprovalGate.UNKNOWN


def test_a_runtime_that_predates_the_gate_sends_none() -> None:
    detail = ApprovalCallbackDetail.model_validate({
        "effect": {
            "kind": "tool",
            "toolName": "file_system.bash",
            "input": {"command": "ls"},
            "display": {"summary": "ls", "statusText": "running"},
        },
        "gate": None,
    })

    assert detail.gate is None


@pytest.mark.parametrize(
    "tool_name", ["file_system.bash", "mcp_github.create_issue"], ids=str
)
def test_a_prompt_from_an_unknown_gate_is_never_remembered(tool_name: str) -> None:
    """*Prepare*: A prompt whose gate a later Runtime added, for a shell call or
        a tool with no permissions to scope a grant.
    *Do*: Settle what its answers would remember.
    *Assert*: It offers only this call or a denial, and the app server records
        no grant: such a gate may be one whose answers the Runtime keeps itself,
        as with the guard, and an empty grant would allow the whole tool.
    """
    detail = ApprovalCallbackDetail.model_validate({
        "effect": {
            "kind": "tool",
            "toolName": tool_name,
            "input": {"command": "ls"},
            "display": {"summary": "ls", "statusText": "running"},
        },
        "gate": "future",
    })

    scoped = with_grant_scope(detail, home=_HOME)

    assert _SESSION not in scoped.choices
    assert _ALWAYS not in scoped.choices
    assert ApprovalDecisionType.APPROVE in scoped.choices
    assert scoped.grant_scopes == {}
    assert not records_grant(scoped)


def test_a_smart_grant_on_a_read_command_covers_its_prefix_for_the_session() -> None:
    command = "gh pr checks 86043 --json name,state"
    permission = _command(command, "gh pr checks *").model_copy(
        update={"reads_only": True}
    )

    detail = _smart_detail(permission, command=command)
    [grant] = approval_grant_permissions(detail, ApprovalDecision(type=_SESSION))

    assert _ALWAYS not in detail.choices
    assert _scopes(detail) == [(GrantScopeKind.COMMAND_PREFIX, "gh pr checks")]
    assert grant.session_pattern == "gh pr checks *"
    assert grant.reads_only


@pytest.mark.parametrize(
    "gate", [ApprovalGate.CLASSIFY, ApprovalGate.ASK, ApprovalGate.HOOK], ids=str
)
def test_a_read_command_is_never_offered_always(gate: ApprovalGate) -> None:
    command = "gh api repos/o/r/pulls"
    permission = _command(command, "gh api *").model_copy(update={"reads_only": True})

    detail = _smart_detail(permission, command=command, gate=gate)

    assert _SESSION in detail.choices
    assert _ALWAYS not in detail.choices


@pytest.mark.parametrize(
    "gate", [ApprovalGate.CLASSIFY, ApprovalGate.ASK, ApprovalGate.HOOK], ids=str
)
@pytest.mark.parametrize(
    "command",
    [
        "gh api -X POST repos/o/r/pulls/1/reviews --input review.json",
        "/opt/homebrew/bin/gh pr merge 1 --squash",
        "gh.exe pr merge 1 --squash",
        "C:\\Tools\\gh.exe pr merge 1 --squash",
    ],
)
def test_a_gh_write_is_never_remembered_for_good(
    gate: ApprovalGate, command: str
) -> None:
    permission = RequiredPermission(
        scope=PermissionScope.COMMAND_PATTERN,
        invocation_pattern=command,
        session_pattern=command,
        label=command,
        literal=True,
    )

    detail = _smart_detail(permission, command=command, gate=gate)

    assert _SESSION in detail.choices
    assert _ALWAYS not in detail.choices


@pytest.mark.parametrize(
    ("rule", "kind"),
    [
        (
            ApprovedRule(
                tool_name="read_file",
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                session_pattern=path_grant_pattern(
                    "/notes", PathGrantScope.DIRECTORY_RECURSIVE, reads_only=True
                ),
            ),
            GrantScopeKind.READS_UNDER,
        ),
        (
            ApprovedRule(
                tool_name="read_file",
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                session_pattern=path_grant_pattern(
                    "/notes/a.md", PathGrantScope.EXACT, reads_only=True
                ),
            ),
            GrantScopeKind.PATH,
        ),
        (
            ApprovedRule(
                tool_name="write_file",
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                session_pattern=path_grant_pattern(
                    "/notes", PathGrantScope.DIRECTORY_RECURSIVE
                ),
            ),
            GrantScopeKind.PATHS_UNDER,
        ),
        (
            ApprovedRule(
                tool_name="write_file",
                scope=PermissionScope.OUTSIDE_DIRECTORY,
                session_pattern=path_grant_pattern("/notes/a.md", PathGrantScope.EXACT),
            ),
            GrantScopeKind.PATH,
        ),
        (
            ApprovedRule(
                tool_name="bash",
                scope=PermissionScope.COMMAND_PATTERN,
                session_pattern="npm test *",
            ),
            GrantScopeKind.COMMAND_PREFIX,
        ),
        (
            ApprovedRule(
                tool_name="bash",
                scope=PermissionScope.COMMAND_PATTERN,
                session_pattern="python3 tools/gen.py",
                literal=True,
            ),
            GrantScopeKind.EXACT_COMMAND,
        ),
        (
            ApprovedRule(
                tool_name="web_fetch",
                scope=PermissionScope.URL_PATTERN,
                session_pattern="docs.example.com",
            ),
            GrantScopeKind.PERMISSION,
        ),
    ],
)
def test_a_remembered_rule_is_named_by_the_kind_of_call_it_covers(
    rule: ApprovedRule, kind: GrantScopeKind
) -> None:
    """*Prepare*: One remembered rule of each shape.
    *Do*: Name its kind.
    *Assert*: The kind is the one the prompt words the grant with.
    """
    assert remembered_scope_kind(rule) is kind


@pytest.mark.parametrize(
    ("path_scope", "kind"),
    [
        (None, GrantScopeKind.PATH),
        (PathGrantScope.DIRECTORY_RECURSIVE, GrantScopeKind.PATHS_UNDER),
    ],
)
def test_an_answer_is_named_by_the_kind_of_call_it_granted(
    path_scope: PathGrantScope | None, kind: GrantScopeKind
) -> None:
    """*Prepare*: A prompt for a write to a folder outside the workdir, which
        offers to remember the whole folder.
    *Do*: Answer it for the session, picking the folder or not.
    *Assert*: The answer's kind is the one its grant has, the same kind the
        remembered rule reports when it later clears a call: picking the folder
        grants paths under it, not the exact path the prompt's preview names.
    """
    detail = with_grant_scope(
        ApprovalCallbackDetail(
            effect=GenericEffectDetail(
                tool_name="write_file",
                display=EffectCallDisplay(summary="write", status_text="writing"),
            ),
            required_permissions=[
                _outside_permission(
                    "/outside/shared",
                    path_scope_root="/outside/shared",
                    reads_only=False,
                )
            ],
        ),
        home=_HOME,
    )
    decision = ApprovalDecision(type=_SESSION, path_scope=path_scope)
    [granted] = approval_grant_permissions(detail, decision)

    kinds = granted_scope_kinds(detail, decision)

    assert kinds == [kind]
    assert (
        remembered_scope_kind(
            ApprovedRule(
                tool_name="write_file",
                scope=granted.scope,
                session_pattern=granted.session_pattern,
            )
        )
        is kind
    )


@pytest.mark.parametrize(
    "decision", [ApprovalDecisionType.APPROVE, ApprovalDecisionType.DENY], ids=str
)
def test_an_answer_that_remembers_nothing_has_no_grant_kind(
    decision: ApprovalDecisionType,
) -> None:
    detail = _smart_detail(_command("npm test", "npm test *"), command="npm test")

    assert granted_scope_kinds(detail, ApprovalDecision(type=decision)) == []


@pytest.mark.parametrize(
    "detail",
    [
        _smart_detail(_command("npm test", "npm test *"), command="npm test"),
        _smart_detail(
            _command("npm test", "npm test *"),
            command="npm test",
            gate=ApprovalGate.ASK,
        ),
        _smart_detail(
            _outside_permission(
                "/Users/me/notes/a.md", path_scope_root="/Users/me/notes"
            ),
            tool_name="file_system.read_file",
        ),
        _smart_detail(tool_name="file_system.edit", gate=ApprovalGate.ASK),
        _smart_detail(tool_name="mcp_linear.get_issue", gate=ApprovalGate.ASK),
    ],
    ids=["command", "ask_command", "widened_read", "edit", "tool"],
)
def test_an_answer_reports_the_kinds_its_prompt_offered(
    detail: ApprovalCallbackDetail,
) -> None:
    """*Prepare*: Prompts of each shape whose answer is recorded here.
    *Do*: Name what each remembering answer they offer granted.
    *Assert*: The answer's kinds are the ones the prompt worded the grant with.
    """
    choices = [choice for choice in detail.choices if choice in detail.grant_scopes]
    assert choices

    for choice in choices:
        assert granted_scope_kinds(detail, ApprovalDecision(type=choice)) == sorted({
            scope.kind for scope in detail.grant_scopes[choice]
        })


@pytest.mark.parametrize(
    "detail",
    [
        _smart_detail(
            command="git push --force-with-lease origin feature",
            gate=ApprovalGate.GUARD,
        ),
        _smart_detail(command="./deploy.sh"),
        _smart_detail(tool_name="process.write", command=""),
        _smart_detail(
            tool_name="file_system.edit", gate=ApprovalGate.GUARD, command=""
        ),
    ],
    ids=["guarded_push", "unscoped_shell", "unscoped_process_write", "guarded_edit"],
)
def test_an_answer_only_the_runtime_keeps_reports_the_exact_call(
    detail: ApprovalCallbackDetail,
) -> None:
    """*Prepare*: Prompts whose remembering answer nothing here records: the
        Runtime remembers that exact call itself.
    *Do*: Name what a session answer granted.
    *Assert*: It is the exact call, the kind the Runtime reports on the later
        runs it clears, whatever words the prompt used.
    """
    assert granted_scope_kinds(detail, ApprovalDecision(type=_SESSION)) == [
        GrantScopeKind.EXACT_CALL
    ]
    assert GrantScopeKind.EXACT_CALL.value == "exact_call"


def test_a_plain_ask_answer_nothing_keeps_reports_no_grant() -> None:
    """*Prepare*: A plain ask for a shell call with nothing to record.
    *Do*: Name what a session answer granted.
    *Assert*: Nothing: neither side keeps it, so no later run can match it.
    """
    detail = _smart_detail(command="./deploy.sh", gate=ApprovalGate.ASK)

    assert granted_scope_kinds(detail, ApprovalDecision(type=_SESSION)) == []


def test_the_builtins_an_unscoped_answer_does_not_record_are_the_fallback_ones() -> (
    None
):
    from vibe.app_server._unified_permissions import _FALLBACK_SCOPES

    assert set(_FALLBACK_SCOPES) == UNRECORDED_WHEN_UNSCOPED
