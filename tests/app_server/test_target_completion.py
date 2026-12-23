"""The completion settings a target Session starts with, for each provider."""

from __future__ import annotations

from dataclasses import replace
import logging
from typing import Any

from mistralai.vibe.harness.app_server.session import AgentConfig
import pytest

from mistralai_vibe_local_harness.vibe import LocalModelRoute
from vibe.app_server import _vertex_credentials
from vibe.app_server._runtime_host_port import TARGET_RUNTIME_UNSUPPORTED
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.core.config.models import ProviderConfig
from vibe.core.types import Backend

_target_session_store = pytest.importorskip("vibe.app_server._target_session_store")
_session_api_commands = pytest.importorskip("vibe.app_server._session_api_commands")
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
                "top_p": 0.9,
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
                "top_p": 0.9,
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
                "top_p": 0.9,
            },
            id="anthropic",
        ),
        pytest.param(
            ProviderConfig(
                name="vertex",
                api_base="https://us-east5-aiplatform.googleapis.com/v1",
                api_style="vertex-anthropic",
                project_id="a-project",
                region="us-east5",
                extra_headers={"X-Team": "a"},
                env_http_headers={"X-Project": "PROJECT_ID"},
            ),
            {
                "type": "vertex_anthropic",
                "model": "model",
                "project_id": "a-project",
                "region": "us-east5",
                "thinking": "high",
            },
            id="vertex anthropic",
        ),
        pytest.param(
            ProviderConfig(
                name="llamacpp",
                api_base="http://127.0.0.1:8080/v1",
                extra_headers={"X-Team": "a"},
                env_http_headers={"X-Project": "PROJECT_ID"},
            ),
            {
                "type": "openai",
                "model": "model",
                "base_url": "http://127.0.0.1:8080/v1",
                "api_key_env_var": "",
                "temperature": 0.3,
                "top_p": 0.9,
                "reasoning_effort": "high",
            },
            id="keyless openai with headers",
        ),
    ],
)
def test_a_supported_provider_gets_its_type_and_the_settings_it_takes(
    provider: ProviderConfig, expected: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    # Do
    with caplog.at_level(logging.WARNING, logger="vibe"):
        completion = _target_session_store._completion(
            provider, replace(_ROUTE, model=expected["model"])
        )

    # Assert
    assert completion == expected
    assert not caplog.records
    parsed = _target_completion.parse_completion_config(completion)
    if "api_key_env_var" in expected:
        assert parsed.api_key_env_var == expected["api_key_env_var"]


@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(
            ProviderConfig(
                name="bedrock",
                api_base="https://bedrock.example",
                api_key_env_var="KEY",
                api_style="bedrock-anthropic",
                region="us-east-1",
            ),
            id="bedrock anthropic",
        ),
        pytest.param(
            ProviderConfig(
                name="reasoning",
                api_base="https://reasoning.example/mistral",
                api_key_env_var="KEY",
                api_style="reasoning",
            ),
            id="reasoning without /v1",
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


@pytest.mark.parametrize(
    ("completion", "sent"),
    [
        pytest.param({"type": "mistral", "model": "m"}, "session", id="mistral"),
        pytest.param(
            {
                "type": "vertex_anthropic",
                "model": "m",
                "project_id": "p",
                "region": "us-east5",
            },
            "google",
            id="vertex anthropic",
        ),
        pytest.param(
            {"type": "anthropic", "model": "m", "api_key_env_var": "KEY"},
            None,
            id="anthropic",
        ),
    ],
)
def test_each_completion_sends_its_own_providers_credential(
    completion: dict[str, Any], sent: str | None
) -> None:
    """*Prepare*: A Session's credential, of whatever provider it runs on.
    *Do*: Ask which credential each completion sends.
    *Assert*: A Mistral call sends the Session's; a Vertex AI call the app
        server's Google token, never the Session's, which may be another
        provider's key; the others read their key variable.
    """
    # Prepare
    credentials: Any = object()
    expected = {
        "session": credentials,
        "google": _vertex_credentials.GOOGLE_TOKEN_CREDENTIAL,
        None: None,
    }[sent]

    # Do
    chosen = _target_session_store._by_completion(credentials).for_completion(
        _target_completion.parse_completion_config(completion)
    )

    # Assert
    assert chosen is expected


@pytest.mark.parametrize(
    ("project_id", "region"), [("", "us-east5"), ("a-project", "")]
)
def test_a_vertex_provider_without_project_or_region_is_refused_by_name(
    project_id: str, region: str
) -> None:
    # Prepare
    provider = ProviderConfig(
        name="vertex",
        api_base="https://us-east5-aiplatform.googleapis.com/v1",
        api_style="vertex-anthropic",
        project_id=project_id,
        region=region,
    )

    # Do
    with pytest.raises(SessionBackendError) as exc_info:
        _target_session_store._completion(provider, _ROUTE)

    # Assert
    assert "without project_id or region" in str(exc_info.value)


@pytest.mark.parametrize(
    ("project_id", "region"),
    [("example.com:a-project", "us-east5"), ("a-project", "US-EAST5")],
)
def test_a_vertex_provider_with_a_name_the_target_runtime_refuses_is_refused_by_name(
    project_id: str, region: str
) -> None:
    # Prepare
    provider = ProviderConfig(
        name="vertex",
        api_base="https://us-east5-aiplatform.googleapis.com/v1",
        api_style="vertex-anthropic",
        project_id=project_id,
        region=region,
    )

    # Do
    with pytest.raises(SessionBackendError) as exc_info:
        _target_session_store._completion(provider, _ROUTE)

    # Assert
    assert exc_info.value.data == {"reason": TARGET_RUNTIME_UNSUPPORTED}
    assert "project_id or region" in str(exc_info.value)
    assert "not supported on target Sessions yet" in str(exc_info.value)


_MISTRAL = {"type": "mistral", "model": "m", "api_key_env_var": "MISTRAL_API_KEY"}
_VERTEX_A = {
    "type": "vertex_anthropic",
    "model": "claude@1",
    "project_id": "project-a",
    "region": "us-east5",
}


def test_a_switch_out_of_vertex_drops_its_project_and_region() -> None:
    # Prepare
    agent = AgentConfig.model_validate({"completion": _VERTEX_A})

    # Do
    switched = _session_api_commands._with_target_model(
        agent, write=lambda _current: {"completion": dict(_MISTRAL)}
    )

    # Assert
    assert switched.completion == _MISTRAL
