"""Where a shared app server's endpoint lives (ADR 0023).

The run directory holds, per rendezvous key: the server's lifetime lock
``<key>.lock``, the socket it binds ``<key>.sock`` and the CLI's spawn lock
``<key>.spawn.lock``; and the server's working directory ``cwd``. On Windows
it holds no socket: the server listens on a named pipe (``_shared_pipe``).

Its checks run before anything is created in it. A directory that fails
them is refused, never fixed: another user may have made it.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import socket
import stat
import sys

RUN_DIR_MODE = 0o700
# Empty and read-only: a leftover ``Path.cwd()`` finds nothing and cannot write.
SERVER_CWD_MODE = 0o500
_KEY_HEX_LENGTH = 16


class RunDirRejected(Exception):
    """The run directory, the Vibe home, or the processes' loopback registry
    (``_turns_in_flight_peers``) fails a check. The message names the path
    and the reason.
    """


def rendezvous_key(
    *,
    user: str,
    vibe_home: str,
    build: str,
    machine_id: str,
    boot_id: str,
    mount_namespace: str,
) -> str:
    """The key that decides which clients share a server: the first 16 hex of
    the SHA-256 of the fields in this order, UTF-8, each followed by a NUL.
    ``user``: the effective uid in decimal, or the user SID on Windows.
    ``mount_namespace``: see :func:`mount_namespace`.
    """
    digest = hashlib.sha256()
    for field in (user, vibe_home, build, machine_id, boot_id, mount_namespace):
        digest.update(field.encode())
        digest.update(b"\0")
    return digest.hexdigest()[:_KEY_HEX_LENGTH]


def current_user() -> str:
    """The key's user field: the user SID on Windows, the effective uid in
    decimal elsewhere.
    """
    if sys.platform == "win32":
        from vibe.app_server._win_security import current_user_sid

        return current_user_sid()
    return str(os.geteuid())


def current_rendezvous_key(build: str, vibe_home: Path) -> str:
    return rendezvous_key(
        user=current_user(),
        vibe_home=os.path.realpath(vibe_home),
        build=build,
        machine_id=machine_id(),
        boot_id=boot_id(),
        mount_namespace=mount_namespace(),
    )


_LINUX_MACHINE_ID_FILES = ("/etc/machine-id", "/var/lib/dbus/machine-id")


def machine_id() -> str:
    """This machine's stable id, which a host name is not (macOS renames hosts
    as networks change): Linux ``/etc/machine-id``, else
    ``/var/lib/dbus/machine-id``; macOS ``IOPlatformUUID`` (``gethostuuid``),
    uppercase; Windows ``MachineGuid`` as stored. The host name when none can
    be read.
    """
    if sys.platform == "darwin":
        found = _darwin_platform_uuid()
    elif sys.platform == "win32":
        found = _windows_machine_guid()
    else:
        found = ""
        for path in _LINUX_MACHINE_ID_FILES:
            try:
                found = Path(path).read_text().strip()
            except OSError:
                continue
            if found:
                break
    return found or socket.gethostname()


def _darwin_platform_uuid() -> str:
    import ctypes
    import uuid

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        raw = (ctypes.c_ubyte * 16)()
        # struct timespec: how long to wait for the answer.
        wait = (ctypes.c_long * 2)(5, 0)
        if libc.gethostuuid(raw, wait):
            return ""
    except (OSError, AttributeError):
        return ""
    return str(uuid.UUID(bytes=bytes(raw))).upper()


_WINDOWS_CRYPTOGRAPHY_KEY = r"SOFTWARE\Microsoft\Cryptography"


def _windows_machine_guid() -> str:
    """``HKLM\\SOFTWARE\\Microsoft\\Cryptography\\MachineGuid``, trimmed,
    from the 64-bit view also for a 32-bit Python.
    """
    if sys.platform != "win32":
        return ""
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            _WINDOWS_CRYPTOGRAPHY_KEY,
            0,
            winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            value, _ = winreg.QueryValueEx(key, "MachineGuid")
    except OSError:
        return ""
    return value.strip() if isinstance(value, str) else ""


def boot_id() -> str:
    """This boot's id: Linux ``boot_id``, macOS ``kern.bootsessionuuid``;
    empty elsewhere (Windows) or when it cannot be read.
    """
    if sys.platform == "darwin":
        return _darwin_boot_session_uuid()
    if sys.platform == "win32":
        return ""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _darwin_boot_session_uuid() -> str:
    import ctypes

    try:
        libc = ctypes.CDLL(None, use_errno=True)
        size = ctypes.c_size_t(64)
        buffer = ctypes.create_string_buffer(size.value)
        if libc.sysctlbyname(
            b"kern.bootsessionuuid", buffer, ctypes.byref(size), None, 0
        ):
            return ""
    except (OSError, AttributeError):
        return ""
    return buffer.value.decode(errors="replace")


def mount_namespace() -> str:
    """The view of the file system a server serves: the inode of Linux's
    mount namespace, in decimal; on Windows, the logon session (drive
    letters, network credentials and desktop are per logon session), as 16
    hex digits; empty elsewhere or when it cannot be read.
    """
    if sys.platform == "win32":
        from vibe.app_server._win_security import current_logon_session

        try:
            return current_logon_session()
        except OSError:
            return ""
    if not sys.platform.startswith("linux"):
        return ""
    try:
        return str(os.stat("/proc/self/ns/mnt").st_ino)
    except OSError:
        return ""


@dataclass(frozen=True, slots=True)
class SharedEndpoint:
    run_dir: Path
    key: str

    @property
    def lock(self) -> Path:
        return self.run_dir / f"{self.key}.lock"

    @property
    def socket(self) -> Path:
        return self.run_dir / f"{self.key}.sock"

    @property
    def spawn_lock(self) -> Path:
        return self.run_dir / f"{self.key}.spawn.lock"

    @property
    def server_cwd(self) -> Path:
        return self.run_dir / "cwd"


def check_vibe_home_owner(vibe_home: Path, *, euid: int) -> None:
    """``sudo vibe`` keeps ``HOME`` on macOS: never serve another user's home."""
    try:
        owner = os.stat(vibe_home).st_uid
    except OSError as e:
        raise RunDirRejected(f"{vibe_home} cannot be read: {e.strerror}") from e
    if owner != euid:
        raise RunDirRejected(
            f"{vibe_home} belongs to uid {owner}, not to this process's uid {euid}"
        )


def prepare_run_dir(run_dir: Path, *, euid: int) -> None:
    """Create ``run_dir`` owner-only if missing, then require a real
    directory, not a symlink, owned by ``euid``, with mode exactly 0700.
    """
    try:
        os.mkdir(run_dir, RUN_DIR_MODE)
    except FileExistsError:
        pass
    except OSError as e:
        raise RunDirRejected(f"{run_dir} cannot be created: {e.strerror}") from e
    else:
        # Only one this process just made: the umask may have narrowed it.
        os.chmod(run_dir, RUN_DIR_MODE)
    check_run_dir(run_dir, euid=euid)


def check_run_dir(run_dir: Path, *, euid: int) -> None:
    check_private_dir(run_dir, euid=euid)


def check_private_dir(path: Path, *, euid: int, fix_mode: bool = False) -> int | None:
    """Require a real directory, not a symlink, owned by ``euid``, with mode
    exactly 0700. Another mode is refused, or with ``fix_mode`` set to 0700,
    and the mode it had is returned; None when it had 0700 already. A mode
    that lets others write in it is refused even then: what they may have put
    there stays after the change. Raises :class:`RunDirRejected`.
    """
    try:
        status = os.lstat(path)
    except OSError as e:
        raise RunDirRejected(f"{path} cannot be read: {e.strerror}") from e
    if stat.S_ISLNK(status.st_mode):
        raise RunDirRejected(f"{path} is a symbolic link")
    if not stat.S_ISDIR(status.st_mode):
        raise RunDirRejected(f"{path} is not a directory")
    if status.st_uid != euid:
        raise RunDirRejected(
            f"{path} belongs to uid {status.st_uid}, not to this process's uid {euid}"
        )
    mode = stat.S_IMODE(status.st_mode)
    if mode == RUN_DIR_MODE:
        return None
    if not fix_mode:
        raise RunDirRejected(f"{path} has mode {mode:o}, not {RUN_DIR_MODE:o}")
    if mode & 0o022:
        raise RunDirRejected(f"{path} has mode {mode:o}: others may have written in it")
    try:
        os.chmod(path, RUN_DIR_MODE)
    except OSError as e:
        raise RunDirRejected(
            f"{path} cannot be made owner-only: {e.strerror or e}"
        ) from e
    return mode


def prepare_server_cwd(endpoint: SharedEndpoint) -> Path:
    """The server's empty, read-only working directory, inside the checked
    run directory, so it is this user's.
    """
    cwd = endpoint.server_cwd
    try:
        os.mkdir(cwd, RUN_DIR_MODE)
    except FileExistsError:
        pass
    status = os.lstat(cwd)
    if not stat.S_ISDIR(status.st_mode):
        raise RunDirRejected(f"{cwd} is not a directory")
    if stat.S_IMODE(status.st_mode) != SERVER_CWD_MODE:
        os.chmod(cwd, SERVER_CWD_MODE)
    return cwd


__all__ = [
    "RunDirRejected",
    "SharedEndpoint",
    "boot_id",
    "check_private_dir",
    "check_run_dir",
    "check_vibe_home_owner",
    "current_rendezvous_key",
    "current_user",
    "machine_id",
    "mount_namespace",
    "prepare_run_dir",
    "prepare_server_cwd",
    "rendezvous_key",
]
