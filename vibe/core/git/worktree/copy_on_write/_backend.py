"""Platform backend protocol for copy-on-write worktree cloning."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol


class CopyOnWriteStrategy(Protocol):
    def populate(
        self,
        template_path: Path,
        target: Path,
        template_index: Path,
        target_index: Path,
    ) -> None: ...


class CopyOnWriteBackend(Protocol):
    def probe(self, scratch: Path) -> CopyOnWriteStrategy | None: ...

    def prepare_template(self, path: Path) -> None: ...

    def flush_template(self, path: Path) -> None: ...

    def remove_tree(self, path: Path) -> None: ...
