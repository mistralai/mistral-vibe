"""A ``RuntimeHost`` for per-Session adapters a test builds by hand."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal, Never

from vibe.app_server._runtime_host_port import RuntimeType

if TYPE_CHECKING:
    from vibe.app_server._runtime_host_port import LocalOnlyOperation


class LocalTestRuntime:
    """The local runtime as an adapter sees it: everything is supported.

    Adapters ask for the type, ``require``, and summary calls (when a ``host``
    is supplied); the rest is never called.
    """

    def __init__(self, host: Any = None) -> None:
        self._host = host

    @property
    def runtime_type(self) -> RuntimeType:
        return "local"

    def require(self, operation: LocalOnlyOperation) -> None:
        return None

    async def start(self, request: object) -> Never:
        raise NotImplementedError

    async def reopen(self, session_id: str, request: object) -> Never:
        raise NotImplementedError

    async def fork(
        self, source_id: str, request: object, *, entry_id: str | None
    ) -> Never:
        raise NotImplementedError

    async def close_session(self, session: object) -> None:
        return None

    async def rewrite_session_plugins(
        self, session_id: str, requested: object
    ) -> Never:
        raise NotImplementedError

    async def rename(
        self, session_id: str, title: str, *, closed_context: object
    ) -> Never:
        raise NotImplementedError

    async def write_title(self, session_id: str, title: str) -> Never:
        raise NotImplementedError

    async def stamp_owner(
        self, session_id: str, owner: object, *, only_unstamped: bool = False
    ) -> bool:
        if self._host is None:
            return False
        return await self._host.stamp_owner(
            session_id, owner, only_unstamped=only_unstamped
        )

    async def read_closed(
        self,
        params: object,
        *,
        resuming_owner: object = None,
        resuming_session_ids: object = None,
    ) -> Never:
        raise NotImplementedError

    async def started_by_session_id(self, session_id: str) -> Never:
        raise NotImplementedError

    async def archive(
        self, session_id: str, archived: bool, *, closed_context: object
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

    async def check_summarizable(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: object,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> Any:
        if self._host is None:
            raise NotImplementedError
        return await self._host.check_summarizable(
            session_id, entry_id, scope=scope, running_processes=running_processes
        )

    async def summarize(
        self,
        session_id: str,
        entry_id: str,
        *,
        scope: object,
        summary: str,
        message: str,
        expected_last_entry_id: str | None,
        running_processes: Literal["refuse", "stop"] = "refuse",
    ) -> Any:
        if self._host is None:
            raise NotImplementedError
        return await self._host.summarize(
            session_id,
            entry_id,
            scope=scope,
            summary=summary,
            message=message,
            expected_last_entry_id=expected_last_entry_id,
            running_processes=running_processes,
        )

    def turn_limit(self, session_id: str) -> Never:
        raise NotImplementedError

    def set_turn_limit(self, session_id: str, turn_limit: int | None) -> Never:
        raise NotImplementedError


LOCAL_RUNTIME = LocalTestRuntime()
