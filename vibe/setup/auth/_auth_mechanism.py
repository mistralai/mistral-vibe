"""Persisted CLI authentication mechanism choice (``api_key`` or ``oidc``).

Setup records which mechanism the user chose for first-party Mistral
authentication so restarts and rollout-flag changes preserve that choice
instead of silently switching mechanisms. Kept lightweight (stdlib + ``vibe``
path/IO utilities only) so it stays on the fast startup import path.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
import json
import os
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
# The legacy-key probe's name among the keyring reads an app server's loop
# leaves to a thread (``KeyringReads``): not the key's, which it never reads.
_MISTRAL_API_KEY_PROBE = f"probe:{_MISTRAL_API_KEY_ENV}"
AUTH_MECHANISM_ENV_VAR = "VIBE_AUTH_MECHANISM"
_CUSTOM_CONSOLE_URL_ENV_VAR = "VIBE_CUSTOM_CONSOLE_URL"
_CI_ENV_VARS: tuple[str, ...] = (
    "CI",
    "GITHUB_ACTIONS",
    "BUILDKITE",
    "GITLAB_CI",
    "JENKINS_URL",
    "CIRCLECI",
    "TF_BUILD",
)
_FALSY_ENV_VALUES = frozenset({"", "0", "false"})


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
    ignore_shell_api_key: bool = False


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
    ignore_shell_api_key = (
        data.get("ignore_shell_api_key") is True
        and parsed_mechanism is AuthMechanism.OIDC
    )
    return ResolvedAuthMechanism(
        mechanism=parsed_mechanism,
        source=source,
        ignore_shell_api_key=ignore_shell_api_key,
    )


def write_persisted_auth_mechanism(
    mechanism: AuthMechanism,
    *,
    source: AuthMechanismSource = AuthMechanismSource.EXPLICIT,
    ignore_shell_api_key: bool = False,
    path: Path | None = None,
) -> None:
    """Atomically persist the CLI's selected authentication mechanism."""
    target = path if path is not None else AUTH_MECHANISM_FILE.path
    target.parent.mkdir(parents=True, exist_ok=True)
    effective_ignore = bool(ignore_shell_api_key) and mechanism is AuthMechanism.OIDC
    record: dict[str, object] = {
        "version": _VERSION,
        "mechanism": mechanism.value,
        "source": source.value,
    }
    if effective_ignore:
        record["ignore_shell_api_key"] = True
    payload = json.dumps(record) + "\n"
    atomic_write_bytes(target, payload.encode("utf-8"))
    _remember(
        target,
        file_signature(target),
        ResolvedAuthMechanism(
            mechanism=mechanism, source=source, ignore_shell_api_key=effective_ignore
        ),
    )


def clear_persisted_auth_mechanism(
    *, path: Path | None = None, raise_on_error: bool = False
) -> None:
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
        if raise_on_error:
            raise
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
        config = OidcConfig.from_env()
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
    """Whether the OS keyring holds a legacy ``MISTRAL_API_KEY``, as
    ``keyring_has_api_key`` tells it: on macOS, without reading the secret.
    """
    from keyring.errors import KeyringError

    from vibe.utils.keyring import keyring_has_api_key

    try:
        return keyring_has_api_key(_MISTRAL_API_KEY_ENV)
    except KeyringError:
        return False


def _keyring_holds_mistral_api_key() -> bool | None:
    """Whether the OS keyring holds a legacy ``MISTRAL_API_KEY``; ``None``
    when it cannot be told yet.

    On an app server's loop the keyring is never read there (``KeyringReads``):
    the probe runs on a thread, under a name of its own so it is never taken
    for a read of the key itself, and until it has answered once nothing is
    known. It reads as ``_has_cached_keyring_api_key`` does: a keyring that
    cannot be searched is no key, and a miss is never cached for the resolving reads.
    Elsewhere, ``_has_cached_keyring_api_key`` itself.
    """
    from vibe.utils.api_keys import process_keyring_reads
    from vibe.utils.keyring import (
        cached_probe_answer,
        keyring_holds_api_key,
        probe_generation,
        refresh_probe_answer,
        remember_probe_answer,
    )
    from vibe.utils.keyring_reads import ReadOutcome

    reads = process_keyring_reads()
    if not reads.on_its_loop():
        return _has_cached_keyring_api_key()

    def probe() -> ReadOutcome:
        # Every connection is told when the answer changed only: an answer
        # the cache keeps for a short while is probed again as often.
        if refresh_probe_answer(_MISTRAL_API_KEY_ENV):
            return ReadOutcome.ANSWERED
        return ReadOutcome.UNCHANGED

    generation = probe_generation()

    def broken(_error: Exception) -> None:
        # A backend broken outside ``KeyringError``: no key, as above.
        remember_probe_answer(_MISTRAL_API_KEY_ENV, False, generation=generation)

    return reads.read_entry(
        _MISTRAL_API_KEY_PROBE,
        cached=partial(cached_probe_answer, _MISTRAL_API_KEY_ENV),
        read=partial(keyring_holds_api_key, _MISTRAL_API_KEY_ENV),
        fill=probe,
        remember_failure=broken,
    )


def _infer_legacy_auth_mechanism() -> tuple[AuthMechanism | None, bool]:
    """Infer the pre-upgrade mechanism when ``auth_mechanism.json`` is absent.

    Returns ``(mechanism, persist)`` where ``persist`` is ``True`` only when
    the inferred choice came from a definitive read of durable on-disk /
    keyring state (never from an ephemeral shell export, and never when the
    OIDC keyring probe was indeterminate such as a locked keyring or a session
    for different OIDC settings), so one-time migration writes
    ``auth_mechanism.json`` only on a clear yes or no.

    Preserves existing setups across upgrades:
    - When CLI OIDC has a client registration for the configured issuer (always
      true for built-in SaaS issuers):
      - If a durable ``MISTRAL_API_KEY`` exists (in ``$VIBE_HOME/.env`` or OS
        keyring):
        - If a matching OIDC session is stored, keep ``OIDC`` (and persist it).
        - If the OIDC slot is definitively empty, keep ``API_KEY`` (and persist
          it) so upgrading never silently switches an existing API-key user to
          OIDC.
        - If the OIDC probe is indeterminate (locked keyring, unreadable slot,
          or session for different OIDC settings), keep ``API_KEY`` for this
          run without persisting so a transient read failure cannot permanently
          lock in ``api_key``.
      - If the keyring cannot tell yet whether it holds one (an app server's
        loop left its read to a thread), go on as if it did, without
        persisting: never taken for "no API key".
    - When a custom ``VIBE_CLI_OIDC_ISSUER`` has no client registration, returns
      ``(None, False)`` so resolution falls back to ``API_KEY``.
    """
    if not oidc_enabled():
        return None, False
    holds_api_key = (
        True if _env_file_holds_mistral_api_key() else _keyring_holds_mistral_api_key()
    )
    if holds_api_key is not False:
        oidc_probe = _probe_stored_oidc_session()
        if oidc_probe is True:
            return AuthMechanism.OIDC, holds_api_key is True
        return AuthMechanism.API_KEY, holds_api_key is True and oidc_probe is False
    return None, False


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


def is_ci_env(environ: Mapping[str, str] | None = None) -> bool:
    """Whether standard CI environment variables indicate a non-interactive CI run."""
    env = session_variables() if environ is None else environ
    for name in _CI_ENV_VARS:
        value = env.get(name)
        if value is not None and value.strip().lower() not in _FALSY_ENV_VALUES:
            return True
    return False


def env_auth_mechanism_override(
    environ: Mapping[str, str] | None = None,
) -> AuthMechanism | None:
    """Explicit one-off ``VIBE_AUTH_MECHANISM`` environment override, if valid."""
    env = session_variables() if environ is None else environ
    raw = env.get(AUTH_MECHANISM_ENV_VAR)
    if raw is None:
        return None
    normalized = raw.strip().lower()
    if normalized == AuthMechanism.API_KEY.value:
        return AuthMechanism.API_KEY
    return None


def has_explicit_shell_api_key(
    env_var: str = _MISTRAL_API_KEY_ENV, *, environ: Mapping[str, str] | None = None
) -> bool:
    """Whether ``env_var`` is explicitly set to a non-blank value in the shell
    environment (excluding values Vibe loaded from ``$VIBE_HOME/.env`` at
    start).
    """
    if not env_var:
        return False
    env = session_variables() if environ is None else environ
    value = env.get(env_var)
    if not value or not value.strip():
        return False
    if (
        environ is not None and environ is not os.environ
    ) or current_session_environment() is not None:
        # A client's environment or pre-dotenv snapshot holds what its shell
        # set, never what Vibe injected from ``$VIBE_HOME/.env``.
        return True
    # Lazy import: ``vibe.core.config`` would push startup imports over budget
    # when ``MISTRAL_API_KEY`` is unset.
    from vibe.core.config import env_value_origin

    return env_value_origin(env_var) is None


def is_shell_api_key_ignored(
    env_var: str = _MISTRAL_API_KEY_ENV,
    *,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Whether an explicit shell ``env_var`` is present and ignored in favor of
    persisted explicit CLI OIDC (``ignore_shell_api_key=True``).
    """
    if env_var != _MISTRAL_API_KEY_ENV:
        return False
    if not has_explicit_shell_api_key(env_var, environ=environ):
        return False
    persisted = read_persisted_auth_mechanism_with_source(path)
    return (
        persisted is not None
        and persisted.mechanism is AuthMechanism.OIDC
        and persisted.source is AuthMechanismSource.EXPLICIT
        and persisted.ignore_shell_api_key
    )


def _resolve_configured_cli_auth_mechanism(
    path: Path | None = None, *, persist_inferred: bool = True
) -> ResolvedAuthMechanism:
    """Resolve the CLI's configured (non-ephemeral) auth mechanism."""
    persisted = read_persisted_auth_mechanism_with_source(path)
    if persisted is not None:
        return persisted
    inferred, should_persist = _infer_legacy_auth_mechanism()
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


def _has_pinned_console_url(environ: Mapping[str, str] | None = None) -> bool:
    """Whether ``VIBE_CUSTOM_CONSOLE_URL`` pins a valid custom/on-prem console.

    Lazy-imports ``onboarding_context`` only when the env var is non-empty so
    the fast startup import path never loads it in normal SaaS runs.
    """
    env = session_variables() if environ is None else environ
    raw = env.get(_CUSTOM_CONSOLE_URL_ENV_VAR)
    if raw is None:
        raw = next(
            (
                value
                for name, value in env.items()
                if name.upper() == _CUSTOM_CONSOLE_URL_ENV_VAR
            ),
            None,
        )
    if not raw or not raw.strip():
        return False
    from vibe.setup.auth.onboarding_context import pinned_console_url_from_env

    return pinned_console_url_from_env(environ=env) is not None


def resolve_cli_auth_mechanism(
    path: Path | None = None,
    *,
    entrypoint: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> ResolvedAuthMechanism:
    """The CLI's effective Mistral auth mechanism and how it was decided.

    Precedence:
    1. Explicit ``VIBE_AUTH_MECHANISM=api_key`` or an admin-pinned custom
       console (``VIBE_CUSTOM_CONSOLE_URL``) forces ``api_key`` ephemerally
       without modifying ``auth_mechanism.json`` (``source="explicit"``).
    2. An explicit process/editor ``MISTRAL_API_KEY`` environment variable
       (excluding values Vibe injected from ``$VIBE_HOME/.env`` or the OS
       keyring) overrides persisted OIDC ephemerally (``source="inferred"``),
       **except** in interactive sessions (not CI, not ``programmatic`` /
       ``vibe -p``) when ``auth_mechanism.json`` holds explicit OIDC with
       ``ignore_shell_api_key=True`` and CLI OIDC is configured.
    3. Otherwise, a persisted setup selection always wins over the default.
       When no choice has been persisted yet (legacy upgrade), existing stored
       credentials are inspected (and durable inferences are written once to
       ``auth_mechanism.json`` with ``source="inferred"`` so future calls skip
       repeated ``.env``/keyring probes) before falling back to the default
       (``OIDC`` when an OIDC client registration exists, else ``API_KEY``;
       ``source="default"``).
    """
    if env_auth_mechanism_override(
        environ
    ) is AuthMechanism.API_KEY or _has_pinned_console_url(environ):
        return ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.EXPLICIT
        )
    if has_explicit_shell_api_key(_MISTRAL_API_KEY_ENV, environ=environ):
        if entrypoint != "programmatic" and not is_ci_env(environ):
            persisted = read_persisted_auth_mechanism_with_source(path)
            if (
                persisted is not None
                and persisted.mechanism is AuthMechanism.OIDC
                and persisted.source is AuthMechanismSource.EXPLICIT
                and persisted.ignore_shell_api_key
                and oidc_enabled()
            ):
                return persisted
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


def effective_cli_auth_mechanism(
    path: Path | None = None,
    *,
    entrypoint: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> AuthMechanism:
    """The CLI's effective Mistral auth mechanism for a new connection/process."""
    return resolve_cli_auth_mechanism(
        path, entrypoint=entrypoint, environ=environ
    ).mechanism


def resolve_post_logout_auth_mechanism(
    environ: Mapping[str, str] | None = None,
) -> ResolvedAuthMechanism:
    """The CLI's post-logout default mechanism, without re-probing cleared stores.

    Sign-out has already removed persisted credentials and ``auth_mechanism.json``,
    so the effective mechanism depends only on ``VIBE_AUTH_MECHANISM``,
    ``VIBE_CUSTOM_CONSOLE_URL``, any remaining shell ``MISTRAL_API_KEY``, and
    whether CLI OIDC is configured.
    """
    if env_auth_mechanism_override(
        environ
    ) is AuthMechanism.API_KEY or _has_pinned_console_url(environ):
        return ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.EXPLICIT
        )
    if has_explicit_shell_api_key(_MISTRAL_API_KEY_ENV, environ=environ):
        return ResolvedAuthMechanism(
            mechanism=AuthMechanism.API_KEY, source=AuthMechanismSource.INFERRED
        )
    return ResolvedAuthMechanism(
        mechanism=AuthMechanism.OIDC if oidc_enabled() else AuthMechanism.API_KEY,
        source=AuthMechanismSource.DEFAULT,
    )


def has_configured_cli_oidc(path: Path | None = None) -> bool:
    """Whether the CLI is configured for OIDC, ignoring any ephemeral shell
    ``MISTRAL_API_KEY`` override and without persisting inferred state.
    """
    return (
        _resolve_configured_cli_auth_mechanism(path, persist_inferred=False).mechanism
        is AuthMechanism.OIDC
    )


__all__ = [
    "AUTH_MECHANISM_ENV_VAR",
    "AuthMechanism",
    "AuthMechanismSource",
    "ResolvedAuthMechanism",
    "clear_auth_mechanism_cache",
    "clear_persisted_auth_mechanism",
    "effective_cli_auth_mechanism",
    "env_auth_mechanism_override",
    "has_configured_cli_oidc",
    "has_explicit_shell_api_key",
    "is_ci_env",
    "is_shell_api_key_ignored",
    "read_persisted_auth_mechanism",
    "read_persisted_auth_mechanism_with_source",
    "resolve_cli_auth_mechanism",
    "resolve_post_logout_auth_mechanism",
    "write_persisted_auth_mechanism",
]
