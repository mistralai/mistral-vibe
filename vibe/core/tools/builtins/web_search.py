from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from vibe.core.config import VibeConfigSchema
from vibe.core.tools.base import BaseTool, BaseToolConfig, BaseToolState, ToolPermission


class WebSearchSource(BaseModel):
    title: str
    url: str


class WebSearchArgs(BaseModel):
    query: str = Field(min_length=1, description="The search query")

    @field_validator("query")
    @classmethod
    def _validate_query(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("Search query must not contain NUL bytes.")
        if not value.strip():
            raise ValueError("Search query must not be blank.")
        return value


class WebSearchResult(BaseModel):
    query: str
    answer: str
    sources: list[WebSearchSource] = Field(default_factory=list)


class WebSearchConfig(BaseToolConfig):
    permission: ToolPermission = ToolPermission.ALWAYS
    timeout: int = Field(default=120, gt=0, description="HTTP timeout in seconds.")
    model: str = Field(
        default="mistral-medium-latest",
        min_length=1,
        description="Mistral model to use for web search.",
    )

    @field_validator("model")
    @classmethod
    def _validate_model(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Web search model must not be blank.")
        return value


class WebSearch(
    BaseTool[WebSearchArgs, WebSearchResult, WebSearchConfig, BaseToolState]
):
    """Schema/config descriptor for the native ``vibe.web_search`` tool.

    Runtime availability is gated in ``vibe.app_server`` using the session's
    ``PlatformCredentialProvider``; ``is_available`` deliberately performs zero
    credential I/O so ``ToolManager.available_tools`` stays credential-free.
    """

    @classmethod
    def is_available(cls, config: VibeConfigSchema | None = None) -> bool:
        del config
        return True
