from __future__ import annotations

from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from vibe.core.experiments.active import ExperimentSurface
from vibe.core.platform_auth import (
    TelemetryAuthMechanism,
    TelemetryAuthMechanismSource,
    TelemetryCredentialSource,
)
from vibe.utils import AgentEntrypoint
from vibe.utils.terminal import TerminalEmulator


class AttachmentKind(StrEnum):
    IMAGE = "image"


class LaunchContext(BaseModel):
    agent_entrypoint: AgentEntrypoint
    agent_version: str
    client_name: str
    client_version: str
    terminal_emulator: TerminalEmulator | None = None

    def telemetry_fields(self) -> dict[str, Any]:
        return {
            "agent_entrypoint": self.agent_entrypoint,
            "agent_version": self.agent_version,
            "client_name": self.client_name,
            "client_version": self.client_version,
            "terminal_emulator": (
                self.terminal_emulator.value
                if self.terminal_emulator is not None
                else None
            ),
        }

    def sentry_tags(self) -> dict[str, str]:
        return {"entrypoint": self.agent_entrypoint, "client_name": self.client_name}


# ``smart_approve`` marks the smart-approve tool-gate risk classifier's own
# completion; ``title_generation`` and ``worktree_title`` mark background naming
# completions; ``follow_up`` marks the composer's next-prompt suggestion, the
# same label the cloud suggestion uses so the data marts count both together;
# ``model_probe`` marks fast-model availability probes sent at session open or
# before prompt suggestions.
# All are utility calls that never answer a user prompt, so request-volume
# metrics can exclude them from model-turn counting.
TelemetryCallType = Literal[
    "main_call",
    "secondary_call",
    "smart_approve",
    "title_generation",
    "worktree_title",
    "follow_up",
    "model_probe",
]


class ExperimentAssignment(BaseModel):
    experiment_id: str
    experiment_name: str
    variation_name: str
    variation_id: int | None = None
    # GrowthBook result payload for the assignment. `in_experiment` confirms a
    # genuine exposure; `hash_attribute`/`hash_value` record the unit GrowthBook
    # actually bucketed on (used to verify the randomization unit).
    in_experiment: bool | None = None
    hash_attribute: str | None = None
    hash_value: str | None = None
    feature_id: str | None = None


type TelemetryRuntime = Literal["local", "target"]


class TelemetryBaseMetadata(BaseModel):
    model_config = ConfigDict(use_enum_values=True)

    agent_entrypoint: AgentEntrypoint | None = None
    agent_version: str | None = None
    client_name: str | None = None
    client_version: str | None = None
    os: str | None = None
    arch: str | None = None
    os_version: str | None = None
    version: str | None = None
    terminal_emulator: TerminalEmulator | None = None
    session_id: str | None = None
    parent_session_id: str | None = None
    experiments: dict[str, str] | None = None
    experiment_assignments: list[ExperimentAssignment] | None = None
    # DEPRECATED: prefer ``experiment_attributes`` (planName/planType). This is a
    # display label from the account-panel path, set asynchronously and often
    # absent on early events; it does not reliably reflect the GrowthBook
    # bucketing plan. Kept for backward compatibility with existing consumers.
    user_plan: str | None = None
    # The exact attribute snapshot sent to GrowthBook for bucketing (see
    # ExperimentAttributes), gathered as one self-describing object rather than
    # flattened. Emitted on the exposure event so warehouse analysis can segment
    # on the same dimensions GrowthBook assigns on (e.g. planName, planType) and
    # verify the randomization unit (userId). Keeps GrowthBook's own attribute
    # names. Distinct from ``user_plan``, a display label from the account panel.
    experiment_attributes: dict[str, Any] | None = None
    # The backend that produced the event: "legacy" (AgentLoop) or "unified"
    # (harness). Set statically per client so it rides every event regardless of
    # Mistral key / experiments state, unlike ``experiment_attributes.harness``.
    harness_backend: ExperimentSurface | None = None
    # Which harness runtime executes the session ("local" or "target").
    runtime: TelemetryRuntime | None = None
    # First-party Mistral auth state on the connection/client sending this event:
    # ``auth_mechanism`` ("oidc" | "api_key"), ``auth_mechanism_source``
    # ("explicit" | "inferred" | "default" | "unknown", CLI connections only),
    # and ``credential_source`` ("cli_oidc" | "desktop_oidc" | "os_keyring" |
    # "vibe_home_env_file" | "process_env" | "session"). Never carries secrets.
    auth_mechanism: TelemetryAuthMechanism | None = None
    auth_mechanism_source: TelemetryAuthMechanismSource | None = None
    credential_source: TelemetryCredentialSource | None = None


class TelemetryRequestMetadata(TelemetryBaseMetadata):
    call_type: TelemetryCallType
    call_source: str = "vibe_code"
    host_kind: Literal["local"] = "local"
    message_id: str | None = None
