"""How the app server reports a config the user can fix.

Session reads, session starts and the host's picker reads all ask
``user_config_error`` what to answer, so the same config gets the same error
whichever request loads it. Each caller raises it as its own request failure.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import tomllib

from pydantic import JsonValue, ValidationError
from pydantic_core import ErrorDetails

from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.config._setting_keys import UnusedConfigKeysError
from vibe.core.config.builder import InvalidConfigError
from vibe.core.config.layer import ConfigStorageError, LayerImplementationError
from vibe.core.config.vibe_schema import VibeConfigSchema

logger = logging.getLogger(__name__)

USER_CONFIG_ERRORS = (
    ConfigStorageError,
    LayerImplementationError,
    UnusedConfigKeysError,
    ValidationError,
)
"""The config failures ``user_config_error`` sorts into the user's or internal."""


@dataclass(frozen=True, slots=True)
class UserConfigError:
    """The protocol error for a config file the user can fix."""

    code: ProtocolErrorCode
    message: str
    data: JsonValue


def user_config_error(
    exc: ConfigStorageError
    | LayerImplementationError
    | UnusedConfigKeysError
    | ValidationError,
) -> UserConfigError | None:
    """The configuration error to answer for ``exc``, or None if it is internal.

    Not a server failure: clients show it as one.
    """
    if isinstance(exc, UnusedConfigKeysError):
        # strict_config refused settings Vibe does not use: the user's to fix.
        return _configuration_error(str(exc))
    if isinstance(exc, ValidationError):
        # A refusal from any other model is not the user's config.
        if exc.title != VibeConfigSchema.__name__:
            return None
        issues = "; ".join(_config_issue(issue) for issue in exc.errors())
        return _configuration_error(f"Cannot load the Vibe config. {issues}")
    if not _is_user_config_error(exc):
        return None
    cause = f": {exc.__cause__}" if exc.__cause__ is not None else ""
    return _configuration_error(f"Cannot load the Vibe config. {exc}{cause}")


_THRESHOLD_TOO_SMALL = (
    "The model's compaction threshold is too small to hold Vibe's system"
    " prompt, tools and compaction prompt. Use a model with a larger context"
    " window, raise the model's auto_compact_threshold or max_context_length"
    " in config.toml if the model allows it, raise the agent's"
    " auto_compact_threshold if it sets one, or turn off MCP servers,"
    " connectors or plugins you do not need."
)


# Core names the refused setting in ``field`` (agents/harness/harness/core/src/
# core/compiled_config.rs): python_binding.rs ``with_field`` sets it on a new
# Session's error; the runtime reads a running Session's from ``details.field``.
CORE_COMPACTION_THRESHOLD = "settings.context.model_facts.compaction_threshold"


def refuses_threshold(refused: BaseException) -> bool:
    """Whether ``refused`` is Core's refusal of the compaction threshold.

    The runtime wraps Core's refusal (as a tool or configuration rejection), so
    this reads the ``field`` of each error in the ``__cause__`` chain.
    """
    seen: set[int] = set()
    cause: BaseException | None = refused
    while cause is not None and id(cause) not in seen:
        if getattr(cause, "field", None) == CORE_COMPACTION_THRESHOLD:
            return True
        seen.add(id(cause))
        cause = cause.__cause__
    return False


def core_refusal_error(
    refused: BaseException, model: str | None = None
) -> UserConfigError | None:
    """The configuration error when Core refused the compaction threshold;
    ``None`` for any other error, which keeps its earlier handling.
    """
    if not refuses_threshold(refused):
        return None
    return _threshold_too_small_error(refused, model)


def _threshold_too_small_error(
    refused: BaseException, model: str | None = None
) -> UserConfigError:
    """The configuration error for a compaction threshold too small for Vibe's
    prompt and tools, which the model's window and the user's settings decide.
    """
    # Not sent to Sentry: the log shows when Vibe's prompt outgrows small-window models.
    logger.warning(
        "Compaction threshold too small for model %s: %s", model or "unknown", refused
    )
    return _configuration_error(_THRESHOLD_TOO_SMALL)


def _configuration_error(message: str) -> UserConfigError:
    return UserConfigError(
        ProtocolErrorCode.INVALID_PARAMS, message, {"kind": "configuration"}
    )


def _config_issue(issue: ErrorDetails) -> str:
    """One refused setting, named once, without pydantic's ``Value error,``.

    Each issue reads as its setting and the validator's own words, so a client
    shows what to fix.
    """
    message = issue["msg"].removeprefix("Value error, ")
    setting = ".".join(str(part) for part in issue["loc"])
    if not setting or message.startswith(f"{setting}:"):
        return message
    return f"{setting}: {message}"


def _is_user_config_error(exc: ConfigStorageError | LayerImplementationError) -> bool:
    """Whether a layer failure is a config file the user can fix."""
    if isinstance(exc, ConfigStorageError):
        return True
    # A layer may wrap the decode error to name the file, as config.d does,
    # or refuse files that cannot combine, as config.d does too.
    cause = exc.__cause__
    while cause is not None:
        if isinstance(cause, tomllib.TOMLDecodeError | InvalidConfigError):
            return True
        cause = cause.__cause__
    return False
