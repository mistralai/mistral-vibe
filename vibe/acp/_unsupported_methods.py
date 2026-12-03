from __future__ import annotations

from typing import Any, Literal, override

from acp import Agent as AcpAgent
from acp.meta import AGENT_METHODS
from acp.schema import (
    CloseNesResponse,
    DisableProviderResponse,
    ListProvidersResponse,
    NesRepository,
    NesSuggestContext,
    Position,
    Range,
    SetProviderResponse,
    StartNesResponse,
    SuggestNesResponse,
    TextDocumentContentChangeEvent,
    WorkspaceFolder,
)

from vibe.acp.exceptions import NotImplementedMethodError


class UnsupportedAgentMethods(AcpAgent):
    """ACP methods Vibe lacks: requests get method-not-found, notifications are ignored."""

    @override
    async def list_providers(self, **kwargs: Any) -> ListProvidersResponse:
        raise NotImplementedMethodError(AGENT_METHODS["providers_list"])

    @override
    async def set_provider(
        self,
        provider_id: str,
        api_type: Literal["anthropic"]
        | Literal["openai"]
        | Literal["azure"]
        | Literal["vertex"]
        | Literal["bedrock"]
        | str,
        base_url: str,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> SetProviderResponse:
        raise NotImplementedMethodError(AGENT_METHODS["providers_set"])

    @override
    async def disable_provider(
        self, provider_id: str, **kwargs: Any
    ) -> DisableProviderResponse:
        raise NotImplementedMethodError(AGENT_METHODS["providers_disable"])

    @override
    async def mcp_message(
        self,
        connection_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        raise NotImplementedMethodError(AGENT_METHODS["mcp_message"])

    @override
    async def notify_mcp(
        self,
        connection_id: str,
        method: str,
        params: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        return None

    @override
    async def start_nes(
        self,
        workspace_uri: str | None = None,
        workspace_folders: list[WorkspaceFolder] | None = None,
        repository: NesRepository | None = None,
        **kwargs: Any,
    ) -> StartNesResponse:
        raise NotImplementedMethodError(AGENT_METHODS["nes_start"])

    @override
    async def suggest_nes(
        self,
        session_id: str,
        uri: str,
        version: int,
        position: Position,
        trigger_kind: Literal["automatic", "diagnostic", "manual"],
        selection: Range | None = None,
        context: NesSuggestContext | None = None,
        **kwargs: Any,
    ) -> SuggestNesResponse:
        raise NotImplementedMethodError(AGENT_METHODS["nes_suggest"])

    @override
    async def close_nes(self, session_id: str, **kwargs: Any) -> CloseNesResponse:
        raise NotImplementedMethodError(AGENT_METHODS["nes_close"])

    @override
    async def accept_nes(self, session_id: str, id: str, **kwargs: Any) -> None:
        return None

    @override
    async def reject_nes(
        self,
        session_id: str,
        id: str,
        reason: Literal["rejected", "ignored", "replaced", "cancelled"] | None = None,
        **kwargs: Any,
    ) -> None:
        return None

    @override
    async def did_open(
        self,
        session_id: str,
        uri: str,
        language_id: str,
        version: int,
        text: str,
        **kwargs: Any,
    ) -> None:
        return None

    @override
    async def did_change(
        self,
        session_id: str,
        uri: str,
        version: int,
        content_changes: list[TextDocumentContentChangeEvent],
        **kwargs: Any,
    ) -> None:
        return None

    @override
    async def did_close(self, session_id: str, uri: str, **kwargs: Any) -> None:
        return None

    @override
    async def did_save(self, session_id: str, uri: str, **kwargs: Any) -> None:
        return None

    @override
    async def did_focus(
        self,
        session_id: str,
        uri: str,
        version: int,
        position: Position,
        visible_range: Range,
        **kwargs: Any,
    ) -> None:
        return None
