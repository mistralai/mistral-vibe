from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum, auto
from pathlib import Path
from typing import Protocol

from vibe.app_server.sandbox._policy import FileSystemSandboxPolicy

_LINUX_SIGSYS = 31


class SandboxType(StrEnum):
    MACOS_SEATBELT = "macos-seatbelt"
    LINUX_BWRAP = "linux-bwrap"


@dataclass(frozen=True, slots=True)
class NetworkOff:
    allow_localhost: bool


@dataclass(frozen=True, slots=True)
class NetworkOpen:
    pass


@dataclass(frozen=True, slots=True)
class NetworkProxy:
    http_port: int
    socks_port: int | None
    allow_localhost: bool


type SandboxNetwork = NetworkOff | NetworkOpen | NetworkProxy


@dataclass(frozen=True, slots=True)
class SandboxLaunch:
    command: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str] = field(repr=False)
    filesystem: FileSystemSandboxPolicy
    blocked_patterns: tuple[str, ...]
    project_roots: tuple[Path, ...]
    network: SandboxNetwork
    hidden_unix_socket_dirs: tuple[Path, ...]

    def __post_init__(self) -> None:
        if not self.project_roots:
            raise ValueError("A sandbox launch needs at least one project root")


class SandboxDenialReason(StrEnum):
    OPERATION_NOT_PERMITTED = auto()
    PERMISSION_DENIED = auto()
    READ_ONLY_FILE_SYSTEM = auto()
    SIGSYS = auto()


_PERMISSION_ERRORS = {
    "operation not permitted": SandboxDenialReason.OPERATION_NOT_PERMITTED,
    "permission denied": SandboxDenialReason.PERMISSION_DENIED,
    "read-only file system": SandboxDenialReason.READ_ONLY_FILE_SYSTEM,
}


@dataclass(frozen=True, slots=True)
class SandboxExecRequest:
    command: tuple[str, ...]
    cwd: Path
    env: Mapping[str, str] = field(repr=False)
    sandbox: SandboxType

    def likely_denial(
        self, exit_code: int, *, stderr: str = "", stdout: str = ""
    ) -> SandboxDenialReason | None:
        if not exit_code:
            return None
        if self.sandbox is SandboxType.LINUX_BWRAP and exit_code in {
            -_LINUX_SIGSYS,
            128 + _LINUX_SIGSYS,
        }:
            return SandboxDenialReason.SIGSYS
        for stream in (stderr, stdout):
            text = stream.lower()
            for marker, reason in _PERMISSION_ERRORS.items():
                if marker in text:
                    return reason
        return None


@dataclass(frozen=True, slots=True)
class SandboxAvailability:
    available: bool
    reason: str = ""


class SandboxUnavailableError(RuntimeError):
    pass


class PlatformSandbox(Protocol):
    @property
    def sandbox_type(self) -> SandboxType: ...

    def availability(self) -> SandboxAvailability: ...

    def wrap(self, launch: SandboxLaunch) -> SandboxExecRequest: ...


@dataclass(frozen=True, slots=True)
class SandboxManager:
    platform: PlatformSandbox

    def __post_init__(self) -> None:
        availability = self.platform.availability()
        if not availability.available:
            raise SandboxUnavailableError(
                availability.reason or f"{self.platform.sandbox_type} is unavailable"
            )

    def transform(self, launch: SandboxLaunch) -> SandboxExecRequest:
        return self.platform.wrap(launch)
