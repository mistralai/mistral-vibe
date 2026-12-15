from __future__ import annotations

import asyncio
from pathlib import Path
import tomllib
from typing import TYPE_CHECKING, Any

from vibe.core.config.fingerprint import open_fingerprinted_file
from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.layers._base import _internal_toml_document
from vibe.core.config.types import EMPTY_CONFIG_SNAPSHOT, LayerConfigSnapshot
from vibe.core.paths import LOCAL_MANAGED_CONFIG_FILE
from vibe.core.paths._managed_trust import is_link_or_junction, managed_path_refusal
from vibe.observability.logging import logger

if TYPE_CHECKING:
    from vibe.core.config.orchestrator import ConfigOrchestrator


def _read_local_managed_snapshot(path: Path) -> tuple[LayerConfigSnapshot, str | None]:
    """Read the MDM-deployed TOML file if present and safe, and why it was not applied.

    Refuses symlinks, Windows directory junctions, and user-replaceable Windows
    managed paths so a local user cannot redirect or plant an MDM policy, and
    returns an empty snapshot when absent, unreadable, or malformed so startup
    is never bricked.
    """
    try:
        if (
            not is_link_or_junction(path)
            and not is_link_or_junction(path.parent)
            and not path.exists()
        ):
            return EMPTY_CONFIG_SNAPSHOT, None
        if reason := managed_path_refusal(path, managed_dir=path.parent):
            logger.warning(
                "Ignoring local managed config at %s because %s", path, reason
            )
            return EMPTY_CONFIG_SNAPSHOT, f"Ignored because {reason}."
        if not path.is_file():
            return EMPTY_CONFIG_SNAPSHOT, None
        with open_fingerprinted_file(path) as (file, fingerprint):
            data = tomllib.load(file)
        normalized = _internal_toml_document(data)
    except Exception as exc:
        logger.warning("Could not load local managed config at %s: %s", path, exc)
        return EMPTY_CONFIG_SNAPSHOT, f"Could not load the managed config: {exc}"
    return LayerConfigSnapshot(data=normalized, fingerprint=fingerprint), None


class LocalManagedConfigLayer(ConfigLayer[RawConfig]):
    """Read-only enforced layer loaded from an MDM-deployed TOML file on disk.

    Sits above user, project, environment, override, and agent-profile layers
    and just below the cloud-fetched ``AdminConfigLayer`` so IT/MDM settings
    cannot be overridden locally while still working offline or with custom
    gateways.
    """

    NAME = "managed-toml"
    # MDM tooling rewrites the file while Vibe runs.
    shared_store = True

    def __init__(self, *, path: Path | None = None) -> None:
        super().__init__(name=self.NAME)
        self._path = path
        # Why the last read applied nothing, for the session's config issues.
        self.load_problem: str | None = None

    @property
    def file_path(self) -> Path:
        return self._path or LOCAL_MANAGED_CONFIG_FILE.path

    def snapshot(self) -> dict[str, Any]:
        data = self.cached_data
        return data.model_dump() if data is not None else {}

    async def _check_trust(self) -> bool:
        return True

    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        snapshot, self.load_problem = await asyncio.to_thread(
            _read_local_managed_snapshot, self.file_path
        )
        return snapshot

    async def _save_to_store(self, _next_config: RawConfig) -> str:
        raise NotImplementedError("LocalManagedConfigLayer is enforced and read-only")


def local_managed_layer(
    orchestrator: ConfigOrchestrator[Any],
) -> LocalManagedConfigLayer | None:
    try:
        layer = orchestrator.get_layer(LocalManagedConfigLayer.NAME)
    except KeyError:
        return None
    return layer if isinstance(layer, LocalManagedConfigLayer) else None
