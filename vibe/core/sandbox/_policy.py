from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePath

from pydantic import BaseModel, ConfigDict

from vibe.core.config.models import SandboxFilesystemAccess, SandboxNetworkAccess

_POLICY_CONFIG = ConfigDict(frozen=True, extra="forbid")


@dataclass(frozen=True, slots=True)
class SandboxContext:
    project_roots: tuple[PurePath, ...]
    home: PurePath
    tmpdir: PurePath | None
    vibe_home: PurePath

    def __post_init__(self) -> None:
        if not self.project_roots:
            raise ValueError("A sandbox needs at least one project root")

    @property
    def working_directory(self) -> PurePath:
        return self.project_roots[0]


class SandboxPathRule(BaseModel):
    model_config = _POLICY_CONFIG

    path: str
    access: SandboxFilesystemAccess


class SandboxFilesystemPolicy(BaseModel):
    model_config = _POLICY_CONFIG

    default: SandboxFilesystemAccess
    paths: tuple[SandboxPathRule, ...]
    blocked_patterns: tuple[str, ...]


class SandboxNetworkPolicy(BaseModel):
    model_config = _POLICY_CONFIG

    default: SandboxNetworkAccess
    allow: tuple[str, ...]
    deny: tuple[str, ...]
    allow_localhost: bool


class SandboxPolicy(BaseModel):
    model_config = _POLICY_CONFIG

    filesystem: SandboxFilesystemPolicy
    network: SandboxNetworkPolicy
