from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
import sys

from pydantic import ValidationError
import pytest

from tests.core.sandbox._lookup import access
from vibe.core.config.models import (
    SandboxConfig,
    SandboxFilesystemAccess,
    SandboxFilesystemConfig,
    SandboxNetworkAccess,
    SandboxNetworkConfig,
)
from vibe.core.sandbox import SandboxContext, SandboxPolicy, resolve_sandbox_policy

READ = SandboxFilesystemAccess.READ
READ_WRITE = SandboxFilesystemAccess.READ_WRITE
BLOCKED = SandboxFilesystemAccess.BLOCKED


def _config(rules: dict[str, SandboxFilesystemAccess] | None = None) -> SandboxConfig:
    return SandboxConfig(filesystem=SandboxFilesystemConfig(rules=rules or {}))


def _paths(policy: SandboxPolicy) -> dict[str, SandboxFilesystemAccess]:
    return {rule.path: rule.access for rule in policy.filesystem.paths}


type _GitSetup = Callable[[Path, pytest.MonkeyPatch], tuple[Path, list[Path]]]


def _not_a_pointer(tmp_path: Path, _: pytest.MonkeyPatch) -> tuple[Path, list[Path]]:
    root = tmp_path / "repo"
    root.mkdir()
    (root / ".git").write_text("ref: refs/heads/main\n")
    return root, []


def _unreadable_pointer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, list[Path]]:
    root = tmp_path / "repo"
    root.mkdir()
    dot_git = root / ".git"
    dot_git.write_text(f"gitdir: {tmp_path / 'elsewhere'}\n")
    open_file = os.open

    def refuse(path: Path, flags: int) -> int:
        if path == dot_git.resolve():
            raise PermissionError(path)
        return open_file(path, flags)

    monkeypatch.setattr(os, "open", refuse)
    return root, []


def _submodule(tmp_path: Path, _: pytest.MonkeyPatch) -> tuple[Path, list[Path]]:
    git_dir = tmp_path / "super" / ".git" / "modules" / "sub"
    git_dir.mkdir(parents=True)
    root = tmp_path / "super" / "sub"
    root.mkdir()
    (root / ".git").write_text("gitdir: ../.git/modules/sub\n")
    return root, [git_dir.resolve()]


def _subdirectory_of_worktree(
    tmp_path: Path, _: pytest.MonkeyPatch
) -> tuple[Path, list[Path]]:
    git_dir = tmp_path / "main" / ".git" / "worktrees" / "feature"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n")
    root = tmp_path / "feature" / "pkg"
    root.mkdir(parents=True)
    (root.parent / ".git").write_text(f"gitdir: {git_dir}\n")
    return root, []


_PROTECTED = (".git", ".vibe", ".agents")
HOME = PurePosixPath("/home/me")
REPO = HOME / "repo"


def _context(root: Path, home: Path) -> SandboxContext:
    return SandboxContext(
        project_roots=(root,), home=home, tmpdir=None, vibe_home=home / ".vibe"
    )


def _worktree(tmp_path: Path) -> tuple[Path, Path]:
    git_dir = tmp_path / "main" / ".git" / "worktrees" / "feature"
    git_dir.mkdir(parents=True)
    (git_dir / "commondir").write_text("../..\n")
    worktree = tmp_path / "feature"
    worktree.mkdir()
    (worktree / ".git").write_text(f"gitdir: {git_dir}\n")
    return worktree, git_dir


@pytest.fixture
def context() -> SandboxContext:
    return SandboxContext(
        project_roots=(REPO,), home=HOME, tmpdir=None, vibe_home=HOME / ".vibe"
    )


class TestWorkspaceBase:
    @pytest.mark.skipif(
        sys.platform == "win32", reason="POSIX temp folders and symlinks"
    )
    def test_writes_roots_and_temp_folders_and_locks_agent_metadata(
        self, tmp_path: Path
    ) -> None:
        home = tmp_path / "home"
        repo, extra = home / "repo", home / "extra"
        real_tmp = tmp_path / "private" / "T"
        for folder in (repo, extra, real_tmp):
            folder.mkdir(parents=True)
        (tmp_path / "T").symlink_to(real_tmp)
        context = SandboxContext(
            project_roots=(repo, extra),
            home=home,
            tmpdir=tmp_path / "T",
            vibe_home=home / ".vibe",
        )

        policy = resolve_sandbox_policy(_config(), context=context, layers=[])

        writable = [
            repo,
            extra,
            Path("/tmp").resolve(),
            real_tmp,
            Path("/dev").resolve(),
        ]
        assert policy.filesystem.default is READ
        assert _paths(policy) == {
            **{str(root): READ_WRITE for root in writable},
            **{
                str(root / name): READ
                for root in writable
                for name in (".git", ".vibe", ".agents")
            },
            str(home / ".vibe"): READ,
        }
        assert policy.filesystem.blocked_patterns == ()
        assert policy.network.default is SandboxNetworkAccess.BLOCKED
        assert policy.network.allow_localhost is True

    def test_the_policy_is_immutable_and_round_trips_through_json(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{"~/.ssh": BLOCKED, "**/.env": BLOCKED}]
        )

        assert SandboxPolicy.model_validate_json(policy.model_dump_json()) == policy
        with pytest.raises(ValidationError):
            policy.filesystem.default = READ_WRITE

    @pytest.mark.parametrize("absolute", [True, False])
    def test_a_worktree_locks_its_real_git_dir_and_common_dir(
        self, tmp_path: Path, absolute: bool
    ) -> None:
        common_dir = tmp_path / "main" / ".git"
        git_dir = common_dir / "worktrees" / "feature"
        git_dir.mkdir(parents=True)
        (git_dir / "commondir").write_text("../..\n")
        worktree = tmp_path / "feature"
        worktree.mkdir()
        pointer = git_dir if absolute else Path("..") / "main/.git/worktrees/feature"
        (worktree / ".git").write_text(f"gitdir: {pointer}\n")
        context = _context(worktree, tmp_path)

        policy = resolve_sandbox_policy(_config(), context=context, layers=[])

        assert _paths(policy)[str(worktree / ".git")] is READ
        assert _paths(policy)[str(git_dir.resolve())] is READ
        assert _paths(policy)[str(common_dir.resolve())] is READ

    @pytest.mark.parametrize(
        "setup",
        [
            pytest.param(_not_a_pointer, id="git-file-without-gitdir"),
            pytest.param(_unreadable_pointer, id="unreadable-git-file"),
            pytest.param(_submodule, id="gitdir-without-commondir"),
            pytest.param(_subdirectory_of_worktree, id="root-inside-a-worktree"),
        ],
    )
    def test_git_pointer_edge_cases(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setup: _GitSetup
    ) -> None:
        root, expected = setup(tmp_path, monkeypatch)
        context = _context(root, tmp_path)

        policy = resolve_sandbox_policy(_config(), context=context, layers=[])

        read_only = {path for path, level in _paths(policy).items() if level is READ}
        protected = {path for path in read_only if Path(path).name in _PROTECTED}
        assert read_only - protected == {str(path) for path in expected}


class TestRules:
    def test_macos_rejects_inconsistent_write_grants(
        self, context: SandboxContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        with pytest.raises(ValueError, match="spelling"):
            resolve_sandbox_policy(
                _config(), context=context, layers=[{"/home/Me": READ_WRITE}]
            )

    def test_macos_metadata_grants_remain_read_only(
        self, context: SandboxContext, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "platform", "darwin")
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{".GIT/hooks": READ_WRITE}]
        )
        assert access(policy, REPO / ".GIT/hooks/pre-commit") is READ

    def test_a_wildcard_stays_a_blocked_pattern(self, context: SandboxContext) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{"**/.env": BLOCKED}]
        )

        assert policy.filesystem.blocked_patterns == ("**/.env",)
        assert not any("*" in path for path in _paths(policy))

    def test_rules_expand_home_and_resolve_relative_paths_against_the_project(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{"~/.cargo": READ_WRITE, "build/../dist": BLOCKED}],
        )

        assert _paths(policy)[str(HOME / ".cargo")] is READ_WRITE
        assert _paths(policy)[str(REPO / "dist")] is BLOCKED

    def test_inside_a_layer_the_deepest_rule_wins(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{"~": BLOCKED, "~/.cargo": READ_WRITE, ".": READ}],
        )

        assert access(policy, HOME / "Documents" / "notes") is BLOCKED
        assert access(policy, HOME / ".cargo" / "bin") is READ_WRITE
        assert access(policy, REPO / "src") is READ
        assert access(policy, PurePosixPath("/usr/bin")) is READ

    def test_rules_can_restrict_but_not_unlock_project_metadata(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{".git": READ_WRITE, ".vibe": BLOCKED, "~": READ}],
        )

        assert access(policy, REPO / ".git" / "config") is READ
        assert access(policy, REPO / ".vibe" / "config.toml") is BLOCKED
        assert access(policy, REPO / "src") is READ

    @pytest.mark.parametrize("parent", ["~", ".", "/"])
    def test_a_writable_parent_rule_leaves_agent_metadata_read_only(
        self, context: SandboxContext, parent: str
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{}, {parent: READ_WRITE}]
        )

        for name in (".git", ".vibe", ".agents"):
            assert access(policy, REPO / name / "config") is READ
        assert access(policy, REPO / "src") is READ_WRITE

    def test_a_higher_writable_parent_rule_keeps_a_lower_metadata_block(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{".git": BLOCKED}, {".": READ_WRITE}]
        )

        assert access(policy, REPO / ".git" / "index") is BLOCKED
        assert access(policy, REPO / ".vibe" / "config.toml") is READ

    @pytest.mark.parametrize("level", [READ, BLOCKED])
    def test_a_higher_parent_rule_that_is_not_writable_still_applies(
        self, context: SandboxContext, level: SandboxFilesystemAccess
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{".git": READ_WRITE}, {"~": level}]
        )

        assert access(policy, REPO / ".git" / "index") is level

    def test_a_higher_exact_rule_wins_on_a_protected_path(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{".git": READ_WRITE}, {"~/repo/.git": READ}],
        )

        assert access(policy, REPO / ".git" / "index") is READ

    def test_a_writable_rule_protects_the_agent_metadata_at_its_top(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{"~": READ_WRITE, "/srv": READ_WRITE}]
        )

        assert access(policy, HOME / ".vibe" / "config.toml") is READ
        for name in _PROTECTED:
            assert access(policy, HOME / name / "x") is READ
            assert access(policy, PurePosixPath("/srv") / name / "x") is READ
            assert access(policy, PurePosixPath("/tmp") / name / "x") is READ
        assert access(policy, HOME / "notes") is READ_WRITE

    @pytest.mark.parametrize(
        "folder",
        [
            pytest.param(HOME / ".vibe", id="default"),
            pytest.param(PurePosixPath("/opt/vibe"), id="custom"),
        ],
    )
    def test_the_vibe_home_is_read_only_even_if_a_rule_names_it(
        self, folder: PurePosixPath
    ) -> None:
        context = SandboxContext(
            project_roots=(REPO,), home=HOME, tmpdir=None, vibe_home=folder
        )

        locked = resolve_sandbox_policy(
            _config(), context=context, layers=[{"/": READ_WRITE}]
        )
        explicit = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{"/": READ_WRITE, str(folder): READ_WRITE}],
        )

        assert access(locked, folder / "config.toml") is READ
        assert access(locked, folder.parent / "other") is READ_WRITE
        assert access(explicit, folder / "config.toml") is READ

    def test_protected_paths_outside_writable_ones_follow_a_blocked_default(
        self, tmp_path: Path
    ) -> None:
        worktree, git_dir = _worktree(tmp_path)
        home = tmp_path.resolve()
        config = SandboxConfig(filesystem=SandboxFilesystemConfig(default=BLOCKED))
        pure = SandboxContext(
            project_roots=(REPO,), home=HOME, tmpdir=None, vibe_home=HOME / ".vibe"
        )
        # On Linux tmp_path sits under the writable /tmp, which caps protected paths at read.
        outside = READ if home.is_relative_to("/tmp") else BLOCKED

        policy = resolve_sandbox_policy(
            config, context=_context(worktree, tmp_path), layers=[]
        )
        pure_policy = resolve_sandbox_policy(config, context=pure, layers=[])
        readable_home = resolve_sandbox_policy(
            config, context=pure, layers=[{"~": READ}]
        )

        assert access(pure_policy, HOME / ".vibe" / ".env") is BLOCKED
        assert access(policy, git_dir.resolve() / "HEAD") is outside
        assert access(policy, home / "main" / ".git" / "config") is outside
        assert access(policy, worktree.resolve() / ".git") is READ
        assert access(readable_home, HOME / ".vibe" / ".env") is READ

    @pytest.mark.parametrize(
        ("roots", "rules"),
        [
            pytest.param((HOME / ".vibe",), {}, id="vibe-home-as-project-root"),
            pytest.param((REPO,), {"~/.vibe": READ_WRITE}, id="rule-on-vibe-home"),
        ],
    )
    def test_a_writable_root_inside_metadata_remains_read_only(
        self,
        roots: tuple[PurePosixPath, ...],
        rules: dict[str, SandboxFilesystemAccess],
    ) -> None:
        vibe_home = HOME / ".vibe"
        context = SandboxContext(
            project_roots=roots, home=HOME, tmpdir=None, vibe_home=vibe_home
        )

        policy = resolve_sandbox_policy(_config(), context=context, layers=[rules])

        assert access(policy, vibe_home / "config.toml") is READ
        for name in _PROTECTED:
            assert access(policy, vibe_home / name / "config") is READ

    @pytest.mark.parametrize(
        ("default", "rules"),
        [
            pytest.param(READ_WRITE, {}, id="read-write-default"),
            pytest.param(READ, {"/": READ_WRITE}, id="read-write-rule-on-root"),
        ],
    )
    def test_a_writable_default_protects_like_a_writable_rule_on_the_root(
        self,
        context: SandboxContext,
        default: SandboxFilesystemAccess,
        rules: dict[str, SandboxFilesystemAccess],
    ) -> None:
        config = SandboxConfig(filesystem=SandboxFilesystemConfig(default=default))

        policy = resolve_sandbox_policy(config, context=context, layers=[rules])

        for name in _PROTECTED:
            assert access(policy, PurePosixPath("/") / name / "x") is READ
            assert access(policy, REPO / name / "x") is READ
        assert access(policy, HOME / ".vibe" / "config.toml") is READ
        assert access(policy, PurePosixPath("/usr/bin")) is READ_WRITE

    def test_explicit_rules_cannot_unlock_shared_or_worktree_git_dirs(
        self, tmp_path: Path
    ) -> None:
        worktree, git_dir = _worktree(tmp_path)
        context = _context(worktree, tmp_path)
        common_dir = (tmp_path / "main" / ".git").resolve()

        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{str(common_dir): READ_WRITE, str(git_dir / "index"): READ_WRITE}],
        )

        assert access(policy, git_dir.resolve() / "index") is READ
        assert access(policy, common_dir / "objects" / "x") is READ

    def test_writable_extra_worktree_protects_its_git_storage(
        self, tmp_path: Path
    ) -> None:
        worktree, git_dir = _worktree(tmp_path)
        context = _context(tmp_path / "repo", tmp_path)
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{"~": READ_WRITE, str(worktree): READ_WRITE}],
        )

        assert access(policy, worktree.resolve() / "src") is READ_WRITE
        assert access(policy, git_dir.resolve() / "HEAD") is READ
        assert access(policy, git_dir.resolve().parents[1] / "config") is READ

    def test_a_higher_writable_rule_caps_a_lower_blocked_parent_at_read(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{"~": BLOCKED}, {".": READ_WRITE}]
        )

        assert access(policy, REPO / ".git" / "HEAD") is READ
        assert access(policy, REPO / "src") is READ_WRITE

    def test_a_blocked_parent_rule_still_blocks_agent_metadata(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{"~": BLOCKED}]
        )

        assert access(policy, REPO / ".git" / "config") is BLOCKED
        assert access(policy, REPO / "src") is BLOCKED

    def test_a_writable_parent_rule_leaves_a_worktree_git_dir_read_only(
        self, tmp_path: Path
    ) -> None:
        worktree, git_dir = _worktree(tmp_path)
        context = _context(worktree, tmp_path)

        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{"~": READ_WRITE}]
        )

        main = (tmp_path / "main").resolve()
        assert access(policy, git_dir.resolve() / "HEAD") is READ
        assert access(policy, main / ".git" / "config") is READ
        assert access(policy, main / "src") is READ_WRITE

    def test_rules_on_and_inside_metadata_cannot_reopen_it(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[
                {
                    str(REPO / ".git"): READ_WRITE,
                    "~/repo/.vibe/cache": READ_WRITE,
                    "~": READ_WRITE,
                }
            ],
        )

        assert access(policy, REPO / ".git" / "index") is READ
        assert access(policy, REPO / ".vibe" / "cache" / "x") is READ
        assert access(policy, REPO / ".vibe" / "config.toml") is READ
        assert access(policy, REPO / ".agents" / "skills") is READ

    def test_agent_metadata_is_protected_only_at_the_top_of_each_root(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(_config(), context=context, layers=[])

        assert not any("sub" in path for path in _paths(policy))
        for name in (".git", ".vibe", ".agents"):
            assert access(policy, REPO / "sub" / name / "config") is READ_WRITE

    def test_missing_agent_metadata_folders_are_still_read_only(
        self, tmp_path: Path
    ) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        context = _context(repo, tmp_path)

        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{".": READ_WRITE}]
        )

        for name in (".git", ".vibe", ".agents"):
            assert not (repo / name).exists()
            assert _paths(policy)[str(repo.resolve() / name)] is READ

    def test_the_workspace_base_applies_where_no_rule_covers_a_path(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{"~/.ssh": BLOCKED}]
        )

        assert access(policy, HOME / ".ssh" / "id_ed25519") is BLOCKED
        assert access(policy, REPO / "src") is READ_WRITE
        assert access(policy, REPO / ".git" / "HEAD") is READ
        assert access(policy, PurePosixPath("/tmp/build")) is READ_WRITE


class TestLayers:
    @pytest.mark.parametrize(
        ("lower", "higher", "path"),
        [
            pytest.param("~/x", "/home/me/x", HOME / "x", id="tilde-vs-absolute"),
            pytest.param("~/x", "~/x/", HOME / "x", id="trailing-slash"),
            pytest.param("./x", "x", REPO / "x", id="dot-relative-vs-relative"),
        ],
    )
    def test_the_highest_layer_wins_on_one_path_whatever_its_spelling(
        self, context: SandboxContext, lower: str, higher: str, path: PurePosixPath
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(), context=context, layers=[{lower: BLOCKED}, {higher: READ_WRITE}]
        )

        assert access(policy, path) is READ_WRITE

    def test_a_lower_rule_cannot_reopen_a_subfolder_of_a_higher_blocked_folder(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{"~/.ssh/key": READ_WRITE}, {"~/.ssh": BLOCKED}],
        )

        assert access(policy, HOME / ".ssh" / "key") is BLOCKED

    def test_a_higher_rule_opens_a_subfolder_of_a_lower_blocked_folder(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[{"~/.ssh": BLOCKED}, {"~/.ssh/known_hosts": READ_WRITE}],
        )

        assert access(policy, HOME / ".ssh" / "known_hosts") is READ_WRITE
        assert access(policy, HOME / ".ssh" / "id_ed25519") is BLOCKED

    def test_inside_the_highest_covering_layer_the_deepest_rule_wins(
        self, context: SandboxContext
    ) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[
                {"~/.ssh/known_hosts": BLOCKED},
                {"~/.ssh": BLOCKED, "~/.ssh/known_hosts": READ_WRITE},
            ],
        )

        assert access(policy, HOME / ".ssh" / "known_hosts") is READ_WRITE
        assert access(policy, HOME / ".ssh" / "config") is BLOCKED

    def test_every_layers_patterns_apply(self, context: SandboxContext) -> None:
        policy = resolve_sandbox_policy(
            _config(),
            context=context,
            layers=[
                {"**/.env": BLOCKED},
                {"**/.npmrc": BLOCKED},
                {"**/.env": BLOCKED, "**/id_*": BLOCKED},
            ],
        )

        assert policy.filesystem.blocked_patterns == ("**/.env", "**/.npmrc", "**/id_*")


class TestMergedSettings:
    def test_defaults_and_network_lists_come_from_the_merged_config(
        self, context: SandboxContext
    ) -> None:
        merged = SandboxConfig(
            filesystem=SandboxFilesystemConfig(default=BLOCKED),
            network=SandboxNetworkConfig(
                default=SandboxNetworkAccess.ALLOWED,
                allow=["github.com", "pypi.org"],
                deny=["ads.net"],
                allow_localhost=False,
            ),
        )

        policy = resolve_sandbox_policy(merged, context=context, layers=[])

        assert policy.filesystem.default is BLOCKED
        assert policy.network.default is SandboxNetworkAccess.ALLOWED
        assert policy.network.allow == ("github.com", "pypi.org")
        assert policy.network.deny == ("ads.net",)
        assert policy.network.allow_localhost is False


class TestWindowsPaths:
    def test_resolves_windows_paths_without_posix_entries(self) -> None:
        home = PureWindowsPath(r"C:\Users\me")
        repo = home / "repo"
        context = SandboxContext(
            project_roots=(repo,),
            home=home,
            tmpdir=home / r"AppData\Local\Temp",
            vibe_home=home / ".vibe",
        )
        merged = _config({
            r"~\.ssh": BLOCKED,
            "~/.cargo": READ_WRITE,
            r"shared\out": READ_WRITE,
            r"D:\data": READ_WRITE,
            "**/.env": BLOCKED,
        })

        policy = resolve_sandbox_policy(
            merged,
            context=context,
            layers=[merged.filesystem.rules, {r"C:\Users\me\.ssh": BLOCKED}],
        )

        writable = [
            r"C:\Users\me\repo",
            r"C:\Users\me\AppData\Local\Temp",
            r"C:\Users\me\.cargo",
            r"C:\Users\me\repo\shared\out",
            r"D:\data",
        ]
        assert _paths(policy) == {
            **dict.fromkeys(writable, READ_WRITE),
            **{f"{root}\\{name}": READ for root in writable for name in _PROTECTED},
            r"C:\Users\me\.vibe": READ,
            r"C:\Users\me\.ssh": BLOCKED,
        }
        assert policy.filesystem.blocked_patterns == ("**/.env",)
        query: PurePath = PureWindowsPath("c:/users/ME/.SSH/id_ed25519")
        assert access(policy, query) is BLOCKED
