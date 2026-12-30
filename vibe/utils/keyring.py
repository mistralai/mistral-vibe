from __future__ import annotations

from collections.abc import Callable
import configparser
from contextlib import closing
from dataclasses import dataclass
import hashlib
import hmac
import os
import subprocess
import sys
from threading import Lock
import time
from typing import Literal

import keyring
from keyring.backend import KeyringBackend
from keyring.backends.chainer import ChainerBackend
import keyring.backends.null
from keyring.errors import (
    KeyringError,
    KeyringLocked,
    NoKeyringError,
    PasswordDeleteError,
)

from vibe.observability.logging import logger
from vibe.utils import _posix_spawn
from vibe.utils.session_environment import session_variables

_KEYRING_SERVICE = "ai.mistral.vibe"
_LEGACY_KEYRING_SERVICES = ("vibe",)
API_KEY_KEYRING_SERVICE = _KEYRING_SERVICE
LEGACY_API_KEY_KEYRING_SERVICES = _LEGACY_KEYRING_SERVICES
_DISABLE_KEYRING_ENV_VAR = "VIBE_TEST_DISABLE_KEYRING"
SKIP_KEYRING_SIGN_OUT_ENV_VAR = "VIBE_SKIP_KEYRING_SIGN_OUT"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
# Long enough to type a password into the unlock dialog, short enough that an
# unattended run fails instead of waiting on a dialog nobody sees.
SECURITY_TIMEOUT_SECONDS = 60
# Shared by the back-to-back reads of one startup, retried on the user's next turn.
READ_FAILURE_TTL_SECONDS = 10


@dataclass(frozen=True, slots=True)
class _ReadFailure:
    reason: str
    failed_at: float


class _KeychainTimeoutError(KeyringError):
    pass


class _SecretServiceLockedError(KeyringLocked):
    _vibe_keyring_error_category: KeyringErrorCategory = "secret_service"


class KeyringNoDefaultCollectionError(_SecretServiceLockedError):
    """Raised on Linux Secret Service when no default collection exists."""


class KeyringSecretTooLargeError(KeyringError):
    pass


type KeyringErrorCategory = Literal[
    "secret_service", "dbus", "os_error", "keyring_error"
]


_WINDOWS_ERROR_BAD_STUB_DATA = 1783
_WINDOWS_CREDENTIAL_FUNCTIONS = frozenset({"CredRead", "CredWrite", "CredDelete"})
# Exceptions keyring.core.load_config() can raise on an unreadable or malformed
# keyringrc.cfg (Path.exists() -> PermissionError/OSError, RawConfigParser.read()
# -> configparser.Error or UnicodeDecodeError) and file-backed backends can raise
# on unreadable/corrupt password stores.
KEYRING_CONFIG_ERRORS = (OSError, configparser.Error, UnicodeDecodeError)
_KEYRING_ERROR_CATEGORY_ATTR = "_vibe_keyring_error_category"
_SECRET_STORAGE_LOCKED_TYPES = (
    ("secretstorage.exceptions", "LockedException"),
    ("secretstorage", "LockedException"),
)
_SECRET_STORAGE_ERROR_TYPES = (
    ("secretstorage.exceptions", "SecretStorageException"),
    ("secretstorage", "SecretStorageException"),
)
_DBUS_ERROR_TYPES = (
    ("jeepney.wrappers", "DBusErrorResponse"),
    ("jeepney", "DBusErrorResponse"),
    ("jeepney.auth", "AuthenticationError"),
)


_cache_lock = Lock()
_api_key_cache: dict[str, str | None | _ReadFailure] = {}
_read_locks: dict[str, Lock] = {}
# A Keychain that timed out on one key would make every other key wait it out again.
_keychain_timeout: _ReadFailure | None = None
# Whether the keyring held a key when an app server's loop last had it probed
# on a thread (``keyring_holds_api_key``), and when. Apart from
# ``_api_key_cache``, which a probe never fills: probed again once
# ``READ_FAILURE_TTL_SECONDS`` have passed, so a key another process stores
# later is still found.
_probe_cache: dict[str, tuple[bool, float]] = {}
# Bumped by every write, delete or forget of a cached key: a probe that started
# before one never records its answer, which may predate it.
_probe_generation = 0
# Substring in security's output when an item doesn't exist.
_SECURITY_NOT_FOUND = "could not be found"


def is_keyring_disabled() -> bool:
    return os.environ.get(_DISABLE_KEYRING_ENV_VAR) == "1"


def is_keyring_sign_out_skipped() -> bool:
    return (
        session_variables().get(SKIP_KEYRING_SIGN_OUT_ENV_VAR, "").strip().lower()
        in _TRUTHY_ENV_VALUES
    )


def format_keyring_manual_delete_hint(
    service: str,
    *,
    legacy_services: tuple[str, ...] = (),
    platform: str | None = None,
    windows: bool | None = None,
) -> str:
    """Return per-OS instructions for manually deleting a keyring service entry."""
    active_platform = sys.platform if platform is None else platform
    is_win = (active_platform == "win32") if windows is None else windows
    services = (service, *legacy_services)
    service_label = (
        service
        if not legacy_services
        else f"{service} / legacy {', '.join(legacy_services)}"
    )
    if is_win:
        return f"Credential Manager ({service_label})"
    if active_platform == "darwin":
        return f"Keychain Access ({service_label})"
    if active_platform.startswith("linux"):
        commands = " or ".join(
            f"`secret-tool clear service {name}`" for name in services
        )
        return f"Seahorse or {commands}"
    return (
        f"Keychain Access ({service_label} on macOS), "
        f"Credential Manager ({service_label} on Windows), or "
        f"Seahorse / `secret-tool clear service {service}` (Linux)"
    )


def _is_keyring_disabled() -> bool:
    return is_keyring_disabled()


def _should_use_macos_security() -> bool:
    return sys.platform == "darwin" and not _has_installed_keyring_backend()


def _has_installed_keyring_backend() -> bool:
    # A backend class from outside the keyring package, installed with
    # keyring.set_keyring by a test or script (a fake, a mock), must win:
    # /usr/bin/security would read, write and delete the user's real Keychain
    # items behind its back. keyring's own backends do not count, even null or
    # fail: keyring loads them itself from a user's PYTHON_KEYRING_BACKEND or
    # keyringrc once anything calls get_keyring. To keep a script off the
    # Keychain without a fake backend, set VIBE_TEST_DISABLE_KEYRING=1.
    backend = getattr(keyring.core, "_keyring_backend", None)
    return backend is not None and not type(backend).__module__.startswith("keyring.")


_SECURITY_ERR_ITEM_NOT_FOUND = 44
_SECURITY_EXECUTABLE = "/usr/bin/security"


def _exec_security(
    argv: list[str], *, timeout: int
) -> subprocess.CompletedProcess[str]:
    if _posix_spawn.posix_spawn_usable():
        try:
            result = _posix_spawn.run_posix_captured(
                argv, timeout=float(timeout), capture_stderr=True
            )
        except NotImplementedError as exc:
            _posix_spawn.mark_posix_spawn_refused(exc)
        else:
            if result is None:
                raise subprocess.TimeoutExpired(argv, timeout)
            code, stdout_bytes, stderr_bytes = result
            stdout = stdout_bytes.decode("utf-8", errors="replace")
            stderr = stderr_bytes.decode("utf-8", errors="replace")
            if code != 0:
                raise subprocess.CalledProcessError(
                    code, argv, output=stdout, stderr=stderr
                )
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=stderr)
    return subprocess.run(
        argv,
        text=True,
        capture_output=True,
        check=True,
        timeout=timeout,
        close_fds=True,
    )


def _run_security(
    args: list[str], *, redact_exception: bool = False
) -> subprocess.CompletedProcess[str]:
    try:
        return _exec_security(
            [_SECURITY_EXECUTABLE, *args], timeout=SECURITY_TIMEOUT_SECONDS
        )
    except FileNotFoundError as exc:
        raise KeyringError("Can't run macOS Keychain security command") from (
            None if redact_exception else exc
        )
    except subprocess.TimeoutExpired as exc:
        raise _KeychainTimeoutError(
            f"macOS Keychain did not answer within {SECURITY_TIMEOUT_SECONDS}s; "
            "it may be locked or waiting for approval"
        ) from (None if redact_exception else exc)
    except _posix_spawn.PosixReapStatusUnknownError as exc:
        raise KeyringError(
            "Can't tell whether the macOS Keychain command succeeded"
        ) from (None if redact_exception else exc)


def _is_security_not_found(exc: subprocess.CalledProcessError) -> bool:
    if exc.returncode == _SECURITY_ERR_ITEM_NOT_FOUND:
        return True
    output = f"{exc.stdout or ''}\n{exc.stderr or ''}".lower()
    return _SECURITY_NOT_FOUND in output


def _delete_macos_password(service: str, username: str) -> None:
    try:
        _run_security(["delete-generic-password", "-s", service, "-a", username])
    except subprocess.CalledProcessError as exc:
        if _is_security_not_found(exc):
            raise PasswordDeleteError() from exc
        raise KeyringError("Can't delete password in macOS Keychain") from exc


def _raise_windows_credential_error(exc: Exception, action: str) -> None:
    # keyring maps only "not found"; other win32cred pywintypes.error escape as is.
    funcname = getattr(exc, "funcname", None)
    if funcname not in _WINDOWS_CREDENTIAL_FUNCTIONS:
        return
    # CredWrite fails with 1783 for a secret over 2560 bytes.
    too_large = (
        funcname == "CredWrite"
        and getattr(exc, "winerror", None) == _WINDOWS_ERROR_BAD_STUB_DATA
    )
    error = KeyringSecretTooLargeError if too_large else KeyringError
    raise error(f"Can't {action} Windows Credential Manager: {exc}") from exc


def _loaded_exception_types(
    candidates: tuple[tuple[str, str], ...],
) -> tuple[type[BaseException], ...]:
    # Inspect already-loaded modules only so startup import cost stays clean
    # and secretstorage/jeepney are never imported eagerly.
    types_: list[type[BaseException]] = []
    for module_name, attr in candidates:
        module = sys.modules.get(module_name)
        if module is None:
            continue
        candidate = getattr(module, attr, None)
        if (
            isinstance(candidate, type)
            and issubclass(candidate, BaseException)
            and candidate not in types_
        ):
            types_.append(candidate)
    return tuple(types_)


def _raise_system_keyring_error(exc: Exception, action: str) -> None:
    # keyring's SecretService backend leaves dbus_init(), unlock(), search_items(),
    # create_item(), and Item operations outside try/except SecretStorageException,
    # and keyring.core.load_config() only catches FileNotFoundError when reading
    # keyringrc.cfg, letting raw SecretStorage/D-Bus/socket/config/decode errors
    # escape as non-KeyringError.
    locked_types = _loaded_exception_types(_SECRET_STORAGE_LOCKED_TYPES)
    if locked_types and isinstance(exc, locked_types):
        raise KeyringLocked(f"Can't {action} Linux Secret Service: {exc}") from exc
    secret_storage_types = _loaded_exception_types(_SECRET_STORAGE_ERROR_TYPES)
    if secret_storage_types and isinstance(exc, secret_storage_types):
        raise KeyringError(f"Can't {action} Linux Secret Service: {exc}") from exc
    dbus_error_types = _loaded_exception_types(_DBUS_ERROR_TYPES)
    if dbus_error_types and isinstance(exc, dbus_error_types):
        raise KeyringError(f"Can't {action} Linux Secret Service: {exc}") from exc
    if isinstance(exc, KEYRING_CONFIG_ERRORS):
        err = KeyringError(f"Can't {action} system keyring")
        if isinstance(exc, OSError):
            setattr(err, _KEYRING_ERROR_CATEGORY_ATTR, "os_error")
        raise err from None


def _normalize_keyring_exception(exc: Exception, action: str) -> None:
    _raise_windows_credential_error(exc, action)
    _raise_system_keyring_error(exc, action)


def classify_keyring_error(exc: BaseException) -> KeyringErrorCategory:
    """Classify a keyring exception into a closed vocabulary without importing
    optional backend packages or exposing raw error text.
    """
    secret_storage_types = _loaded_exception_types(_SECRET_STORAGE_ERROR_TYPES)
    dbus_error_types = _loaded_exception_types(_DBUS_ERROR_TYPES)
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        match getattr(cur, _KEYRING_ERROR_CATEGORY_ATTR, None):
            case "secret_service" | "dbus" | "os_error" | "keyring_error" as category:
                return category
            case _:
                pass
        if secret_storage_types and isinstance(cur, secret_storage_types):
            return "secret_service"
        if dbus_error_types and isinstance(cur, dbus_error_types):
            return "dbus"
        if isinstance(cur, OSError):
            return "os_error"
        cur = (
            cur.__cause__
            if cur.__cause__ is not None
            else (None if cur.__suppress_context__ else cur.__context__)
        )
    return "keyring_error"


def _load_keyring_backend() -> KeyringBackend:
    try:
        return keyring.get_keyring()
    except KeyringError:
        raise
    except ImportError as exc:
        raise NoKeyringError("Can't load keyring backend") from exc
    except Exception as exc:
        _raise_windows_credential_error(exc, "initialize")
        if isinstance(exc, KEYRING_CONFIG_ERRORS):
            raise NoKeyringError("Can't load keyring backend") from None
        _raise_system_keyring_error(exc, "initialize")
        raise


def get_keyring_backend() -> KeyringBackend:
    """Return ``keyring.get_keyring()``, normalizing backend and config errors."""
    return _load_keyring_backend()


def _call_keyring[T](action: str, operation: Callable[[], T]) -> T:
    try:
        return operation()
    except KeyringError:
        raise
    except ImportError as exc:
        raise NoKeyringError("Can't load keyring backend") from exc
    except Exception as exc:
        _normalize_keyring_exception(exc, action)
        raise


def _secret_service_write_target(backend: KeyringBackend) -> KeyringBackend | None:
    from keyring.backends.SecretService import Keyring as SecretServiceKeyring

    if isinstance(backend, SecretServiceKeyring):
        return backend
    if isinstance(backend, ChainerBackend):
        # ChainerBackend.set_password dispatches to the highest-priority backend
        # first (SecretService has priority 5, ahead of KWallet / keyrings.alt),
        # so pre-check when SecretService is that first write target.
        backends = backend.backends
        if backends and isinstance(backends[0], SecretServiceKeyring):
            return backends[0]
    return None


def _ensure_secret_service_writable(backend: KeyringBackend) -> None:
    # keyring's Secret Service write calls get_default_collection() / unlock(),
    # which spawns a blocking /usr/libexec/gcr-prompter dialog with no timeout
    # when the default collection is missing or locked. Match
    # _may_hold_secret_service_item's fail-closed design across Linux (both
    # headless/SSH and local desktop): never trigger an unbounded prompt.
    # Called inside _call_keyring, which normalizes SecretStorage, D-Bus, and
    # OSError failures into classified KeyringError / KeyringLocked exceptions.
    if sys.platform != "linux":
        return
    target = _secret_service_write_target(backend)
    if target is None:
        return
    import secretstorage

    preferred = getattr(target, "preferred_collection", None)
    with closing(secretstorage.dbus_init()) as connection:
        try:
            collection = (
                secretstorage.Collection(connection)
                if preferred is None
                else secretstorage.Collection(connection, preferred)
            )
        except secretstorage.ItemNotFoundException as exc:
            if preferred is None:
                raise KeyringNoDefaultCollectionError(
                    "The system keyring has no default collection"
                ) from exc
            raise
        if collection.is_locked():
            raise _SecretServiceLockedError("The system keyring is locked")


def _set_password(
    service: str, username: str, password: str, *, allow_any_app: bool = True
) -> None:
    if not _should_use_macos_security():
        backend = _load_keyring_backend()

        def _set() -> None:
            _ensure_secret_service_writable(backend)
            keyring.set_password(service, username, password)

        _call_keyring("store password in", _set)
        return

    try:
        _delete_macos_password(service, username)
    except PasswordDeleteError:
        pass
    args = ["add-generic-password", "-s", service, "-a", username, "-w", password]
    if allow_any_app:
        args.append("-A")
    try:
        _run_security(args, redact_exception=True)
    except subprocess.CalledProcessError:
        # Never chain ``CalledProcessError``: its ``cmd`` holds ``-w <secret>``.
        raise KeyringError("Can't store password in macOS Keychain") from None


def _may_hold_secret_service_item(
    backend: KeyringBackend, service: str, username: str
) -> bool:
    # keyring's Secret Service read unlocks its collection before searching,
    # so a missing key still raises an unlock prompt that can wait forever.
    if sys.platform != "linux":
        return True
    from keyring.backends.SecretService import Keyring as SecretServiceKeyring

    if not isinstance(backend, SecretServiceKeyring):
        return True
    from jeepney.wrappers import DBusErrorResponse
    import secretstorage

    preferred = getattr(backend, "preferred_collection", None)
    scheme = backend.schemes[backend.scheme]
    attributes = {scheme["username"]: username, scheme["service"]: service}
    try:
        with closing(secretstorage.dbus_init()) as connection:
            try:
                collection = (
                    secretstorage.Collection(connection)
                    if preferred is None
                    else secretstorage.Collection(connection, preferred)
                )
            except secretstorage.ItemNotFoundException:
                # keyring prompts to create a missing default collection, but
                # raises its own error for a missing preferred one.
                return preferred is not None
            if not collection.is_locked():
                return True
            # The service-wide search never prompts, but some providers
            # (KeePassXC) skip locked collections, so a miss stays unknown.
            items = secretstorage.search_items(connection, attributes)
            if next(items, None) is not None:
                return True
            raise _SecretServiceLockedError("The system keyring is locked")
    except (secretstorage.SecretStorageException, DBusErrorResponse, OSError):
        return True


def _get_password(service: str, username: str) -> str | None:
    if _should_use_macos_security():
        return _find_macos_password(service, username, read_secret=True)

    backend = _load_keyring_backend()
    return _call_keyring(
        "get password from",
        lambda: (
            keyring.get_password(service, username)
            if _may_hold_secret_service_item(backend, service, username)
            else None
        ),
    )


def _find_macos_password(
    service: str, username: str, *, read_secret: bool
) -> str | None:
    """The item's secret, or ``""`` when ``read_secret`` is off and it exists.

    Without -w, security reads only the item's attributes, which its ACL does
    not guard: an item another binary wrote (the legacy service, written by
    Python keyring) raises no "security wants to use" dialog.
    """
    args = ["find-generic-password", "-s", service, "-a", username]
    try:
        result = _run_security([*args, "-w"] if read_secret else args)
    except subprocess.CalledProcessError as exc:
        if _is_security_not_found(exc):
            return None
        detail = (exc.stderr or "").strip()
        message = "Can't get password from macOS Keychain"
        raise KeyringError(f"{message}: {detail}" if detail else message) from exc
    return result.stdout.removesuffix("\n") if read_secret else ""


def _delete_password(service: str, username: str) -> None:
    if _should_use_macos_security():
        _delete_macos_password(service, username)
        return

    # Load through _call_keyring rather than _load_keyring_backend so broken
    # keyringrc.cfg errors fail closed as KeyringError instead of NoKeyringError
    # (which sign-out treats as "no backend, nothing to remove").
    # Only short-circuit null.Keyring (whose delete_password is a silent no-op):
    # fail.Keyring.delete_password raises NoKeyringError on its own, and
    # delegating to keyring.delete_password preserves callers/tests that patch
    # keyring.delete_password directly on headless hosts where get_keyring()
    # returns fail.Keyring.
    backend = _call_keyring("delete password in", keyring.get_keyring)
    if isinstance(backend, keyring.backends.null.Keyring):
        raise NoKeyringError("No usable keyring backend")

    def _delete() -> None:
        if not _may_hold_secret_service_item(backend, service, username):
            raise PasswordDeleteError("No such password!")
        keyring.delete_password(service, username)

    _call_keyring("delete password in", _delete)


def read_keyring_secret(service: str, username: str) -> str | None:
    """Read a secret for ``(service, username)`` using Vibe's OS keyring backend.

    On macOS, routes through ``/usr/bin/security`` with a bounded timeout so
    items are not pinned to a single Python binary's ``cdhash`` ACL, unless a
    test or script installed its own backend with ``keyring.set_keyring``. On Linux,
    checks Secret Service availability without unlocking an empty collection.
    """
    if _is_keyring_disabled():
        return None
    return _get_password(service, username)


def write_keyring_secret(service: str, username: str, secret: str) -> None:
    """Store a secret for ``(service, username)`` using Vibe's OS keyring backend.

    On macOS, recreates the item via ``/usr/bin/security add-generic-password``
    without ``-A`` so macOS Keychain trusts ``/usr/bin/security`` across Python
    and binary upgrades without granting every application silent access. On
    Linux, verifies Secret Service has an unlocked collection before writing so
    a missing or locked collection fails closed instead of hanging on a prompt.
    """
    if _is_keyring_disabled():
        raise KeyringError("keyring disabled")
    _set_password(service, username, secret, allow_any_app=False)


def delete_keyring_secret(service: str, username: str) -> None:
    """Delete a secret for ``(service, username)`` using Vibe's OS keyring backend."""
    if _is_keyring_disabled():
        return
    _delete_password(service, username)


def _migrate_legacy_password(username: str, password: str, legacy_service: str) -> None:
    try:
        _set_password(_KEYRING_SERVICE, username, password)
    except KeyringError:
        return
    try:
        _delete_password(legacy_service, username)
    except KeyringError:
        pass


def _delete_legacy_passwords(username: str) -> None:
    for legacy_service in _LEGACY_KEYRING_SERVICES:
        try:
            _delete_password(legacy_service, username)
        except KeyringError:
            pass


def _get_uncached_password(
    username: str, *, search_legacy_services: bool, migrate_legacy: bool = True
) -> str | None:
    services = (_KEYRING_SERVICE, *_LEGACY_KEYRING_SERVICES)
    if not search_legacy_services:
        services = (_KEYRING_SERVICE,)
    locked: _SecretServiceLockedError | None = None
    for service in services:
        try:
            api_key = _get_password(service, username)
        except _SecretServiceLockedError as exc:
            # Another service name may still match outside the locked collection.
            locked = exc
            continue
        if api_key is None:
            continue
        if migrate_legacy and service != _KEYRING_SERVICE:
            _migrate_legacy_password(username, api_key, service)
        return api_key
    if locked is not None:
        raise locked
    return None


def _holds_uncached_password(username: str) -> bool:
    if not _should_use_macos_security():
        return bool(
            _get_uncached_password(
                username, search_legacy_services=True, migrate_legacy=False
            )
        )
    return any(
        _find_macos_password(service, username, read_secret=False) is not None
        for service in (_KEYRING_SERVICE, *_LEGACY_KEYRING_SERVICES)
    )


def get_api_key_from_keyring(
    env_key: str, *, search_legacy_services: bool = True
) -> str | None:
    """Read a secret, optionally without the pre-rename service-name fallback.

    Callers whose secrets were never written under the legacy service names pass
    ``search_legacy_services=False``: on macOS every service tried is a separate
    ``security`` subprocess, and a miss otherwise pays for all of them.
    """
    value, _answered = _read_api_key(
        env_key, search_legacy_services=search_legacy_services
    )
    return value


def fill_api_key_cache(env_key: str) -> bool:
    """``get_api_key_from_keyring(env_key)`` for its cache alone: whether the
    keyring answered, the answer then cached. ``False`` only on a host with no
    keyring backend, whose answer is never cached.
    """
    _value, answered = _read_api_key(env_key, search_legacy_services=True)
    return answered


def _read_api_key(
    env_key: str, *, search_legacy_services: bool
) -> tuple[str | None, bool]:
    if not env_key:
        return None, True
    if _is_keyring_disabled():
        return None, True

    with _cache_lock:
        _drop_expired_failure(env_key)
        if env_key in _api_key_cache:
            return _value(_api_key_cache[env_key]), True
        read_lock = _read_locks.setdefault(env_key, Lock())

    # One read per key at a time: on a locked Keychain every concurrent read
    # would raise its own dialog and wait out its own timeout.
    with read_lock:
        with _cache_lock:
            _drop_expired_failure(env_key)
            if env_key in _api_key_cache:
                return _value(_api_key_cache[env_key]), True
            recent_timeout = _recent_keychain_timeout()
        result: str | None | _ReadFailure
        try:
            result = recent_timeout or _get_uncached_password(
                env_key, search_legacy_services=search_legacy_services
            )
        except NoKeyringError:
            return None, False
        except KeyringError as exc:
            logger.warning("Keyring read failed for %s: %s", env_key, exc)
            result = _ReadFailure(str(exc) or type(exc).__name__, time.monotonic())
            if isinstance(exc, _KeychainTimeoutError):
                _remember_keychain_timeout(result)

        # Keyed on the name alone, not on the flag: a miss cached by a caller that
        # skipped the legacy services would otherwise be served to one that wanted
        # them. Safe only because the two sets of names are disjoint -- env var keys
        # on one side, MCP OAuth aliases on the other.
        with _cache_lock:
            return _value(_api_key_cache.setdefault(env_key, result)), True


def cached_keyring_answer(env_key: str) -> tuple[str | None, bool]:
    """What ``get_api_key_from_keyring`` would answer from its cache alone,
    and whether it would read the keyring first: nothing is cached for
    ``env_key`` yet, or its cached failure has expired. Never reads the keyring.
    """
    if not env_key or _is_keyring_disabled():
        return None, False
    with _cache_lock:
        if env_key not in _api_key_cache:
            return None, True
        cached = _api_key_cache[env_key]
    if isinstance(cached, _ReadFailure):
        return None, _is_expired(cached)
    return cached, False


def remember_keyring_read_failure(env_key: str, error: Exception) -> None:
    """Cache a read that raised outside ``KeyringError`` (a broken backend) as
    ``get_api_key_from_keyring`` caches a ``KeyringError``: its reason is named
    (``keyring_read_failure``), and the keyring is read again once
    ``READ_FAILURE_TTL_SECONDS`` have passed. An answer cached meanwhile stands.
    """
    failure = _ReadFailure(str(error) or type(error).__name__, time.monotonic())
    with _cache_lock:
        _api_key_cache.setdefault(env_key, failure)


def keyring_read_failure(env_key: str) -> str | None:
    with _cache_lock:
        _drop_expired_failure(env_key)
        cached = _api_key_cache.get(env_key)
    return cached.reason if isinstance(cached, _ReadFailure) else None


def _value(cached: str | None | _ReadFailure) -> str | None:
    return None if isinstance(cached, _ReadFailure) else cached


def _is_expired(failure: _ReadFailure) -> bool:
    return time.monotonic() - failure.failed_at >= READ_FAILURE_TTL_SECONDS


def _drop_expired_failure(env_key: str) -> None:
    cached = _api_key_cache.get(env_key)
    if isinstance(cached, _ReadFailure) and _is_expired(cached):
        del _api_key_cache[env_key]


def _recent_keychain_timeout() -> _ReadFailure | None:
    if _keychain_timeout is None or _is_expired(_keychain_timeout):
        return None
    return _keychain_timeout


def _remember_keychain_timeout(failure: _ReadFailure) -> None:
    global _keychain_timeout
    with _cache_lock:
        _keychain_timeout = failure


def probe_api_key_from_keyring(env_key: str) -> str | None:
    """The keyring value for ``env_key``, raising when the keyring is unreadable.

    An unreadable keyring is an inspection failure rather than a silent "no
    credential": a caller that must distinguish "no source available" from
    "cannot be inspected" (``/status``) needs the error, while a caller that
    only needs a usable key does not.

    Read-only twice over: no legacy migration write, and no cache write.
    The probe serves from the cache when resolution already put a value
    there — the view the session authenticates with — but a miss leaves it
    untouched, so inspecting a source cannot change what a later model call
    sends: a key added after the probe is still found, and the first
    resolving read still migrates the legacy entry.

    A host with no keyring backend answers ``None`` like ``get_api_key_from_keyring``
    does: the store cannot hold a key, so the source is checked-and-empty, not
    unavailable. Only a keyring that exists but cannot be read raises.
    """
    return _probe(
        env_key,
        lambda: _get_uncached_password(
            env_key, search_legacy_services=True, migrate_legacy=False
        ),
    )


def keyring_has_api_key(env_key: str) -> bool:
    """Whether the keyring holds an item for ``env_key``, raising as
    ``probe_api_key_from_keyring`` does.

    On macOS this checks existence only, never reading a secret the cache does
    not hold: reading an item another binary wrote asks the user to let
    ``security`` use it, unprompted by anything they did. An item whose secret
    the user denied, or that is empty, counts as held there. Elsewhere the
    secret is read, and an empty one is no key.
    """
    return bool(_probe(env_key, lambda: _holds_uncached_password(env_key)))


def _probe[T](env_key: str, read: Callable[[], T]) -> str | T | None:
    if not env_key or _is_keyring_disabled():
        return None
    with _cache_lock:
        read_lock = _read_locks.setdefault(env_key, Lock())

    # Same guards as get: one Keychain dialog per key, no second wait after a timeout.
    with read_lock:
        with _cache_lock:
            _drop_expired_failure(env_key)
            is_cached = env_key in _api_key_cache
            cached = _api_key_cache.get(env_key)
            recent_timeout = _recent_keychain_timeout()
        if isinstance(cached, _ReadFailure):
            raise KeyringError(cached.reason)
        if is_cached:
            return cached
        if recent_timeout is not None:
            raise KeyringError(recent_timeout.reason)
        try:
            return read()
        except NoKeyringError:
            return None
        except _KeychainTimeoutError as exc:
            _remember_keychain_timeout(
                _ReadFailure(str(exc) or type(exc).__name__, time.monotonic())
            )
            raise


def keyring_holds_api_key(env_key: str) -> bool:
    """Whether the keyring holds ``env_key``, as ``keyring_has_api_key``
    tells it (on macOS an item whose secret cannot be read is held), a keyring
    that cannot be searched reading as no; remembered for
    ``cached_probe_answer``.
    """
    held, _changed = _probe_and_remember(env_key)
    return held


def refresh_probe_answer(env_key: str) -> bool:
    """``keyring_holds_api_key`` for ``cached_probe_answer`` alone: whether
    what it answers changed (first answer, another answer, or one a write or
    delete of the key made stale meanwhile, not remembered).
    """
    _held, changed = _probe_and_remember(env_key)
    return changed


def _probe_and_remember(env_key: str) -> tuple[bool, bool]:
    generation = probe_generation()
    try:
        held = keyring_has_api_key(env_key)
    except KeyringError:
        held = False
    return held, remember_probe_answer(env_key, held, generation=generation)


def probe_generation() -> int:
    """To pass to ``remember_probe_answer`` for a probe starting now."""
    with _cache_lock:
        return _probe_generation


def remember_probe_answer(env_key: str, held: bool, *, generation: int) -> bool:
    """Remember a probe that started at ``generation``, unless the key was
    written, deleted or forgotten since; whether ``cached_probe_answer``
    answers differently now (a stale probe not remembered counts).
    """
    with _cache_lock:
        if generation != _probe_generation:
            return True
        before = _probe_cache.get(env_key)
        _probe_cache[env_key] = (held, time.monotonic())
    return before is None or before[0] != held


def cached_probe_answer(env_key: str) -> tuple[bool | None, bool]:
    """What ``keyring_holds_api_key`` would answer from the caches alone
    (``None``: never probed), and whether to probe first: never probed, or
    probed ``READ_FAILURE_TTL_SECONDS`` ago. Never reads the keyring.
    """
    if not env_key or _is_keyring_disabled():
        return False, False
    with _cache_lock:
        _drop_expired_failure(env_key)
        if env_key in _api_key_cache:
            cached = _api_key_cache[env_key]
            return isinstance(cached, str) and bool(cached), False
        probed = _probe_cache.get(env_key)
    if probed is None:
        return None, True
    held, probed_at = probed
    return held, time.monotonic() - probed_at >= READ_FAILURE_TTL_SECONDS


def set_api_key_in_keyring(env_key: str, api_key: str) -> None:
    if _is_keyring_disabled():
        forget_api_key_in_keyring_cache(env_key)
        raise KeyringError("keyring disabled")

    try:
        _set_password(_KEYRING_SERVICE, env_key, api_key)
    except KeyringError:
        # Write failed: the keyring has no new value, so drop any stale cache entry.
        forget_api_key_in_keyring_cache(env_key)
        raise
    _delete_legacy_passwords(env_key)
    remember_api_key_in_keyring_cache(env_key, api_key)


def delete_api_key_from_keyring(
    env_key: str, *, search_legacy_services: bool = True
) -> None:
    if _is_keyring_disabled():
        forget_api_key_in_keyring_cache(env_key)
        return

    missing_error: PasswordDeleteError | None = None
    locked_error: _SecretServiceLockedError | None = None
    operation_error: KeyringError | None = None
    delete_succeeded = False
    legacy = _LEGACY_KEYRING_SERVICES if search_legacy_services else ()
    try:
        for service in (_KEYRING_SERVICE, *legacy):
            try:
                _delete_password(service, env_key)
                delete_succeeded = True
            except PasswordDeleteError as exc:
                missing_error = missing_error or exc
            except _SecretServiceLockedError as exc:
                # A locked miss on one service name must not override a
                # successful delete under another service name.
                locked_error = locked_error or exc
            except KeyringError as exc:
                operation_error = operation_error or exc
        if operation_error is not None:
            raise operation_error
        if not delete_succeeded:
            if locked_error is not None:
                raise locked_error
            if missing_error is not None:
                raise missing_error
    finally:
        forget_api_key_in_keyring_cache(env_key)


def read_api_key_from_keyring_service(service: str, env_key: str) -> str | None:
    """Fresh, uncached, read-only read of ``(service, env_key)`` from the OS keyring.

    Never performs legacy migration and never reads or writes ``_api_key_cache``,
    so callers inspecting individual services or verifying a rejected key's
    fingerprint always observe what the keyring currently holds. Returns
    ``None`` when the keyring is disabled, no backend exists, or the entry is
    absent; raises ``KeyringError`` when the keyring cannot be inspected.
    """
    if not env_key or _is_keyring_disabled():
        return None
    with _cache_lock:
        read_lock = _read_locks.setdefault(env_key, Lock())
    with read_lock:
        with _cache_lock:
            recent_timeout = _recent_keychain_timeout()
        if recent_timeout is not None:
            raise KeyringError(recent_timeout.reason)
        try:
            return _get_password(service, env_key)
        except NoKeyringError:
            return None
        except _KeychainTimeoutError as exc:
            _remember_keychain_timeout(
                _ReadFailure(str(exc) or type(exc).__name__, time.monotonic())
            )
            raise


def delete_matching_api_key_from_keyring(
    env_key: str, expected_sha256: bytes, *, search_legacy_services: bool = True
) -> bool:
    """Delete only the keyring service entry(ies) for ``env_key`` whose fresh
    value matches ``expected_sha256``.

    Checks each keyring service (current and legacy) separately with a fresh,
    uncached read immediately before deleting that service's entry, so a
    different key stored under another service name or written concurrently is
    never deleted.
    """
    if not env_key or _is_keyring_disabled():
        return False
    services = (
        (_KEYRING_SERVICE, *_LEGACY_KEYRING_SERVICES)
        if search_legacy_services
        else (_KEYRING_SERVICE,)
    )
    with _cache_lock:
        read_lock = _read_locks.setdefault(env_key, Lock())
    deleted_any = False
    operation_error: KeyringError | None = None
    with read_lock:
        with _cache_lock:
            recent_timeout = _recent_keychain_timeout()
        if recent_timeout is not None:
            raise KeyringError(recent_timeout.reason)
        try:
            for service in services:
                try:
                    value = _get_password(service, env_key)
                except NoKeyringError:
                    break
                except _KeychainTimeoutError as exc:
                    _remember_keychain_timeout(
                        _ReadFailure(str(exc) or type(exc).__name__, time.monotonic())
                    )
                    operation_error = operation_error or exc
                    break
                except KeyringError as exc:
                    operation_error = operation_error or exc
                    continue
                if not value:
                    continue
                digest = hashlib.sha256(
                    value.encode("utf-8", "surrogateescape")
                ).digest()
                if not hmac.compare_digest(digest, expected_sha256):
                    continue
                try:
                    _delete_password(service, env_key)
                except (NoKeyringError, PasswordDeleteError):
                    continue
                except KeyringError as exc:
                    operation_error = operation_error or exc
                    continue
                deleted_any = True
        finally:
            if deleted_any:
                forget_api_key_in_keyring_cache(env_key)
    if operation_error is not None:
        raise operation_error
    return deleted_any


def remember_api_key_in_keyring_cache(env_key: str, api_key: str) -> None:
    global _probe_generation
    if not env_key:
        return
    with _cache_lock:
        _api_key_cache[env_key] = api_key
        _probe_generation += 1


def forget_api_key_in_keyring_cache(env_key: str) -> None:
    global _probe_generation
    if not env_key:
        return
    with _cache_lock:
        _api_key_cache.pop(env_key, None)
        _probe_cache.pop(env_key, None)
        _probe_generation += 1


def clear_api_key_keyring_cache() -> None:
    global _keychain_timeout, _probe_generation
    with _cache_lock:
        _api_key_cache.clear()
        _probe_cache.clear()
        _probe_generation += 1
        _keychain_timeout = None
