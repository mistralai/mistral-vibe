"""Persisted CLI authentication mechanism choice (``api_key`` or ``oidc``).

Setup records which mechanism the user chose for first-party Mistral
authentication so restarts and rollout-flag changes preserve that choice
instead of silently switching mechanisms. Kept lightweight (stdlib + ``vibe``
path/IO utilities only) so it stays on the fast startup import path.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import json
from pathlib import Path
from threading import Lock

from vibe.core.paths import AUTH_MECHANISM_FILE
from vibe.observability.logging import logger
from vibe.setup.auth._oidc_config import oidc_enabled
from vibe.utils.io import FileSignature, atomic_write_bytes, file_signature
from vibe.utils.session_environment import (
    current_session_environment,
    session_variables,
)

_VERSION = 1
_MISTRAL_API_KEY_ENV = "MISTRAL_API_KEY"


class AuthMechanism(StrEnum):
    """The first-party Mistral authentication mechanism selected for the CLI."""

    API_KEY = "api_key"
    OIDC = "oidc"


class AuthMechanismSource(StrEnum):
    """How the CLI's first-party Mistral authentication mechanism was decided."""

    EXPLICIT = "explicit"
    INFERRED = "inferred"
    DEFAULT = "default"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ResolvedAuthMechanism:
    """The resolved CLI authentication mechanism and how it was decided."""

    mechanism: AuthMechanism
    source: AuthMechanismSource


# Cached per-path parsed mechanism keyed by ``file_signature(path)`` so hot
# paths avoid re-reading and parsing JSON when the file has not changed.
_cache_lock = Lock()
_cache: dict[Path, tuple[FileSignature, ResolvedAuthMechanism | None]] = {}


def read_persisted_auth_mechanism_with_source(
    path: Path | None = None,
) -> ResolvedAuthMechanism | None:
    """Read the persisted CLI auth mechanism and its source, or ``None``.

    A missing, unreadable, or malformed file returns ``None`` so startup and
    unconfigured environments fall back cleanly without crashing. Pre-existing
    version-1 files without a ``source`` key return ``AuthMechanismSource.UNKNOWN``.
    Results are cached by ``file_signature`` so repeated reads avoid re-parsing JSON.
    """
    target = path if path is not None else AUTH_MECHANISM_FILE.path
    signature = file_signature(target)
    with _cache_lock:
        cached = _cache.get(target)
        if cached is not None and cached[0] == signature:
            return cached[1]
    if signature is None:
        _remember(target, None, None)
        return None
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        _remember(target, None, None)
        return None
    except OSError as exc:
        logger.warning("Could not read auth mechanism file %s: %s", target, exc)
        return None
    parsed = _parse_auth_mechanism(raw, target)
    _remember(target, signature, parsed)
    return parsed


def read_persisted_auth_mechanism(path: Path | None = None) -> AuthMechanism | None:
    """Read the persisted CLI auth mechanism, or ``None`` if none is recorded."""
    resolved = read_persisted_auth_mechanism_with_source(path)
    return resolved.mechanism if resolved is not None else None


def _remember(
    target: Path, signature: FileSignature, resolved: ResolvedAuthMechanism | None
) -> None:
    with _cache_lock:
        _cache[target] = (signature, resolved)


def _parse_auth_mechanism(raw: str, target: Path) -> ResolvedAuthMechanism | None:
    try:
        data = json.loads(raw)
    except ValueError as exc:
        logger.warning("Ignoring malformed auth mechanism file %s: %s", target, exc)
        return None
    if not isinstance(data, dict):
        return None
    mechanism = data.get("mechanism")
    if not isinstance(mechanism, str):
        return None
    try:
        parsed_mechanism = AuthMechanism(mechanism)
    except ValueError:
        logger.warning("Ignoring unknown auth mechanism %r in %s", mechanism, target)
        return None
    raw_source = data.get("source")
    source = AuthMechanismSource.UNKNOWN
    if isinstance(raw_source, str):
        try:
            source = AuthMechanismSource(raw_source)
        except ValueError:
            source = AuthMechanismSource.UNKNOWN
    return ResolvedAuthMechanism(mechanism=parsed_mechanism, source=source)


def write_persisted_auth_mechanism(
    mechanism: AuthMechanism,
    *,
    source: AuthMechanismSource = AuthMechanismSource.EXPLICIT,
    path: Path | None = None,
) -> None:
    """Atomically persist the CLI's selected authentication mechanism."""
    target = path if path is not None else AUTH_MECHANISM_FILE.path
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps({
            "version": _VERSION,
            "mechanism": mechanism.value,
            "source": source.value,
        })
        + "\n"
    )
    atomic_write_bytes(target, payload.encode("utf-8"))
    _remember(
        target,
        file_signature(target),
        ResolvedAuthMechanism(mechanism=mechanism, source=source),
    )


def clear_persisted_auth_mechanism(*, path: Path | None = None) -> None:
    """Remove the persisted CLI authentication mechanism file if present."""
    target = path if path is not None else AUTH_MECHANISM_FILE.path
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not clear auth mechanism file %s: %s", target, exc)
        with _cache_lock:
            _cache.pop(target, None)
        return
    _remember(target, None, None)


def clear_auth_mechanism_cache() -> None:
    """Drop the in-memory cache of persisted auth mechanisms (for tests)."""
    with _cache_lock:
        _cache.clear()


def _probe_stored_oidc_session() -> bool | None:
    """Check whether a matching CLI OIDC token bundle is stored in keyring.

    Returns:
        ``True`` if a matching OIDC session is definitely stored.
        ``False`` if the OIDC keyring slot was read cleanly and is empty.
        ``None`` if the check is indeterminate — keyring could not be read
        (e.g. locked keyring / storage error), OIDC config failed to load, or
        a token bundle exists for different OIDC settings (issuer/client/
        audience) so a one-time migration must not lock in ``api_key``.
    """
    from vibe.setup.auth._oidc_config import OidcConfig, OidcError
    from vibe.setup.auth._oidc_credentials import OidcCredentialStore, OidcStorageError

    try:
        config = OidcConfig.from_env(require_flag=False)
        tokens = OidcCredentialStore()._load()
    except (OidcError, OidcStorageError):
        return None
    if tokens is None:
        return False
    return True if tokens.matches(config) else None


def _env_file_holds_mistral_api_key() -> bool:
    """Whether ``$VIBE_HOME/.env`` holds a ``MISTRAL_API_KEY`` now, as
    resolution reads it (``env_file_value``).
    """
    from vibe.utils.api_keys import env_file_value

    return env_file_value(_MISTRAL_API_KEY_ENV) is not None


def _has_cached_keyring_api_key() -> bool:
    """Whether the OS keyring holds a legacy ``MISTRAL_API_KEY``."""
    from keyring.errors import KeyringError

    from vibe.utils.keyring import probe_api_key_from_keyring

    try:
        return bool(probe_api_key_from_keyring(_MISTRAL_API_KEY_ENV))
    except KeyringError:
        return False


def _infer_legacy_auth_mechanism(
    *, ignore_process_env: bool = False
) -> tuple[AuthMechanism | None, bool]:
    """Infer the pre-upgrade mechanism when ``auth_mechanism.json`` is absent.

    Returns ``(mechanism, persist)`` where ``persist`` is ``True`` only when
    the inferred choice came from a definitive read of durable on-disk /
    keyring state (never from an ephemeral shell export, and never when the
    OIDC keyring probe was indeterminate such as a locked keyring or a session
    for different OIDC settings), so one-time migration writes
    ``auth_mechanism.json`` only on a clear yes or no.

    Preserves existing setups across upgrades and rollout-flag flips:
    - When ``VIBE_CLI_OIDC_ENABLED`` is on:
      - If a durable ``MISTRAL_API_KEY`` exists (in ``$VIBE_HOME/.env`` or OS
        keyring):
        - If a matching OIDC session is stored, keep ``OIDC`` (and persist it).
        - If the OIDC slot is definitively empty, keep ``API_KEY`` (and persist
          it) so enabling the rollout flag never silently switches a legacy
          API-key user to OIDC.
        - If the OIDC probe is indeterminate (locked keyring, unreadable slot,
          or session for different OIDC settings), keep ``API_KEY`` for this
          run without persisting so a transient read failure cannot permanently
          lock in ``api_key``.
    - When ``VIBE_CLI_OIDC_ENABLED`` is off:
      - If a matching OIDC session is stored in the OIDC keyring slot (and
        no ambient/``.env`` API key is set), keep ``OIDC`` (and persist it)
        so rolling back the flag never silently drops an existing OIDC user.
    """
    if oidc_enabled():
        if _env_file_holds_mistral_api_key() or _has_cached_keyring_api_key():
            oidc_probe = _probe_stored_oidc_session()
            if oidc_probe is True:
                return AuthMechanism.OIDC, True
            return AuthMechanism.API_KEY, oidc_probe is False
        return None, False
    # A value loaded from ``$VIBE_HOME/.env`` at start stays in this process's
    # environment after a sign-out removes it from the file: only a shell
    # export counts here; the file as it is now is read just after.
    if (
        not ignore_process_env and has_explicit_shell_api_key()
    ) or _env_file_holds_mistral_api_key():
        return None, False
    return (
        (AuthMechanism.OIDC, True)
        if _probe_stored_oidc_session() is True
        else (None, False)
    )


def _persist_inferred_auth_mechanism(
    mechanism: AuthMechanism, *, path: Path | None
) -> None:
    """Best-effort one-time write of a durably inferred legacy mechanism."""
    try:
        write_persisted_auth_mechanism(
            mechanism, source=AuthMechanismSource.INFERRED, path=path
        )
    except OSError as exc:
        logger.warning(
            "Could not persist inferred auth mechanism %s: %s", mechanism.value, exc
        )


def has_explicit_shell_api_key(env_var: str = _MISTRAL_API_KEY_ENV) -> bool:
    """Whether ``env_var`` is explicitly set to a non-blank value in the shell
    environment (excluding values Vibe loaded from ``$VIBE_HOME/.env`` at
    start).
    """
    if not env_var:
        return False
    value = session_variables().get(env_var)
    if not value or not value.strip():
        return False
    if current_session_environment() is not None:
        # A client's environment holds what its shell set, never what Vibe
        # injected: its launcher leaves those out.
        return True
    # Lazy import: ``vibe.core.config`` would push startup imports over budget
    # when ``MISTRAL_API_KEY`` is unset.
    from vibe.core.config import env_value_origin

    return env_value_origin(env_var) is None


def _resolve_configured_cli_auth_mechanism(
    path: Path | None = None,
    *,
    persist_inferred: bool = True,
    ignore_process_env: bool = False,
) -> ResolvedAuthMechanism:
    """Resolve the CLI's configured (non-ephemeral) auth mechanism."""
    persisted = read_persisted_auth_mechanism_with_source(path)
    if persisted is not None:
        return persisted
    inferred, should_persist = _infer_legacy_auth_mechanism(
        ignore_process_env=ignore_process_env
    )
    if inferred is not None:
        if persist_inferred and should_persist:
            _persist_inferred_auth_mechanism(inferred, path=path)
        return ResolvedAuthMechanism(
            mechanism=inferred, source=AuthMechanismSource.INFERRED
        )
    return ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC if oidc_enabled() else AuthMechanism.API_KEY,
        source=AuthMechanismSource.DEFAULT,
    )


def resolve_cli_auth_mechanism(path: Path | None = None) -> ResolvedAuthMechanism:
    """The CLI's effective Mistral auth mechanism and how it was decided.

    An explicit process/editor ``MISTRAL_API_KEY`` environment variable
    (excluding values Vibe injected from ``$VIBE_HOME/.env`` or the OS
    keyring) overrides persisted OIDC ephemerally for this process/connection
    without modifying ``auth_mechanism.json`` (``source="inferred"``).

    Otherwise, a persisted setup selection always wins over the rollout flag
    so enabling or disabling ``VIBE_CLI_OIDC_ENABLED`` never silently switches
    an already configured CLI between API-key and OIDC mode. When no choice
    has been persisted yet (legacy upgrade), existing stored credentials are
    inspected (and durable inferences are written once to
    ``auth_mechanism.json`` with ``source="inferred"`` so future calls skip
    repeated ``.env``/keyring probes) before falling back to the rollout flag
    (``source="default"``).
    """
    if has_explicit_shell_api_key(_MISTRAL_API_KEY_ENV):
        return ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
        )
    resolved = _resolve_configured_cli_auth_mechanism(path)
    if (
        resolved.mechanism is AuthMechanism.OIDC
        and resolved.source is AuthMechanismSource.DEFAULT
    ):
        from vibe.utils.api_keys import has_session_credential

        if (
            has_session_credential(_MISTRAL_API_KEY_ENV)
            and _probe_stored_oidc_session() is not True
        ):
            return ResolvedAuthMechanism(
                mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
            )
    return resolved


def effective_cli_auth_mechanism(path: Path | None = None) -> AuthMechanism:
    """The CLI's effective Mistral auth mechanism for a new connection/process."""
    return resolve_cli_auth_mechanism(path).mechanism


def has_configured_cli_oidc(path: Path | None = None) -> bool:
    """Whether the CLI is configured for OIDC, ignoring any ephemeral shell
    ``MISTRAL_API_KEY`` override and without persisting inferred state.
    """
    return (
        _resolve_configured_cli_auth_mechanism(
            path, persist_inferred=False, ignore_process_env=True
        ).mechanism
        is AuthMechanism.OIDC
    )


__all__ = [
    "AuthMechanism",
    "AuthMechanismSource",
    "ResolvedAuthMechanism",
    "clear_auth_mechanism_cache",
    "clear_persisted_auth_mechanism",
    "effective_cli_auth_mechanism",
    "has_configured_cli_oidc",
    "has_explicit_shell_api_key",
    "read_persisted_auth_mechanism",
    "read_persisted_auth_mechanism_with_source",
    "resolve_cli_auth_mechanism",
    "write_persisted_auth_mechanism",
]
