from __future__ import annotations

import platform
from typing import Any, cast

from vibe import __version__
from vibe.core.experiments.active import ExperimentSurface
from vibe.core.platform_auth import (
    TelemetryAuthMechanism,
    TelemetryAuthMechanismSource,
    TelemetryCredentialSource,
)
from vibe.core.telemetry.types import (
    AgentEntrypoint,
    ExperimentAssignment,
    LaunchContext,
    TelemetryBaseMetadata,
    TelemetryCallType,
    TelemetryRequestMetadata,
    TelemetryRuntime,
    TerminalEmulator,
)
from vibe.utils.platform import get_platform_id, get_platform_version


def build_base_metadata(  # noqa: PLR0913 - keyword-only metadata builder
    *,
    launch_context: LaunchContext | None,
    session_id: str | None,
    parent_session_id: str | None = None,
    experiment_assignments: list[ExperimentAssignment] | None = None,
    user_plan: str | None = None,
    experiment_attributes: dict[str, Any] | None = None,
    harness_backend: ExperimentSurface | None = None,
    runtime: TelemetryRuntime | None = None,
    auth_mechanism: TelemetryAuthMechanism | None = None,
    auth_mechanism_source: TelemetryAuthMechanismSource | None = None,
    credential_source: TelemetryCredentialSource | None = None,
) -> dict[str, Any]:
    launch_payload = (
        launch_context.telemetry_fields() if launch_context is not None else {}
    )
    assignments = experiment_assignments or []
    experiments = {a.experiment_id: a.variation_name for a in assignments}
    return cast(
        dict[str, Any],
        TelemetryBaseMetadata(
            os=get_platform_id(),
            arch=platform.machine().lower(),
            os_version=get_platform_version(),
            version=__version__,
            session_id=session_id,
            parent_session_id=parent_session_id,
            experiments=experiments or None,
            experiment_assignments=experiment_assignments or None,
            user_plan=user_plan,
            experiment_attributes=experiment_attributes or None,
            harness_backend=harness_backend,
            runtime=runtime,
            auth_mechanism=auth_mechanism,
            auth_mechanism_source=auth_mechanism_source,
            credential_source=credential_source,
            **launch_payload,
        ).model_dump(exclude_none=True),
    )


def build_request_metadata(
    *,
    launch_context: LaunchContext | None,
    session_id: str | None,
    parent_session_id: str | None = None,
    call_type: TelemetryCallType,
    message_id: str | None = None,
    user_plan: str | None = None,
) -> TelemetryRequestMetadata:
    launch_payload = (
        launch_context.telemetry_fields() if launch_context is not None else {}
    )
    return TelemetryRequestMetadata(
        os=get_platform_id(),
        arch=platform.machine().lower(),
        os_version=get_platform_version(),
        version=__version__,
        session_id=session_id,
        parent_session_id=parent_session_id,
        call_type=call_type,
        message_id=message_id,
        user_plan=user_plan,
        **launch_payload,
    )


def build_launch_context(
    *,
    agent_entrypoint: AgentEntrypoint,
    agent_version: str,
    client_name: str,
    client_version: str,
    terminal_emulator: TerminalEmulator | None = None,
) -> LaunchContext:
    return LaunchContext(
        agent_entrypoint=agent_entrypoint,
        agent_version=agent_version,
        client_name=client_name,
        client_version=client_version,
        terminal_emulator=terminal_emulator,
    )
