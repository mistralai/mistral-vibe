from __future__ import annotations

from pathlib import Path
import tomllib

from acp.schema import (
    SessionConfigOptionBoolean,
    SessionConfigOptionSelect,
    SessionConfigSelectOption,
)
import pytest
import tomli_w

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.exceptions import InvalidRequestError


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
