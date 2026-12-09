from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import logging
from pathlib import Path
import tomllib
from typing import Any

import pytest

from vibe.app_server import _channel_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.stdio import serve_stdio
from vibe.app_server.transport import (
    JsonRpcTransport,
    StdioJsonRpcTransport,
    memory_transport_pair,
)
from vibe.core.trusted_folders import trusted_folders_manager

# A signal can raise inside a server task instead of the test. Retire the
# worker on a hard hang rather than interrupting its fixture cleanup.
pytestmark = [pytest.mark.asyncio, pytest.mark.timeout(60, method="thread")]


class MultiplexClient:
    def __init__(
        self, transport: JsonRpcTransport, *, request_timeout: float = 10
    ) -> None:
        self.transport = transport
        self.incoming = transport.messages()
        self.next_id = 0
        self.request_timeout = request_timeout

    async def request(
        self,
        channel: str,
        method: str,
        params: dict[str, Any],
        *,
        deadline: asyncio.Timeout | None = None,
    ) -> dict[str, Any]:
        self.next_id += 1
        request_id = self.next_id
        try:
            async with deadline or asyncio.timeout(self.request_timeout):
                await self.transport.send({
                    "channelId": channel,
                    "message": {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "method": method,
                        "params": params,
                    },
                })
                async for frame in self.incoming:
                    message = frame["message"]
                    if message is not None and message.get("id") == request_id:
                        assert frame["channelId"] == channel
                        assert "error" not in message, message
                        return message["result"]
        except TimeoutError as exc:
            # The test stops here: canceling a read can close the message iterator.
            raise TimeoutError(f"Channel {channel} did not complete {method}") from exc
        raise AssertionError("Server closed before responding")

    async def initialize(
        self, channel: str, *, deadline: asyncio.Timeout | None = None
    ) -> None:
        await self.request(
            channel,
            "initialize",
            {"clientInfo": {"name": "trust-test", "version": "1"}},
            deadline=deadline,
        )
        await self.transport.send({
            "channelId": channel,
            "message": {"jsonrpc": "2.0", "method": "initialized", "params": {}},
        })

    async def start(self, channel: str, cwd: Path, *, trust: bool = False) -> str:
        await self.initialize(channel)
        result = await self.request(
            channel,
            "session/start",
            {"agentConfig": {"cwd": str(cwd), "trustWorkspace": trust}},
        )
        return result["state"]["session"]["id"]


async def _stop_server(
    peer: JsonRpcTransport, serving: asyncio.Task[None], timeout: float
) -> None:
    async def drain() -> None:
        async for _ in peer.messages():
            pass

    # The server may need room in the outbox to send its close frames and EOF.
    draining = asyncio.create_task(drain())
    try:
        async with asyncio.timeout(timeout):
            await peer.close()
            # Wait without forwarding the deadline's cancellation to the server.
            await asyncio.wait({serving})
    except TimeoutError as exc:
        raise TimeoutError("Multiplex server did not stop after EOF") from exc
    finally:
        try:
            cancelled = serving.cancel()
            (result,) = await asyncio.gather(serving, return_exceptions=True)
            if isinstance(result, asyncio.CancelledError):
                if not cancelled:
                    raise RuntimeError("Multiplex server was cancelled") from result
            elif isinstance(result, BaseException):
                raise result
        finally:
            draining.cancel()
            await asyncio.gather(draining, return_exceptions=True)


@asynccontextmanager
async def running_client(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, *, shutdown_timeout: float = 5
) -> AsyncIterator[MultiplexClient]:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("TEST_FAKE_API_KEY", "test")
    (config_dir / "config.toml").write_text("""
active_model = "fake-model"
theme = "dark"
include_project_context = false
enable_connectors = false
[experiments]
enable = false
[telemetry]
enable = false
[[providers]]
name = "fake"
api_base = "http://127.0.0.1:1/v1"
api_key_env_var = "TEST_FAKE_API_KEY"
api_style = "openai"
[[models]]
name = "fake-model"
provider = "fake"
alias = "fake-model"
thinking = "off"
""")
    peer, transport = memory_transport_pair()
    monkeypatch.setattr(
        StdioJsonRpcTransport, "from_standard_streams", lambda: transport
    )
    serving = asyncio.create_task(serve_stdio(multiplex=True))
    try:
        yield MultiplexClient(peer)
    except BaseException:
        try:
            await _stop_server(peer, serving, shutdown_timeout)
        except BaseException:
            logging.getLogger(__name__).warning(
                "Multiplex server shutdown failed after the test failed", exc_info=True
            )
        raise
    else:
        await _stop_server(peer, serving, shutdown_timeout)


async def test_reports_timeout_when_a_channel_does_not_reply() -> None:
    peer, server = memory_transport_pair()
    client = MultiplexClient(peer, request_timeout=0.05)
    try:
        with pytest.raises(TimeoutError, match="Channel 1 did not complete initialize"):
            await client.initialize("1")
        async with asyncio.timeout(1):
            frame = await anext(server.messages())
        assert frame["channelId"] == "1"
        assert frame["message"]["method"] == "initialize"
    finally:
        await peer.close()
        await server.close()


@pytest.mark.parametrize(
    ("request_stalls", "shutdown_fails"),
    [
        pytest.param(True, False, id="stalled-channel"),
        pytest.param(True, True, id="stalled-channel-and-shutdown-error"),
        pytest.param(False, True, id="shutdown-error-only"),
    ],
)
async def test_reports_primary_failure_when_the_server_stops(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    request_stalls: bool,
    shutdown_fails: bool,
) -> None:
    stopped = asyncio.Event()
    close_failed = asyncio.Event()
    request_deadline = asyncio.timeout(10)

    async def stall(*_args: Any, **_kwargs: Any) -> None:
        # Only shorten the request deadline once the server reaches the stall.
        request_deadline.reschedule(asyncio.get_running_loop().time() + 0.05)
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    if request_stalls:
        # Multiplexed channels are created by ChannelHost, which imports the factory.
        monkeypatch.setattr(_channel_host, "create_harness_server", stall)
    if shutdown_fails:
        close = ProcessServices.close

        async def fail_after_close(self: ProcessServices) -> None:
            await close(self)
            close_failed.set()
            raise RuntimeError("server shutdown failed")

        monkeypatch.setattr(ProcessServices, "close", fail_after_close)

    expected = (
        pytest.raises(TimeoutError, match="Channel 1 did not complete initialize")
        if request_stalls
        else pytest.raises(RuntimeError, match="server shutdown failed")
    )
    # Allow the 10 s startup budget and 5 s shutdown budget before the guard.
    async with asyncio.timeout(20) as deadline:
        with expected:
            async with running_client(
                config_dir, monkeypatch, shutdown_timeout=0.05 if request_stalls else 5
            ) as client:
                if request_stalls:
                    await client.initialize("1", deadline=request_deadline)
    assert not deadline.expired(), "The test guard had to interrupt shutdown"
    if request_stalls:
        assert stopped.is_set()
    assert close_failed.is_set() == shutdown_fails


@pytest.mark.parametrize("peer_relative_path", [".", "packages/foo"])
async def test_temporary_trust_cannot_reach_other_channels(
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    peer_relative_path: str,
) -> None:
    repo = tmp_path / "repo"
    peer_cwd = repo / peer_relative_path
    peer_cwd.mkdir(parents=True)
    (repo / ".vibe").mkdir()
    (repo / ".vibe" / "config.toml").write_text('theme = "light"\n')

    async with running_client(config_dir, monkeypatch) as client:
        existing_peer = await client.start("1", peer_cwd)
        trusted = await client.start("2", repo, trust=True)
        config = await client.request("2", "config/read", {"sessionId": trusted})
        assert config["config"]["theme"] == "light"

        status = await client.request(
            "1", "workspace/trust/status", {"cwd": str(peer_cwd)}
        )
        assert status["status"] == "untrusted"
        new_peer = await client.start("3", peer_cwd)
        for channel, session_id in (("1", existing_peer), ("3", new_peer)):
            await client.request(channel, "config/reload", {"sessionId": session_id})
            config = await client.request(
                channel, "config/read", {"sessionId": session_id}
            )
            assert config["config"]["theme"] == "dark"

        await client.request("2", "session/stop", {"sessionId": trusted})
        replacement = await client.start("4", repo)
        config = await client.request("4", "config/read", {"sessionId": replacement})
        assert config["config"]["theme"] == "dark"
    assert trusted_folders_manager.is_trusted(repo) is None


async def test_channels_share_persistent_decisions_without_losing_updates(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    roots = [tmp_path / "first", tmp_path / "second"]
    for root in roots:
        root.mkdir()
        (root / "AGENTS.md").write_text("Project instructions")
    async with running_client(config_dir, monkeypatch) as client:
        for channel in ("1", "2", "3"):
            await client.initialize(channel)

        for channel, root in zip(("1", "2"), roots, strict=True):
            result = await client.request(
                channel,
                "workspace/trust/decision",
                {"cwd": str(root), "decision": "trust_cwd"},
            )
            assert result["status"] == "trusted"

        for channel in ("1", "2", "3"):
            for root in roots:
                status = await client.request(
                    channel, "workspace/trust/status", {"cwd": str(root)}
                )
                assert status["status"] == "trusted"

        stored = tomllib.loads((config_dir / "trusted_folders.toml").read_text())
        assert set(stored["trusted"]) == {str(root.resolve()) for root in roots}

        trusted_folders_manager.add_untrusted(roots[0])
        status = await client.request(
            "2", "workspace/trust/status", {"cwd": str(roots[0])}
        )
        assert status["status"] == "untrusted"


async def test_channel_does_not_inherit_ambient_temporary_trust(
    config_dir: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    trusted_folders_manager.trust_for_session(tmp_path)
    async with running_client(config_dir, monkeypatch) as client:
        await client.initialize("1")
        status = await client.request(
            "1", "workspace/trust/status", {"cwd": str(tmp_path)}
        )
        assert status["status"] == "untrusted"
