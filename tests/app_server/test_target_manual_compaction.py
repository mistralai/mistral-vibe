"""A manual compaction of a real target-runtime Session, as the app server shows it."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

from mistralai.vibe.harness.app_server.session import (
    AgentConfig,
    SessionClient,
    SessionStartParams,
    models as target_models,
)
from mistralai.vibe.harness.app_server.session.local import LocalSessionTransport
from mistralai.vibe.harness.app_server.session.local_manager import LocalSessionManager
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import (
    CallableCompletionProvider,
    CompletionUsage,
    ModelAssistantContentDelta,
    ModelCompletionFinished,
)
from mistralai.vibe.harness.runtime.completion.models import (
    CompletionRequest,
    CompletionStreamItem,
)
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session.procedures import (
    SessionReadResponse,
)
from tests.app_server.target_session_bridge import TARGET_MODEL, target_model_facts
from tests.constants import MISTRAL_BASE_URL
from vibe.app_server._session_api_projection import ApiHistoryProjection
from vibe.app_server.models import PublicCheckpointEntry


async def _answer(_request: CompletionRequest) -> AsyncIterator[CompletionStreamItem]:
    yield ModelAssistantContentDelta(
        content=[core_protocol.TextContentBlock(text="The summary.")]
    )
    yield ModelCompletionFinished(finish_reason="stop", usage=CompletionUsage())


@pytest.mark.asyncio
async def test_a_manual_compaction_of_a_target_session_is_marked_manual(
    tmp_path: Path,
) -> None:
    """*Prepare*: A target-runtime Session with one finished Turn.
    *Do*: Compact it, as ``/compact`` does, then project its history as the
        app server does.
    *Assert*: The compaction's checkpoint is marked manual, so the CLI draws
        only its own ``/compact`` row for it.
    """
    # Prepare
    manager = LocalSessionManager(
        completion_provider_factory=lambda _: CallableCompletionProvider(_answer)
    )
    client = SessionClient(LocalSessionTransport.attach(manager))
    config = AgentConfig(
        completion={
            "type": "mistral",
            "model": TARGET_MODEL,
            "base_url": MISTRAL_BASE_URL,
        }
    )
    try:
        with target_model_facts():
            await client.start_session(SessionStartParams(agent_config=config))
            async for _ in client.run_turn([target_models.TextContentBlock(text="Hi")]):
                pass

            # Do
            await client.compact_session()
            target_read = await client.read_session(
                history=target_models.PageRequest(limit=100)
            )
    finally:
        await client.close()
        await manager.close()
    read = SessionReadResponse.model_validate(
        target_read.model_dump(mode="json", by_alias=True)
    )
    projection = ApiHistoryProjection(client.session_id, [tmp_path])
    projection.reset(read.state.history.items if read.state.history else [])

    # Assert
    [compaction] = [
        entry
        for entry in projection.history
        if isinstance(entry, PublicCheckpointEntry) and entry.kind == "compaction"
    ]
    assert isinstance(compaction.details, dict)
    assert compaction.details["trigger"] == "manual"
