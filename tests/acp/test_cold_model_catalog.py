from __future__ import annotations

import asyncio
from pathlib import Path
import tomllib
from typing import Any

from acp.schema import (
    ConfigOptionUpdate,
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
    TextContentBlock,
)
import httpx
import pytest
import respx
import tomli_w

from tests.constants import CHAT_COMPLETIONS_PATH, MISTRAL_BASE_URL
from tests.stubs.fake_client import FakeClient
from tests.stubs.mistral_responses import mistral_sse_payload
from tests.stubs.process_services import FakeModelCatalogServer, runnable_catalog
from vibe.acp.agent import VibeAcpAgent
from vibe.core.model_catalog import wait as model_catalog_wait
from vibe.core.paths import MODEL_CATALOG_CACHE_FILE

LOCAL_MODELS = {"devstral-latest", "mistral-large-4-0"}
CATALOG_MODELS = {"catalog-a", "catalog-b"}


@pytest.fixture(autouse=True)
def model_catalog_enabled(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["enable_model_catalog"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _fresh_install(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["active_model"] = ""
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


def _catalog_wait_cap(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    monkeypatch.setattr(model_catalog_wait, "MODEL_CATALOG_WAIT_CAP_SECONDS", seconds)


def _connected_agent(
    server: FakeModelCatalogServer, monkeypatch: pytest.MonkeyPatch
) -> tuple[VibeAcpAgent, FakeClient]:
    agent = VibeAcpAgent()
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    monkeypatch.setattr(
        agent._harness_host.services.model_catalog, "_fetch_catalog", server.fetch
    )
    return agent, client


def _models(
    options: list[SessionConfigOptionSelect | SessionConfigOptionBoolean] | None,
) -> set[str]:
    model = next(
        option
        for option in options or []
        if isinstance(option, SessionConfigOptionSelect) and option.id == "model"
    )
    return {
        str(option.value)
        for option in model.options
        if isinstance(option, SessionConfigSelectOption)
    }


def _pushed_models(client: FakeClient) -> list[set[str]]:
    return [
        _models(notification.update.config_options)
        for notification in client._session_updates
        if isinstance(notification.update, ConfigOptionUpdate)
    ]


async def _release_once_session_opens(
    agent: VibeAcpAgent, release: asyncio.Event
) -> None:
    while not agent.sessions:
        await asyncio.sleep(0.01)
    release.set()


@pytest.mark.asyncio
async def test_a_cold_first_session_lists_the_catalog_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalog_wait_cap(monkeypatch, 3600)
    release = asyncio.Event()
    server = FakeModelCatalogServer(release=release)
    server.serve(runnable_catalog(*CATALOG_MODELS))
    agent, _client = _connected_agent(server, monkeypatch)
    releaser = asyncio.create_task(_release_once_session_opens(agent, release))

    try:
        async with asyncio.timeout(30):
            response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        releaser.cancel()
        await agent.close()

    assert CATALOG_MODELS <= _models(response.config_options)


@pytest.mark.asyncio
async def test_a_catalog_with_no_listed_model_lists_the_local_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalog_wait_cap(monkeypatch, 3600)
    release = asyncio.Event()
    server = FakeModelCatalogServer(release=release)
    server.serve(runnable_catalog())
    agent, _client = _connected_agent(server, monkeypatch)
    releaser = asyncio.create_task(_release_once_session_opens(agent, release))

    try:
        async with asyncio.timeout(30):
            response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        releaser.cancel()
        await agent.close()

    assert server.fetches == 1
    assert _models(response.config_options) == LOCAL_MODELS


@pytest.mark.asyncio
async def test_a_catalog_that_never_lands_answers_after_the_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalog_wait_cap(monkeypatch, 0.2)
    release = asyncio.Event()
    server = FakeModelCatalogServer(release=release)
    server.serve(runnable_catalog(*CATALOG_MODELS))
    agent, client = _connected_agent(server, monkeypatch)

    try:
        async with asyncio.timeout(30):
            response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
            release.set()
            while not any(
                CATALOG_MODELS <= models for models in _pushed_models(client)
            ):
                await asyncio.sleep(0.01)
    finally:
        await agent.close()

    assert _models(response.config_options) == LOCAL_MODELS


@pytest.mark.asyncio
async def test_a_process_holding_the_catalog_answers_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = FakeModelCatalogServer()
    server.serve(runnable_catalog(*CATALOG_MODELS))
    cold, _client = _connected_agent(server, monkeypatch)
    try:
        await cold.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await cold.close()
    _catalog_wait_cap(monkeypatch, 3600)
    hanging = FakeModelCatalogServer(release=asyncio.Event())
    warm, _client = _connected_agent(hanging, monkeypatch)

    try:
        async with asyncio.timeout(30):
            response = await warm.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await warm.close()

    assert hanging.fetches == 0
    assert CATALOG_MODELS <= _models(response.config_options)


@pytest.mark.asyncio
async def test_a_session_opened_once_the_catalog_landed_lists_it_without_a_new_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalog_wait_cap(monkeypatch, 3600)
    server = FakeModelCatalogServer()
    server.serve(runnable_catalog(*CATALOG_MODELS))
    agent, _client = _connected_agent(server, monkeypatch)

    try:
        async with asyncio.timeout(30):
            await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
            second = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert server.fetches == 1
    assert CATALOG_MODELS <= _models(second.config_options)


@pytest.mark.asyncio
async def test_a_fresh_install_sends_no_picker_update_before_the_response(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fresh_install(config_dir)
    _catalog_wait_cap(monkeypatch, 3600)
    release = asyncio.Event()
    server = FakeModelCatalogServer(release=release)
    server.serve(runnable_catalog(*CATALOG_MODELS))
    agent, client = _connected_agent(server, monkeypatch)
    releaser = asyncio.create_task(_release_once_session_opens(agent, release))

    try:
        async with asyncio.timeout(30):
            response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
            updates_before_response = [
                notification.update.session_update
                for notification in client._session_updates
                if notification.update.session_update
                in {"config_option_update", "available_commands_update"}
            ]
    finally:
        releaser.cancel()
        await agent.close()

    assert updates_before_response == []
    assert CATALOG_MODELS <= _models(response.config_options)


@pytest.mark.asyncio
async def test_sessions_opened_together_on_a_cold_process_all_list_the_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalog_wait_cap(monkeypatch, 3600)
    release = asyncio.Event()
    server = FakeModelCatalogServer(release=release)
    server.serve(runnable_catalog(*CATALOG_MODELS))
    agent, _client = _connected_agent(server, monkeypatch)

    async def release_once_both_open() -> None:
        while len(agent.sessions) < 2:
            await asyncio.sleep(0.01)
        release.set()

    releaser = asyncio.create_task(release_once_both_open())
    try:
        async with asyncio.timeout(30):
            responses = await asyncio.gather(
                agent.new_session(cwd=str(tmp_path), mcp_servers=[]),
                agent.new_session(cwd=str(tmp_path), mcp_servers=[]),
            )
    finally:
        releaser.cancel()
        await agent.close()

    for response in responses:
        assert CATALOG_MODELS <= _models(response.config_options)


@pytest.mark.asyncio
async def test_a_resume_and_a_load_racing_on_a_cold_process_share_one_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, respx_mock: respx.MockRouter
) -> None:
    respx_mock.post(f"{MISTRAL_BASE_URL}{CHAT_COMPLETIONS_PATH}").mock(
        return_value=httpx.Response(
            200,
            content=mistral_sse_payload("Hi.", None, finish_reason="stop"),
            headers={"Content-Type": "text/event-stream"},
        )
    )
    saved = FakeModelCatalogServer()
    saved.serve(runnable_catalog(*CATALOG_MODELS))
    first, _client = _connected_agent(saved, monkeypatch)
    try:
        session_id = (
            await first.new_session(cwd=str(tmp_path), mcp_servers=[])
        ).session_id
        await first.prompt(
            prompt=[TextContentBlock(type="text", text="hello")], session_id=session_id
        )
    finally:
        await first.close()
    MODEL_CATALOG_CACHE_FILE.path.unlink(missing_ok=True)
    _catalog_wait_cap(monkeypatch, 3600)
    release = asyncio.Event()
    server = FakeModelCatalogServer(release=release)
    server.serve(runnable_catalog(*CATALOG_MODELS))
    agent, _client = _connected_agent(server, monkeypatch)
    opens = 0
    open_session = agent._open_acp_session

    async def counted_open(*args: Any, **kwargs: Any) -> Any:
        nonlocal opens
        opens += 1
        return await open_session(*args, **kwargs)

    monkeypatch.setattr(agent, "_open_acp_session", counted_open)
    releaser = asyncio.create_task(_release_once_session_opens(agent, release))

    try:
        async with asyncio.timeout(30):
            resumed, loaded = await asyncio.gather(
                agent.resume_session(
                    session_id=session_id, cwd=str(tmp_path), mcp_servers=[]
                ),
                agent.load_session(
                    cwd=str(tmp_path), session_id=session_id, mcp_servers=[]
                ),
            )
    finally:
        releaser.cancel()
        await agent.close()

    assert loaded is not None
    assert opens == 1
    assert CATALOG_MODELS <= _models(resumed.config_options)
    assert CATALOG_MODELS <= _models(loaded.config_options)
