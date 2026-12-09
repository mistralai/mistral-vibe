"""``SessionApiPath.close`` leaves the approval gate stopped when a step of it fails."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest

from tests.app_server.approvals.test_gate import (
    FakePolicy,
    FakePrompts,
    Harness,
    approval,
)
from vibe.app_server._session_api_path import SessionApiPath
from vibe.app_server.approvals import ApprovalGate, UserAnswer


def _path_with(gate: ApprovalGate) -> SessionApiPath:
    path = SessionApiPath(
        cast(
            Any,
            SimpleNamespace(
                session_id="root-session", _mcp_apps=None, _plugin_owners=None
            ),
        ),
        cast(Any, SimpleNamespace(approvals=None)),
    )
    path._gate = gate
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
async def test_a_close_that_fails_midway_still_stops_the_approval_gate(
    failure: type[BaseException], monkeypatch: pytest.MonkeyPatch
) -> None:
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=asyncio.Event()),
        policy=FakePolicy(),
    )
    gate = harness.gate()
    gate.opened(approval(number=1))
    await asyncio.sleep(0)
    deciding = list(gate._tasks.values())
    assert len(deciding) == 1

    path = _path_with(gate)
    path._closing_streams.add(cast(Any, object()))

    async def fail(_streams: object) -> None:
        raise failure

    monkeypatch.setattr(path, "_close_streams_instance", fail)

    with pytest.raises(failure):
        await path.close()
    await asyncio.sleep(0)

    assert deciding[0].cancelled()
    assert path._gate is None
    assert harness.transport.answers == []
    assert harness.policy is not None and "root-session" in harness.policy.closed


@pytest.mark.asyncio
async def test_a_close_cancelled_while_the_gate_closes_still_stops_it() -> None:
    harness = Harness(
        prompts=FakePrompts(replies=[UserAnswer("approve")], hold=asyncio.Event()),
        policy=FakePolicy(),
    )
    gate = harness.gate()
    gate.opened(approval(number=1))
    await asyncio.sleep(0)
    path = _path_with(gate)

    closing = asyncio.create_task(path.close())
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    assert path._gate is None
    assert harness.policy is not None and "root-session" in harness.policy.closed
