from __future__ import annotations

import asyncio
import copy
from pathlib import Path

from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.layers._base import BaseTomlConfigLayer
from vibe.core.config.models import normalize_mcp_server_name
from vibe.core.paths._vibe_home import VIBE_HOME
from vibe.core.trusted_folders import TrustedFoldersManager, trusted_folders_manager
from vibe.utils.session_environment import fallback_cwd


def layer_declares_mcp_server(layer: ConfigLayer[RawConfig], name: str) -> bool:
    """Whether ``layer``'s loaded config declares an MCP server named ``name``.

    ``name`` is the merged config's, which normalizes each server's name, so
    the raw name is normalized the same way before comparing.
    """
    data = layer.cached_data
    servers = None if data is None else data.model_dump().get("mcp_servers")
    return isinstance(servers, list) and any(
        isinstance(server, dict)
        and isinstance(raw := server.get("name"), str)
        and normalize_mcp_server_name(raw) == name
        for server in servers
    )


class ProjectConfigLayer(BaseTomlConfigLayer):
    """Reads a project-level TOML config file.
    If no file is found in the current working directory, walks up parent directories
    until a trusted .vibe/config.toml is found.
    """

    NAME = "project-toml"

    def __init__(
        self,
        *,
        path: Path | None = None,
        name: str = NAME,
        trust_store: TrustedFoldersManager | None = None,
    ) -> None:
        super().__init__(name=name)
        self._root = path or fallback_cwd()
        self._trust_store = trust_store or trusted_folders_manager
        self._config_file_path: Path | None = None
        self._is_set = False
        self._find_lock = asyncio.Lock()

    def __deepcopy__(self, memo: dict[int, object]) -> ProjectConfigLayer:
        copied = type(self)(
            path=self._root, name=self.name, trust_store=self._trust_store
        )
        memo[id(self)] = copied
        copied._config_file_path = self._config_file_path
        copied._is_set = self._is_set
        copied._state = copy.deepcopy(self._state, memo)
        return copied

    def rebind_trust_store(self, trust_store: TrustedFoldersManager) -> None:
        self._trust_store = trust_store

    @property
    def config_file_path(self) -> Path | None:
        return self._config_file_path

    @property
    def is_file_discovered(self) -> bool:
        return self._is_set and self._config_file_path is not None

    @property
    def project_root(self) -> Path | None:
        """The folder holding ``.vibe/config.toml``, once discovered."""
        if self._config_file_path is None:
            return None
        # The folder holding `.vibe`, not where a symlinked config file points.
        return self._config_file_path.parent.parent.resolve()

    def declares_mcp_server(self, name: str) -> bool:
        """Whether the loaded config declares an MCP server named ``name``.

        Only a trusted layer loads data, so an untrusted project declares none.
        """
        return layer_declares_mcp_server(self, name)

    @property
    def _target_path(self) -> Path:
        return self._config_file_path or (self._root / ".vibe" / "config.toml")

    async def _save_to_store(self, next_config: RawConfig) -> str:
        fingerprint = await super()._save_to_store(next_config)
        # A persist may have created the file we hadn't discovered; adopt it so
        # discovery state and trust transitions track the on-disk file.
        self._config_file_path = self._target_path
        self._is_set = True
        return fingerprint

    async def _check_trust(self) -> bool:
        await self._find_config_file()

        if self._config_file_path is None:
            return True

        return bool(self._trust_store.is_trusted(self._config_file_path.parent))

    async def _find_config_file(self) -> None:
        async with self._find_lock:
            if self._is_set:
                return
            self._config_file_path = await asyncio.to_thread(
                _discover_config_file, self._root
            )
            self._is_set = True


def project_config_candidates(root: Path) -> list[Path]:
    """The files discovery tries for *root*, nearest first; the first that is a
    file is the project config.
    """
    stop = VIBE_HOME.path.parent
    candidates: list[Path] = []
    for directory in [root, *root.parents]:
        if directory == stop:
            break
        candidates.append(directory / ".vibe" / "config.toml")
    return candidates


def _discover_config_file(root: Path) -> Path | None:
    return next(
        (path for path in project_config_candidates(root) if path.is_file()), None
    )
