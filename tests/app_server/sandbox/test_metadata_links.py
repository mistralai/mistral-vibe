from __future__ import annotations

from pathlib import Path
import sys
import tempfile

import pytest

from vibe.app_server.sandbox import (
    FileSystemAccessMode,
    FileSystemSandboxEntry,
    FileSystemSandboxPolicy,
)


def _writable(*roots: Path) -> FileSystemSandboxPolicy:
    return FileSystemSandboxPolicy.restricted(
        tuple(
            FileSystemSandboxEntry(root, FileSystemAccessMode.WRITE) for root in roots
        )
    )


@pytest.mark.parametrize("name", [".git", ".agents", ".vibe"])
@pytest.mark.parametrize("existing", [False, True])
def test_metadata_link_protects_another_writable_tree(
    tmp_path: Path, name: str, existing: bool
) -> None:
    project = tmp_path / "project"
    other = tmp_path / "other"
    project.mkdir()
    other.mkdir()
    target = other / "state"
    if existing:
        target.mkdir()
    (project / name).symlink_to(target, target_is_directory=True)
    policy = _writable(project, other)

    assert not policy.can_write_path(project / name, project)
    assert not policy.can_write_path(target, project)
    assert not policy.can_write_path(target / "file", project)
    assert policy.can_write_path(other / "sibling", project)
    assert target.exists() == existing


def test_metadata_link_only_protects_project_entry_under_writable_parent(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / ".vibe").symlink_to("state", target_is_directory=True)

    assert _writable(project).can_write_path(project, project)
    policy = _writable(tmp_path)
    assert policy.can_write_path(tmp_path, project)
    assert not policy.can_write_path(project, project)
    assert policy.can_write_path(project / "src", project)


def test_relative_link_chain_protects_every_hop(tmp_path: Path) -> None:
    target = tmp_path / "state"
    target.mkdir()
    hop = tmp_path / "current"
    hop.symlink_to("state", target_is_directory=True)
    (tmp_path / ".vibe").symlink_to("current", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(hop, tmp_path)
    assert not policy.can_write_path(hop / "config", tmp_path)
    assert not policy.can_write_path(target / "config", tmp_path)
    assert policy.can_write_path(tmp_path / "source", tmp_path)


def test_link_prefix_is_not_a_subtree_exclusion(tmp_path: Path) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    link = tmp_path / "alias"
    link.symlink_to(shared, target_is_directory=True)
    (tmp_path / ".agents").symlink_to("alias/skills", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(link, tmp_path)
    assert not policy.can_write_path(shared / "skills", tmp_path)
    assert policy.can_write_path(shared / "code", tmp_path)
    assert policy.can_write_path(link / "code", tmp_path)


def test_parent_component_is_evaluated_after_following_links(tmp_path: Path) -> None:
    nested = tmp_path / "actual" / "nested"
    nested.mkdir(parents=True)
    (tmp_path / "jump").symlink_to(nested, target_is_directory=True)
    (tmp_path / ".vibe").symlink_to("jump/../settings", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(nested.parent / "settings", tmp_path)
    assert not policy.can_write_path(nested, tmp_path)
    assert policy.can_write_path(nested / "file", tmp_path)
    assert policy.can_write_path(tmp_path / "settings", tmp_path)


def test_repeated_link_is_not_a_cycle(tmp_path: Path) -> None:
    (tmp_path / "here").symlink_to(".", target_is_directory=True)
    (tmp_path / ".agents").symlink_to("here/here/skills", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(tmp_path / "skills" / "file", tmp_path)
    assert policy.can_write_path(tmp_path / "notes", tmp_path)


def test_a_cycle_protects_the_links_without_blocking_siblings(tmp_path: Path) -> None:
    link = tmp_path / ".vibe"
    hop = tmp_path / "hop"
    link.symlink_to(hop, target_is_directory=True)
    hop.symlink_to(link, target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(link, tmp_path)
    assert not policy.can_write_path(hop, tmp_path)
    assert policy.can_write_path(tmp_path / "ordinary", tmp_path)


def test_another_link_into_metadata_does_not_reopen_it(tmp_path: Path) -> None:
    alias = tmp_path / "link"
    alias.symlink_to(".git", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(alias / "config", tmp_path)


@pytest.mark.parametrize("marker", [".git", ".vibe"])
def test_double_slash_metadata_target_is_protected(tmp_path: Path, marker: str) -> None:
    target = tmp_path.resolve() / "storage"
    target.mkdir()
    if target.anchor != "/":
        pytest.skip("Double-slash POSIX anchor")
    if marker == ".git":
        (tmp_path / marker).write_text(f"gitdir: /{target}\n", encoding="utf-8")
    else:
        (tmp_path / marker).symlink_to(f"/{target}", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(target / "config", tmp_path)
    assert policy.can_write_path(tmp_path / "ordinary", tmp_path)


def test_a_nested_grant_cannot_reopen_a_link_target(tmp_path: Path) -> None:
    target = tmp_path / "state"
    nested = target / "nested"
    nested.mkdir(parents=True)
    (tmp_path / ".agents").symlink_to(target, target_is_directory=True)
    policy = _writable(tmp_path, nested)

    assert not policy.can_write_path(nested / "entry", tmp_path)
    assert policy.can_write_path(tmp_path / "ordinary", tmp_path)


@pytest.mark.parametrize("relative_link", [False, True])
def test_worktree_pointer_through_a_directory_alias(
    tmp_path: Path, relative_link: bool
) -> None:
    worktree = tmp_path / "checkout"
    worktree.mkdir()
    storage = tmp_path / "storage"
    sub = storage / "sub"
    admin = sub / "admin"
    admin.mkdir(parents=True)
    alias = (worktree if relative_link else tmp_path) / "alias"
    alias.symlink_to(
        "../storage/sub" if relative_link else sub, target_is_directory=True
    )
    pointer = (alias / "admin").relative_to(worktree, walk_up=True)
    (worktree / ".git").write_text(f"gitdir: {pointer}\n", encoding="utf-8")
    policy = _writable(tmp_path, worktree)

    assert policy.can_write_path(worktree, worktree)
    assert not policy.can_write_path(alias, worktree)
    assert not policy.can_write_path(storage, worktree)
    assert not policy.can_write_path(sub, worktree)
    assert not policy.can_write_path(admin / "HEAD", worktree)
    assert policy.can_write_path(storage / "ordinary", worktree)


@pytest.mark.parametrize("pointer", ["gitdir", "commondir"])
@pytest.mark.parametrize("directory", [False, True])
def test_git_pointer_prefix_cannot_be_replaced(
    tmp_path: Path, pointer: str, directory: bool
) -> None:
    prefix = tmp_path / "storage"
    if directory:
        prefix.mkdir()
    else:
        prefix.touch()
    marker = tmp_path / ".git"
    if pointer == "gitdir":
        marker.write_text("gitdir: storage/admin\n", encoding="utf-8")
    else:
        marker.mkdir()
        (marker / "commondir").write_text("../storage/admin\n", encoding="utf-8")
    policy = _writable(tmp_path)

    assert not policy.can_write_path(prefix, tmp_path)
    assert policy.can_write_path(tmp_path / "ordinary", tmp_path)
    if directory:
        assert policy.can_write_path(prefix / "ordinary", tmp_path)


def test_alias_of_the_filesystem_root_is_not_a_writable_root(tmp_path: Path) -> None:
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path.anchor, target_is_directory=True)
    policy = _writable(alias)

    with pytest.raises(ValueError, match="root"):
        policy.get_writable_roots(tmp_path)
    assert not policy.can_write_path(alias / "file", tmp_path)


def test_write_projection_distinguishes_link_and_target(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    actual = root / "state"
    actual.mkdir()
    alias = root / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    (root / ".agents").symlink_to("alias/skills", target_is_directory=True)
    policy = _writable(root)

    (grant,) = policy.get_writable_roots(root)

    assert alias in grant.protected_entries
    assert actual / "skills" in grant.read_only_subpaths
    assert grant.is_path_writable(actual / "ordinary")
    assert not grant.is_path_writable(actual / "skills" / "entry")


def test_unreadable_link_does_not_return_partial_write_grants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    link = root / ".vibe"
    link.symlink_to("storage", target_is_directory=True)
    readlink = Path.readlink

    def refuse(path: Path) -> Path:
        if path == link:
            raise PermissionError(path)
        return readlink(path)

    monkeypatch.setattr(Path, "readlink", refuse)
    policy = _writable(root, root / "storage")
    with pytest.raises(PermissionError):
        policy.get_writable_roots(root)
    assert not policy.can_write_path(root / "storage" / "config", root)


def test_overlong_chain_does_not_grant_writes(tmp_path: Path) -> None:
    link = tmp_path / ".agents"
    for index in range(42):
        target = tmp_path / str(index)
        link.symlink_to(target, target_is_directory=True)
        link = target
    policy = _writable(tmp_path)

    with pytest.raises(OSError, match="Too many links"):
        policy.get_writable_roots(tmp_path)
    assert not policy.can_write_path(link, tmp_path)


def test_link_inside_metadata_cannot_turn_the_source_into_a_grant(
    tmp_path: Path,
) -> None:
    marker = tmp_path / ".vibe"
    marker.mkdir()
    link = marker / "config"
    link.symlink_to(tmp_path / "settings")
    target = tmp_path / "src"
    target.mkdir()
    directory = marker / "dir"
    directory.symlink_to(target, target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(link, tmp_path)
    assert not policy.can_write_path(directory / "file", tmp_path)
    assert policy.can_write_path(target / "file", tmp_path)


@pytest.mark.parametrize("directory", [False, True])
def test_metadata_link_prefix_cannot_be_replaced(
    tmp_path: Path, directory: bool
) -> None:
    prefix = tmp_path / "storage"
    if directory:
        prefix.mkdir()
    else:
        prefix.touch()
    (tmp_path / ".vibe").symlink_to("storage/skills", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(prefix, tmp_path)
    assert policy.can_write_path(tmp_path / "ordinary", tmp_path)
    if directory:
        assert policy.can_write_path(prefix / "ordinary", tmp_path)


def test_missing_link_prefix_is_protected_without_creating_it(tmp_path: Path) -> None:
    (tmp_path / ".vibe").symlink_to("missing/state", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(tmp_path / "missing", tmp_path)
    assert not policy.can_write_path(tmp_path / "missing/state/config", tmp_path)
    assert not (tmp_path / "missing").exists()


def test_linked_common_pointer_protects_its_file_and_directory(tmp_path: Path) -> None:
    git = tmp_path / ".git"
    git.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    pointer = tmp_path / "pointer"
    pointer.write_text("../shared\n", encoding="utf-8")
    (git / "commondir").symlink_to(pointer)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(pointer, tmp_path)
    assert not policy.can_write_path(shared / "config", tmp_path)
    assert policy.can_write_path(tmp_path / "other", tmp_path)


@pytest.mark.parametrize(
    "access", [FileSystemAccessMode.READ, FileSystemAccessMode.DENY]
)
def test_literal_link_rule_does_not_restrict_the_destination(
    tmp_path: Path, access: FileSystemAccessMode
) -> None:
    target = tmp_path / "src"
    target.mkdir()
    alias = tmp_path / "link"
    alias.symlink_to(target, target_is_directory=True)
    policy = FileSystemSandboxPolicy((
        FileSystemSandboxEntry(tmp_path, FileSystemAccessMode.WRITE),
        FileSystemSandboxEntry(alias, access),
    ))

    assert not policy.can_write_path(alias / "file", tmp_path)
    assert policy.can_write_path(target / "file", tmp_path)
    (grant,) = policy.get_writable_roots(tmp_path)
    assert not grant.is_path_writable(grant.root / "link/file")


def test_macos_excluded_link_keeps_its_restriction_through_case_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    target = tmp_path / "src"
    target.mkdir()
    alias = tmp_path / "LINK"
    alias.symlink_to(target, target_is_directory=True)
    policy = FileSystemSandboxPolicy((
        FileSystemSandboxEntry(tmp_path, FileSystemAccessMode.WRITE),
        FileSystemSandboxEntry(tmp_path / "link", FileSystemAccessMode.DENY),
    ))

    assert not policy.can_write_path(alias / "file", tmp_path)
    assert policy.can_write_path(target / "file", tmp_path)


def test_trailing_parent_step_checks_the_destination(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.mkdir()
    policy = FileSystemSandboxPolicy((
        FileSystemSandboxEntry(tmp_path, FileSystemAccessMode.WRITE),
        FileSystemSandboxEntry(blocked, FileSystemAccessMode.DENY),
    ))

    assert policy.can_write_path(Path("blocked/.."), tmp_path)
    assert not policy.can_write_path(Path("blocked/sub/.."), tmp_path)


@pytest.mark.parametrize("grant", ["alias", "alias/src", "project/.agents/skills"])
def test_symlinked_writable_root_is_refused(tmp_path: Path, grant: str) -> None:
    project = tmp_path / "project"
    (project / "src").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(project, target_is_directory=True)
    (tmp_path / "state" / "skills").mkdir(parents=True)
    (project / ".agents").symlink_to(tmp_path / "state", target_is_directory=True)
    policy = _writable(project, tmp_path / grant)

    with pytest.raises(ValueError, match="symlink"):
        policy.get_writable_roots(project)
    for path in (project / "src/file", tmp_path / grant / "file"):
        assert not policy.can_write_path(path, project)


def test_symlinked_project_inheriting_parent_writes_is_refused(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(project, target_is_directory=True)
    policy = _writable(tmp_path)

    with pytest.raises(ValueError, match="symlink"):
        policy.get_writable_roots(tmp_path, (alias,))
    assert not policy.can_write_path(project / ".git" / "config", tmp_path, (alias,))
    assert policy.can_write_path(project / "src", tmp_path, (project,))


def test_top_level_alias_matches_physical_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path.resolve()
    alias = Path(base.anchor) / "test-system-alias"
    is_symlink = Path.is_symlink
    resolve = Path.resolve

    def resolve_alias(path: Path, strict: bool = False) -> Path:
        if path.is_relative_to(alias):
            path = base / path.relative_to(alias)
        return resolve(path, strict=strict)

    monkeypatch.setattr(
        Path, "is_symlink", lambda path: path == alias or is_symlink(path)
    )
    monkeypatch.setattr(Path, "resolve", resolve_alias)
    project = alias / "project"
    policy = _writable(project)

    (grant,) = policy.get_writable_roots(project)
    assert grant.root == base / "project"
    assert policy.can_write_path(base / "project/file", project)
    assert not policy.can_write_path(project / ".git/config", project)


@pytest.mark.skipif(
    not Path("/tmp").is_symlink(), reason="Needs /tmp to be a system alias"
)
def test_top_level_system_alias_stays_writable() -> None:
    with tempfile.TemporaryDirectory(dir="/tmp") as raw:
        project = Path(raw)
        policy = _writable(project)

        (grant,) = policy.get_writable_roots(project)
        assert grant.root == project.resolve()
        for root in (project, project.resolve()):
            assert policy.can_write_path(root / "file", project)
            assert not policy.can_write_path(root / ".git" / "config", project)


def test_dangling_metadata_link_keeps_siblings_writable(tmp_path: Path) -> None:
    (tmp_path / ".agents").symlink_to("missing/state", target_is_directory=True)
    policy = _writable(tmp_path)

    assert not policy.can_write_path(tmp_path / ".agents/config", tmp_path)
    assert not policy.can_write_path(tmp_path / "missing", tmp_path)
    assert policy.can_write_path(tmp_path / "missing/other", tmp_path)
    assert not (tmp_path / "missing").exists()


def test_junctions_are_links_for_roots_and_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    junction = root / ".vibe"
    junction.mkdir()
    target = root / "settings"
    target.mkdir()
    readlink = Path.readlink
    monkeypatch.setattr(Path, "is_junction", lambda path: path == junction)
    monkeypatch.setattr(
        Path, "readlink", lambda path: target if path == junction else readlink(path)
    )

    with pytest.raises(ValueError, match="symlink"):
        _writable(junction / "skills").get_writable_roots(root)
    policy = _writable(root)
    assert not policy.can_write_path(target / "config", root)
    assert policy.can_write_path(root / "ordinary", root)


def test_uninspectable_root_refuses_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path.resolve()
    lstat = Path.lstat

    def inspect(path: Path):
        if path == root:
            raise PermissionError(path)
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", inspect)
    policy = _writable(root)
    with pytest.raises(PermissionError):
        policy.get_writable_roots(root)
    assert not policy.can_write_path(root / "file", root)
