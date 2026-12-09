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

from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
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
    pin_executable: bool = False,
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
    if resolved is None:
        if pin_executable and PureWindowsPath(argv[0]).name == argv[0]:
            # ``CreateProcess`` would search this process's ``PATH`` for the
            # bare name: another terminal's helper, with its credential.
            raise CredentialCommandError(
                f"The credential command {argv[0]!r} was not found."
            )
        return list(argv)
    if PureWindowsPath(resolved).suffix.lower() not in _BATCH_SUFFIXES:
        # ``CreateProcess`` searches this process's ``PATH``, not the one a
        # session's command runs with: ``pin_executable`` names the executable
        # ``which`` found there.
        return [resolved, *argv[1:]] if pin_executable else list(argv)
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


def run_credential_command(
    argv: Sequence[str], env: Mapping[str, str] | None = None, cwd: Path | None = None
) -> str:
    """Run ``argv`` without a shell and return its standard output.

    A Windows batch helper is the one exception, run by ``cmd.exe`` with every
    argument quoted; see ``command_to_launch``. ``env`` is the session's
    environment and ``cwd`` the folder its client started in; ``None``
    inherits the process's.
    """
    program = argv[0] if argv else ""
    if cwd is not None and program and _is_relative_path(program):
        # A relative helper (``./helper.sh``) is the client's, not one beside
        # the server process: find it from the client's folder.
        argv = [str(cwd / program), *argv[1:]]
    # A session without PATH searches what the OS would, never the process's.
    search_path = None if env is None else env.get("PATH", os.defpath)
    try:
        completed = subprocess.run(
            command_to_launch(
                argv,
                which=lambda name: shutil.which(name, path=search_path),
                comspec=None if env is None else env.get("COMSPEC"),
                pin_executable=env is not None,
            ),
            env=None if env is None else dict(env),
            cwd=cwd,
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


def _is_relative_path(program: str) -> bool:
    """A program named by a relative path, not a bare name ``PATH`` finds."""
    path = Path(program)
    return path.name != program and not path.is_absolute()


class CredentialCommands:
    """The last credential each command printed, until it is invalidated.

    One lock serializes every run, so concurrent model calls that find no
    cached credential start the command once rather than once each. A command
    run with another session environment is another entry: its output may
    depend on it (``AWS_PROFILE``, for one).
    """

    def __init__(
        self,
        run: Callable[
            [Sequence[str], Mapping[str, str] | None, Path | None], str
        ] = run_credential_command,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._run = run
        self._clock = clock
        self._cached: OrderedDict[
            tuple[tuple[str, ...], str | None, Path | None], CommandCredential
        ] = OrderedDict()
        self._lock = threading.Lock()

    def read(self, argv: Sequence[str]) -> CommandCredential:
        """The cached credential of ``argv``, running it when none is cached
        or the cached one expires within a few minutes.

        Runs with the session environment in effect, if any, from the folder
        its client started in. Blocks while the command runs; call it off the
        event loop.
        """
        from vibe.utils.session_environment import current_session_environment

        environment = current_session_environment()
        env = None if environment is None else environment.vars
        cwd = None if environment is None else environment.cwd
        key = (tuple(argv), _environment_key(env), cwd)
        with self._lock:
            now = self._clock()
            # Ones that would run again anyway, kept by no one.
            for stale in [k for k, c in self._cached.items() if not c.fresh(now)]:
                del self._cached[stale]
            cached = self._cached.get(key)
            if cached is not None:
                self._cached.move_to_end(key)
                return cached
            credential = parse_command_output(self._run(key[0], env, cwd))
            self._cached[key] = credential
            # One entry per command and client environment: a long-lived shared
            # server keeps the most recent ones only.
            while len(self._cached) > _MAX_CACHED:
                self._cached.popitem(last=False)
            return credential

    def invalidate(self, argv: Sequence[str]) -> None:
        """Drop the cached credentials so the next read runs the command."""
        command = tuple(argv)
        with self._lock:
            for key in [key for key in self._cached if key[0] == command]:
                del self._cached[key]


_MAX_CACHED = 32


def _environment_key(env: Mapping[str, str] | None) -> str | None:
    if env is None:
        return None
    digest = hashlib.sha256()
    for name, value in sorted(env.items()):
        digest.update(f"{name}\0{value}\0".encode())
    return digest.hexdigest()


CREDENTIAL_COMMANDS = CredentialCommands()
