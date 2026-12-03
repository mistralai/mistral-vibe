"""A ``RuntimeHost`` for per-Session adapters a test builds by hand."""

from __future__ import annotations

from typing import TYPE_CHECKING, Never

from vibe.app_server._runtime_host_port import RuntimeType

if TYPE_CHECKING:
    from vibe.app_server._runtime_host_port import LocalOnlyOperation


class LocalTestRuntime:
    """The local runtime as an adapter sees it: everything is supported.

    Adapters only ask for the type and ``require``; the rest is never called.
    """

    @property
    def runtime_type(self) -> RuntimeType:
        return "local"

    def require(self, operation: LocalOnlyOperation) -> None:
        return None

    async def start(self, request: object) -> Never:
        raise NotImplementedError

    async def reopen(self, session_id: str, request: object) -> Never:
        raise NotImplementedError

    async def close_session(self, session: object) -> None:
        return None

    async def rename(self, session_id: str, title: str) -> Never:
        raise NotImplementedError

    async def write_title(self, session_id: str, title: str) -> Never:
        raise NotImplementedError

    async def read_closed(
        self,
        params: object,
        *,
        resuming_owner: object = None,
        resuming_session_ids: object = None,
    ) -> Never:
        raise NotImplementedError

    async def delete(self, session_id: str, *, owner: object | None = None) -> Never:
        raise NotImplementedError

    async def session_cwd(self, session_id: str) -> Never:
        raise NotImplementedError

    async def reopen_cwd(self, session_id: str) -> Never:
        raise NotImplementedError

    async def session_pins(self, session_id: str) -> Never:
        raise NotImplementedError


LOCAL_RUNTIME = LocalTestRuntime()
