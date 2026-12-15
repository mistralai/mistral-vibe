"""Process-level flag set when the host (Desktop) disables external monitoring.

Set once at app-server startup via ``--disable-external-monitoring`` or
``VIBE_DISABLE_EXTERNAL_MONITORING=1`` when the organization's
``externalMonitoringEnabled`` setting is off or Desktop is on Private Cloud /
on-prem. Unlike ``EnvironmentLayer``, this outranks Vibe's managed
``AdminConfigLayer`` via ``ExternalMonitoringPolicyLayer`` and also gates direct
``VibeConfigSchema`` callers without mutating ``~/.vibe/config.toml``.
"""

from __future__ import annotations

import copy
import os
from typing import Any

from vibe.core.config.fingerprint import create_dict_fingerprint
from vibe.core.config.layer import ConfigLayer, RawConfig
from vibe.core.config.types import LayerConfigSnapshot

DISABLE_EXTERNAL_MONITORING_ENV_VAR = "VIBE_DISABLE_EXTERNAL_MONITORING"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})

_disabled: bool = False

_DISABLED_POLICY_DATA: dict[str, Any] = {
    "enable_telemetry": False,
    "experiments": {"enable": False},
    "enable_otel": False,
}


def external_monitoring_disabled_by_env() -> bool:
    """Whether the launch environment requests disabling external monitoring."""
    return any(
        key.upper() == DISABLE_EXTERNAL_MONITORING_ENV_VAR
        and value.strip().lower() in _TRUTHY_ENV_VALUES
        for key, value in os.environ.items()
    )


def set_external_monitoring_disabled(disabled: bool) -> None:
    """Record whether this process forbids external monitoring."""
    global _disabled
    _disabled = disabled


def is_external_monitoring_disabled() -> bool:
    """Whether this process was started with external monitoring disabled."""
    return _disabled


class ExternalMonitoringPolicyLayer(ConfigLayer[RawConfig]):
    """Top-precedence read-only layer installed when external monitoring is disabled.

    Sits above ``AdminConfigLayer`` so ``enable_telemetry``,
    ``experiments.enable``, and ``enable_otel`` evaluate to ``False`` across
    every effective config view (``config/read``, ``config/effective/read``,
    ``config/telemetry/read``, and direct ``config.enable_telemetry`` reads).
    """

    NAME = "host-policy"

    def __init__(self, *, name: str = NAME) -> None:
        super().__init__(name=name)

    async def _check_trust(self) -> bool:
        return True

    async def _build_config_snapshot(self) -> LayerConfigSnapshot:
        data = copy.deepcopy(_DISABLED_POLICY_DATA)
        return LayerConfigSnapshot(data=data, fingerprint=create_dict_fingerprint(data))

    async def _save_to_store(self, _next_config: RawConfig) -> str:
        raise NotImplementedError(
            "ExternalMonitoringPolicyLayer is enforced and read-only"
        )
