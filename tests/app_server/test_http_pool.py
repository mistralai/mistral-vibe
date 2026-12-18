"""Tests for process-shared HTTP transport pooling in ``ProcessServices``."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import importlib
import json
from pathlib import Path
from typing import Any, cast

import httpx
import httpx2
import pytest

from vibe.app_server import _http_pool as http_pool_mod
from vibe.app_server._http_pool import SharedHttpTransportPool
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._target_runtime import TargetRuntimeHost


class _KeepAliveModelServer:
    """Minimal HTTP/1.1 keep-alive OpenAI-compatible server counting TCP connections."""

    def __init__(self) -> None:
        self.tcp_connections = 0
        self.active_connections = 0
        self.requests: list[tuple[str, dict[str, str]]] = []
        self._server: asyncio.Server | None = None
        self.port = 0

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return f"http://127.0.0.1:{self.port}/v1"

    async def close(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.tcp_connections += 1
        self.active_connections += 1
        try:
            while True:
                request_line = await reader.readline()
                if not request_line:
                    break
                parts = request_line.decode("latin1").strip().split(" ")
                path = parts[1] if len(parts) > 1 else "/"
                headers: dict[str, str] = {}
                content_length = 0
                while True:
                    line = await reader.readline()
                    if not line or line in (b"\r\n", b"\n"):
                        break
                    name, _, value = line.decode("latin1").partition(":")
                    key = name.strip().lower()
                    headers[key] = value.strip()
                    if key == "content-length":
                        content_length = int(value.strip())
                if content_length:
                    await reader.readexactly(content_length)
                self.requests.append((path, headers))
                idx = len(self.requests)
                chunk = {
                    "id": f"cmpl-{idx}",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "test-model",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": f"reply-{idx}"},
                            "finish_reason": None,
                        }
                    ],
                }
                done = {
                    "id": f"cmpl-{idx}",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": "test-model",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 2},
                }
                body = (
                    f"data: {json.dumps(chunk)}\n\n"
                    f"data: {json.dumps(done)}\n\n"
                    "data: [DONE]\n\n"
                ).encode()
                writer.write(
                    b"HTTP/1.1 200 OK\r\n"
                    b"Content-Type: text/event-stream\r\n"
                    b"Connection: keep-alive\r\n"
                    b"Set-Cookie: cross_acct=never_leak; Path=/\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            self.active_connections -= 1
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()


async def _until_no_active_connections(server: _KeepAliveModelServer) -> None:
    deadline = asyncio.get_running_loop().time() + 5.0
    while server.active_connections:
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail("connections stayed open after close")
        await asyncio.sleep(0.02)


@pytest.mark.asyncio
async def test_shared_http_transport_pool_local_lazy_init_and_clean_close() -> None:
    pool = SharedHttpTransportPool()
    local_pool = pool.local
    assert local_pool is pool.local
    assert pool._target_pool is None

    await pool.close()
    assert pool.local.is_closed is True
    assert pool.local is local_pool


@pytest.mark.asyncio
async def test_shared_http_transport_pool_target_lifecycle() -> None:
    pool = SharedHttpTransportPool()
    try:
        target_pool = pool.target
        if target_pool is None:
            pytest.skip("mistralai-vibe-harness pin predates runtime.http_pool")
        assert target_pool is pool.target
        assert target_pool.is_closed is False
    finally:
        await pool.close()

    assert target_pool.is_closed is True


@pytest.mark.asyncio
async def test_shared_http_transport_pool_tolerates_older_target_runtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_import = importlib.import_module

    def missing_target_pool(name: str, package: str | None = None) -> Any:
        if name == "mistralai.vibe.harness.runtime.http_pool":
            raise ModuleNotFoundError(name)
        return real_import(name, package)

    monkeypatch.setattr(http_pool_mod.importlib, "import_module", missing_target_pool)
    pool = SharedHttpTransportPool()
    host = TargetRuntimeHost(str(tmp_path), http_pool=pool)
    try:
        assert pool.target is None
        _ = host._loaded()
    finally:
        await host.close()
        await pool.close()


@pytest.mark.asyncio
async def test_process_services_owns_and_closes_http_pool() -> None:
    services = ProcessServices.create()
    try:
        assert isinstance(services.http_pool, SharedHttpTransportPool)
        local_pool = services.http_pool.local
        assert local_pool.is_closed is False
    finally:
        await services.close()

    assert local_pool.is_closed is True


@pytest.mark.asyncio
async def test_multiplexed_channels_share_local_pool_with_zero_leaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai_vibe_local_harness.protocol import (
        RustMessage,
        RustTextContentBlock,
        RustUserMessage,
    )
    from mistralai_vibe_local_harness.vibe import (
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
        ProviderCredentialSnapshot,
    )
    from mistralai_vibe_local_harness.vibe.adapters.generic import (
        execute_generic_completion,
    )

    server = _KeepAliveModelServer()
    base_url = await server.start()
    services = ProcessServices.create()
    created_httpx2 = 0
    orig_httpx2_init = httpx2.AsyncClient.__init__

    def count_httpx2(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal created_httpx2
        created_httpx2 += 1
        orig_httpx2_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", count_httpx2)
    proc_a = HarnessProcess(services=services, shared=True)
    proc_b = HarnessProcess(services=services, shared=True)

    try:
        assert (
            cast(Any, proc_a._local_harness_host())._http_transport_pool
            is services.http_pool.local
        )
        assert (
            cast(Any, proc_b._local_harness_host())._http_transport_pool
            is services.http_pool.local
        )
        route = LocalModelRoute(model="test-model")
        msg: list[RustMessage] = [
            RustUserMessage(content=[RustTextContentBlock(text="hello")])
        ]
        cfg = LocalRuntimeAdapterConfig(
            provider="test",
            backend="generic",
            api_style="openai",
            base_url=base_url,
            active_model=route,
            http_transport_pool=services.http_pool.local,
        )
        await execute_generic_completion(
            msg,
            [],
            cfg,
            ProviderCredentialSnapshot(token="local-key-a", headers={}, revision="a"),
            route=route,
        )
        await execute_generic_completion(
            msg,
            [],
            cfg,
            ProviderCredentialSnapshot(token="local-key-b", headers={}, revision="b"),
            route=route,
        )
        local_tcp_conns = server.tcp_connections
    finally:
        await proc_a.close()
        await proc_b.close()
        await services.close()
        await _until_no_active_connections(server)
        active_after_close = server.active_connections
        await server.close()

    assert local_tcp_conns == 1
    assert created_httpx2 == 1
    assert all("cookie" not in hdrs for _, hdrs in server.requests)
    assert active_after_close == 0
    assert [hdrs.get("authorization") for _, hdrs in server.requests] == [
        "Bearer local-key-a",
        "Bearer local-key-b",
    ]


@pytest.mark.asyncio
async def test_multiplexed_channels_share_target_pool_with_zero_leaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai.vibe.harness.runtime.completion.config import (
        OpenAICompletionConfig,
        build_completion_provider,
    )
    from mistralai.vibe.harness.runtime.completion.models import (
        CompletionRequest,
        CompletionUserMessage,
    )

    services = ProcessServices.create()
    target_pool = services.http_pool.target
    if target_pool is None:
        await services.close()
        pytest.skip("mistralai-vibe-harness pin predates runtime.http_pool")

    server = _KeepAliveModelServer()
    base_url = await server.start()
    created_httpx = 0
    orig_httpx_init = httpx.AsyncClient.__init__

    def count_httpx(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal created_httpx
        created_httpx += 1
        orig_httpx_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", count_httpx)
    monkeypatch.setenv("VIBE_POOL_TEST_KEY_A", "target-key-a")
    monkeypatch.setenv("VIBE_POOL_TEST_KEY_B", "target-key-b")
    target_host = TargetRuntimeHost(str(tmp_path), http_pool=services.http_pool)

    try:
        assert (
            getattr(target_host._loaded()._manager, "_http_transport_pool", None)
            is target_pool
        )
        for env_var in ("VIBE_POOL_TEST_KEY_A", "VIBE_POOL_TEST_KEY_B"):
            provider = cast(Any, build_completion_provider)(
                OpenAICompletionConfig(
                    model="test-model", base_url=base_url, api_key_env_var=env_var
                ),
                http_transport_pool=target_pool,
            )
            req = CompletionRequest(
                action_id="a1",
                turn_id="t1",
                purpose="agent",
                iteration=0,
                max_iterations=4,
                messages=[CompletionUserMessage(content="hello")],
            )
            async for _ in provider.complete(req):
                pass
        total_tcp_conns = server.tcp_connections
    finally:
        await target_host.close()
        await services.close()
        await _until_no_active_connections(server)
        active_after_close = server.active_connections
        await server.close()

    assert total_tcp_conns == 1
    assert created_httpx == 1
    assert all("cookie" not in hdrs for _, hdrs in server.requests)
    assert active_after_close == 0
    assert [hdrs.get("authorization") for _, hdrs in server.requests] == [
        "Bearer target-key-a",
        "Bearer target-key-b",
    ]


@pytest.mark.asyncio
async def test_utility_completions_reuse_process_http_pool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``run_utility_completion`` and ``title_completion`` reuse the injected pool."""
    from tests.conftest import build_test_vibe_config
    from vibe.app_server._session_titler import title_completion
    from vibe.app_server._session_titles import TitleRequest
    from vibe.core.config import ModelConfig, ProviderConfig
    from vibe.core.llm.utility_completion import run_utility_completion
    from vibe.core.types import Backend

    server = _KeepAliveModelServer()
    base_url = await server.start()
    services = ProcessServices.create()
    created_httpx2 = 0
    orig_httpx2_init = httpx2.AsyncClient.__init__

    def count_httpx2(self: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal created_httpx2
        created_httpx2 += 1
        orig_httpx2_init(self, *args, **kwargs)

    monkeypatch.setattr(httpx2.AsyncClient, "__init__", count_httpx2)
    monkeypatch.setenv("VIBE_UTIL_POOL_TEST_KEY", "util-key")
    provider = ProviderConfig(
        name="local-test",
        api_base=base_url,
        api_key_env_var="VIBE_UTIL_POOL_TEST_KEY",
        api_style="openai",
        backend=Backend.GENERIC,
    )
    model = ModelConfig(name="test-model", provider="local-test", alias="test-model")
    config = build_test_vibe_config(
        active_model="test-model", providers=[provider], models=[model]
    )

    try:
        first = await run_utility_completion(
            config=config,
            system_prompt="sys",
            user_content="u1",
            max_tokens=16,
            request_timeout_seconds=5.0,
            retry_budget_seconds=0.0,
            call_type="secondary_call",
            fixed_model=(model, provider),
            http_transport_pool=services.http_pool.local,
        )
        titler = title_completion(
            config=lambda: config,
            session_id="s1",
            credentials=lambda: None,
            telemetry=None,
            launch_context=lambda: None,
            http_transport_pool=services.http_pool.local,
        )
        second = await titler(
            TitleRequest(
                user_content="u2",
                max_tokens=16,
                request_timeout_seconds=5.0,
                retry_budget_seconds=0.0,
            )
        )
        tcp_conns = server.tcp_connections
    finally:
        await services.close()
        await server.close()

    assert first is not None
    assert second is not None
    assert tcp_conns == 1
    assert created_httpx2 == 1
