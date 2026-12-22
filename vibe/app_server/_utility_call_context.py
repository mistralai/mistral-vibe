"""What a session's utility completion needs: config, attribution and credentials."""

from __future__ import annotations

from dataclasses import dataclass

from vibe.core.config import VibeConfigSchema
from vibe.core.llm.completion import UtilityCompletionBackend
from vibe.core.llm.utility_credentials import UtilityCredentials
from vibe.core.telemetry.send import TelemetryClient
from vibe.core.telemetry.types import LaunchContext


@dataclass(frozen=True, slots=True)
class UtilityCallContext:
    config: VibeConfigSchema
    session_id: str
    launch_context: LaunchContext | None
    telemetry: TelemetryClient | None
    credentials: UtilityCredentials | None
    http_transport_pool: object | None = None
    completion_backend: UtilityCompletionBackend | None = None
