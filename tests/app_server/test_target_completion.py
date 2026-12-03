"""The completion settings a target Session starts with, for each provider."""

from __future__ import annotations

from dataclasses import replace
import logging
from typing import Any

import pytest

from mistralai_vibe_local_harness.vibe import LocalModelRoute
from vibe.app_server._runtime_host_port import TARGET_RUNTIME_UNSUPPORTED
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.config.models import ProviderConfig
from vibe.core.types import Backend

_target_session_store = pytest.importorskip("vibe.app_server._target_session_store")
_target_completion = pytest.importorskip(
    "mistralai.vibe.harness.runtime.completion.config"
)

_ROUTE = LocalModelRoute(model="model", temperature=0.3, thinking="high", top_p=0.9)
_RESPONSES = ProviderConfig(
    name="openai",
    api_base="https://api.openai.com/v1",
    api_key_env_var="OPENAI_API_KEY",
    api_style="openai-responses",
)


@pytest.mark.parametrize(
    ("provider", "expected"),
    [
        pytest.param(
            ProviderConfig(
                name="mistral",
                api_base="https://api.mistral.ai/v1",
                api_key_env_var="MISTRAL_API_KEY",
                backend=Backend.MISTRAL,
            ),
            {
                "type": "mistral",
                "model": "model",
                "base_url": "https://api.mistral.ai",
                "api_key_env_var": "MISTRAL_API_KEY",
                "temperature": 0.3,
                "top_p": 0.9,
                "reasoning_effort": "high",
            },
            id="mistral",
        ),
        pytest.param(
            ProviderConfig(
                name="local",
                api_base="http://127.0.0.1:8080/v1",
                api_key_env_var="LOCAL_KEY",
            ),
            {
                "type": "openai",
                "model": "model",
                "base_url": "http://127.0.0.1:8080/v1",
                "api_key_env_var": "LOCAL_KEY",
                "temperature": 0.3,
                "reasoning_effort": "high",
            },
            id="openai",
        ),
        pytest.param(
            _RESPONSES,
            {
                "type": "openai_responses",
                "model": "gpt-4.1",
                "base_url": "https://api.openai.com/v1",
                "api_key_env_var": "OPENAI_API_KEY",
                "temperature": 0.3,
                "reasoning_effort": "high",
            },
            id="openai responses",
        ),
        pytest.param(
            _RESPONSES,
            {
                "type": "openai_responses",
                "model": "gpt-5",
                "base_url": "https://api.openai.com/v1",
                "api_key_env_var": "OPENAI_API_KEY",
                "reasoning_effort": "high",
            },
            id="openai responses without temperature",
        ),
        pytest.param(
            ProviderConfig(
                name="anthropic",
                api_base="https://api.anthropic.com",
                api_key_env_var="ANTHROPIC_API_KEY",
                api_style="anthropic",
            ),
            {
                "type": "anthropic",
                "model": "model",
                "base_url": "https://api.anthropic.com",
                "api_key_env_var": "ANTHROPIC_API_KEY",
                "thinking": "high",
            },
            id="anthropic",
        ),
    ],
)
def test_a_supported_provider_gets_its_type_and_the_settings_it_takes(
    provider: ProviderConfig, expected: dict[str, Any]
) -> None:
    # Do
    completion = _target_session_store._completion(
        provider, replace(_ROUTE, model=expected["model"])
    )

    # Assert
    assert completion == expected
    _target_completion.parse_completion_config(completion)


def test_a_top_p_the_target_cannot_send_is_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Do
    with caplog.at_level(logging.WARNING, logger="vibe"):
        _target_session_store._completion(
            _RESPONSES, replace(_ROUTE, model="gpt-4-logged")
        )

    # Assert
    assert "top_p of model 'gpt-4-logged'" in caplog.text


@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(
            ProviderConfig(
                name="vertex",
                api_base="https://vertex.example",
                api_key_env_var="KEY",
                api_style="vertex-anthropic",
            ),
            id="vertex anthropic",
        ),
        pytest.param(
            ProviderConfig(
                name="reasoning",
                api_base="https://reasoning.example/v1",
                api_key_env_var="KEY",
                api_style="reasoning",
            ),
            id="reasoning",
        ),
        pytest.param(
            ProviderConfig(
                name="proxied",
                api_base="https://proxy.example/v1",
                api_key_env_var="KEY",
                extra_headers={"X-Team": "a"},
            ),
            id="extra headers",
        ),
        pytest.param(
            ProviderConfig(
                name="mistral-proxied",
                api_base="https://proxy.example/v1",
                api_key_env_var="KEY",
                backend=Backend.MISTRAL,
                extra_headers={"X-Team": "a"},
            ),
            id="Mistral with extra headers",
        ),
        pytest.param(
            ProviderConfig(name="llamacpp", api_base="http://127.0.0.1:8080/v1"),
            id="no API key",
        ),
    ],
)
def test_a_provider_the_target_cannot_call_as_configured_is_refused(
    provider: ProviderConfig,
) -> None:
    # Do
    with pytest.raises(SessionBackendError) as exc_info:
        _target_session_store._completion(provider, _ROUTE)

    # Assert
    assert exc_info.value.code is ProtocolErrorCode.NOT_IMPLEMENTED
    assert exc_info.value.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}
    assert provider.name in str(exc_info.value)
