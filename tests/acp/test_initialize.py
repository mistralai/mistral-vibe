from __future__ import annotations

from acp import PROTOCOL_VERSION
import pytest

from vibe.acp.agent import VibeAcpAgent
from vibe.core.config import ProviderConfig
from vibe.core.types import Backend
from vibe.setup.auth.onboarding_context import OnboardingContext


@pytest.mark.asyncio
async def test_initialize_advertises_http_and_stdio_mcp_servers_but_not_sse() -> None:
    async def context_loader() -> OnboardingContext:
        return OnboardingContext(
            provider=ProviderConfig(
                name="custom",
                api_base="https://custom.example/v1",
                api_key_env_var="CUSTOM_API_KEY",
                backend=Backend.GENERIC,
            )
        )

    agent = VibeAcpAgent(onboarding_context_loader=context_loader)

    response = await agent.initialize(protocol_version=PROTOCOL_VERSION)

    wire = response.model_dump(mode="json", by_alias=True)
    mcp_capabilities = wire["agentCapabilities"]["mcpCapabilities"]
    assert mcp_capabilities["http"] is True
    assert mcp_capabilities["sse"] is False


@pytest.mark.asyncio
async def test_initialize_advertises_logout() -> None:
    async def context_loader() -> OnboardingContext:
        return OnboardingContext(
            provider=ProviderConfig(
                name="custom",
                api_base="https://custom.example/v1",
                api_key_env_var="CUSTOM_API_KEY",
                backend=Backend.GENERIC,
            )
        )

    agent = VibeAcpAgent(onboarding_context_loader=context_loader)

    response = await agent.initialize(protocol_version=PROTOCOL_VERSION)

    wire = response.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert wire["agentCapabilities"]["auth"]["logout"] == {}
