"""Calls the user approved "for this session", remembered by the app server.

With Smart Approve in the runtime, the app server keeps each answer that
remembers a call and tells the runtime through the permission resolver; the
runtime keeps nothing. A remembered repeat opens no prompt, on both paths, and
once the answer is revoked the repeat is asked about again.
"""

from __future__ import annotations

from collections.abc import Callable
import json
from pathlib import Path
import tomllib

import httpx
import pytest
import respx
import tomli_w

from tests.app_server.backend_contract.conftest import connect_backend_contract_host
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.events import CallbackRequested
from vibe.app_server.models import (
    AnsweredCallbackState,
    ApprovalCallbackDetail,
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    ApprovalGate,
    PublicCallbackEntry,
)
from vibe.app_server.protocol import (
    ClientCapabilities,
    RememberedApprovalLifetime,
    RememberedApprovalsRevokeParams,
    SessionOptions,
)

_SAFE = '{"safe": true, "risk_level": "low", "user_authorization": "high", "reason": "pushes the branch"}'
_RISKY = '{"safe": false, "risk_level": "high", "user_authorization": "high", "reason": "Rewrites files"}'

pytestmark = pytest.mark.both_paths


@pytest.fixture
def smart_approve_in_the_runtime(config_dir: Path) -> None:
    config_file = config_dir / "config.toml"
    config = tomllib.loads(config_file.read_text(encoding="utf-8"))
    config["smart_approve_available"] = True
    config_file.write_text(tomli_w.dumps(config), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_in_the_runtime")
@pytest.mark.parametrize(
    ("command", "verdict", "gate"),
    [
        ("git push --force-with-lease origin feat:feat", _SAFE, ApprovalGate.GUARD),
        ("printf remembered > out.txt", _RISKY, ApprovalGate.CLASSIFY),
    ],
    ids=["guard", "classify"],
)
async def test_a_remembered_call_runs_unasked_until_its_answer_is_revoked(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
    command: str,
    verdict: str,
    gate: ApprovalGate,
) -> None:
    """*Prepare*: A Session in Smart Approve mode; a call the guard holds, or
        the classifier asks about.
    *Do*: Answer its prompt "for this session" and repeat it; revoke the
        session's answers and repeat it again.
    *Assert*: The first repeat opens no prompt and runs; after the revoke the
        repeat is asked about again.
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(backend_contract_mistral_response, command, call_id="b1"),
            backend_contract_mistral_response(verdict),
            _bash_call(backend_contract_mistral_response, command, call_id="b2"),
            backend_contract_mistral_response("done"),
            _bash_call(backend_contract_mistral_response, command, call_id="b3"),
            backend_contract_mistral_response(verdict),
            backend_contract_mistral_response("done again"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], agent="smart-approve"
        ),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()

        # Do
        remembered = await _prompts(
            session, "run it twice", ApprovalDecisionType.APPROVE_FOR_SESSION
        )
        await connection.client.request(
            "session/rememberedApprovals/revoke",
            RememberedApprovalsRevokeParams(
                session_id=session.session_id,
                lifetime=RememberedApprovalLifetime.SESSION,
            ),
        )
        revoked = await _prompts(session, "run it again", ApprovalDecisionType.APPROVE)

        # Assert
        assert remembered == [gate]
        assert revoked == [gate]
    finally:
        await connection.host.close()


@pytest.mark.asyncio
@pytest.mark.usefixtures("smart_approve_in_the_runtime")
async def test_a_session_answer_replays_as_the_session_answer(
    backend_contract_mistral_api: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
    tmp_path: Path,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Session in Smart Approve mode whose classifier asks about a
        call.
    *Do*: Answer the prompt "for this session".
    *Assert*: The answered prompt in the Session's history, as the Runtime
        stored it, reads "for this session", not "allow once".
    """
    # Prepare
    backend_contract_mistral_api.mock(
        side_effect=[
            _bash_call(
                backend_contract_mistral_response,
                "printf remembered > out.txt",
                call_id="b1",
            ),
            backend_contract_mistral_response(_RISKY),
            backend_contract_mistral_response("done"),
        ]
    )
    connection = await connect_backend_contract_host(
        session_options=SessionOptions(
            cwd=str(tmp_path), enabled_tools=["bash"], agent="smart-approve"
        ),
        capabilities=ClientCapabilities(callback_kinds=["approval"]),
        process_services=process_services,
    )
    try:
        session = await connection.host.open_session()

        # Do
        await _prompts(session, "run it", ApprovalDecisionType.APPROVE_FOR_SESSION)

        # Assert
        assert [
            entry.state.output.decision.type
            for entry in session.history
            if isinstance(entry, PublicCallbackEntry)
            and isinstance(entry.state, AnsweredCallbackState)
            and isinstance(entry.state.output, ApprovalCallbackOutput)
        ] == [ApprovalDecisionType.APPROVE_FOR_SESSION]
    finally:
        await connection.host.close()


async def _prompts(
    session: object, message: str, answer: ApprovalDecisionType
) -> list[ApprovalGate | None]:
    gates: list[ApprovalGate | None] = []
    async for event in session.act(message):  # type: ignore[attr-defined]
        if not isinstance(event, CallbackRequested):
            continue
        detail = event.callback.detail
        assert isinstance(detail, ApprovalCallbackDetail)
        gates.append(detail.gate)
        await session.respond_to_callback(  # type: ignore[attr-defined]
            event.callback.callback_id,
            ApprovalCallbackOutput(decision=ApprovalDecision(type=answer)),
        )
    return gates


def _bash_call(
    response: Callable[..., httpx.Response], command: str, *, call_id: str
) -> httpx.Response:
    return response(
        "",
        tool_calls=[
            {
                "id": call_id,
                "index": 0,
                "function": {
                    "name": "bash",
                    "arguments": json.dumps({"command": command, "timeout_seconds": 5}),
                },
            }
        ],
    )
