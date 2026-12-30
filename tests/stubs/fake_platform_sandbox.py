from __future__ import annotations

from dataclasses import dataclass, field

from vibe.app_server.sandbox import (
    SandboxAvailability,
    SandboxExecRequest,
    SandboxLaunch,
    SandboxType,
)


@dataclass
class FakePlatformSandbox:
    sandbox_type: SandboxType = SandboxType.MACOS_SEATBELT
    unavailable_reason: str | None = None
    launches: list[SandboxLaunch] = field(default_factory=list)

    def availability(self) -> SandboxAvailability:
        return SandboxAvailability(
            available=self.unavailable_reason is None,
            reason=self.unavailable_reason or "",
        )

    def wrap(self, launch: SandboxLaunch) -> SandboxExecRequest:
        self.launches.append(launch)
        return SandboxExecRequest(
            command=("fake-sandbox", "--", *launch.command),
            cwd=launch.cwd,
            env=launch.env,
            sandbox=self.sandbox_type,
        )
