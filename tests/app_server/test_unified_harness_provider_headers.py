from __future__ import annotations

import os
from pathlib import Path
import tomllib

import pytest
import tomli_w

from vibe import __version__
from vibe.app_server import _runtime as runtime_module
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._unified_harness_backend_adapter import UnifiedSessionSettings
from vibe.app_server.protocol import SessionOptions
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


def _use_custom_provider(
    config_dir: Path,
    extra_headers: dict[str, str],
    *,
    env_http_headers: dict[str, str] | None = None,
    supports_images: bool | None = None,
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    provider_entry: dict[str, object] = {
        "name": "custom-provider",
        "api_base": "https://custom.example.com/v1",
        "api_key_env_var": "CUSTOM_API_KEY",
        "backend": "generic",
        "extra_headers": extra_headers,
    }
    if env_http_headers is not None:
        provider_entry["env_http_headers"] = env_http_headers
    config["providers"].append(provider_entry)
    model_entry: dict[str, object] = {
        "name": "glm-5.3",
        "provider": "custom-provider",
        "alias": "glm-5.3",
    }
    if supports_images is not None:
        model_entry["supports_images"] = supports_images
    config["models"].append(model_entry)
    config["active_model"] = "glm-5.3"
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


async def _session_request_headers(
    tmp_path: Path, process_services: ProcessServices
) -> dict[str, str]:
    process = runtime_module.HarnessProcess(services=process_services)
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path))
        )
        derivation = context.derive(UnifiedSessionSettings())
    finally:
        await process.close()
    return derivation.adapter_config.request_headers()


@pytest.mark.asyncio
async def test_session_requests_identify_vibe_to_the_provider(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    _use_custom_provider(config_dir, {"X-Team": "vibe"})
    monkeypatch.setenv("CUSTOM_API_KEY", "test-key")

    headers = await _session_request_headers(tmp_path, process_services)

    assert headers["user-agent"] == f"Mistral-Vibe/{__version__}"
    assert headers["X-Team"] == "vibe"


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_images", [True, False])
async def test_session_sends_tool_result_images_whatever_its_model_takes(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    supports_images: bool,
) -> None:
    _use_custom_provider(config_dir, {}, supports_images=supports_images)
    monkeypatch.setenv("CUSTOM_API_KEY", "test-key")
    process = runtime_module.HarnessProcess(services=process_services)
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path))
        )
        derivation = context.derive(UnifiedSessionSettings())
    finally:
        await process.close()

    # The harness gives a model without image input `[Image]` itself.
    assert derivation.adapter_config.tool_result_images is True


@pytest.mark.asyncio
async def test_session_requests_keep_a_user_agent_set_in_extra_headers(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    _use_custom_provider(config_dir, {"User-Agent": "my-gateway-client"})
    monkeypatch.setenv("CUSTOM_API_KEY", "test-key")

    headers = await _session_request_headers(tmp_path, process_services)

    assert [
        value for name, value in headers.items() if name.lower() == "user-agent"
    ] == ["my-gateway-client"]


@pytest.mark.asyncio
async def test_session_and_subagent_env_headers_use_opening_client_environment(
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
) -> None:
    _use_custom_provider(
        config_dir,
        {"X-Static": "keep"},
        env_http_headers={"x-project-id": "MISTRAL_PROJECT_ID"},
    )
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["providers"].append({
        "name": "subagent-gateway",
        "api_base": "https://subagent.example.com/v1",
        "api_key_env_var": "SUBAGENT_API_KEY",
        "backend": "generic",
        "extra_headers": {"X-Sub": "1"},
        "env_http_headers": {"x-project-id": "MISTRAL_PROJECT_ID"},
    })
    config["models"].append({
        "name": "sub-model",
        "provider": "subagent-gateway",
        "alias": "sub",
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")

    monkeypatch.setenv("CUSTOM_API_KEY", "test-key")
    monkeypatch.setenv("SUBAGENT_API_KEY", "sub-key")
    monkeypatch.setenv("MISTRAL_PROJECT_ID", "ambient-process")
    client_env = SessionEnvironment.from_client({
        **os.environ,
        "MISTRAL_PROJECT_ID": "client-terminal",
    })

    process = runtime_module.HarnessProcess(services=process_services)
    try:
        with using_session_environment(client_env):
            context = await process.build_unified_session_context(
                SessionOptions(cwd=str(tmp_path))
            )
        derivation = context.derive(UnifiedSessionSettings())
        other_env = SessionEnvironment.from_client({
            **os.environ,
            "MISTRAL_PROJECT_ID": "other-terminal",
        })
        assert context.plugin_provider._agent_tools is not None  # pyright: ignore[reportPrivateUsage]
        agent_tools = context.plugin_provider._agent_tools()  # pyright: ignore[reportPrivateUsage]
        assert agent_tools.completion_route is not None
        with using_session_environment(other_env):
            subagent_route = agent_tools.completion_route({"active_model": "sub"})
    finally:
        await process.close()

    headers = derivation.adapter_config.request_headers()
    assert headers["X-Static"] == "keep"
    assert headers["x-project-id"] == "client-terminal"
    assert subagent_route is not None
    assert subagent_route.provider is not None
    assert subagent_route.provider.extra_headers["X-Sub"] == "1"
    assert subagent_route.provider.extra_headers["x-project-id"] == "client-terminal"
