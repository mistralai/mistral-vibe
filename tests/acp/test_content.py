from __future__ import annotations

import base64
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from acp.schema import (
    Annotations,
    AudioContentBlock,
    EmbeddedResourceContentBlock,
    ImageContentBlock,
    Implementation,
    ResourceContentBlock,
    TextContentBlock,
    TextResourceContents,
)
import pytest

from tests.stubs.fake_client import FakeClient
from vibe.acp.agent import VibeAcpAgent
from vibe.acp.commands.registry import AcpCommandRegistry
from vibe.acp.content import project_prompt
from vibe.acp.exceptions import InvalidRequestError
from vibe.acp.session import AcpSession
from vibe.acp.user_display_content import USER_DISPLAY_CONTENT_META_KEY
from vibe.app_server.events import AppServerEvent
from vibe.app_server.models import (
    AgentStatsSnapshot,
    PreparedPrompt,
    SkillSummary,
    TextContentBlock as AppServerTextContentBlock,
)
from vibe.app_server.session import AppServerSession
from vibe.user_content import UserDisplayContent

PNG_B64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16).decode("ascii")


def _img(annotations: Annotations | None = None) -> ImageContentBlock:
    return ImageContentBlock(
        type="image", data=PNG_B64, mime_type="image/png", annotations=annotations
    )


def _res(
    uri: str, text: str, annotations: Annotations | None = None
) -> EmbeddedResourceContentBlock:
    return EmbeddedResourceContentBlock(
        type="resource",
        resource=TextResourceContents(uri=uri, text=text),
        annotations=annotations,
    )


def _make_agent() -> tuple[
    VibeAcpAgent, AcpSession, list[tuple[str, dict[str, Any]]], AsyncMock
]:
    captured: list[tuple[str, dict[str, Any]]] = []

    async def act(text: str, **kwargs: Any) -> AsyncIterator[AppServerEvent]:
        captured.append((text, kwargs))
        return
        yield

    prepare = AsyncMock(
        side_effect=lambda text, **_: PreparedPrompt(
            display_text=text, prompt_text=text
        )
    )
    app_server = MagicMock(spec=AppServerSession)
    app_server.turn_active = False
    app_server.unsolicited_events_pending = False
    app_server.resources = MagicMock()
    app_server.resources.runtime.stats = AgentStatsSnapshot()
    app_server.resources.runtime.skills = [
        SkillSummary(name="review", description="Review", prompt="review")
    ]
    app_server.resources.feedback.should_show = AsyncMock(return_value=False)
    app_server.resources.workspace.prepare_prompt = prepare
    app_server.state.turns = []
    app_server.act = act

    session = AcpSession(
        session_id="session",
        app_server=cast(AppServerSession, app_server),
        cwd=Path.cwd(),
        commands=AcpCommandRegistry(),
    )
    agent = VibeAcpAgent()
    agent.client = FakeClient()
    agent.client_info = Implementation(name="t3-code-provider-test", version="1.0.0")
    agent.sessions[session.id] = session
    return agent, session, captured, prepare


@pytest.mark.parametrize(
    "annotations",
    [
        None,
        Annotations(),
        Annotations(audience=["assistant"]),
        Annotations(audience=["user", "assistant"]),
        Annotations.model_validate({"audience": ["future-role", "assistant"]}),
    ],
)
def test_project_prompt_includes_assistant_and_unscoped_blocks(
    annotations: Annotations | None,
) -> None:
    projected = project_prompt([
        TextContentBlock(type="text", text="included", annotations=annotations),
        _res("file:///a.py", "x = 1", annotations),
        ResourceContentBlock(
            type="resource_link",
            uri="file:///b.py",
            name="b.py",
            annotations=annotations,
        ),
        _img(annotations),
    ])
    assert projected.text == "included"
    assert [r.uri for r in projected.resources] == ["file:///a.py", "file:///b.py"]
    assert len(projected.images) == 1


@pytest.mark.parametrize(
    "excluded",
    [
        Annotations(audience=["user"]),
        Annotations(audience=[]),
        Annotations.model_validate({"audience": ["future-role"]}),
        Annotations.model_validate({"audience": ["future-role", "user"]}),
    ],
)
def test_project_prompt_excludes_non_assistant_blocks(excluded: Annotations) -> None:
    projected = project_prompt([
        TextContentBlock(type="text", text="keep"),
        TextContentBlock(type="text", text="secret", annotations=excluded),
        _res("file:///secret.txt", "secret", excluded),
        ResourceContentBlock(
            type="resource_link", uri="file:///l.txt", name="l", annotations=excluded
        ),
        _img(excluded),
        AudioContentBlock(
            type="audio", data=PNG_B64, mime_type="audio/wav", annotations=excluded
        ),
    ])
    assert projected.text == "keep"
    assert projected.resources == []
    assert projected.images == []
    assert projected.title_content == [AppServerTextContentBlock(text="keep")]


@pytest.mark.asyncio
async def test_agent_prompt_filters_audience_and_keeps_display_meta() -> None:
    agent, session, captured, _ = _make_agent()
    display_meta = {
        "version": "1.0.0",
        "host": "test-client",
        "content": [{"type": "text", "text": "USER_ONLY"}],
    }
    await agent.prompt(
        session.id,
        [
            TextContentBlock(
                type="text",
                text="USER_ONLY",
                annotations=Annotations(audience=["user"]),
            ),
            TextContentBlock(type="text", text="$review auth"),
            _img(Annotations(audience=["user"])),
        ],
        **{USER_DISPLAY_CONTENT_META_KEY: display_meta},
    )
    assert len(captured) == 1
    sent_text, sent_kwargs = captured[0]
    assert sent_text == "/review auth"
    assert sent_kwargs["images"] == []
    assert sent_kwargs["user_display_content"] == UserDisplayContent.model_validate(
        display_meta
    )


@pytest.mark.asyncio
async def test_agent_prompt_rejects_fully_filtered_prompt_but_allows_media_only() -> (
    None
):
    agent, session, captured, prepare = _make_agent()
    user_only = Annotations(audience=["user"])
    with pytest.raises(InvalidRequestError, match="no content for the assistant"):
        await agent.prompt(
            session.id,
            [TextContentBlock(type="text", text="USER_ONLY", annotations=user_only)],
        )
    assert captured == []
    prepare.assert_not_called()

    await agent.prompt(
        session.id,
        [
            TextContentBlock(type="text", text="USER_ONLY", annotations=user_only),
            _img(),
        ],
    )
    await agent.prompt(
        session.id,
        [
            TextContentBlock(type="text", text="USER_ONLY", annotations=user_only),
            _res("file:///code.py", "print(1)"),
        ],
    )
    assert len(captured) == 2
    assert len(captured[0][1]["images"]) == 1
    assert [r.uri for r in captured[1][1]["resources"]] == ["file:///code.py"]
