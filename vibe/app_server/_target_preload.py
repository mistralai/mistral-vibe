"""Load the target runtime before the app server freezes its startup heap,
when this process expects to run target Sessions.

The target runtime's modules (the harness and the HTTP and logging stacks it
imports: about 139k objects) live as long as the process; the MCP SDK is not
among them: a Session loads it when it first lists an MCP server's tools (HTTP
or stdio) or makes its first MCP tool call, and connectors never load it
(``tests/app_server/test_target_session_mcp_sdk_loads.py``). Loaded before
``tune_gc_for_serving`` freezes the heap, no collection walks them; loaded by
the first target Session, every full collection does. Freezing again then is
no way out: it would also keep the Sessions alive at that moment out of every
collection, so their reference cycles would never be freed.

Each new Session picks its runtime from its own config
(``experimental_target_runtime``), which this process cannot build before it
serves. ``expects_target_sessions`` guesses it from what needs no Session, in
the config's order of precedence: the process's ``VIBE_*`` variables, the
user's ``config.toml``, the GrowthBook evals cached on this machine, then the
schema's default. It does not read:

- a project's config, nor the org's admin config, which overrides every layer;
- the user's config fragments (``config.d/*.toml``), nor the MDM-managed local
  config;
- the environment a client sends in ``initialize``, which a Session reads
  instead of the process's;
- which account the cached evals are for: any account's counts;
- whether the deployment is self-hosted, where Vibe does not ask GrowthBook;
- the JSON form of the experiments opt-out, ``VIBE_EXPERIMENTS='{"enable": false}'``.

A wrong guess costs time and memory (an import no Session needs) or
collection time (a target Session that loads the runtime itself), never
behavior. That is why this read, before any Session exists, does not break
ADR 0020's rule to read the flag only when a client creates a Session: it
decides an import, not a runtime.
"""

from __future__ import annotations

from collections.abc import Mapping
import importlib
import os
from pathlib import Path
import time
import tomllib
from typing import Any

from pydantic import TypeAdapter, ValidationError

from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.core.config.layers.growthbook import GROWTHBOOK_CONFIG_MAPPINGS
from vibe.core.config.vibe_schema import VibeConfigSchema
from vibe.core.experiments.active import ExperimentName
from vibe.core.experiments.cache import (
    is_eval_record_fresh,
    load_all_cached_eval_records,
)
from vibe.core.experiments.manager import config_variants_from_response
from vibe.core.paths import VIBE_HOME
from vibe.observability.logging import logger

_FIELD = "experimental_target_runtime"

# Importing the store loads the rest of the target runtime; summarization and
# utility completions are imported lazily on their own paths.
TARGET_RUNTIME_MODULES: tuple[str, ...] = (
    "vibe.app_server._target_session_store",
    "vibe.app_server._target_summarize",
    "vibe.app_server._target_utility_completion",
)


def expects_target_sessions() -> bool:
    """Whether this process's new Sessions will likely run on the target
    runtime, from the sources the module's docstring lists.
    """
    variables = {
        name.upper(): value
        for name, value in os.environ.items()
        if name.upper().startswith("VIBE_") and value
    }
    from_environment = _parse_bool(variables.get("VIBE_EXPERIMENTAL_TARGET_RUNTIME"))
    if from_environment is not None:
        return from_environment
    user = _read_toml(VIBE_HOME.path / "config.toml")
    from_user = user.get(_FIELD)
    if isinstance(from_user, bool):
        return from_user
    if _experiments_allowed(variables, user) and _cached_eval_turns_it_on():
        return True
    return bool(VibeConfigSchema.model_fields[_FIELD].default)


def preload_target_runtime() -> None:
    started = time.monotonic()
    for name in TARGET_RUNTIME_MODULES:
        importlib.import_module(name)
    logger.info(
        "Loaded the target runtime before serving in %d ms",
        (time.monotonic() - started) * 1000,
    )


def _parse_bool(value: str | None) -> bool | None:
    if value is None:
        return None
    try:
        return TypeAdapter(bool).validate_python(value)
    except ValidationError:
        return None


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}


def _experiments_allowed(variables: Mapping[str, str], user: Mapping[str, Any]) -> bool:
    """The opt-outs of GrowthBook that ``experiments_allowed`` reads without a
    Session: the host's ``--disable-external-monitoring``, then the user's own,
    the variables first.
    """
    if is_external_monitoring_disabled():
        return False
    experiments = user.get("experiments")
    for variable, from_user in (
        ("VIBE_ENABLE_TELEMETRY", user.get("enable_telemetry")),
        (
            "VIBE_EXPERIMENTS__ENABLE",
            experiments.get("enable") if isinstance(experiments, Mapping) else None,
        ),
    ):
        enabled = _parse_bool(variables.get(variable))
        if (from_user if enabled is None else enabled) is False:
            return False
    return True


def _cached_eval_turns_it_on() -> bool:
    """Whether a fresh eval cached for any account on this machine puts new
    Sessions on the target runtime.
    """
    map_variant = dict(GROWTHBOOK_CONFIG_MAPPINGS[ExperimentName.TARGET_RUNTIME]).get(
        _FIELD
    )
    if map_variant is None:
        return False
    now = time.time()
    for response, stored_at in load_all_cached_eval_records().values():
        if not is_eval_record_fresh(stored_at, now=now):
            continue
        variant = config_variants_from_response(response).get(
            ExperimentName.TARGET_RUNTIME.value
        )
        if variant is not None and map_variant(variant) is True:
            return True
    return False


__all__ = [
    "TARGET_RUNTIME_MODULES",
    "expects_target_sessions",
    "preload_target_runtime",
]
