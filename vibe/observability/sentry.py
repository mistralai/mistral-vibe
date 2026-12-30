from __future__ import annotations

from collections.abc import Iterator, Mapping
import errno
import os
from pathlib import Path
import platform
import re
import signal
from typing import TYPE_CHECKING, Any, cast
import uuid

from vibe import __version__
from vibe.core.utils.exceptions import leaf_exceptions
from vibe.observability import held_reports
from vibe.utils.secrets import redact

if TYPE_CHECKING:
    import asyncio

    from sentry_sdk.envelope import Envelope
    from sentry_sdk.transport import Transport
    from sentry_sdk.types import Event, Hint

# Injected at release time by scripts/ci/inject-sentry-dsn.sh, for vibe-acp only.
_ACP_SENTRY_DSN = None

# The terminal UI hands its own DSN to the app server it spawns: one project per launch.
CLI_CRASH_REPORT_DSN_ENV = "VIBE_CRASH_REPORT_DSN"
_cli_dsn: str | None = None

# The terminal UI tells a private app server why it is private (`ServerMode` in
# `cli-rust/src/shared_server/mode.rs`): a mode and a reason code, never free text.
APP_SERVER_MODE_ENV = "VIBE_APP_SERVER_MODE"
APP_SERVER_MODE_REASON_ENV = "VIBE_APP_SERVER_MODE_REASON"
_PRIVATE_MODES = frozenset({"private", "private_fallback"})
_MODE_REASON = re.compile(r"[a-z_]{1,40}")
# `app_server_mode` (and `app_server_reason`) of this process, on every report.
_app_server_tags: dict[str, str] = {}

# Random per process and never persisted: alerts count affected launches, not events.
_LAUNCH_ID = str(uuid.uuid4())

# Set once init returns: mid-import, `sys.modules` holds a half-built SDK module.
_started = False
# The bound client writes to disk until the config gate is known.
_holding = False
# The app server for the terminal clients reports exceptions only, never error logs.
_cli = False


# Benign exceptions to drop before reporting: clean Ctrl-C quit, and a broken
# stdout/stderr pipe (headless output consumer closed the pipe).
_FILTERED_EXCEPTIONS: tuple[type[BaseException], ...] = (
    KeyboardInterrupt,
    BrokenPipeError,
)

# Benign exception class names to drop without importing their modules.
_FILTERED_EXCEPTION_NAMES: frozenset[str] = frozenset({
    "RealtimeTranscriptionException",
    # Vibe was updated under a running agent; it asks for a restart.
    "BackgroundWorkerOutdatedError",
})


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    """Walk cause/context so a filtered exception wrapped by another is still caught."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


# Benign log-message prefixes to drop before reporting.
_FILTERED_LOG_PREFIXES: tuple[str, ...] = (
    # asyncio GC'ing a pending task on teardown.
    "Task was destroyed but it is pending!",
    # MCP streamable-http client logging an external server fault (e.g. 502), not a Vibe bug.
    "Error in post_writer",
    # MCP streamable-http client logging a non-SSE response from a misbehaving server.
    "Unexpected content type",
    # MCP stdio client logging a non-JSON stdout line from a server; the line is skipped.
    "Failed to parse JSONRPC message from server",
    # MCP streamable-http client forwarding an SSE message to a stream torn down mid-read.
    "Error parsing SSE message",
    # ACP SDK logging a request handler failure, already reported by the handler.
    "Unhandled error while handling request",
)

# Benign exception messages to drop; substring match against str(exc).
_FILTERED_EXCEPTION_MESSAGES: tuple[str, ...] = (
    # Textual writer thread racing terminal teardown, writing to a closed stream.
    "I/O operation on closed file",
)
_PATH_RE = re.compile(
    r"(?<![\w\\/])(?:[A-Za-z]:[\\/]|~?[\\/])"
    r"(?:[^\s\"'`\\/]+(?:[ ]+[^\s\"'`\\/]+)*[\\/])+"
    r"([^\s\"'`\\/]+)"
)
_HOME_RE = re.compile(
    r"(?<![\w\\/])(?:[A-Za-z]:[\\/]|~?[\\/])(?:Users|home)[\\/]"
    r"[^\s\"'`\\/]++(?!(?:[ ]+[^\s\"'`\\/]+)*+[\\/][^\s\"'`\\/])"
)
# UNC paths (\\host\share\..., //host/share/...), also with repr/JSON-escaped separators.
_UNC_RE = re.compile(
    r"(?<![\w:\\/])(?:\\{4}|\\{2}|//)[^\s\"'`\\/]+"
    r"(?:(?:\\{1,2}|/)[^\s\"'`\\/]+(?:[ ]+[^\s\"'`\\/]+)*(?=[\\/]))*"
    r"(?:\\{1,2}|/)[^\s\"'`\\/]+"
)
_UNC_SEP_RE = re.compile(r"\\{1,2}|/")
_FILTERED = "[Filtered]"


def _scrub_unc_path(match: re.Match[str]) -> str:
    _host, *parents, name = _UNC_SEP_RE.split(match[0].lstrip("\\/"))
    # A bare share or home directory is often named after the user.
    if not parents or parents[-1].lower() in {"home", "users"}:
        return _FILTERED
    return f"{_FILTERED}/{name}"


def scrub_paths(value: Any) -> Any:
    match value:
        case str():
            value = _UNC_RE.sub(_scrub_unc_path, value)
            return _PATH_RE.sub(rf"{_FILTERED}/\1", _HOME_RE.sub(_FILTERED, value))
        case dict():
            return {key: scrub_paths(item) for key, item in value.items()}
        case list():
            return [scrub_paths(item) for item in value]
        case tuple():
            return tuple(scrub_paths(item) for item in value)
        case _:
            return value


def _is_benign_oserror(exc: OSError) -> bool:
    # EIO on stdio when the terminal/pty is already gone.
    if exc.errno == errno.EIO and exc.filename is None:
        return True
    # Environmental filesystem faults: disk full, permission denied, read-only mount.
    if exc.errno in {errno.ENOSPC, errno.EACCES, errno.EROFS}:
        return True
    # The OS refused a file, e.g. macOS privacy controls; os.kill's EPERM has no file.
    if exc.errno == errno.EPERM and exc.filename is not None:
        return True
    # The user deleted the directory Vibe runs in, so every cwd lookup fails.
    return (
        isinstance(exc, FileNotFoundError) and exc.filename is None and _cwd_is_gone()
    )


def _cwd_is_gone() -> bool:
    try:
        os.getcwd()
    except FileNotFoundError:
        return True
    return False


def _is_environmental(exc: BaseException) -> bool:
    """The machine or the network broke (offline, DNS, proxy, TLS, timeout), not Vibe."""
    if isinstance(exc, ConnectionError):
        return True
    if isinstance(exc, OSError) and _is_benign_oserror(exc):
        return True
    # Matched by name so the filter never imports the HTTP client.
    return any(
        cls.__name__ == "TransportError"
        and cls.__module__.partition(".")[0] in {"httpx", "httpx2"}
        for cls in type(exc).__mro__
    )


def _is_environmental_failure(exc: BaseException) -> bool:
    """The chain has an environmental link, or every leaf of a group's chain has one."""
    return any(_is_environmental(link) for link in _exception_chain(exc)) or all(
        any(_is_environmental(link) for link in _exception_chain(leaf))
        for leaf in leaf_exceptions(exc)
    )


# Exit codes of a worker stopped from outside; crash signals (SIGSEGV, SIGABRT) stay reported.
_TERMINATED_EXIT_CODES: frozenset[int] = frozenset(
    -sig
    for name in ("SIGTERM", "SIGINT", "SIGKILL", "SIGHUP")
    if (sig := getattr(signal, name, None)) is not None
)


def _is_signal_killed_worker(exc: BaseException) -> bool:
    """A background worker stopped by a signal, e.g. SIGTERM when the editor quits."""
    if type(exc).__name__ != "BackgroundWorkerDiedError" or not exc.args:
        return False
    return exc.args[0] in _TERMINATED_EXIT_CODES


def _is_acp_request_error(exc: BaseException) -> bool:
    """An answer to the editor, not a crash; matched by name to skip importing acp."""
    return any(
        cls.__name__ == "RequestError" and cls.__module__.partition(".")[0] == "acp"
        for cls in type(exc).__mro__
    )


def _is_invalid_acp_notification(message: str, exc: BaseException) -> bool:
    """The ACP SDK rejecting an editor notification that fails schema validation."""
    if not message.startswith("Unhandled error while handling notification"):
        return False
    return any(
        cls.__name__ == "ValidationError"
        and cls.__module__.partition(".")[0] in {"pydantic", "pydantic_core"}
        for cls in type(exc).__mro__
    )


def _is_lost_connection(logger: str, exc: BaseException) -> bool:
    """asyncio's Windows proactor loop logging the pipe the editor closed, not a crash.

    It raises aborted reads (WinError 64, 995) as ConnectionResetError too.
    """
    return logger == "asyncio" and isinstance(exc, ConnectionError)


def _is_interrupted_shutdown(exc: BaseException) -> bool:
    """A close cut short by a signal: its steps were interrupted or cancelled."""
    from asyncio import CancelledError

    return isinstance(exc, BaseExceptionGroup) and all(
        isinstance(leaf, KeyboardInterrupt | CancelledError)
        for leaf in leaf_exceptions(exc)
    )


def _is_benign_exception(exc: BaseException) -> bool:
    if isinstance(exc, _FILTERED_EXCEPTIONS):
        return True
    # Walk the cause/context chain: filtered types are often wrapped in a
    # generic RuntimeError.
    if any(
        isinstance(e, KeyboardInterrupt)
        or type(e).__name__ in _FILTERED_EXCEPTION_NAMES
        or _is_signal_killed_worker(e)
        for e in _exception_chain(exc)
    ):
        return True
    # Clean exits (sys.exit(0) / sys.exit(None)) propagating through asyncio tasks.
    if isinstance(exc, SystemExit) and exc.code in {0, None}:
        return True
    if isinstance(exc, OSError) and _is_benign_oserror(exc):
        return True
    if any(
        msg in str(e)
        for e in _exception_chain(exc)
        for msg in _FILTERED_EXCEPTION_MESSAGES
    ):
        return True
    # A group is benign when every failure in it is, e.g. several full-disk writes.
    return _is_interrupted_shutdown(exc) or (
        isinstance(exc, BaseExceptionGroup)
        and all(_is_benign_exception(leaf) for leaf in leaf_exceptions(exc))
    )


def _scrub_pii(event: Event) -> None:
    event_dict = cast(dict[str, Any], event)
    user = event_dict.get("user")
    if isinstance(user, dict):
        user.pop("ip_address", None)

    event_dict.pop("breadcrumbs", None)
    for key, value in event_dict.items():
        event_dict[key] = scrub_paths(_redact_secrets(value))


def _redact_secrets(value: Any) -> Any:
    match value:
        case str():
            return redact(value)
        case dict():
            return {key: _redact_secrets(item) for key, item in value.items()}
        case list():
            return [_redact_secrets(item) for item in value]
        case tuple():
            return tuple(_redact_secrets(item) for item in value)
        case _:
            return value


def _before_send(event: Event, hint: Hint) -> Event | None:
    exc_info = hint.get("exc_info")
    if exc_info is not None and _is_benign_exception(exc_info[1]):
        return None

    log_record = hint.get("log_record")
    if log_record is not None:
        message = log_record.getMessage()
        if message.startswith(_FILTERED_LOG_PREFIXES):
            return None
        # The user's OpenTelemetry collector rejecting an export (e.g. 401); the local log keeps it.
        if log_record.name.startswith("opentelemetry.exporter."):
            return None
        if exc_info is not None and (
            _is_acp_request_error(exc_info[1])
            or _is_invalid_acp_notification(message, exc_info[1])
            # A remote config fetch (e.g. GrowthBook) failed; the cache keeps its last value.
            or type(exc_info[1]).__name__ == "RemoteFetchFailedError"
            or _is_lost_connection(log_record.name, exc_info[1])
        ):
            return None

    _scrub_pii(event)
    return event


def _before_send_cli(event: Event, hint: Hint) -> Event | None:
    exc_info = hint.get("exc_info")
    if exc_info is not None and _is_environmental_failure(exc_info[1]):
        return None
    if _before_send(event, hint) is None:
        return None
    user = cast(dict[str, Any], event).setdefault("user", {})
    user.pop("ip_address", None)
    user["id"] = _LAUNCH_ID
    return event


def claim_cli_crash_report_dsn() -> None:
    """Takes the terminal UI's DSN out of the environment, so tools never inherit it."""
    global _cli_dsn
    _cli_dsn = os.environ.pop(CLI_CRASH_REPORT_DSN_ENV, None) or None


def claim_app_server_mode(*, shared: bool) -> None:
    """Takes the mode the terminal UI handed out of the environment, so tools
    never inherit it, and keeps it for the reports' tags. A value outside the
    closed set is dropped.
    """
    global _app_server_tags
    mode = os.environ.pop(APP_SERVER_MODE_ENV, None)
    reason = os.environ.pop(APP_SERVER_MODE_REASON_ENV, None)
    if shared:
        _app_server_tags = {"app_server_mode": "shared"}
        return
    if mode not in _PRIVATE_MODES:
        _app_server_tags = {"app_server_mode": "private"}
        return
    _app_server_tags = {"app_server_mode": mode}
    if reason is not None and _MODE_REASON.fullmatch(reason):
        _app_server_tags["app_server_reason"] = reason


def cli_crash_reporting_available() -> bool:
    return _cli_dsn is not None


def init_sentry(*, enabled: bool, headless: bool, tags: Mapping[str, str]) -> bool:
    return _init(enabled=enabled, headless=headless, tags=tags, cli=False)


def hold_crash_reports(
    directory: Path, *, headless: bool, tags: Mapping[str, str]
) -> bool:
    """Captures what fails before the config gate is known, to disk only."""
    return _init(
        enabled=True,
        headless=headless,
        tags=tags,
        cli=False,
        transport=_hold_transport(directory),
    )


def release_held_crash_reports(directory: Path) -> None:
    """Sends *directory*'s held reports through the bound client."""
    # Without a live client, as in a DSN-less build, they wait.
    if (transport := _live_transport()) is None:
        return
    from sentry_sdk.envelope import Envelope

    held_reports.release(
        directory,
        send=lambda data: transport.capture_envelope(Envelope.deserialize(data)),
    )


def _live_transport() -> Transport | None:
    if not _started or _holding:
        return None
    import sentry_sdk

    return sentry_sdk.get_client().transport


def _hold_transport(directory: Path) -> Transport:
    from sentry_sdk.transport import Transport

    class HoldTransport(Transport):
        def capture_envelope(self, envelope: Envelope) -> None:
            held_reports.hold(directory, envelope.serialize())

    return HoldTransport()


def init_cli_sentry(*, enabled: bool, headless: bool, tags: Mapping[str, str]) -> bool:
    return _init(enabled=enabled, headless=headless, tags=tags, cli=True)


def _init(
    *,
    enabled: bool,
    headless: bool,
    tags: Mapping[str, str],
    cli: bool,
    transport: Transport | None = None,
) -> bool:
    global _started, _cli, _holding
    if not enabled:
        _close_sentry()
        return False
    dsn = _cli_dsn if cli else _ACP_SENTRY_DSN or os.environ.get("SENTRY_DSN")
    # The SDK installs its integrations even without a DSN; dev builds skip it.
    if not dsn:
        return False

    import sentry_sdk

    if _holding and transport is None:
        _close_sentry()
    if sentry_sdk.is_initialized():
        _started = True
        return True

    # Pass `transport` only when holding: an explicit `None` would replace the
    # transport tests inject through `sentry_sdk.init`.
    transport_kwargs: dict[str, Any] = (
        {} if transport is None else {"transport": transport}
    )
    sentry_sdk.init(
        dsn=dsn,
        release=f"vibe@{__version__}",
        # Holding, only explicit captures: before the gate, error logs come
        # from loading the config and quote its values.
        integrations=_cli_integrations()
        if cli or transport is not None
        else _acp_integrations(),
        auto_enabling_integrations=False,
        server_name="vibe-app-server" if cli else "vibe-acp",
        include_local_variables=False,
        before_send=_before_send_cli if cli else _before_send,
        **transport_kwargs,
    )
    if not sentry_sdk.is_initialized():
        return False

    # The first init's tags stay: on the shared app server, the first client's.
    # Every client it accepts runs this build's `vibe-rs` in a terminal, so
    # `entrypoint`, `client_name`, `client_version` and `headless` are the same
    # for all of them; `app_server_mode` tells its reports apart.
    global_tags = (
        {
            "headless": "true" if headless else "false",
            "os": platform.system().lower(),
            "arch": platform.machine().lower(),
        }
        | (_app_server_tags if cli else {})
        | dict(tags)
    )
    # The global scope, not the context-local one: init may run in a worker thread.
    scope = sentry_sdk.get_global_scope()
    for key, value in global_tags.items():
        scope.set_tag(key, value)
    _holding = transport is not None
    if not cli and not _holding:
        # Release health: the SDK never starts a session itself; atexit ends it.
        sentry_sdk.start_session()
    _started = True
    _cli = cli
    return True


def _acp_integrations() -> list[Any]:
    from sentry_sdk.integrations.asyncio import AsyncioIntegration

    return [AsyncioIntegration()]


def _cli_integrations() -> list[Any]:
    from sentry_sdk.integrations.logging import LoggingIntegration

    # Error logs are not crashes: only exceptions become Sentry events.
    return [LoggingIntegration(level=None, event_level=None)]


def _close_sentry() -> None:
    global _started, _holding
    # Never started means nothing to close: keep the disabled path import-free.
    if not _started:
        return
    import sentry_sdk

    _started = False
    _holding = False
    if sentry_sdk.is_initialized():
        sentry_sdk.get_isolation_scope().end_session()
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)


def capture_sentry_exception(
    error: BaseException,
    *,
    fatal: bool,
    tags: dict[str, str] | None = None,
    extras: dict[str, Any] | None = None,
    fingerprint: list[str] | None = None,
) -> None:
    if not _started:
        return
    import sentry_sdk

    if not sentry_sdk.is_initialized():
        return

    with sentry_sdk.new_scope() as scope:
        scope.set_tag("fatal", "true" if fatal else "false")
        if fingerprint is not None:
            scope.fingerprint = fingerprint
        for key, value in (tags or {}).items():
            scope.set_tag(key, value)
        for key, value in (extras or {}).items():
            scope.set_extra(key, value)
        scope.capture_exception(error)


def set_sentry_tags(tags: Mapping[str, str]) -> None:
    if not _started:
        return
    import sentry_sdk

    scope = sentry_sdk.get_global_scope()
    for key, value in tags.items():
        scope.set_tag(key, value)


def capture_cli_exception(
    error: BaseException, *, tags: dict[str, str], fingerprint: list[str] | None = None
) -> None:
    """Reports a failure the code logs and survives; vibe-acp gets it from the log."""
    if _cli:
        capture_sentry_exception(error, fatal=False, tags=tags, fingerprint=fingerprint)


def report_unhandled_asyncio_errors(loop: asyncio.AbstractEventLoop) -> None:
    """Reports only what asyncio found unhandled: an unawaited task, a failed callback."""

    def handle(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        if isinstance(error := context.get("exception"), Exception):
            capture_sentry_exception(
                error, fatal=False, tags={"vibe_boundary": "asyncio"}
            )
        loop.default_exception_handler(context)

    loop.set_exception_handler(handle)


__all__ = [
    "CLI_CRASH_REPORT_DSN_ENV",
    "capture_cli_exception",
    "capture_sentry_exception",
    "claim_cli_crash_report_dsn",
    "cli_crash_reporting_available",
    "hold_crash_reports",
    "init_cli_sentry",
    "init_sentry",
    "release_held_crash_reports",
    "report_unhandled_asyncio_errors",
    "scrub_paths",
    "set_sentry_tags",
]
