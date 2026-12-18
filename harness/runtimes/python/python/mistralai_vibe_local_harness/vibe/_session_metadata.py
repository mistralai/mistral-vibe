# ruff: noqa: I002 -- new modules here do without postponed annotations.
"""Keep native header identity separate from the host's provider metadata."""

from collections.abc import Mapping
from dataclasses import dataclass

from mistralai_vibe_local_harness.vibe._runtime_config import (
    CompletionMetadataSource,
    CompletionPurpose,
    LocalRuntimeAdapterConfig,
)


@dataclass(frozen=True, slots=True)
class SessionMetadata:
    # Keep the host source available when another session inherits this config.
    source: CompletionMetadataSource | None
    session_id: str
    parent_session_id: str | None

    def __call__(self, purpose: CompletionPurpose, iteration: int) -> dict[str, str]:
        metadata = (
            dict(self.source(purpose, iteration)) if self.source is not None else {}
        )
        metadata["session_id"] = self.session_id
        if self.parent_session_id is None:
            metadata.pop("parent_session_id", None)
        else:
            metadata["parent_session_id"] = self.parent_session_id
        return metadata


def provider_metadata(
    config: LocalRuntimeAdapterConfig, purpose: CompletionPurpose, iteration: int
) -> Mapping[str, str] | None:
    source = config.completion_metadata
    if config.backend == "mistral" and isinstance(source, SessionMetadata):
        source = source.source
    return source(purpose, iteration) if source is not None else None


def connector_metadata(
    config: LocalRuntimeAdapterConfig | None,
) -> Mapping[str, str] | None:
    """The Host metadata of the Session's agent model calls, for its connector calls."""
    source = config.completion_metadata if config is not None else None
    return source("agent", 0) if source is not None else None
