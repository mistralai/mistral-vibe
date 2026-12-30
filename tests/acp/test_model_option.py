from __future__ import annotations

import asyncio
from pathlib import Path
import tomllib

from acp.schema import (
    ConfigOptionUpdate,
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
)
import pytest
import tomli_w

from tests.stubs.fake_client import FakeClient
from tests.stubs.process_services import FakeOrgConfigServer
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import InvalidRequestError
from vibe.acp.session import AcpSession


def _connected_agent() -> VibeAcpAgent:
    agent = VibeAcpAgent()
    client = FakeClient()
    agent.on_connect(client)
    client.on_connect(agent)
    return agent


def _add_model(
    config_dir: Path, alias: str, thinking_levels: list[str] | None = None
) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["models"].append({
        "name": "mistral-small-latest",
        "provider": "mistral",
        "alias": alias,
        **({"thinking_levels": thinking_levels} if thinking_levels else {}),
    })
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
async def test_the_model_option_picks_through_the_app_server(
    config_dir: Path, tmp_path: Path
) -> None:
    """*Prepare*: An ACP session over a real backend with two models.
    *Do*: Pick the other model, then a model the configuration does not offer.
    *Assert*: The app-server takes the first pick and refuses the second; the
    session stays on the model it picked.
    """
    _add_model(config_dir, "small")
    agent = _connected_agent()
    response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

    try:
        await agent.set_config_option(
            config_id="model", session_id=response.session_id, value="small"
        )
        with pytest.raises(InvalidRequestError):
            await agent.set_config_option(
                config_id="model", session_id=response.session_id, value="nope"
            )
        session = agent.sessions[response.session_id]
        active = session.app_server.resources.config.current.active_model.alias
    finally:
        await agent.close()

    assert active == "small"


def _select(
    options: list[SessionConfigOptionSelect | SessionConfigOptionBoolean],
    option_id: str,
) -> SessionConfigOptionSelect:
    return next(
        option
        for option in options
        if isinstance(option, SessionConfigOptionSelect) and option.id == option_id
    )


@pytest.mark.asyncio
async def test_each_model_option_lists_its_thinking_levels(
    config_dir: Path, tmp_path: Path
) -> None:
    _add_model(config_dir, "small", thinking_levels=["off", "high"])
    agent = _connected_agent()
    response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

    try:
        config = agent.sessions[response.session_id].app_server.resources.config
        expected = {
            model.alias: model.thinking_levels for model in config.current.models
        }
        model_option = _select(response.config_options or [], "model")
        picked = await agent.set_config_option(
            config_id="model", session_id=response.session_id, value="small"
        )
    finally:
        await agent.close()

    advertised = {
        option.value: (option.field_meta or {}).get("thinking_levels")
        for option in model_option.options
        if isinstance(option, SessionConfigSelectOption)
    }
    assert advertised == expected
    assert advertised["small"] == ["off", "high"]
    assert model_option.model_dump(by_alias=True)["options"][0]["_meta"]
    thinking = _select(picked.config_options, "thinking")
    assert [option.value for option in thinking.options] == ["off", "high"]


@pytest.mark.asyncio
async def test_the_thinking_option_uses_the_acp_thought_level_category(
    tmp_path: Path,
) -> None:
    agent = _connected_agent()
    try:
        response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    options = {option.id: option for option in response.config_options or []}
    assert options["thinking"].category == "thought_level"


@pytest.mark.asyncio
async def test_a_model_list_the_session_loads_unasked_reaches_the_client(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An ACP session over a real backend with two models, done
    warming up.
    *Do*: The session's config drops one, as an org config or a model catalog
    it loads while idle does.
    *Assert*: The client is sent the new model option, without asking.
    """
    _add_model(config_dir, "small")
    agent = _connected_agent()
    client = agent.client
    assert isinstance(client, FakeClient)
    warm_up = agent._warm_up
    warmed_up = asyncio.Event()

    async def warm_up_then_signal(session: AcpSession) -> None:
        try:
            await warm_up(session)
        finally:
            warmed_up.set()

    monkeypatch.setattr(agent, "_warm_up", warm_up_then_signal)
    response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

    def pushed() -> list[ConfigOptionUpdate]:
        return [
            notification.update
            for notification in client._session_updates
            if isinstance(notification.update, ConfigOptionUpdate)
        ]

    try:
        # The warm-up re-reads the config from the backend, which still lists
        # "small": landing after the change below, it would undo it.
        await asyncio.wait_for(warmed_up.wait(), timeout=10)
        config = agent.sessions[response.session_id].app_server.resources.config
        before = len(pushed())
        previous = config.current
        config._state.config = previous.model_copy(
            update={
                "models": [model for model in previous.models if model.alias != "small"]
            }
        )
        config.publish_change(previous)
        for _ in range(100):
            if len(pushed()) > before:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        updates = pushed()[before:]
    finally:
        await agent.close()

    assert len(updates) == 1
    model = _select(updates[0].config_options, "model")
    assert "small" not in {
        option.value
        for option in model.options
        if isinstance(option, SessionConfigSelectOption)
    }


@pytest.mark.asyncio
async def test_an_org_config_landing_on_an_idle_session_reaches_the_model_picker(
    config_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An ACP session with two models, under an org config that
    enforces nothing.
    *Do*: The admin allows only one; the process refreshes its copy while
    nobody types in the session.
    *Assert*: The client is sent the model option without the other model,
    before any message.
    """
    _add_model(config_dir, "small")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    server = FakeOrgConfigServer()
    server.serve("")
    agent = _connected_agent()
    client = agent.client
    assert isinstance(client, FakeClient)
    org_config = agent._harness_host.services.org_config
    monkeypatch.setattr(org_config, "_fetch_managed_config", server.fetch)
    response = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

    def model_options() -> list[set[str]]:
        return [
            {
                str(option.value)
                for option in _select(
                    notification.update.config_options, "model"
                ).options
                if isinstance(option, SessionConfigSelectOption)
            }
            for notification in client._session_updates
            if isinstance(notification.update, ConfigOptionUpdate)
        ]

    try:
        offered = {
            model.alias
            for model in agent.sessions[
                response.session_id
            ].app_server.resources.config.current.models
        }
        assert "small" in offered and len(offered) > 1
        (key,) = [key for key, _entry in org_config._cache.cached_items()]
        server.serve('allowed_models = ["mistral-small-latest"]\n')
        await org_config.refresh(key)
        for _ in range(200):
            if any(options == {"small"} for options in model_options()):
                break
            await asyncio.sleep(0.01)
    finally:
        await agent.close()

    assert {"small"} in model_options()


@pytest.mark.asyncio
async def test_model_and_thinking_picks_stay_in_their_session(
    config_dir: Path, tmp_path: Path
) -> None:
    _add_model(config_dir, "small", thinking_levels=["off", "high"])
    config_file = config_dir / "config.toml"
    saved_before = tomllib.loads(config_file.read_text(encoding="utf-8"))
    agent = _connected_agent()
    picked = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])

    try:
        await agent.set_config_option(
            config_id="model", session_id=picked.session_id, value="small"
        )
        response = await agent.set_config_option(
            config_id="thinking", session_id=picked.session_id, value="off"
        )
        other = await agent.new_session(cwd=str(tmp_path), mcp_servers=[])
    finally:
        await agent.close()

    assert _select(response.config_options, "model").current_value == "small"
    assert _select(response.config_options, "thinking").current_value == "off"
    assert tomllib.loads(config_file.read_text(encoding="utf-8")) == saved_before
    assert (
        _select(other.config_options or [], "model").current_value
        == (saved_before["active_model"])
    )
