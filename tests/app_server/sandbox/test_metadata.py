from __future__ import annotations

from pathlib import Path
import sys

from git import Repo
import pytest

from vibe.app_server.sandbox import (
    FileSystemAccessMode,
    FileSystemSandboxEntry,
    FileSystemSandboxPolicy,
    FileSystemSpecialPath,
)

WRITE = FileSystemAccessMode.WRITE
DENY = FileSystemAccessMode.DENY
PROJECT_WRITE = FileSystemSandboxEntry(FileSystemSpecialPath.project_roots(), WRITE)


@pytest.mark.parametrize("name", [".git", ".vibe", ".agents"])
@pytest.mark.parametrize("existing", [True, False], ids=["existing", "missing"])
def test_metadata_is_read_only_at_each_writable_root(
    tmp_path: Path, name: str, existing: bool
) -> None:
    roots = (tmp_path / "first", tmp_path / "second")
    extra = tmp_path / "extra"
    policy = FileSystemSandboxPolicy.restricted((
        PROJECT_WRITE,
        FileSystemSandboxEntry(extra, WRITE),
    ))

    for root in (*roots, extra):
        root.mkdir()
        metadata = root / name
        if existing:
            metadata.mkdir()
            (metadata / "config").touch()

        assert policy.can_write_path(root / f"{name}-copy", tmp_path, roots)
        assert policy.can_write_path(root / "src" / name / "config", tmp_path, roots)
        for path in (metadata, metadata / "config"):
            assert policy.can_read_path(path, tmp_path, roots)
            assert not policy.can_write_path(path, tmp_path, roots)


def test_broad_write_does_not_reopen_metadata_of_nested_roots(tmp_path: Path) -> None:
    roots = (tmp_path, tmp_path / "nested")
    extra = tmp_path / "extra"
    policy = FileSystemSandboxPolicy.restricted((
        PROJECT_WRITE,
        FileSystemSandboxEntry(extra, WRITE),
    ))

    for root in (roots[1], extra):
        assert policy.can_write_path(root / "notes", tmp_path, roots)
        assert not policy.can_write_path(root / ".git" / "config", tmp_path, roots)


@pytest.mark.parametrize("project_write", [False, True])
def test_explicit_writes_cannot_reopen_metadata(
    tmp_path: Path, project_write: bool
) -> None:
    vibe = tmp_path / ".vibe"
    skills = tmp_path / ".agents" / "skills"
    policy = FileSystemSandboxPolicy.restricted((
        *((PROJECT_WRITE,) if project_write else ()),
        FileSystemSandboxEntry(vibe, WRITE),
        FileSystemSandboxEntry(skills, WRITE),
    ))

    assert not policy.can_write_path(vibe, tmp_path)
    assert not policy.can_write_path(vibe / "config.toml", tmp_path)
    assert not policy.can_write_path(skills / "example", tmp_path)
    assert not policy.can_write_path(skills.parent, tmp_path)
    assert not policy.can_write_path(skills.parent / "other", tmp_path)
    assert not policy.can_write_path(tmp_path / ".git", tmp_path)


def test_metadata_protection_preserves_deny(tmp_path: Path) -> None:
    git = tmp_path / ".git"
    policy = FileSystemSandboxPolicy.restricted((
        PROJECT_WRITE,
        FileSystemSandboxEntry(git, DENY),
    ))

    assert not policy.can_read_path(git / "config", tmp_path)
    assert not policy.can_write_path(git / "config", tmp_path)


@pytest.mark.parametrize("absolute", [True, False], ids=["absolute", "relative"])
def test_worktree_gitdir_is_read_only(tmp_path: Path, absolute: bool) -> None:
    worktree = tmp_path / "projects" / "worktree"
    worktree.mkdir(parents=True)
    storage = tmp_path / "storage"
    gitdir = storage / "admin"
    gitdir.mkdir(parents=True)
    target = gitdir if absolute else gitdir.relative_to(worktree, walk_up=True)
    (worktree / ".git").write_text(f"gitdir: {target}\n", encoding="utf-8")
    policy = FileSystemSandboxPolicy.restricted((
        PROJECT_WRITE,
        FileSystemSandboxEntry(storage, WRITE),
        FileSystemSandboxEntry(worktree.parent, WRITE),
    ))

    assert policy.can_write_path(worktree, worktree)
    assert policy.can_write_path(worktree.parent, worktree)
    assert policy.can_write_path(storage / "notes", worktree)
    assert policy.can_read_path(gitdir / "HEAD", worktree)
    assert not policy.can_write_path(gitdir / "HEAD", worktree)
    assert not policy.can_write_path(worktree / ".git", worktree)


def test_worktree_commondir_in_another_root_is_read_only(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    storage = tmp_path / "storage"
    common = storage / "repository"
    gitdir = common / "worktrees" / "feature"
    gitdir.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    relative = common.relative_to(gitdir, walk_up=True)
    (gitdir / "commondir").write_text(f"{relative}\n", encoding="utf-8")
    roots = (worktree, storage)
    policy = FileSystemSandboxPolicy.restricted((PROJECT_WRITE,))

    assert policy.can_write_path(storage / "notes", tmp_path, roots)
    assert policy.can_read_path(common / "config", tmp_path, roots)
    assert not policy.can_write_path(common / "config", tmp_path, roots)


@pytest.mark.parametrize("name", [" docs", "docs "])
def test_git_pointer_preserves_path_spaces(tmp_path: Path, name: str) -> None:
    # Git's write_worktree_linking_files writes one separator before the path.
    (tmp_path / ".git").write_bytes(f"gitdir: {name}\r\n".encode())
    policy = FileSystemSandboxPolicy((PROJECT_WRITE,))

    assert policy.can_write_path(tmp_path / "docs/new", tmp_path)
    assert not policy.can_write_path(tmp_path / name / "HEAD", tmp_path)


@pytest.mark.parametrize("prefix", ["not-gitdir: ", "gitdir:"])
def test_non_pointer_git_file_does_not_protect_unrelated_paths(
    tmp_path: Path, prefix: str
) -> None:
    git = tmp_path / ".git"
    other = tmp_path / "other"
    other.mkdir()
    git.write_text(f"{prefix}{other}\n", encoding="utf-8")
    policy = FileSystemSandboxPolicy.restricted((PROJECT_WRITE,))

    assert policy.can_write_path(other / "config", tmp_path)
    assert not policy.can_write_path(git, tmp_path)


def test_a_broad_grant_keeps_each_project_marker_read_only(tmp_path: Path) -> None:
    projects = (tmp_path / "a", tmp_path / "b")
    policy = FileSystemSandboxPolicy((FileSystemSandboxEntry(tmp_path, WRITE),))

    (grant,) = policy.get_writable_roots(tmp_path, projects)
    for project in projects:
        assert project.resolve() / ".git" in grant.read_only_subpaths
        assert not policy.can_write_path(project / ".vibe", tmp_path, projects)
        assert policy.can_write_path(project / "src", tmp_path, projects)


def test_read_only_and_denied_subtrees_are_excluded_from_the_parent(
    tmp_path: Path,
) -> None:
    policy = FileSystemSandboxPolicy((
        PROJECT_WRITE,
        FileSystemSandboxEntry(Path("docs"), FileSystemAccessMode.READ),
        FileSystemSandboxEntry(Path("blocked"), WRITE),
        FileSystemSandboxEntry(Path("blocked"), DENY),
        FileSystemSandboxEntry(Path("docs/build"), WRITE),
    ))
    parent, nested = policy.get_writable_roots(tmp_path)

    assert not parent.is_path_writable(parent.root / "blocked" / "key")
    assert not parent.is_path_writable(parent.root / "docs" / "file")
    assert nested.is_path_writable(parent.root / "docs/build" / "file")
    assert not nested.is_path_writable(nested.root / ".git")
    assert policy.can_write_path(Path("docs/build/file"), tmp_path)


def test_explicit_grants_cannot_reopen_worktree_storage(tmp_path: Path) -> None:
    common = tmp_path / "storage"
    admin = common / "worktrees" / "feature"
    admin.mkdir(parents=True)
    (tmp_path / ".git").write_text(
        "gitdir: storage/worktrees/feature\n", encoding="utf-8"
    )
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    policy = FileSystemSandboxPolicy((
        PROJECT_WRITE,
        FileSystemSandboxEntry(common, WRITE),
        FileSystemSandboxEntry(admin, WRITE),
        FileSystemSandboxEntry(admin / "hooks", WRITE),
    ))

    assert not policy.can_write_path(admin / "hooks/pre-commit", tmp_path)
    assert policy.can_write_path(tmp_path / "src", tmp_path)
    assert not policy.can_write_path(common / "config", tmp_path)
    assert not policy.can_write_path(admin.parent, tmp_path)
    assert not policy.can_write_path(admin, tmp_path)
    assert not policy.can_write_path(admin / "HEAD", tmp_path)
    assert not policy.can_write_path(tmp_path / ".git", tmp_path)


def test_real_git_worktree(tmp_path: Path) -> None:
    repo = Repo.init(tmp_path / "main", initial_branch="main")
    with repo.config_writer() as config:
        config.set_value("user", "name", "Tester")
        config.set_value("user", "email", "tester@example.org")
    repo.git.commit("--allow-empty", "-m", "initial")
    worktree = tmp_path / "feature"
    repo.git.worktree("add", "--detach", str(worktree), "HEAD")
    checkout = Repo(worktree)
    policy = FileSystemSandboxPolicy((FileSystemSandboxEntry(tmp_path, WRITE),))

    assert policy.can_write_path(worktree / "file", worktree)
    assert not policy.can_write_path(Path(checkout.git_dir) / "HEAD", worktree)
    assert not policy.can_write_path(Path(repo.git_dir) / "config", worktree)
    assert policy.can_write_path(tmp_path / "main/src", worktree)


def test_no_write_grants_produce_no_writable_roots(tmp_path: Path) -> None:
    assert FileSystemSandboxPolicy().get_writable_roots(tmp_path) == ()


def test_grant_on_worktree_pointer_does_not_grant_git_storage(tmp_path: Path) -> None:
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    marker = worktree / ".git"
    admin = tmp_path / "storage" / "admin"
    admin.mkdir(parents=True)
    shared = tmp_path / "storage" / "shared"
    shared.mkdir()
    marker.write_text("gitdir: ../storage/admin\n", encoding="utf-8")
    (admin / "commondir").write_text("../shared\n", encoding="utf-8")
    policy = FileSystemSandboxPolicy((
        FileSystemSandboxEntry(tmp_path, WRITE),
        FileSystemSandboxEntry(marker, WRITE),
    ))

    assert not policy.can_write_path(marker, worktree)
    assert not policy.can_write_path(admin / "HEAD", worktree)
    assert not policy.can_write_path(shared / "config", worktree)
    assert policy.can_write_path(shared.parent / "notes", worktree)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_exclusion_case_matching_includes_the_root_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    project = tmp_path.resolve() / "code"
    policy = FileSystemSandboxPolicy((
        PROJECT_WRITE,
        FileSystemSandboxEntry(project.with_name("Code") / "private", DENY),
    ))
    path = project / "private/file"
    distinct = platform == "linux" and Path("a") != Path("A")

    (root,) = policy.get_writable_roots(project)
    assert root.is_path_writable(path) is distinct
    assert policy.can_write_path(path, project) is distinct
    assert policy.can_write_path(project / "ordinary", project)


@pytest.mark.parametrize("duplicate", [False, True])
def test_nested_grant_must_match_every_excluded_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, duplicate: bool
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    project = tmp_path.resolve() / "code"
    private = project / "Private"
    public = private / "public"
    entries = [PROJECT_WRITE, FileSystemSandboxEntry(private, DENY)]
    if duplicate:
        entries.append(FileSystemSandboxEntry(project / "private", DENY))
    entries.append(FileSystemSandboxEntry(public, WRITE))
    policy = FileSystemSandboxPolicy(tuple(entries))

    assert policy.can_write_path(public / "file", project) is (
        not duplicate or Path("a") == Path("A")
    )
    assert not policy.can_write_path(project / "private/other", project)
    if Path("a") != Path("A"):
        assert not policy.can_write_path(project / "private/public/file", project)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
@pytest.mark.parametrize("existing", [False, True])
def test_metadata_case_matching_only_restricts_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, existing: bool
) -> None:
    monkeypatch.setattr(sys, "platform", platform)
    if existing:
        (tmp_path / ".git").mkdir()
    policy = FileSystemSandboxPolicy((PROJECT_WRITE,))
    (root,) = policy.get_writable_roots(tmp_path)
    alternate = root.root / ".GIT/config"
    distinct = platform == "linux" and Path("a") != Path("A")
    assert root.is_path_writable(alternate) is distinct
    assert policy.can_write_path(alternate, tmp_path) is distinct
    assert policy.can_write_path(tmp_path / ".GIT-copy/file", tmp_path)
    narrow = FileSystemSandboxPolicy((FileSystemSandboxEntry(tmp_path / "src", WRITE),))
    assert narrow.can_write_path(tmp_path / "SRC/file", tmp_path) is (
        Path("a") == Path("A")
    )


@pytest.mark.parametrize("grant_parent", [False, True])
def test_common_ancestor_keeps_worktree_storage_read_only(
    tmp_path: Path, grant_parent: bool
) -> None:
    checkout = tmp_path / "checkout"
    admin = checkout / "admin"
    admin.mkdir(parents=True)
    (checkout / ".git").write_text("gitdir: admin\n", encoding="utf-8")
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    grant = FileSystemSandboxEntry(tmp_path, WRITE) if grant_parent else PROJECT_WRITE
    policy = FileSystemSandboxPolicy((grant,))

    assert not policy.can_write_path(admin / "HEAD", checkout)
    assert not policy.can_write_path(checkout / "src", checkout)


@pytest.mark.parametrize("alternate", ["Café", "cafe\u0301"])
def test_macos_common_grant_covering_checkout_keeps_git_storage_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alternate: str
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    common = tmp_path / "café"
    checkout = tmp_path / alternate / "checkout"
    admin = common / "worktrees" / "feature"
    checkout.mkdir(parents=True)
    admin.mkdir(parents=True)
    (checkout / ".git").write_text(f"gitdir: {admin}\n", encoding="utf-8")
    (admin / "commondir").write_text("../..\n", encoding="utf-8")
    policy = FileSystemSandboxPolicy((
        PROJECT_WRITE,
        FileSystemSandboxEntry(common, WRITE),
    ))

    assert not policy.can_write_path(checkout / "src", checkout)
    assert not policy.can_write_path(admin / "HEAD", checkout)


@pytest.mark.parametrize("alternate", ["Café", "cafe\u0301"])
@pytest.mark.parametrize("scope", ["parent", "project", "child"])
def test_macos_rejects_inconsistent_project_spelling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alternate: str, scope: str
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    project = tmp_path / "café" / "app"
    alias = tmp_path / alternate / "app"
    if alias == project:
        return  # Windows paths already compare case-insensitively.
    grant = {"parent": alias.parent, "project": alias, "child": alias / "src"}[scope]
    policy = FileSystemSandboxPolicy((FileSystemSandboxEntry(grant, WRITE),))

    with pytest.raises(ValueError, match="spelling"):
        policy.get_writable_roots(project)
    assert not policy.can_write_path(alias / "src/file", project)
    assert not policy.can_write_path(alias / ".git/config", project)


def test_macos_alternate_read_rule_cannot_reopen_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    alias = tmp_path / ".GIT"
    policy = FileSystemSandboxPolicy((
        PROJECT_WRITE,
        FileSystemSandboxEntry(alias, FileSystemAccessMode.READ),
        FileSystemSandboxEntry(alias / "hooks", WRITE),
    ))

    assert not policy.can_write_path(alias / "hooks/pre-commit", tmp_path)
    assert policy.can_write_path(tmp_path / "src", tmp_path)


@pytest.mark.parametrize("alternate", [".GIT", "Private", "prive\u0301"])
def test_macos_excluded_spelling_is_not_projected_as_a_write_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, alternate: str
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    project = tmp_path.resolve()
    policy = FileSystemSandboxPolicy((
        PROJECT_WRITE,
        FileSystemSandboxEntry(project / "private", DENY),
        FileSystemSandboxEntry(project / "privé", DENY),
        FileSystemSandboxEntry(project / alternate, WRITE),
    ))

    assert not policy.can_write_path(project / alternate / "file", project)
    assert [root.root for root in policy.get_writable_roots(project)] == [project]


def test_macos_link_target_matches_equivalent_unicode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    (tmp_path / ".vibe").symlink_to("café", target_is_directory=True)
    policy = FileSystemSandboxPolicy((PROJECT_WRITE,))

    assert not policy.can_write_path(tmp_path / "cafe\u0301/config", tmp_path)
    assert policy.can_write_path(tmp_path / "cafe/config", tmp_path)
