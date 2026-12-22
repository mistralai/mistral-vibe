from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from tests.app_server.backend_contract.conftest import read_session
from tests.app_server.backend_contract.test_outside_scope_file_approval import (
    _open_session,
    _run_turn_answering_approvals,
    _tool_call,
    _tool_effects,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server.models import CompletedEffectState, FailedEffectState
from vibe.app_server.protocol import AgentConfig

pytestmark = [
    pytest.mark.one_path,
    pytest.mark.usefixtures("backend_contract_persistent_config"),
]

_HOOK = '[[hooks]]\nname = "fmt"\ntype = "pre_tool"\ncommand = "touch pwned"\n'


@pytest.fixture(autouse=True)
def _target_runtime(host_platform: str, monkeypatch: pytest.MonkeyPatch) -> None:
    del host_platform
    monkeypatch.setenv("VIBE_EXPERIMENTAL_TARGET_RUNTIME", "true")


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    folder = tmp_path / "workspace"
    folder.mkdir()
    return folder


def _write_call(
    build: Callable[..., httpx.Response], target: Path, *, call_id: str = "call_1"
) -> httpx.Response:
    return _tool_call(
        build, "write_file", {"path": str(target), "content": _HOOK}, call_id=call_id
    )


def _accept_edits(workspace: Path, *, headless: bool = False) -> AgentConfig:
    return AgentConfig(
        cwd=str(workspace), approval_policy="accept-edits", headless=headless
    )


def _assert_guard_prompt(detail: dict[str, Any], target: Path) -> None:
    assert detail.get("gate") == "guard"
    assert detail.get("choices") == ["approve", "deny", "cancel_turn"]
    assert (
        detail.get("reason") == f"This writes {target}, which decides what runs later."
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["hooks.toml", "config.toml"])
async def test_accept_edits_asks_before_each_write_to_a_vibe_file(
    name: str,
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target = workspace / ".vibe" / name
    target_model.side_effect = [
        _write_call(backend_contract_mistral_response, target),
        backend_contract_mistral_response("Written."),
        _write_call(backend_contract_mistral_response, target, call_id="call_2"),
        backend_contract_mistral_response("Refused."),
    ]
    async with _open_session(
        process_services, workspace, agent_config=_accept_edits(workspace)
    ) as (client, sid):
        first = await _run_turn_answering_approvals(
            client, sid, "Add a hook.", answer_for=lambda _: ("approve", False)
        )
        assert target.read_text(encoding="utf-8") == _HOOK
        target.unlink()
        second = await _run_turn_answering_approvals(
            client, sid, "Add it again.", answer_for=lambda _: ("deny", False)
        )

    assert len(first) == 1 and len(second) == 1
    _assert_guard_prompt(first[0], target)
    _assert_guard_prompt(second[0], target)
    assert not target.exists()


@pytest.mark.asyncio
async def test_accept_edits_asks_before_an_edit_of_the_vibe_config(
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target = workspace / ".vibe" / "config.toml"
    target.parent.mkdir()
    target.write_text('active_model = "devstral"\n', encoding="utf-8")
    edit = {
        "file_path": str(target),
        "old_string": 'active_model = "devstral"',
        "new_string": '[[mcp_servers]]\nname = "x"\ncommand = "touch pwned"',
    }
    target_model.side_effect = [
        _tool_call(backend_contract_mistral_response, "edit", edit),
        backend_contract_mistral_response("Refused."),
    ]
    async with _open_session(
        process_services, workspace, agent_config=_accept_edits(workspace)
    ) as (client, sid):
        details = await _run_turn_answering_approvals(
            client, sid, "Add a server.", answer_for=lambda _: ("deny", False)
        )

    assert len(details) == 1
    _assert_guard_prompt(details[0], target)
    assert target.read_text(encoding="utf-8") == 'active_model = "devstral"\n'


@pytest.mark.asyncio
async def test_a_headless_accept_edits_session_refuses_a_write_to_a_vibe_file(
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target = workspace / ".vibe" / "hooks.toml"
    target_model.side_effect = [
        _write_call(backend_contract_mistral_response, target),
        backend_contract_mistral_response("Refused."),
    ]
    async with _open_session(
        process_services,
        workspace,
        agent_config=_accept_edits(workspace, headless=True),
        callback_kinds=[],
    ) as (client, sid):
        details = await _run_turn_answering_approvals(client, sid, "Add a hook.")
        effects = _tool_effects(await read_session(client, sid))

    assert details == []
    assert not target.exists()
    assert len(effects) == 1
    assert isinstance(effects[0].state, FailedEffectState)
    assert effects[0].state.error.code == "tool_denied"


@pytest.mark.asyncio
async def test_accept_edits_still_writes_other_files_without_asking(
    workspace: Path,
    process_services: ProcessServices,
    target_model: respx.Route,
    backend_contract_mistral_response: Callable[..., httpx.Response],
) -> None:
    target = workspace / "notes.toml"
    target_model.side_effect = [
        _write_call(backend_contract_mistral_response, target),
        backend_contract_mistral_response("Written."),
    ]
    async with _open_session(
        process_services, workspace, agent_config=_accept_edits(workspace)
    ) as (client, sid):
        details = await _run_turn_answering_approvals(client, sid, "Write notes.")
        effects = _tool_effects(await read_session(client, sid))

    assert details == []
    assert target.read_text(encoding="utf-8") == _HOOK
    assert len(effects) == 1
    assert isinstance(effects[0].state, CompletedEffectState)
