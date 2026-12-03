"""A plugin switch reaches a session whose background process outlives its turn.

The harness refuses to re-pin a session's plugins while it still has work, a
running background process included, even with no turn running. The reload
waits for the first turn boundary the session can take it at.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
from pathlib import Path

import httpx
import pytest
import respx

from tests.app_server.backend_contract._background_processes import (
    act,
    open_auto_approved_session,
    process_ids,
    process_starting_model,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.session import AppServerSession

_SKILL = "productivity:prepare-report"


def _install_report_plugin() -> None:
    """A user plugin, ``productivity``, with one skill, ``prepare-report``."""
    from vibe.core.paths import VIBE_HOME

    root = VIBE_HOME.path / "plugins" / "productivity"
    skill = root / "skills" / "prepare-report"
    skill.mkdir(parents=True)
    (root / "plugin.json").write_text(
        json.dumps({
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "productivity",
            "version": "1.0.0",
            "description": "Reusable productivity workflows.",
        }),
        encoding="utf-8",
    )
    (skill / "SKILL.md").write_text(
        "---\nname: prepare-report\n"
        "description: Prepare a concise report from source material.\n---\n\n"
        "Prepare a concise report.\n",
        encoding="utf-8",
    )


async def _pinned(session: AppServerSession) -> set[str]:
    catalog = await session.resources.plugins.read()
    assert catalog is not None
    return {plugin.name for plugin in catalog.plugins}


def _offered_to_the_model(route: respx.Route) -> bool:
    """Whether the system message of the last model request lists the skill."""
    messages = json.loads(route.calls.last.request.content)["messages"]
    return any(
        message["role"] == "system" and _SKILL in json.dumps(message["content"])
        for message in messages
    )


@pytest.mark.asyncio
@pytest.mark.both_paths
async def test_a_plugin_switched_off_while_a_background_process_runs_lands_once_it_ends(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    backend_contract_persistent_config: None,
    process_services: ProcessServices,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """*Prepare*: A session with the ``productivity`` plugin whose first turn left
      a background process running.
    *Do*: Switch the plugin off and reload the session, run a turn, stop the
      process, run another turn.
    *Assert*: The reload answers deferred instead of failing; the turn run while
      the process still runs keeps the plugin; the first turn after it stopped
      already runs without it; the log says why it waited, without the command.
    """
    # Prepare
    caplog.set_level(logging.INFO)
    _install_report_plugin()
    backend_contract_mistral_api.mock(
        side_effect=process_starting_model(
            backend_contract_mistral_response, {"First": "SECRET_TOKEN=abc sleep 30"}
        )
    )
    connection, session = await open_auto_approved_session(process_services, tmp_path)
    try:
        await act(session, "First", "user-1")
        process_id = process_ids(session)["SECRET_TOKEN=abc sleep 30"]
        pinned_at_start = await _pinned(session)

        # Do
        await connection.client.request(
            "plugins/local/setEnabled", {"name": "productivity", "enabled": False}
        )
        reloaded = await session.resources.plugins.reload()
        await act(session, "Second", "user-2")
        while_running = (
            await _pinned(session),
            _offered_to_the_model(backend_contract_mistral_api),
        )
        stopped = await connection.client.request(
            "session/backgroundProcess/stop",
            {"sessionId": session.session_id, "processId": process_id},
        )
        await act(session, "Third", "user-3")
        after_stop = (
            await _pinned(session),
            _offered_to_the_model(backend_contract_mistral_api),
        )
    finally:
        await session.close()
        await connection.host.close()

    # Assert
    assert "productivity" in pinned_at_start
    assert reloaded is not None
    assert reloaded.deferred is True
    assert "productivity" in while_running[0]
    assert while_running[1] is True
    assert stopped["status"] == "stopped"
    assert "productivity" not in after_stop[0]
    assert after_stop[1] is False
    parked = [
        record.getMessage()
        for record in caplog.records
        if "Parked the plugin reload" in record.getMessage()
    ]
    assert len(parked) == 1
    assert "plugin_rewrite_busy" in parked[0]
    assert "SECRET_TOKEN" not in caplog.text
