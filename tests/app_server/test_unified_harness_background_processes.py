from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import sys
from typing import Any, Literal, cast

import pytest

from tests.app_server._context_builder_stub import as_runtime_context_builder
from vibe.app_server._listed_rows import ListedRows
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._session_hosts import NO_SESSION_HOSTS
from vibe.app_server._session_lease_poll import SharedSessionLeases

pytest.importorskip("mistralai_vibe_local_harness.session_protocol")
vibe_runtime = pytest.importorskip("mistralai_vibe_local_harness.vibe")
pytest.importorskip("mistralai_vibe_local_harness.vibe._processes._output")

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultPart,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustLLMCallAction,
    RustTextContentBlock,
    RustTokenUsage,
)
from mistralai_vibe_local_harness.vibe._processes._output import ProcessOutputStore
from mistralai_vibe_local_harness.vibe._storage import UnifiedSessionStore
from vibe.app_server._admin_config import OrgConfigSource
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server._session_backend_port import (
    SessionBackend,
    SessionBackendError,
    SessionBackendHost,
)
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedSessionContext,
    UnifiedSessionSettings,
    adapt_harness_host,
)
from vibe.app_server.events import CallbackRequested, TurnCompleted
from vibe.app_server.models import (
    ApprovalCallbackOutput,
    ApprovalDecision,
    ApprovalDecisionType,
    PublicNoticeEntry,
    PublicSessionState,
    TextContentBlock,
)
from vibe.app_server.protocol import (
    CallbackResult,
    CallbackResultParams,
    PageRequest,
    ProtocolErrorCode,
    SessionOptions,
    SessionReadParams,
    SessionResumeParams,
    SessionStartParams,
    TurnStartParams,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.utils import get_windows_bash_path

type _ShellProfile = Literal["unix", "git_bash", "powershell"]

_HOST_SHELL_PROFILES: tuple[_ShellProfile, ...] = (
    ("git_bash", "powershell") if sys.platform == "win32" else ("unix",)
)


@pytest.fixture(params=_HOST_SHELL_PROFILES)
def shell_profile(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> _ShellProfile:
    profile: _ShellProfile = request.param
    if profile == "git_bash" and get_windows_bash_path() is None:
        pytest.skip("Git Bash is not installed")
    monkeypatch.setattr(
        "vibe.app_server._runtime.host_command_environment_mode", lambda: profile
    )
    return profile


def _interactive_process_command(profile: _ShellProfile) -> str:
    if profile == "powershell":
        return (
            "Write-Host -NoNewline ready; "
            "$value = [Console]::ReadLine(); "
            "Write-Host -NoNewline ('got:' + $value); "
            "Start-Sleep -Seconds 30"
        )
    return "printf ready; IFS= read -r value; printf got:$value; sleep 30"


def _interactive_process_writes(profile: _ShellProfile, process_id: str) -> str:
    # PowerShell's [Console]::ReadLine() completes on the carriage return of
    # the enter control, not on a bare newline in the written text; a single
    # write carries either text or control, so the enter is a second write,
    # as the harness's own native Windows test does.
    pid = json.dumps(process_id)
    if profile == "powershell":
        return (
            f'(await tools.process.write({{processId: {pid}, text: "hello"}}), '
            f'await tools.process.write({{processId: {pid}, control: ["enter"]}}))'
        )
    return f'tools.process.write({{processId: {pid}, text: "hello\\n"}})'


def _sleep_command(profile: _ShellProfile) -> str:
    if profile == "powershell":
        return "Start-Sleep -Seconds 30"
    return "sleep 30"


class _ScriptedCompletion:
    def __init__(self) -> None:
        self.next_program: str | None = None
        self.program_call_id: str | None = None
        self.final_inputs: list[list[dict[str, Any]]] = []

    async def __call__(
        self,
        action: RustLLMCallAction,
        messages: list[Any],
        _tools: object,
        _config: object,
        *,
        retry_sink: object | None = None,
        delta_sink: object | None = None,
    ) -> RustCompletionSucceededEvent:
        program = self.next_program
        self.next_program = None
        parts: list[RustCompletionResultPart]
        if program is not None:
            self.program_call_id = f"program-{action.action_id}"
            parts = [
                RustCompletionResultToolCallPart(
                    id=self.program_call_id,
                    name="run_typescript",
                    arguments_json=json.dumps({"code": program}),
                )
            ]
            finish_reason = "tool_call"
        else:
            self.final_inputs.append([
                message.model_dump(mode="json", by_alias=True) for message in messages
            ])
            parts = [RustTextContentBlock(text="done")]
            finish_reason = "stop"
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=parts,
                finish_reason=finish_reason,
                usage=RustTokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
            ),
        )


@pytest.mark.parametrize("profile", ["unix", "git_bash", "powershell"])
@pytest.mark.asyncio
async def test_vibe_enables_background_processes_for_every_host_shell_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    profile: Literal["unix", "git_bash", "powershell"],
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Vibe Unified Harness derivation for one supported host-shell profile.
    *Do*: Resolve the Core and local Runtime configuration.
    *Assert*: Background tools are enabled and use the same explicit shell authority.
    """
    # Prepare
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    monkeypatch.setattr(
        "vibe.app_server._runtime.host_command_environment_mode", lambda: profile
    )
    process = HarnessProcess(HarnessFilesManager(sources=()), services=process_services)

    # Do
    context = await process.build_unified_session_context(
        SessionOptions(cwd=str(tmp_path), auto_approve=False)
    )
    derivation = context.derive(UnifiedSessionSettings())

    # Assert
    assert derivation.core_config.settings.tools.background_processes.mode == "enabled"
    assert derivation.core_config.settings.tools.command_environment.mode == profile
    assert derivation.adapter_config.command_environment == profile
    assert derivation.adapter_config.process_authority == "host_shell"
    assert all(
        derivation.adapter_config.tool_modes[name] == "ask"
        for name in (
            "process.start",
            "process.output",
            "process.write",
            "process.list",
            "process.stop",
        )
    )


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_vibe_background_process_survives_adapter_replacement_and_is_session_scoped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell_profile: _ShellProfile,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A process-enabled Vibe Harness and scripted turns for two Sessions.
    *Do*: Start a process, replace its adapter, isolate another Session, then use all tools.
    *Assert*: The process survives replacement, remains isolated, and ends with one notification.
    """
    # Prepare
    scripted = _ScriptedCompletion()
    monkeypatch.setattr(
        "mistralai_vibe_local_harness.vibe._local_actions.execute_completion", scripted
    )
    host, storage_root = await _process_host(
        tmp_path, auto_approve=True, process_services=process_services
    )
    first = await host.start(_start_params(tmp_path, auto_approve=True))
    first_backend = first.backend

    # Do
    await _run_turn(
        first_backend,
        scripted,
        "start",
        f"""
async function main() {{
  return tools.process.start({{
    command: {json.dumps(_interactive_process_command(shell_profile))}
  }});
}}
""",
    )
    first_store = UnifiedSessionStore(storage_root, first_backend.session_id)
    process_id = first_store.load().runtime_state.processes[0].process_id
    await first_backend.shutdown()
    replacement = (await host.resume(_resume_params(first_backend.session_id))).backend

    second = await host.start(_start_params(tmp_path, auto_approve=True))
    await _run_turn(
        second.backend,
        scripted,
        "list another session",
        "async function main() { return tools.process.list({}); }",
    )
    scripted.program_call_id = None
    final_state = await _run_turn(
        replacement,
        scripted,
        "manage the process",
        f"""
async function main() {{
  const processId = {json.dumps(process_id)};
  const before = await tools.process.list({{}});
  let cursor = 0;
  async function readUntil(marker) {{
    const deadline = Date.now() + 5000;
    let seen = "";
    let status;
    do {{
      const waitMs = Math.max(0, deadline - Date.now());
      const page = await tools.process.output({{processId, cursor, waitMs}});
      cursor = page.nextCursor;
      status = page.status;
      seen += page.output;
      if (seen.includes(marker)) return seen;
    }} while (status === "running" && Date.now() < deadline);
    throw new Error(`Expected process output ${{marker}}, got ${{JSON.stringify(seen)}} (${{status}})`);
  }}
  let output, written, after, stopped;
  let exchangeSucceeded = false;
  try {{
    // A late-starting PowerShell may lose early input; terminal echo isn't the reply.
    output = await readUntil("ready");
    written = await {_interactive_process_writes(shell_profile, process_id)};
    after = await readUntil("got:hello");
    exchangeSucceeded = true;
  }} finally {{
    try {{
      stopped = await tools.process.stop({{processId}});
    }} catch (error) {{
      // Don't replace the read or write failure with a cleanup error.
      if (exchangeSucceeded) throw error;
    }}
  }}
  return {{before, output, written, after, stopped}};
}}
""",
        # Two 5s reads and up to 4s for termination and drain leave little room at 15s.
        timeout_seconds=20,
    )
    assert scripted.program_call_id is not None, (
        "Process management program was not called"
    )
    for result in scripted.final_inputs[-1]:
        if (
            result.get("role") == "tool"
            and result.get("name") == "run_typescript"
            and result.get("tool_call_id") == scripted.program_call_id
        ):
            break
    else:
        pytest.fail(
            f"Missing run_typescript result for call {scripted.program_call_id}"
        )
    assert result["outcome"] == "success", result["content"]
    assert {"before", "output", "written", "after", "stopped"} <= json.loads(
        result["content"][0]["text"]
    ).keys()

    output_page = await cast(Any, replacement).dispatch_extension(
        "session/backgroundProcess/output",
        {
            "sessionId": replacement.session_id,
            "processId": process_id,
            "fromEnd": True,
            "cursor": 0,
            "waitMs": 0,
            "maxBytes": 64_000,
        },
    )
    with pytest.raises(SessionBackendError) as invalid_cursor:
        await cast(Any, replacement).dispatch_extension(
            "session/backgroundProcess/output",
            {
                "sessionId": replacement.session_id,
                "processId": process_id,
                "fromEnd": False,
                "cursor": output_page.response.bytes_available + 1,
                "waitMs": 0,
                "maxBytes": 64_000,
            },
        )

    # Assert
    assert r"{\"processes\":[]}" in _model_input_text(scripted.final_inputs[1])
    stored = (
        UnifiedSessionStore(storage_root, replacement.session_id).load().runtime_state
    )
    assert stored.processes[0].process_id == process_id
    assert stored.processes[0].status == "stopped"
    assert [item.process_id for item in stored.submitted_process_notifications] == [
        process_id
    ]
    assert output_page.response.availability == "available"
    assert output_page.response.is_final
    assert b"got:hello" in base64.b64decode(output_page.response.output_base64)
    assert invalid_cursor.value.code is ProtocolErrorCode.INVALID_PARAMS
    assert (
        UnifiedSessionStore(storage_root, second.backend.session_id)
        .load()
        .runtime_state.processes
        == []
    )
    assert not any(
        isinstance(entry, PublicNoticeEntry) for entry in final_state.history or []
    )
    transcript = ProcessOutputStore.recover(first_store.session_root, process_id).read(
        from_end=True, cursor=0, max_bytes=64_000
    )
    assert "got:hello" in transcript.output.decode()
    await second.backend.shutdown()
    await replacement.shutdown()
    await host.shutdown()


@pytest.mark.asyncio
async def test_vibe_background_process_approval_denial_never_starts_a_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell_profile: _ShellProfile,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Vibe Harness whose shell policy requires approval.
    *Do*: Deny the callback raised by process.start.
    *Assert*: The turn completes with a denied effect and no process record.
    """
    # Prepare
    scripted = _ScriptedCompletion()
    monkeypatch.setattr(
        "mistralai_vibe_local_harness.vibe._local_actions.execute_completion", scripted
    )
    host, storage_root = await _process_host(
        tmp_path, auto_approve=False, process_services=process_services
    )
    backend = (await host.start(_start_params(tmp_path, auto_approve=False))).backend
    subscription = await backend.subscribe(
        SessionReadParams(session_id=backend.session_id, history=PageRequest(limit=100))
    )
    scripted.next_program = (
        "async function main() { return tools.process.start("
        "{command: " + json.dumps(_sleep_command(shell_profile)) + "}); }"
    )

    # Do
    started = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text="start")]
        )
    )
    assert started.after_response is not None
    started.after_response()
    completed = await _deny_callback_and_wait(subscription.events, backend)
    # Assert
    assert completed.turn.status == "completed"
    assert "tool_denied" in _model_input_text(scripted.final_inputs[-1])
    assert (
        UnifiedSessionStore(storage_root, backend.session_id)
        .load()
        .runtime_state.processes
        == []
    )
    await cast(Any, subscription.events).aclose()
    await backend.shutdown()
    await host.shutdown()


@pytest.mark.asyncio
async def test_vibe_host_shutdown_stops_a_running_background_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell_profile: _ShellProfile,
    process_services: ProcessServices,
) -> None:
    """*Prepare*: A Vibe Unified Session with a running background process.
    *Do*: Shut down the Vibe Session Host without explicitly stopping the process.
    *Assert*: Shutdown durably records a terminal state and notification acknowledgement.
    """
    # Prepare
    scripted = _ScriptedCompletion()
    monkeypatch.setattr(
        "mistralai_vibe_local_harness.vibe._local_actions.execute_completion", scripted
    )
    host, storage_root = await _process_host(
        tmp_path, auto_approve=True, process_services=process_services
    )
    backend = (await host.start(_start_params(tmp_path, auto_approve=True))).backend
    await _run_turn(
        backend,
        scripted,
        "start",
        "async function main() { return tools.process.start("
        "{command: " + json.dumps(_sleep_command(shell_profile)) + "}); }",
    )
    process_id = (
        UnifiedSessionStore(storage_root, backend.session_id)
        .load()
        .runtime_state.processes[0]
        .process_id
    )

    # Do
    await host.shutdown()

    # Assert
    stored = UnifiedSessionStore(storage_root, backend.session_id).load().runtime_state
    assert stored.processes[0].process_id == process_id
    assert stored.processes[0].status == "stopped"
    assert [item.process_id for item in stored.submitted_process_notifications] == [
        process_id
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="local POSIX process handoff")
@pytest.mark.parametrize(
    ("keep_service", "confirmed"), [(True, True), (False, True), (True, False)]
)
async def test_programmatic_session_process_lifetime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    process_services: ProcessServices,
    keep_service: bool,
    confirmed: bool,
) -> None:
    if not keep_service:
        monkeypatch.setenv("VIBE_HEADLESS_KEEP_PROCESSES", "false")
    scripted = _ScriptedCompletion()
    monkeypatch.setattr(
        "mistralai_vibe_local_harness.vibe._local_actions.execute_completion", scripted
    )
    host, storage_root = await _process_host(
        tmp_path, auto_approve=True, process_services=process_services, headless=True
    )
    backend = (await host.start(_start_params(tmp_path, auto_approve=True))).backend
    try:
        await _run_turn(
            backend,
            scripted,
            "start the service",
            'async function main() { return tools.process.start({command: "echo $$ > service.pid; exec sleep 30"}); }',
        )
        if confirmed:
            await cast(Any, backend).dispatch_extension(
                "session/stop",
                {"sessionId": backend.session_id, "reason": "headless_run_finished"},
            )
    finally:
        await host.shutdown()
    released = keep_service and confirmed
    pid = int((tmp_path / "service.pid").read_text())
    try:
        model_input = _model_input_text(scripted.final_inputs[-1])
        assert "run_typescript failed" not in model_input
        if keep_service:
            assert str(pid) in model_input
        if released:
            os.kill(pid, 0)
        else:
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
        stored = (
            UnifiedSessionStore(storage_root, backend.session_id).load().runtime_state
        )
        [record] = stored.processes
        assert record.released is released
        assert record.status == ("orphaned" if released else "stopped")
        if released:
            from mistralai_vibe_local_harness.vibe._runtime import (
                build_terminal_notification,
            )

            notice = build_terminal_notification(record)
            assert notice.level == "info"
            assert "was released" in notice.message
    finally:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass


async def _process_host(
    tmp_path: Path,
    *,
    auto_approve: bool,
    process_services: ProcessServices,
    headless: bool = False,
) -> tuple[SessionBackendHost, Path]:
    process = HarnessProcess(HarnessFilesManager(sources=()), services=process_services)
    options = SessionOptions(
        cwd=str(tmp_path), auto_approve=auto_approve, headless=headless
    )
    context = await process.build_unified_session_context(
        options, entrypoint="programmatic" if headless else "cli"
    )
    storage_root = tmp_path / "sessions"
    context = replace(context, storage_root=str(storage_root))

    async def build_context(
        options: SessionOptions,
        *,
        require_api_key: bool = True,
        entrypoint: Any = "cli",
        org_config: OrgConfigSource,
    ) -> UnifiedSessionContext:
        del options, require_api_key, entrypoint, org_config
        return context

    return adapt_harness_host(
        vibe_runtime.create_harness_host(),
        as_runtime_context_builder(build_context),
        session_hosts=NO_SESSION_HOSTS,
        session_leases=SharedSessionLeases(),
        listed_rows=ListedRows(),
    ), storage_root


def _start_params(tmp_path: Path, *, auto_approve: bool) -> SessionStartParams:
    return SessionStartParams(
        agent_config=SessionOptions(cwd=str(tmp_path), auto_approve=auto_approve),
        history_limit=100,
    )


def _resume_params(session_id: str) -> SessionResumeParams:
    return SessionResumeParams(session_id=session_id, history_limit=100)


async def _run_turn(
    backend: SessionBackend,
    scripted: _ScriptedCompletion,
    prompt: str,
    program: str,
    *,
    timeout_seconds: float = 15,
) -> PublicSessionState:
    subscription = await backend.subscribe(
        SessionReadParams(session_id=backend.session_id, history=PageRequest(limit=100))
    )
    scripted.next_program = program
    result = await backend.start_turn(
        TurnStartParams(
            session_id=backend.session_id, message=[TextContentBlock(text=prompt)]
        )
    )
    assert result.after_response is not None
    result.after_response()
    await asyncio.wait_for(_wait_for_turn(subscription.events), timeout=timeout_seconds)
    await cast(Any, subscription.events).aclose()
    return (
        await backend.read(
            SessionReadParams(
                session_id=backend.session_id, history=PageRequest(limit=100)
            )
        )
    ).state


async def _wait_for_turn(events: AsyncIterator[Any]) -> TurnCompleted:
    async for envelope in events:
        if isinstance(envelope.event, TurnCompleted):
            return envelope.event
    raise AssertionError("event stream ended before turn completion")


async def _deny_callback_and_wait(
    events: AsyncIterator[Any], backend: SessionBackend
) -> TurnCompleted:
    async for envelope in events:
        if isinstance(envelope.event, CallbackRequested):
            await backend.respond_to_callback(
                CallbackResultParams(
                    session_id=backend.session_id,
                    result=CallbackResult(
                        callback_id=envelope.event.callback.callback_id,
                        output=ApprovalCallbackOutput(
                            decision=ApprovalDecision(type=ApprovalDecisionType.DENY)
                        ).model_dump(mode="json", by_alias=True),
                    ),
                )
            )
        elif isinstance(envelope.event, TurnCompleted):
            return envelope.event
    raise AssertionError("event stream ended before turn completion")


def _model_input_text(messages: list[dict[str, Any]]) -> str:
    return json.dumps(messages, sort_keys=True)
