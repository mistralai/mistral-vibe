"""Runs a provider's ``credential_command`` and caches what it prints.

Vibe does not obtain third-party credentials itself. A command the user
configures does (an SSO helper, a token generator, a secrets manager CLI), and
Vibe reads its standard output. The output is cached process-wide per command,
because such commands can be slow or rate-limited, and dropped when the
provider refuses it or when it says it has expired, so the next model call
runs the command again.

The output is either a bearer token alone on one line, or a JSON object in the
AWS ``credential_process`` format, as ``aws configure export-credentials
--format process`` prints it::

    {"Version": 1, "AccessKeyId": "...", "SecretAccessKey": "...",
     "SessionToken": "...", "Expiration": "2026-11-19T12:00:00Z"}
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import PureWindowsPath
import shutil
import subprocess
import sys
import threading
from typing import Any, cast

from mistralai_vibe_local_harness.vibe import AwsCredentials

__all__ = [
    "CREDENTIAL_COMMANDS",
    "CommandCredential",
    "CredentialCommandError",
    "CredentialCommandUnavailable",
    "CredentialCommands",
    "command_to_launch",
    "parse_command_output",
    "run_credential_command",
]

_TIMEOUT_S = 30
# Credentials this close to their expiration are refreshed before use, so a
# long streamed answer does not outlive the signature's credentials.
_REFRESH_BEFORE_EXPIRY = timedelta(minutes=5)
# Enough of stderr to show the command's own error, not a whole log.
_STDERR_TAIL_CHARS = 500
_BATCH_SUFFIXES = frozenset({".bat", ".cmd"})
# ``cmd.exe`` expands ``%`` even inside double quotes, and a ``"`` or a line
# break ends the quoting, so an argument holding one cannot reach a batch file
# as written.
_BATCH_UNSAFE_CHARS = frozenset('"%\r\n')


class CredentialCommandError(RuntimeError):
    """The command did not produce a usable credential.

    The message is shown to the user. It never carries the command's standard
    output, which may hold a partial credential.

    Raised as such, the configuration is at fault (the program cannot start,
    or its output is not a credential), and running it again cannot help.
    """


class CredentialCommandUnavailable(CredentialCommandError):
    """The command ran but failed or timed out, which may pass on its own: an
    expired single sign-on session, a network failure, a slow secrets manager.
    """


@dataclass(frozen=True, slots=True)
class CommandCredential:
    """What one run of a credential command printed: a bearer token, or AWS
    credentials, with the time they expire when the command said.
    """

    token: str | None = field(default=None, repr=False)
    aws: AwsCredentials | None = field(default=None, repr=False)
    expires_at: datetime | None = None

    def fresh(self, now: datetime) -> bool:
        """Whether the credential can be used as is, without running the
        command again.

        A command whose credentials always expire within the refresh margin
        therefore runs again on every read, with no minimum time between
        runs; ``aws configure export-credentials`` prints credentials that
        last far longer than the margin.
        """
        return self.expires_at is None or now < self.expires_at - _REFRESH_BEFORE_EXPIRY


def parse_command_output(stdout: str) -> CommandCredential:
    """Read a bearer token printed alone on one line, or AWS
    ``credential_process`` JSON.
    """
    token = stdout.strip()
    if not token:
        raise CredentialCommandError("The credential command printed nothing.")
    if token.startswith("{"):
        return _parse_aws_process_output(token)
    if "\n" in token:
        raise CredentialCommandError(
            "The credential command printed more than one line; "
            "it must print only the credential."
        )
    return CommandCredential(token=token)


def _parse_aws_process_output(text: str) -> CommandCredential:
    try:
        loaded = json.loads(text)
    except json.JSONDecodeError:
        raise CredentialCommandError(
            "The credential command printed JSON that could not be read."
        ) from None
    if not isinstance(loaded, dict):
        raise CredentialCommandError(
            "The credential command printed JSON that is not an object."
        )
    data = cast(dict[str, Any], loaded)
    if data.get("Version") != 1:
        raise CredentialCommandError(
            'The credential command printed JSON without "Version": 1, the '
            "AWS credential_process format."
        )
    access_key_id = data.get("AccessKeyId")
    secret_access_key = data.get("SecretAccessKey")
    if (
        not isinstance(access_key_id, str)
        or not isinstance(secret_access_key, str)
        or not access_key_id
        or not secret_access_key
    ):
        raise CredentialCommandError(
            "The credential command printed JSON without AccessKeyId and "
            "SecretAccessKey."
        )
    session_token = data.get("SessionToken")
    expiration = data.get("Expiration")
    return CommandCredential(
        aws=AwsCredentials(
            access_key_id=access_key_id,
            secret_access_key=secret_access_key,
            session_token=session_token if isinstance(session_token, str) else None,
        ),
        expires_at=_expiration(expiration) if isinstance(expiration, str) else None,
    )


def _expiration(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise CredentialCommandError(
            f"The credential command printed an Expiration that is not an ISO "
            f"8601 time: {value!r}."
        ) from None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def command_to_launch(
    argv: Sequence[str],
    *,
    platform: str = sys.platform,
    which: Callable[[str], str | None] = shutil.which,
    comspec: str | None = None,
) -> list[str] | str:
    """What to hand ``subprocess.run`` so that ``argv`` runs as written.

    On Windows, ``CreateProcess`` runs only executables, so a helper that is a
    ``.cmd`` or ``.bat`` file, which many installers ship, has to go through
    ``cmd.exe``. Its command line is then built here, every argument quoted,
    because ``subprocess`` quotes for executables, not for ``cmd.exe``, and
    an argument ``cmd.exe`` would still interpret is refused.
    """
    if platform != "win32" or not argv:
        return list(argv)
    resolved = which(argv[0])
    if resolved is None or PureWindowsPath(resolved).suffix.lower() not in (
        _BATCH_SUFFIXES
    ):
        return list(argv)
    words = [resolved, *argv[1:]]
    if any(_BATCH_UNSAFE_CHARS.intersection(word) for word in words):
        raise CredentialCommandError(
            f"The credential command {argv[0]!r} is a batch file, and one of its "
            "arguments holds a character cmd.exe would interpret "
            '(", % or a line break).'
        )
    shell = comspec or os.environ.get("COMSPEC") or "cmd.exe"
    quoted = " ".join(f'"{word}"' for word in words)
    # ``/s`` strips the outer quotes and keeps the inner ones as written,
    # ``/d`` skips AutoRun commands, ``/v:off`` keeps ``!`` literal.
    return f'"{shell}" /d /v:off /s /c "{quoted}"'


def run_credential_command(argv: Sequence[str]) -> str:
    """Run ``argv`` without a shell and return its standard output.

    A Windows batch helper is the one exception, run by ``cmd.exe`` with every
    argument quoted; see ``command_to_launch``.
    """
    program = argv[0] if argv else ""
    try:
        completed = subprocess.run(
            command_to_launch(argv),
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except FileNotFoundError:
        raise CredentialCommandError(
            f"The credential command {program!r} was not found."
        ) from None
    except subprocess.TimeoutExpired:
        raise CredentialCommandUnavailable(
            f"The credential command {program!r} did not finish within {_TIMEOUT_S}s."
        ) from None
    except OSError as exc:
        raise CredentialCommandError(
            f"The credential command {program!r} could not start: "
            f"{exc.strerror or type(exc).__name__}"
        ) from None
    if completed.returncode != 0:
        stderr = completed.stderr.strip()[-_STDERR_TAIL_CHARS:]
        detail = f": {stderr}" if stderr else "."
        raise CredentialCommandUnavailable(
            f"The credential command {program!r} exited with status "
            f"{completed.returncode}{detail}"
        )
    return completed.stdout


class CredentialCommands:
    """The last credential each command printed, until it is invalidated.

    One lock serializes every run, so concurrent model calls that find no
    cached credential start the command once rather than once each.
    """

    def __init__(
        self,
        run: Callable[[Sequence[str]], str] = run_credential_command,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._run = run
        self._clock = clock
        self._cached: dict[tuple[str, ...], CommandCredential] = {}
        self._lock = threading.Lock()

    def read(self, argv: Sequence[str]) -> CommandCredential:
        """The cached credential of ``argv``, running it when none is cached
        or the cached one expires within a few minutes.

        Blocks while the command runs; call it off the event loop.
        """
        key = tuple(argv)
        with self._lock:
            cached = self._cached.get(key)
            if cached is not None and cached.fresh(self._clock()):
                return cached
            credential = parse_command_output(self._run(key))
            self._cached[key] = credential
            return credential

    def invalidate(self, argv: Sequence[str]) -> None:
        """Drop the cached credential so the next read runs the command."""
        with self._lock:
            self._cached.pop(tuple(argv), None)


CREDENTIAL_COMMANDS = CredentialCommands()
