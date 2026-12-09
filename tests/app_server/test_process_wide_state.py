"""State one process shares between every connection it serves: a sign-in on
one connection reaches the others, and serving never writes the process
environment, which every connection and every command it starts would inherit.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from pathlib import Path
import sys

from dotenv import set_key
import pytest

from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._config_changes import ConfigChanges
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import Notification
from vibe.app_server.transport import memory_transport_pair
from vibe.core.config import load_dotenv_values, vibe_schema
from vibe.core.paths import GLOBAL_ENV_FILE
from vibe.utils.api_keys import resolve_api_key

_ENVIRONMENT_EVENTS = frozenset({"os.putenv", "os.unsetenv"})
# The writes seen while ``_environment_writes`` records; ``None`` otherwise.
_recorded: list[str] | None = None
_hook_installed = False


def _audit(event: str, args: tuple[object, ...]) -> None:
    if _recorded is not None and event in _ENVIRONMENT_EVENTS:
        _recorded.append(f"{event} {args[0]!r}")


@contextmanager
def _environment_writes() -> Iterator[list[str]]:
    """Every ``os.environ`` write (``os.putenv`` / ``os.unsetenv``) in the block."""
    global _recorded, _hook_installed
    if not _hook_installed:
        # Audit hooks cannot be removed: one per process, idle unless recording.
        sys.addaudithook(_audit)
        _hook_installed = True
    writes: list[str] = []
    _recorded = writes
    try:
        yield writes
    finally:
        _recorded = None


async def _connect(host: ChannelHost, channel_id: str) -> AppServerClient:
    client_side, server_side = memory_transport_pair()

    async def serve() -> None:
        await host.serve(server_side, channel_id=channel_id)

    client = AppServerClient(client_side, run_peer=serve)
    await client.request(
        "initialize",
        {
            "clientInfo": {
                "name": "process-wide-state-test",
                "version": "1",
                "entrypoint": "cli",
            }
        },
    )
    await client.notify("initialized", {})
    return client


async def _next_config_changed(incoming: AsyncIterator[object]) -> Notification:
    async def wait() -> Notification:
        async for message in incoming:
            if isinstance(message, Notification) and message.method == "config/changed":
                return message
        raise AssertionError("Connection closed before config/changed")

    return await asyncio.wait_for(wait(), timeout=5)


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_serving_never_writes_the_process_environment(tmp_path: Path) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            with _environment_writes() as writes:
                client = await _connect(host, "1")
                try:
                    stored = await client.request(
                        "setup/store-credential",
                        {"provider": "fake", "apiKey": "signed-in-key"},
                    )
                    started = await client.request(
                        "session/start", {"agentConfig": {"cwd": str(tmp_path)}}
                    )
                    await client.request(
                        "session/stop", {"sessionId": started["state"]["session"]["id"]}
                    )
                finally:
                    await client.close()
    finally:
        await services.close()

    assert stored["outcome"] in {"completed", "save_error"}
    assert writes == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_sign_in_on_one_connection_reaches_every_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TEST_FAKE_API_KEY")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            signing_in = await _connect(host, "1")
            other = await _connect(host, "2")
            incoming = other.incoming()
            try:
                await other.request("config/subscribe", {})

                await signing_in.request(
                    "setup/store-credential",
                    {"provider": "fake", "apiKey": "signed-in-key"},
                )

                await _next_config_changed(incoming)
                assert resolve_api_key("TEST_FAKE_API_KEY") == "signed-in-key"
            finally:
                await incoming.aclose()
                await other.close()
                await signing_in.close()
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_key_loaded_on_one_connection_reaches_every_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``setup/load-credential`` (a key another process stored) announces it."""
    monkeypatch.delenv("TEST_FAKE_API_KEY")
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            loading = await _connect(host, "1")
            other = await _connect(host, "2")
            incoming = other.incoming()
            try:
                await other.request("config/subscribe", {})

                loaded = await loading.request(
                    "setup/load-credential",
                    {"provider": "fake", "apiKey": "loaded-key"},
                )

                assert loaded["outcome"] == "completed"
                await _next_config_changed(incoming)
                assert resolve_api_key("TEST_FAKE_API_KEY") == "loaded-key"
            finally:
                await incoming.aclose()
                await other.close()
                await loading.close()
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("fake_model_config")
async def test_a_sign_out_on_one_connection_reaches_every_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An API-key-only sign-out: no OIDC session, the key only in .env.
    monkeypatch.setenv("VIBE_TEST_DISABLE_KEYRING", "1")
    # load_dotenv_values sets it and sign-out never writes the environment
    # back: registered so teardown removes it.
    monkeypatch.setenv("MISTRAL_API_KEY", "")
    monkeypatch.delenv("MISTRAL_API_KEY")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MISTRAL_API_KEY", "sk-stored")
    vibe_schema._ENV_VALUE_ORIGINS.clear()
    load_dotenv_values(env_path=GLOBAL_ENV_FILE.path)
    # The key each connection would re-read at each announcement: the clear
    # of the OIDC sign-in announces before the API key is removed.
    seen_at_announce: list[str | None] = []
    publish = ConfigChanges.publish

    def recording_publish(self: ConfigChanges) -> None:
        seen_at_announce.append(resolve_api_key("MISTRAL_API_KEY"))
        publish(self)

    monkeypatch.setattr(ConfigChanges, "publish", recording_publish)
    services = ProcessServices.create()
    try:
        async with ChannelHost(services, additional_builtin_plugin_roots=()) as host:
            signing_out = await _connect(host, "1")
            other = await _connect(host, "2")
            incoming = other.incoming()
            try:
                await other.request("config/subscribe", {})
                assert resolve_api_key("MISTRAL_API_KEY") == "sk-stored"

                logout = await signing_out.request("setup/logout", {})

                assert logout["clearedApiKey"] is True
                await _next_config_changed(incoming)
                assert seen_at_announce[-1] is None
            finally:
                await incoming.aclose()
                await other.close()
                await signing_out.close()
    finally:
        await services.close()
        vibe_schema._ENV_VALUE_ORIGINS.clear()
