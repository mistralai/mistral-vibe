"""Process-shared immutable asset caches and singleton plugin package stores.

Owned by ``ProcessServices`` (ADR 0019) so multiplexed channels and sessions
share parsed workspace assets, plugin tree digests, rendered prompt strings,
and ``PluginPackageStore`` instances without leaking across workspaces, trust
levels, or tests.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import os
from pathlib import Path
import threading
from typing import TYPE_CHECKING, Any

from cachetools import LRUCache

from vibe.core.agents.registry import (
    AgentFilesFingerprint,
    CachedAgentDiscovery,
    ValidationConfigFingerprint,
)
from vibe.core.plugins._content import (
    ScannedTreeItem,
    TreeStatFingerprint,
    digest_scanned_tree,
    scan_tree_with_paths,
    validate_readonly_tree_fingerprint,
)
from vibe.core.skills.manager import intern_skill_prompt
from vibe.core.skills.models import SkillScope
from vibe.core.tools.builtins.skill import (
    MAX_WALKED_SKILL_ENTRIES,
    SAMPLED_SKILL_FILES,
    SKIPPED_SKILL_DIR_NAMES,
    sample_skill_files as _sample_skill_files,
)

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe.plugins import (
        PluginPackageStore,
        PluginPackageStorePolicy,
    )

DEFAULT_MAX_WORKSPACES = 64


@dataclass(slots=True)
class _RootInitLock:
    lock: threading.Lock
    waiters: int = 0


class PluginPackageStores:
    """One ``PluginPackageStore`` per canonical ``storage_root`` in the process."""

    def __init__(self, *, policy: PluginPackageStorePolicy | None = None) -> None:
        self._lock = threading.Lock()
        self._policy = policy
        self._stores: dict[Path, PluginPackageStore] = {}
        self._root_locks: dict[Path, _RootInitLock] = {}

    def peek(self, storage_root: Path) -> PluginPackageStore | None:
        root = _canonical_root(storage_root)
        with self._lock:
            return self._stores.get(root)

    def get(self, storage_root: Path) -> PluginPackageStore:
        from mistralai_vibe_local_harness.vibe.plugins import PluginPackageStore

        root = _canonical_root(storage_root)
        with self._lock:
            existing = self._stores.get(root)
            if existing is not None:
                return existing
            entry = self._root_locks.get(root)
            if entry is None:
                entry = _RootInitLock(threading.Lock())
                self._root_locks[root] = entry
            entry.waiters += 1
        try:
            with entry.lock:
                with self._lock:
                    existing = self._stores.get(root)
                    if existing is not None:
                        return existing
                created = PluginPackageStore(root, policy=self._policy)
                with self._lock:
                    return self._stores.setdefault(root, created)
        finally:
            with self._lock:
                entry.waiters -= 1
                if entry.waiters == 0 and self._root_locks.get(root) is entry:
                    self._root_locks.pop(root, None)

    def clear(self) -> None:
        with self._lock:
            self._stores.clear()
            self._root_locks.clear()


class WorkspaceAssetsCache:
    """Bounded, stat-validated process cache for immutable workspace assets."""

    def __init__(self, *, max_workspaces: int = DEFAULT_MAX_WORKSPACES) -> None:
        if max_workspaces < 1:
            raise ValueError("max_workspaces must be positive")
        self._lock = threading.RLock()
        self._tree_digests: LRUCache[
            tuple[Path, frozenset[str]], tuple[TreeStatFingerprint, str]
        ] = LRUCache(maxsize=max(256, max_workspaces * 8))
        self._native_plugins: LRUCache[
            tuple[Path, SkillScope, frozenset[str]], tuple[TreeStatFingerprint, Any]
        ] = LRUCache(maxsize=max(256, max_workspaces * 8))
        self._sampled_skill_files: LRUCache[
            Path, tuple[TreeStatFingerprint, tuple[str, ...]]
        ] = LRUCache(maxsize=max(512, max_workspaces * 16))
        self._agent_discoveries: LRUCache[
            tuple[object, ...], tuple[AgentFilesFingerprint, CachedAgentDiscovery]
        ] = LRUCache(maxsize=max_workspaces)
        self._base_prompts: LRUCache[tuple[object, ...], str] = LRUCache(
            maxsize=max(128, max_workspaces * 2)
        )
        self._full_prompts: LRUCache[tuple[str, str, str], str] = LRUCache(
            maxsize=max(128, max_workspaces * 2)
        )
        self._active_scans = threading.local()

    def intern_prompt(self, text: str) -> str:
        return intern_skill_prompt(text)

    def digest_tree(
        self, root: Path, *, ignored_names: frozenset[str] = frozenset()
    ) -> str:
        resolved = root.resolve(strict=False)
        key = (resolved, ignored_names)
        with self._lock:
            cached = self._tree_digests.get(key)
        active: (
            dict[
                tuple[Path, frozenset[str]],
                tuple[TreeStatFingerprint, list[ScannedTreeItem]],
            ]
            | None
        ) = getattr(self._active_scans, "scans", None)
        if active is not None and key in active:
            current_fp, raw_items = active[key]
            if cached is not None and cached[0] == current_fp:
                return cached[1]
            computed = digest_scanned_tree(raw_items)
            with self._lock:
                self._tree_digests[key] = (current_fp, computed)
            return computed
        if cached is not None and validate_readonly_tree_fingerprint(
            resolved, cached[0]
        ):
            return cached[1]
        scanned = scan_tree_with_paths(resolved, ignored_names=ignored_names)
        assert scanned is not None
        current_fp, raw_items = scanned
        if cached is not None and current_fp == cached[0]:
            return cached[1]
        computed = digest_scanned_tree(raw_items)
        with self._lock:
            self._tree_digests[key] = (current_fp, computed)
        return computed

    def get_native_plugin_base[T](
        self,
        root: Path,
        scope: SkillScope,
        ignored_names: frozenset[str],
        loader: Callable[[], T],
        *,
        should_cache: Callable[[T], bool] | None = None,
    ) -> T:
        resolved = root.resolve(strict=False)
        key = (resolved, scope, ignored_names)
        with self._lock:
            cached = self._native_plugins.get(key)
        if cached is not None and validate_readonly_tree_fingerprint(
            resolved, cached[0]
        ):
            return cached[1]
        try:
            scanned = scan_tree_with_paths(resolved, ignored_names=ignored_names)
        except OSError:
            return loader()
        assert scanned is not None
        current_fp, raw_items = scanned
        if cached is not None and current_fp == cached[0]:
            return cached[1]
        scans: dict[
            tuple[Path, frozenset[str]],
            tuple[TreeStatFingerprint, list[ScannedTreeItem]],
        ] = getattr(self._active_scans, "scans", None) or {}
        self._active_scans.scans = scans
        scan_key = (resolved, ignored_names)
        previous = scans.get(scan_key)
        scans[scan_key] = (current_fp, raw_items)
        try:
            loaded = loader()
        finally:
            if previous is None:
                scans.pop(scan_key, None)
            else:
                scans[scan_key] = previous
        if should_cache is None or should_cache(loaded):
            with self._lock:
                self._native_plugins[key] = (current_fp, loaded)
        return loaded

    def sample_skill_files(self, skill_dir: Path | None) -> list[str]:
        if skill_dir is None:
            return []
        resolved = skill_dir.resolve(strict=False)
        with self._lock:
            cached = self._sampled_skill_files.get(resolved)
        if cached is not None and validate_readonly_tree_fingerprint(
            resolved, cached[0]
        ):
            return list(cached[1])
        return self._scan_and_cache_skill_files(skill_dir, resolved, cached)

    def _scan_and_cache_skill_files(
        self,
        skill_dir: Path,
        resolved: Path,
        cached: tuple[TreeStatFingerprint, tuple[str, ...]] | None,
    ) -> list[str]:
        try:
            if not (resolved / "SKILL.md").is_file():
                with self._lock:
                    self._sampled_skill_files.pop(resolved, None)
                return []
            scanned = scan_tree_with_paths(
                resolved,
                ignored_dir_names=SKIPPED_SKILL_DIR_NAMES,
                max_entries=MAX_WALKED_SKILL_ENTRIES,
            )
        except OSError:
            return _sample_skill_files(skill_dir)
        if scanned is None:
            with self._lock:
                self._sampled_skill_files.pop(resolved, None)
            return _sample_skill_files(resolved)
        current_fp, raw_items = scanned
        if cached is not None and current_fp == cached[0]:
            return list(cached[1])
        files = _sampled_from_items(resolved, raw_items)
        with self._lock:
            self._sampled_skill_files[resolved] = (current_fp, files)
        return list(files)

    def get_agents(
        self,
        search_paths: tuple[Path, ...],
        project_dirs: frozenset[Path],
        files_fingerprint: AgentFilesFingerprint,
        config_fingerprint: ValidationConfigFingerprint,
        loader: Callable[[], CachedAgentDiscovery],
        *,
        should_cache: Callable[[CachedAgentDiscovery], bool] | None = None,
    ) -> CachedAgentDiscovery:
        key: tuple[object, ...] = (search_paths, project_dirs, config_fingerprint)
        with self._lock:
            cached = self._agent_discoveries.get(key)
        if cached is not None and cached[0] == files_fingerprint:
            return cached[1]
        loaded = loader()
        if should_cache is None or should_cache(loaded):
            with self._lock:
                self._agent_discoveries[key] = (files_fingerprint, loaded)
        return loaded

    def get_base_prompt(
        self, key: tuple[object, ...], builder: Callable[[], str]
    ) -> str:
        with self._lock:
            cached = self._base_prompts.get(key)
            if cached is not None:
                return cached
        built = builder()
        with self._lock:
            existing = self._base_prompts.get(key)
            if existing is not None:
                return existing
            self._base_prompts[key] = built
            return built

    def intern_full_prompt(
        self,
        base: str,
        project_context: str,
        agents_md: str,
        builder: Callable[[], str],
    ) -> str:
        key = (base, project_context, agents_md)
        with self._lock:
            cached = self._full_prompts.get(key)
            if cached is not None:
                return cached
        built = builder()
        with self._lock:
            existing = self._full_prompts.get(key)
            if existing is not None:
                return existing
            self._full_prompts[key] = built
            return built

    def invalidate_path(self, path: Path | None = None) -> None:
        target: Path | None = None
        if path is not None:
            try:
                target = path.resolve(strict=False)
            except (OSError, RuntimeError):
                target = None
        with self._lock:
            if target is None:
                self._clear_mutable_caches()
                return
            for key in [k for k in self._tree_digests if _paths_overlap(k[0], target)]:
                self._tree_digests.pop(key, None)
            for key in [
                k for k in self._native_plugins if _paths_overlap(k[0], target)
            ]:
                self._native_plugins.pop(key, None)
            for key in [
                k for k in self._sampled_skill_files if _paths_overlap(k, target)
            ]:
                self._sampled_skill_files.pop(key, None)
            for key in [
                k
                for k in self._agent_discoveries
                if isinstance(k[0], tuple)
                and any(
                    isinstance(root, Path) and _paths_overlap(root, target)
                    for root in k[0]
                )
            ]:
                self._agent_discoveries.pop(key, None)

    def _clear_mutable_caches(self) -> None:
        self._tree_digests.clear()
        self._native_plugins.clear()
        self._sampled_skill_files.clear()
        self._agent_discoveries.clear()

    def clear(self) -> None:
        with self._lock:
            self._clear_mutable_caches()
            self._base_prompts.clear()
            self._full_prompts.clear()


def _sampled_from_items(
    resolved: Path, raw_items: list[ScannedTreeItem]
) -> tuple[str, ...]:
    files: list[str] = []
    for _relative, kind, child_path, _target in raw_items:
        if child_path.name == "SKILL.md":
            continue
        if kind == "f":
            files.append(str(child_path.relative_to(resolved)))
        elif kind == "l":
            try:
                if not child_path.is_dir():
                    files.append(str(child_path.relative_to(resolved)))
            except OSError:
                files.append(str(child_path.relative_to(resolved)))
    return tuple(sorted(files)[:SAMPLED_SKILL_FILES])


def _canonical_root(path: Path) -> Path:
    return Path(os.path.abspath(os.path.expanduser(path))).resolve(strict=False)


def _paths_overlap(root: Path, changed: Path) -> bool:
    return changed.is_relative_to(root) or root.is_relative_to(changed)


__all__ = ["DEFAULT_MAX_WORKSPACES", "PluginPackageStores", "WorkspaceAssetsCache"]
