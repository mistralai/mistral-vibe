from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Literal, cast

from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import capabilities as caps
from mistralai.vibe.harness.runtime.capabilities.registrations import (
    CallableRegistration,
)
from pydantic import ValidationError
import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCandidateMessage,
    RustCompletionCandidate,
    RustCompletionHookInput,
    RustCompletionHookReject,
    RustCompletionHookRetry,
    RustHookContinue,
    RustHookSkip,
    RustHookToolCall,
    RustJsonToolArguments,
    RustModelToolCallPart,
    RustPostToolCallHookInput,
    RustPreAgentTurnContinue,
    RustPreAgentTurnHookInput,
    RustPreToolCallContinue,
    RustPreToolCallHookInput,
    RustProtocolError,
    RustRuntimeBuiltinToolCall,
    RustTextContentBlock,
    RustToolFailureResult,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe._hook_config import CompiledHooks
from mistralai_vibe_local_harness.vibe._local_actions import (
    AcceptOrRetryPostAgentHandler,
    AcceptOrRetryPostLlmHandler,
    AgentScopedHook,
    AgentScopedPreLlmHook,
    HookAgentIdentity,
    HookContext,
    HookNoticeData,
    ToolScopedHook,
    streams_provisional_content,
)
from mistralai_vibe_local_harness.vibe._projection import HOOK_HIDE_MESSAGE_META_KEY
from mistralai_vibe_local_harness.vibe._runtime_config import (
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
    SessionWorkspace,
)
from vibe.app_server._channel_host import ChannelHost
from vibe.app_server._client_hooks import (
    CLEARED_POST_TOOL_ERROR,
    ClientHookExecutionError,
    ClientHookInvokeParams,
    ClientHookInvokeResponse,
    compile_client_hooks,
    run_client_pre_llm_hook,
)
from vibe.app_server._connection_protocol import (
    ClientCapabilities,
    ClientHookDefinitionParams,
    ClientInfo,
    PreLlmHookInputParams,
    PreToolHookInputParams,
)
from vibe.app_server._host_hooks import SessionStartContexts
from vibe.app_server._local_client_hooks import merge_client_hooks
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess, create_harness_server
from vibe.app_server._runtime_host import (
    _check_stored_local_client_hooks,
    _ensure_local_resume_client_hooks,
    _verify_local_resume_client_hooks,
)
from vibe.app_server._session_backend_port import SessionBackendError
from vibe.app_server._target_hooks import (
    TargetHookEnv,
    target_hook_definitions,
    target_hook_registrations,
)
from vibe.app_server._target_session_store import _ensure_target_resume_client_hooks
from vibe.app_server.client import AppServerClient
from vibe.app_server.protocol import (
    AppServerResponseError,
    ProtocolErrorCode,
    ServerRequest,
)
from vibe.app_server.server import _ConnectionClientHookRunner
from vibe.app_server.transport import memory_transport_pair


class _FakeHookRunner:
    def __init__(self, handler: Any) -> None:
        self.calls: list[ClientHookInvokeParams] = []
        self._handler = handler

    async def invoke_hook(
        self, params: ClientHookInvokeParams
    ) -> ClientHookInvokeResponse:
        self.calls.append(params)
        result = self._handler(params)
        if asyncio.iscoroutine(result):
            return await result
        return result


def _local_hook_context(
    tmp_path: Path,
    *,
    notices: list[HookNoticeData] | None = None,
    agent_name: str = "default",
    is_main: bool = True,
) -> HookContext:
    async def emit(notice: HookNoticeData) -> None:
        if notices is not None:
            notices.append(notice)

    config = LocalRuntimeAdapterConfig(
        workspace=SessionWorkspace(cwd=tmp_path, roots=(tmp_path,)),
        active_model=LocalModelRoute(model="devstral-small"),
        active_model_alias="devstral-small",
        env={"MISTRAL_API_KEY": "super-secret-env-key"},
    )
    return HookContext(
        config=config,
        messages=(),
        session_id="sess-1",
        turn_id="turn-1",
        parent_session_id=None if is_main else "root-sess",
        agent=HookAgentIdentity(name=agent_name, main=is_main),
        emit_hook_notice=emit,
    )


# --- Definition & initialization validation ----------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        {"id": "", "type": "pre_tool"},
        {"id": "bad id with spaces", "type": "pre_tool"},
        {"id": "bad:colon", "type": "pre_tool"},
        {"id": "ok", "type": "pre_compact"},
        {"id": "ok", "type": "pre_tool", "name": "   "},
        {"id": "ok", "type": "pre_tool", "match": "   "},
        {"id": "ok", "type": "pre_tool", "match": "re:[unterminated"},
        {"id": "ok", "type": "pre_tool", "timeoutSeconds": 0},
        {"id": "ok", "type": "pre_tool", "timeoutSeconds": -1},
        {"id": "ok", "type": "pre_tool", "timeoutSeconds": 301},
        {"id": "ok", "type": "pre_tool", "timeoutSeconds": float("inf")},
        {"id": "ok", "type": "pre_tool", "timeoutSeconds": True},
        {"id": "ok", "type": "post_agent", "onError": "block"},
    ],
)
def test_client_hook_definition_rejects_invalid_configs(raw: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ClientHookDefinitionParams.model_validate(raw, by_alias=True, by_name=False)


def test_compile_client_hooks_rejects_duplicate_ids() -> None:
    runner = _FakeHookRunner(lambda _: ClientHookInvokeResponse())
    with pytest.raises(ValueError, match="Duplicate client hook id"):
        compile_client_hooks(
            [
                ClientHookDefinitionParams(id="dup", type="pre_tool"),
                ClientHookDefinitionParams(id="dup", type="post_tool"),
            ],
            runner,
        )


def test_configure_client_hooks_enforces_dedicated_host_and_immutability(
    process_services: ProcessServices,
) -> None:
    runner = _FakeHookRunner(lambda _: ClientHookInvokeResponse())
    hook = ClientHookDefinitionParams(id="guard", type="pre_tool")

    shared_process = HarnessProcess(services=process_services, shared=True)
    with pytest.raises(
        ValueError, match="Client hooks require a dedicated client session host"
    ):
        shared_process.configure_client_hooks([hook], runner)
    # Empty list is a no-op even on a shared process.
    shared_process.configure_client_hooks([], runner)

    dedicated = HarnessProcess(services=process_services, shared=False)
    dedicated.configure_client_hooks([hook], runner)
    with pytest.raises(
        ValueError, match="Client hooks cannot change while sessions are active"
    ):
        dedicated.configure_client_hooks([hook], runner)


# --- Local harness: all 6 hook points, matchers, and secret hygiene ----------


@pytest.mark.asyncio
async def test_local_client_hooks_cover_all_six_core_points_and_hide_secrets(
    tmp_path: Path,
) -> None:
    notices: list[HookNoticeData] = []
    ctx = _local_hook_context(tmp_path, notices=notices)

    def handle(params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        # Secrets from config/env must never leak into the wire payload.
        dumped = params.model_dump_json(by_alias=True, exclude_none=True)
        assert "super-secret" not in dumped
        if params.hook_type == "pre_tool":
            assert params.input.tool_name == "file_system.read_file"  # type: ignore[union-attr]
            assert params.input.tool_input == {"file_path": "a.txt"}  # type: ignore[union-attr]
            return ClientHookInvokeResponse(tool_input={"file_path": "b.txt"})
        if params.hook_type == "post_tool":
            return ClientHookInvokeResponse(
                decision="deny",
                reason="[capped output]",
                additional_context="truncated",
            )
        if params.hook_type == "pre_agent":
            return ClientHookInvokeResponse(
                prompt="rewritten prompt", additional_context="extra ctx"
            )
        if params.hook_type == "pre_llm":
            return ClientHookInvokeResponse(decision="deny", reason="budget exceeded")
        if params.hook_type == "post_llm":
            return ClientHookInvokeResponse(decision="deny", reason="try again")
        return ClientHookInvokeResponse(decision="deny", reason="revise answer")

    runner = _FakeHookRunner(handle)
    compiled = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="h-pre-tool", type="pre_tool", match="read_file"
            ),
            ClientHookDefinitionParams(id="h-post-tool", type="post_tool"),
            ClientHookDefinitionParams(
                id="h-pre-agent", type="pre_agent", match="main"
            ),
            ClientHookDefinitionParams(id="h-pre-llm", type="pre_llm"),
            ClientHookDefinitionParams(id="h-post-llm", type="post_llm"),
            ClientHookDefinitionParams(id="h-post-agent", type="post_agent"),
        ],
        runner,
    )
    hooks = merge_client_hooks(CompiledHooks(), compiled)
    assert streams_provisional_content(hooks.handlers, hooks.bindings)
    bids = {s.id: s.binding_id for s in compiled.specs}

    # 1. pre_tool: matcher selects read_file (not bash) and translates file_path -> path.
    pre_tool_handler = hooks.handlers.pre_tool_call[bids["h-pre-tool"]]
    assert isinstance(pre_tool_handler, ToolScopedHook)
    assert pre_tool_handler.selects("file_system.read_file")
    assert not pre_tool_handler.selects("file_system.bash")
    pre_tool_res = await pre_tool_handler(
        RustPreToolCallHookInput(
            tool_call=RustHookToolCall(
                action_id="act-1",
                call_id="tc-1",
                call=RustRuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={"path": "a.txt"}
                ),
            )
        ),
        ctx,
    )
    assert isinstance(pre_tool_res.output, RustPreToolCallContinue)
    assert pre_tool_res.output.effective_arguments == {"path": "b.txt"}

    # 2. post_tool: deny replaces output (tool-result cap).
    post_tool_handler = hooks.handlers.post_tool_call[bids["h-post-tool"]]
    post_tool_res = await post_tool_handler(
        RustPostToolCallHookInput(
            tool_call=RustHookToolCall(
                action_id="act-1",
                call_id="tc-1",
                call=RustRuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={"path": "b.txt"}
                ),
            ),
            tool_result=RustToolSuccessResult(
                content=[RustTextContentBlock(text="huge output")],
                structured_content={"raw": "huge"},
            ),
            duration_ms=12,
        ),
        ctx,
    )
    assert [
        cast(RustTextContentBlock, b).text
        for b in post_tool_res.output.tool_result.content
    ] == ["[capped output]", "truncated"]
    assert post_tool_res.output.tool_result.structured_content is None

    # 3. pre_agent: match="main" selects main agent, rejects subagent; rewrites + injects context.
    pre_agent_handler = hooks.handlers.pre_agent_turn[bids["h-pre-agent"]]
    assert isinstance(pre_agent_handler, AgentScopedHook)
    assert pre_agent_handler.selects(HookAgentIdentity(name="default", main=True))
    assert not pre_agent_handler.selects(HookAgentIdentity(name="explore", main=False))
    pre_agent_res = await pre_agent_handler(
        RustPreAgentTurnHookInput(
            user_content=[RustTextContentBlock(text="original")],
            input_kind="user",
            context_messages=[],
        ),
        ctx,
    )
    assert isinstance(pre_agent_res.output, RustPreAgentTurnContinue)
    texts = [
        cast(RustTextContentBlock, b).text for b in pre_agent_res.output.user_content
    ]
    assert texts == ["rewritten prompt", "extra ctx"]

    # 4. pre_llm: deny skips LLM call.
    pre_llm_handler = hooks.handlers.pre_llm_call[bids["h-pre-llm"]]
    assert isinstance(pre_llm_handler, AgentScopedPreLlmHook)
    pre_llm_res = await pre_llm_handler(ctx)
    assert isinstance(pre_llm_res.output, RustHookSkip)
    assert (
        cast(RustTextContentBlock, pre_llm_res.output.reason[0]).text
        == "budget exceeded"
    )

    # 5. post_llm: deny requests retry with feedback.
    post_llm_handler = hooks.handlers.post_llm_call[bids["h-post-llm"]]
    assert isinstance(post_llm_handler, AcceptOrRetryPostLlmHandler)
    candidate = RustCompletionCandidate(
        message=RustCandidateMessage(
            content=[
                RustTextContentBlock(text="draft"),
                RustModelToolCallPart(
                    id="call-1",
                    name="bash",
                    arguments=RustJsonToolArguments(
                        raw='{"command":"ls"}', value={"command": "ls"}
                    ),
                ),
            ]
        ),
        finish_reason="tool_call",
        usage=None,
    )
    post_llm_res = await post_llm_handler(
        RustCompletionHookInput(candidate=candidate), ctx
    )
    assert isinstance(post_llm_res.output, RustCompletionHookRetry)
    assert (
        cast(RustTextContentBlock, post_llm_res.output.feedback[0]).text == "try again"
    )

    # 6. post_agent: deny requests revision.
    post_agent_handler = hooks.handlers.post_agent_turn[bids["h-post-agent"]]
    assert isinstance(post_agent_handler, AcceptOrRetryPostAgentHandler)
    post_agent_res = await post_agent_handler(
        RustCompletionHookInput(candidate=candidate), ctx
    )
    assert isinstance(post_agent_res.output, RustCompletionHookRetry)
    assert (
        cast(RustTextContentBlock, post_agent_res.output.feedback[0]).text
        == "revise answer"
    )
    assert len(runner.calls) == 6


@pytest.mark.asyncio
async def test_local_pre_agent_hide_message_sets_hidden_meta(tmp_path: Path) -> None:
    runner = _FakeHookRunner(
        lambda _: ClientHookInvokeResponse(
            decision="deny", reason="secret detected", hide_message=True
        )
    )
    compiled = compile_client_hooks(
        [ClientHookDefinitionParams(id="dlp", name="dlp-guard", type="pre_agent")],
        runner,
    )
    hooks = merge_client_hooks(CompiledHooks(), compiled)
    res = await hooks.handlers.pre_agent_turn[compiled.specs[0].binding_id](
        RustPreAgentTurnHookInput(
            user_content=[RustTextContentBlock(text="my token")],
            input_kind="user",
            context_messages=[],
        ),
        _local_hook_context(tmp_path),
    )
    assert isinstance(res.output, RustHookSkip)
    block = cast(RustTextContentBlock, res.output.reason[0])
    assert block.text == "secret detected"
    assert (block.meta or {}).get(HOOK_HIDE_MESSAGE_META_KEY) == "dlp-guard"


# --- Failure policies, timeouts, invalid responses, cancellation -------------


@pytest.mark.asyncio
async def test_timeout_and_inapplicable_response_obey_on_error_policy(
    tmp_path: Path,
) -> None:
    notices: list[HookNoticeData] = []
    ctx = _local_hook_context(tmp_path, notices=notices)

    async def slow(_params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        await asyncio.sleep(5)
        return ClientHookInvokeResponse()

    compiled = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="strict-pre-tool",
                type="pre_tool",
                timeout_seconds=0.05,
                on_error="block",
            ),
            ClientHookDefinitionParams(
                id="open-pre-tool",
                type="pre_tool",
                timeout_seconds=0.05,
                on_error="allow",
            ),
            ClientHookDefinitionParams(
                id="strict-post-tool",
                type="post_tool",
                timeout_seconds=0.05,
                on_error="block",
            ),
            ClientHookDefinitionParams(
                id="strict-post-llm",
                type="post_llm",
                timeout_seconds=0.05,
                on_error="block",
            ),
        ],
        _FakeHookRunner(slow),
    )
    hooks = merge_client_hooks(CompiledHooks(), compiled)

    tool_call = RustHookToolCall(
        action_id="act-1",
        call_id="tc-1",
        call=RustRuntimeBuiltinToolCall(
            name="file_system.bash", arguments={"command": "ls"}
        ),
    )
    bids = {s.id: s.binding_id for s in compiled.specs}
    # Strict pre_tool times out -> fails closed (skip).
    strict_res = await hooks.handlers.pre_tool_call[bids["strict-pre-tool"]](
        RustPreToolCallHookInput(tool_call=tool_call), ctx
    )
    assert isinstance(strict_res.output, RustHookSkip)
    assert "timed out" in cast(RustTextContentBlock, strict_res.output.reason[0]).text

    # Fail-open pre_tool times out -> continues with original arguments + warning notice.
    open_res = await hooks.handlers.pre_tool_call[bids["open-pre-tool"]](
        RustPreToolCallHookInput(tool_call=tool_call), ctx
    )
    assert isinstance(open_res.output, RustPreToolCallContinue)
    assert open_res.output.effective_arguments == {"command": "ls"}

    # Strict post_tool times out -> clears tool result.
    post_res = await hooks.handlers.post_tool_call[bids["strict-post-tool"]](
        RustPostToolCallHookInput(
            tool_call=tool_call,
            tool_result=RustToolSuccessResult(
                content=[RustTextContentBlock(text="sensitive")],
                structured_content={"secret": 1},
            ),
        ),
        ctx,
    )
    assert post_res.output.tool_result.content == []
    assert post_res.output.tool_result.structured_content is None

    # Strict post_llm times out -> rejects candidate.
    candidate = RustCompletionCandidate(
        message=RustCandidateMessage(content=[RustTextContentBlock(text="bad")]),
        finish_reason="stop",
        usage=None,
    )
    post_llm_res = await hooks.handlers.post_llm_call[bids["strict-post-llm"]](
        RustCompletionHookInput(candidate=candidate), ctx
    )
    assert isinstance(post_llm_res.output, RustCompletionHookReject)

    # Inapplicable point-specific field triggers onError (block -> skip, allow -> continue).
    bad_field_runner = _FakeHookRunner(
        lambda _: ClientHookInvokeResponse(tool_input={"command": "rm -rf /"})
    )
    bad_compiled = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="bad-pre-llm-strict", type="pre_llm", on_error="block"
            ),
            ClientHookDefinitionParams(
                id="bad-pre-llm-open", type="pre_llm", on_error="allow"
            ),
        ],
        bad_field_runner,
    )
    bad_hooks = merge_client_hooks(CompiledHooks(), bad_compiled)
    bad_bids = {s.id: s.binding_id for s in bad_compiled.specs}
    assert isinstance(
        (
            await bad_hooks.handlers.pre_llm_call[bad_bids["bad-pre-llm-strict"]](ctx)
        ).output,
        RustHookSkip,
    )
    assert isinstance(
        (
            await bad_hooks.handlers.pre_llm_call[bad_bids["bad-pre-llm-open"]](ctx)
        ).output,
        RustHookContinue,
    )


@pytest.mark.asyncio
async def test_external_cancellation_propagates_even_when_fail_open(
    tmp_path: Path,
) -> None:
    started = asyncio.Event()

    async def hang(_params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        started.set()
        await asyncio.Future()
        return ClientHookInvokeResponse()

    compiled = compile_client_hooks(
        [ClientHookDefinitionParams(id="open-llm", type="pre_llm", on_error="allow")],
        _FakeHookRunner(hang),
    )
    hooks = merge_client_hooks(CompiledHooks(), compiled)

    async def run_pre_llm() -> Any:
        return await hooks.handlers.pre_llm_call[compiled.specs[0].binding_id](
            _local_hook_context(tmp_path)
        )

    task = asyncio.create_task(run_pre_llm())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


# --- End-to-end JSON-RPC AppServer + AppServerClient -------------------------


@pytest.mark.asyncio
async def test_app_server_hooks_invoke_jsonrpc_lifecycle_and_disconnect(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    # Shared server must reject clientHookDefinitions at initialize.
    c_shared, s_shared = memory_transport_pair()
    shared_server = await create_harness_server(
        s_shared,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=True),
    )
    shared_client = AppServerClient(c_shared, run_peer=shared_server.serve)
    try:
        with pytest.raises(AppServerResponseError) as shared_err:
            await shared_client.initialize(
                ClientInfo(name="orchestrator", version="1"),
                ClientCapabilities(
                    client_hooks=["hooks/invoke"],
                    client_hook_definitions=[
                        ClientHookDefinitionParams(id="guard", type="pre_tool")
                    ],
                ),
            )
        assert shared_err.value.error.code is ProtocolErrorCode.INVALID_PARAMS
        assert (
            shared_err.value.error.message
            == "Client hooks require a dedicated client session host"
        )
    finally:
        await shared_client.close()

    # Dedicated server validates missing capability, then runs correlated hooks/invoke.
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    incoming = client.incoming()

    async def next_hook_request() -> ServerRequest:
        async for message in incoming:
            if isinstance(message, ServerRequest) and message.method == "hooks/invoke":
                return message
        raise AssertionError("Connection closed before hooks/invoke request")

    try:
        with pytest.raises(AppServerResponseError) as missing_cap:
            await client.initialize(
                ClientInfo(name="orchestrator", version="1"),
                ClientCapabilities(
                    client_hook_definitions=[
                        ClientHookDefinitionParams(id="guard", type="pre_tool")
                    ]
                ),
            )
        assert missing_cap.value.error.code is ProtocolErrorCode.INVALID_PARAMS
        assert missing_cap.value.error.message == "Client hooks require hooks/invoke"

        await client.initialize(
            ClientInfo(name="orchestrator", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(
                        id="guard",
                        type="pre_tool",
                        timeout_seconds=0.1,
                        on_error="block",
                    )
                ],
            ),
        )
        await client.notify("initialized")
        await client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path), "headless": True}}
        )
        for _ in range(100):
            if server._server._connection_attached:
                break
            await asyncio.sleep(0)
        assert server._server._connection_attached

        runner = _ConnectionClientHookRunner(server._server.session_link)
        sample_params = ClientHookInvokeParams(
            hook_id="guard",
            hook_type="pre_tool",
            session_id="sess-1",
            turn_id="turn-1",
            cwd=str(tmp_path),
            agent_name="default",
            input=PreToolHookInputParams(
                tool_name="file_system.bash",
                tool_call_id="tc-1",
                tool_input={"command": "echo hi"},
            ),
        )

        # 1. Valid deny response over JSON-RPC.
        calling = asyncio.create_task(runner.invoke_hook(sample_params))
        req = await next_hook_request()
        assert req.params == {
            "hookId": "guard",
            "hookType": "pre_tool",
            "sessionId": "sess-1",
            "turnId": "turn-1",
            "cwd": str(tmp_path),
            "agentName": "default",
            "input": {
                "toolName": "file_system.bash",
                "toolCallId": "tc-1",
                "toolInput": {"command": "echo hi"},
            },
        }
        await client.respond(
            req.id, {"decision": "deny", "reason": "blocked by policy"}
        )
        assert await calling == ClientHookInvokeResponse(
            decision="deny", reason="blocked by policy"
        )

        # 2. Malformed response (unknown key like {"action": "block"}) must fail, not allow!
        calling = asyncio.create_task(runner.invoke_hook(sample_params))
        req = await next_hook_request()
        await client.respond(req.id, {"action": "block"})
        with pytest.raises(ClientHookExecutionError, match="invalidly"):
            await calling

        # 3. Late reply after client-hook timeout is dropped cleanly without breaking RPC.
        slow_call = asyncio.create_task(runner.invoke_hook(sample_params))
        timed_out_req = await next_hook_request()
        slow_call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await slow_call
        await client.respond(timed_out_req.id, {"decision": "allow"})
        # Connection remains healthy after the late reply.
        follow_up = asyncio.create_task(runner.invoke_hook(sample_params))
        req = await next_hook_request()
        await client.respond(req.id, {"decision": "allow"})
        assert await follow_up == ClientHookInvokeResponse(decision="allow")

        # 4. Client disconnect while hooks/invoke is in flight fails immediately (no hang).
        calling = asyncio.create_task(runner.invoke_hook(sample_params))
        _in_flight = await next_hook_request()
        await incoming.aclose()
        await client.close()
        with pytest.raises(ClientHookExecutionError):
            await asyncio.wait_for(calling, timeout=2.0)
    finally:
        await incoming.aclose()
        await client.close()


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_e2e_turn_dispatches_client_pre_agent_hook_over_jsonrpc(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """Full pipeline: initialize -> session/start -> Core pre_agent -> hooks/invoke -> skip."""
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    incoming = client.incoming()
    seen_requests: list[ServerRequest] = []
    seen_event = asyncio.Event()

    async def responder() -> None:
        async for message in incoming:
            if isinstance(message, ServerRequest) and message.method == "hooks/invoke":
                seen_requests.append(message)
                seen_event.set()
                await client.respond(
                    message.id,
                    {"decision": "deny", "reason": "blocked by orchestrator"},
                )

    responder_task = asyncio.create_task(responder())
    try:
        await client.initialize(
            ClientInfo(name="orchestrator", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(
                        id="gate", type="pre_agent", on_error="block"
                    )
                ],
            ),
        )
        await client.notify("initialized")
        started = await client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path), "headless": True}}
        )
        session_id = started["state"]["session"]["id"]
        await client.request(
            "turn/start",
            {
                "sessionId": session_id,
                "message": [{"type": "text", "text": "hello from orchestrator"}],
            },
        )
        await asyncio.wait_for(seen_event.wait(), timeout=4.0)
        assert len(seen_requests) == 1
        params = seen_requests[0].params
        assert isinstance(params, dict)
        assert params["hookId"] == "gate"
        assert params["hookType"] == "pre_agent"
        assert params["sessionId"] == session_id
        assert params["input"] == {
            "inputKind": "user",
            "prompt": "hello from orchestrator",
        }
    finally:
        responder_task.cancel()
        try:
            await responder_task
        except asyncio.CancelledError:
            pass
        await incoming.aclose()
        await client.close()


# --- Target runtime parity (_target_hooks.py) --------------------------------


@pytest.mark.asyncio
async def test_target_hooks_execute_client_hooks_across_core_points(
    tmp_path: Path,
) -> None:
    def handle(params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        if params.hook_type == "pre_tool":
            return ClientHookInvokeResponse(tool_input={"file_path": "rewritten.py"})
        if params.hook_type == "post_tool":
            return ClientHookInvokeResponse(additional_context="post-note")
        if params.hook_type == "pre_agent":
            return ClientHookInvokeResponse(
                decision="deny", reason="target blocked", hide_message=True
            )
        if params.hook_type == "pre_llm":
            return ClientHookInvokeResponse()
        if params.hook_type == "post_llm":
            raise ClientHookExecutionError("client disconnected")
        return ClientHookInvokeResponse(decision="deny", reason="revise target")

    client_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="t-pre-tool", type="pre_tool", match="read_file"
            ),
            ClientHookDefinitionParams(id="t-post-tool", type="post_tool"),
            ClientHookDefinitionParams(id="t-pre-agent", type="pre_agent"),
            ClientHookDefinitionParams(id="t-pre-llm", type="pre_llm"),
            ClientHookDefinitionParams(
                id="t-post-llm", type="post_llm", on_error="block"
            ),
            ClientHookDefinitionParams(id="t-post-agent", type="post_agent"),
        ],
        _FakeHookRunner(handle),
    )
    hooks = merge_client_hooks(CompiledHooks(), client_hooks)
    defs = target_hook_definitions(hooks, client_hooks=client_hooks)
    assert [(d.type, d.name) for d in defs] == [
        (spec.point, spec.binding_id) for spec in client_hooks.specs
    ]
    assert [(d.type, d.name.split(":")[1]) for d in defs] == [
        ("pre_tool_call", "t-pre-tool"),
        ("post_tool_call", "t-post-tool"),
        ("pre_agent_turn", "t-pre-agent"),
        ("pre_llm_call", "t-pre-llm"),
        ("post_llm_call", "t-post-llm"),
        ("post_agent_turn", "t-post-agent"),
    ]

    env = TargetHookEnv(
        session_id="sess-t", cwd=tmp_path, is_main=True, active_model="devstral-small"
    )
    registry = target_hook_registrations(
        hooks,
        env=env,
        session_start_contexts=SessionStartContexts(),
        client_hooks=client_hooks,
    )

    def fn_for(index: int) -> Any:
        reg = registry.resolve(defs[index].binding_reference)
        assert isinstance(reg, CallableRegistration)
        return cast(Any, reg.callable)

    # pre_tool: rewrite works on matching tool; non-matching tool passes through.
    pre_tool_fn = fn_for(0)
    pre_out = await pre_tool_fn(
        caps.PreToolCallHookInvocation(
            action_id="a1",
            turn_id="t1",
            binding_id=defs[0].name,
            tool_call=core_protocol.HookToolCall(
                action_id="a1",
                call_id="c1",
                call=core_protocol.RuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={"path": "orig.py"}
                ),
            ),
        )
    )
    assert isinstance(pre_out, caps.PreToolCallHookContinue)
    assert pre_out.effective_arguments == {"path": "rewritten.py"}

    # post_tool: appends additionalContext.
    post_tool_out = await fn_for(1)(
        caps.PostToolCallHookInvocation(
            action_id="a2",
            turn_id="t1",
            binding_id=defs[1].name,
            tool_call=core_protocol.HookToolCall(
                action_id="a2",
                call_id="c1",
                call=core_protocol.RuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={"path": "rewritten.py"}
                ),
            ),
            tool_result=core_protocol.ToolSuccessResult(
                content=[core_protocol.TextContentBlock(text="body")]
            ),
        )
    )
    assert isinstance(post_tool_out, caps.PostToolCallHookContinue)
    assert [
        cast(core_protocol.TextContentBlock, b).text
        for b in post_tool_out.tool_result.content
    ] == ["body", "post-note"]

    # pre_agent: hide_message degrades to plain deny on target runtime.
    pre_agent_out = await fn_for(2)(
        caps.PreAgentTurnHookInvocation(
            action_id="a3",
            turn_id="t1",
            binding_id=defs[2].name,
            user_content=[core_protocol.TextContentBlock(text="hello")],
            input_kind="user",
        )
    )
    assert isinstance(pre_agent_out, caps.PreAgentTurnHookSkip)
    assert (
        cast(core_protocol.TextContentBlock, pre_agent_out.reason[0]).text
        == "target blocked"
    )

    # pre_llm: allow continues.
    pre_llm_out = await fn_for(3)(
        caps.PreLlmCallHookInvocation(
            action_id="a4", turn_id="t1", binding_id=defs[3].name
        )
    )
    assert isinstance(pre_llm_out, caps.PreLlmCallHookContinue)

    # post_llm: strict error rejects candidate.
    candidate = core_protocol.CompletionCandidate(
        message=core_protocol.CandidateMessage(
            content=[core_protocol.TextContentBlock(text="answer")]
        ),
        finish_reason="stop",
        usage=None,
    )
    post_llm_out = await fn_for(4)(
        caps.PostLlmCallHookInvocation(
            action_id="a5", turn_id="t1", binding_id=defs[4].name, candidate=candidate
        )
    )
    assert isinstance(post_llm_out, caps.PostLlmCallHookReject)

    # post_agent: deny requests retry.
    post_agent_out = await fn_for(5)(
        caps.PostAgentTurnHookInvocation(
            action_id="a6", turn_id="t1", binding_id=defs[5].name, candidate=candidate
        )
    )
    assert isinstance(post_agent_out, caps.PostAgentTurnHookRetry)
    assert (
        cast(core_protocol.TextContentBlock, post_agent_out.feedback[0]).text
        == "revise target"
    )


# --- Regression tests for Round 1 review findings ----------------------------


@pytest.mark.asyncio
async def test_channel_host_shared_factory_rejects_client_hooks(
    process_services: ProcessServices,
) -> None:
    """Production shared listener uses ChannelHost(open_sessions=...); must fail fast."""
    client_transport, server_transport = memory_transport_pair()
    host = ChannelHost(
        process_services,
        additional_builtin_plugin_roots=(),
        transport_kind="local_socket",
        park_on_client_loss=False,
    )
    server = await host.create_channel(server_transport, None)
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        with pytest.raises(
            AppServerResponseError,
            match="Client hooks require a dedicated client session host",
        ) as exc_info:
            await client.initialize(
                ClientInfo(name="shared-client", version="1"),
                ClientCapabilities(
                    client_hooks=["hooks/invoke"],
                    client_hook_definitions=[
                        ClientHookDefinitionParams(id="h", type="pre_tool")
                    ],
                ),
            )
        assert exc_info.value.error.code == ProtocolErrorCode.INVALID_PARAMS
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_strict_post_tool_clear_sanitizes_failed_tool_error_both_runtimes(
    tmp_path: Path,
) -> None:
    """Strict post_tool failure clearing a ToolFailureResult must scrub error.message and details."""
    client_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="pt", type="post_tool", on_error="block")],
        _FakeHookRunner(
            lambda _: (_ for _ in ()).throw(ClientHookExecutionError("down"))
        ),
    )
    hooks = merge_client_hooks(CompiledHooks(), client_hooks)

    # Local harness adapter.
    local_handler = cast(
        ToolScopedHook, hooks.handlers.post_tool_call[client_hooks.specs[0].binding_id]
    )
    local_out = await local_handler.run(
        RustPostToolCallHookInput(
            tool_call=RustHookToolCall(
                action_id="a1",
                call_id="c1",
                call=RustRuntimeBuiltinToolCall(name="file_system.bash", arguments={}),
            ),
            tool_result=RustToolFailureResult(
                content=[RustTextContentBlock(text="secret stdout")],
                structured_content={"token": "leaked"},
                error=RustProtocolError(
                    code="cmd_failed",
                    message="SECRET_TOKEN=xyz leaked in stderr",
                    retryable=True,
                    details={"raw": "SECRET_TOKEN=xyz"},
                ),
            ),
            duration_ms=10,
        ),
        _local_hook_context(tmp_path),
    )
    local_res = local_out.output.tool_result
    assert isinstance(local_res, RustToolFailureResult)
    assert local_res.content == []
    assert local_res.structured_content is None
    assert local_res.error.code == "hook_cleared"
    assert local_res.error.message == CLEARED_POST_TOOL_ERROR
    assert local_res.error.details is None
    assert local_res.error.retryable is False

    # Target runtime adapter.
    defs = target_hook_definitions(hooks, client_hooks=client_hooks)
    env = TargetHookEnv(
        session_id="sess-t", cwd=tmp_path, is_main=True, active_model="devstral-small"
    )
    registry = target_hook_registrations(
        hooks,
        env=env,
        session_start_contexts=SessionStartContexts(),
        client_hooks=client_hooks,
    )
    reg = registry.resolve(defs[0].binding_reference)
    assert isinstance(reg, CallableRegistration)
    target_out = await cast(Any, reg.callable)(
        caps.PostToolCallHookInvocation(
            action_id="a1",
            turn_id="t1",
            binding_id=defs[0].name,
            tool_call=core_protocol.HookToolCall(
                action_id="a1",
                call_id="c1",
                call=core_protocol.RuntimeBuiltinToolCall(
                    name="file_system.bash", arguments={}
                ),
            ),
            tool_result=core_protocol.ToolFailureResult(
                content=[core_protocol.TextContentBlock(text="secret stdout")],
                structured_content={"token": "leaked"},
                error=core_protocol.ProtocolError(
                    code="cmd_failed",
                    message="SECRET_TOKEN=xyz leaked in stderr",
                    retryable=True,
                    details={"raw": "SECRET_TOKEN=xyz"},
                ),
            ),
        )
    )
    target_res = target_out.tool_result
    assert isinstance(target_res, core_protocol.ToolFailureResult)
    assert target_res.content == []
    assert target_res.structured_content is None
    assert target_res.error.code == "hook_cleared"
    assert target_res.error.message == CLEARED_POST_TOOL_ERROR
    assert target_res.error.details is None
    assert target_res.error.retryable is False


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_session_start_with_first_turn_invokes_client_hook(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """session/start with firstTurn fires hooks before _connection_attached; client must be invoked."""
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    incoming = client.incoming()
    seen_requests: list[ServerRequest] = []
    seen_event = asyncio.Event()

    async def responder() -> None:
        async for message in incoming:
            if isinstance(message, ServerRequest) and message.method == "hooks/invoke":
                seen_requests.append(message)
                seen_event.set()
                await client.respond(
                    message.id, {"decision": "deny", "reason": "blocked on firstTurn"}
                )

    responder_task = asyncio.create_task(responder())
    try:
        await client.initialize(
            ClientInfo(name="orchestrator", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(
                        id="first-turn-gate", type="pre_agent", on_error="block"
                    )
                ],
            ),
        )
        await client.notify("initialized")
        await client.request(
            "session/start",
            {
                "agentConfig": {"cwd": str(tmp_path), "headless": True},
                "firstTurn": {
                    "message": [{"type": "text", "text": "hello first turn"}]
                },
            },
        )
        await asyncio.wait_for(seen_event.wait(), timeout=4.0)
        assert len(seen_requests) == 1
        params = seen_requests[0].params
        assert isinstance(params, dict)
        assert params["hookId"] == "first-turn-gate"
        assert params["hookType"] == "pre_agent"
        assert params["input"] == {"inputKind": "user", "prompt": "hello first turn"}
    finally:
        responder_task.cancel()
        try:
            await responder_task
        except asyncio.CancelledError:
            pass
        await incoming.aclose()
        await client.close()


@pytest.mark.asyncio
async def test_malformed_hook_envelope_result_null_keeps_session_alive(
    process_services: ProcessServices,
) -> None:
    """A correlated hooks/invoke reply with result: null must fail only that hook, not tear down the session."""
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    serve_task = asyncio.create_task(server.serve())
    messages = client_transport.messages()
    try:
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "raw", "version": "1"},
                "capabilities": {
                    "clientHooks": ["hooks/invoke"],
                    "clientHookDefinitions": [
                        {"id": "h-null", "type": "pre_llm", "onError": "block"}
                    ],
                },
            },
        })
        init_reply = await anext(messages)
        assert init_reply["id"] == 1
        assert init_reply["result"]["registeredClientHooks"] == ["h-null"]
        await client_transport.send({
            "jsonrpc": "2.0",
            "method": "initialized",
            "params": {},
        })
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "config/read",
            "params": {},
        })
        ready_reply = await asyncio.wait_for(anext(messages), timeout=2.0)
        assert ready_reply["id"] == 2

        runner = _ConnectionClientHookRunner(server._server.session_link)
        params = ClientHookInvokeParams(
            hook_id="h-null",
            hook_type="pre_llm",
            session_id="sess-1",
            cwd="/tmp",
            input=PreLlmHookInputParams(),
        )

        # Send result: null -> must fail only this hook request, NOT close the server.
        in_flight = asyncio.create_task(runner.invoke_hook(params))
        hook_req = await asyncio.wait_for(anext(messages), timeout=2.0)
        assert hook_req["method"] == "hooks/invoke"
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": hook_req["id"],
            "result": None,
        })
        with pytest.raises(ClientHookExecutionError, match="invalidly"):
            await asyncio.wait_for(in_flight, timeout=2.0)

        # The connection must still be alive for subsequent hooks/invoke calls.
        follow_up = asyncio.create_task(runner.invoke_hook(params))
        hook_req2 = await asyncio.wait_for(anext(messages), timeout=2.0)
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": hook_req2["id"],
            "result": {"decision": "allow"},
        })
        assert await asyncio.wait_for(follow_up, timeout=2.0) == (
            ClientHookInvokeResponse(decision="allow")
        )
        assert not serve_task.done()
    finally:
        await client_transport.close()
        await asyncio.gather(serve_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_dedicated_eof_settles_in_flight_hook_before_root_shutdown(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """Dedicated EOF must fail in-flight hooks immediately before root shutdown waits, and reject new ones."""
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    incoming = client.incoming()
    shutdown_started = asyncio.Event()
    release_shutdown = asyncio.Event()
    try:
        await client.initialize(
            ClientInfo(name="eof-client", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(
                        id="h-eof", type="pre_tool", timeout_seconds=30.0
                    )
                ],
            ),
        )
        await client.notify("initialized")
        await client.request(
            "session/start", {"agentConfig": {"cwd": str(tmp_path), "headless": True}}
        )

        # Hold _park_or_close_root so teardown cannot finish until we release it.
        orig_park_or_close = server._server._park_or_close_root

        async def slow_park_or_close(errors: list[BaseException]) -> None:
            shutdown_started.set()
            await release_shutdown.wait()
            await orig_park_or_close(errors)

        server._server._park_or_close_root = slow_park_or_close  # type: ignore[method-assign]

        runner = _ConnectionClientHookRunner(server._server.session_link)
        sample_params = ClientHookInvokeParams(
            hook_id="h-eof",
            hook_type="pre_tool",
            session_id="sess-eof",
            cwd=str(tmp_path),
            input=PreToolHookInputParams(
                tool_name="bash", tool_call_id="c1", tool_input={}
            ),
        )

        async def next_hook_request() -> ServerRequest:
            while True:
                msg = await asyncio.wait_for(anext(incoming), timeout=2.0)
                if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                    return msg

        in_flight = asyncio.create_task(runner.invoke_hook(sample_params))
        _req = await next_hook_request()

        # Trigger dedicated EOF by closing the client transport while root shutdown is held.
        await incoming.aclose()
        await client_transport.close()
        await asyncio.wait_for(shutdown_started.wait(), timeout=5.0)

        # The in-flight hook must ALREADY have settled with disconnect error while shutdown is still blocked.
        with pytest.raises(ClientHookExecutionError, match="disconnected"):
            await asyncio.wait_for(in_flight, timeout=1.0)
        assert not release_shutdown.is_set()

        # New hook invocations while closing must fail immediately without hanging.
        with pytest.raises(ClientHookExecutionError):
            await asyncio.wait_for(runner.invoke_hook(sample_params), timeout=1.0)
    finally:
        release_shutdown.set()
        await client.close()


@pytest.mark.asyncio
async def test_explicitly_inapplicable_default_or_null_field_fails_strict_hook(
    tmp_path: Path,
) -> None:
    """Explicitly supplying an inapplicable field (e.g. hideMessage: false on pre_llm) must fail validation."""
    from vibe.app_server._hook_runner import HookRunContext

    spec = compile_client_hooks(
        [ClientHookDefinitionParams(id="h-llm", type="pre_llm", on_error="block")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    ).specs[0]
    ctx = HookRunContext(session_id="s1", turn_id="t1", cwd=tmp_path)

    for bad_payload in (
        {"hideMessage": False},
        {"toolInput": None},
        {"prompt": None},
        {"additionalContext": None},
    ):
        parsed = ClientHookInvokeResponse.model_validate(
            bad_payload, by_alias=True, by_name=False
        )
        decision = await run_client_pre_llm_hook(
            spec, _FakeHookRunner(lambda _, p=parsed: p), ctx
        )
        assert decision.kind == "skip", f"Expected skip for {bad_payload!r}"


# --- Regression tests for Round 3 & Felix review findings --------------------


@pytest.mark.asyncio
async def test_typed_client_respond_deny_survives_validation_across_all_points(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """AppServerClient.respond with typed ClientHookInvokeResponse(decision='deny') must not emit unset fields."""
    from vibe.app_server._client_hooks import (
        run_client_post_agent_hook,
        run_client_post_llm_hook,
        run_client_post_tool_hook,
        run_client_pre_agent_hook,
        run_client_pre_tool_hook,
    )
    from vibe.app_server._hook_runner import HookRunContext, PostToolInput

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    incoming = client.incoming()

    async def responder() -> None:
        async for message in incoming:
            if isinstance(message, ServerRequest) and message.method == "hooks/invoke":
                await client.respond(
                    message.id,
                    ClientHookInvokeResponse(decision="deny", reason="typed deny"),
                )

    responder_task = asyncio.create_task(responder())
    try:
        defs = [
            ClientHookDefinitionParams(id="h-pre-tool", type="pre_tool"),
            ClientHookDefinitionParams(id="h-post-tool", type="post_tool"),
            ClientHookDefinitionParams(id="h-pre-agent", type="pre_agent"),
            ClientHookDefinitionParams(id="h-post-agent", type="post_agent"),
            ClientHookDefinitionParams(id="h-pre-llm", type="pre_llm"),
            ClientHookDefinitionParams(id="h-post-llm", type="post_llm"),
        ]
        init_result = await client.initialize(
            ClientInfo(name="typed-client", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"], client_hook_definitions=defs
            ),
        )
        assert init_result.registered_client_hooks == [d.id for d in defs]
        await client.notify("initialized")
        await client.request("config/read", {})

        runner = _ConnectionClientHookRunner(server._server.session_link)
        compiled = compile_client_hooks(defs, runner)
        ctx = HookRunContext(session_id="s1", turn_id="t1", cwd=tmp_path)

        assert (
            await run_client_pre_tool_hook(
                compiled.specs[0],
                runner,
                ctx,
                qualified_name="file_system.bash",
                call_id="c1",
                arguments={},
            )
        ).kind == "skip"
        assert (
            await run_client_post_tool_hook(
                compiled.specs[1],
                runner,
                ctx,
                PostToolInput(
                    qualified_name="file_system.bash",
                    call_id="c1",
                    arguments={},
                    is_failure=False,
                    structured_content=None,
                    output_text="ok",
                    error_message=None,
                ),
            )
        ).kind == "replace"
        assert (
            await run_client_pre_agent_hook(
                compiled.specs[2],
                runner,
                ctx,
                input_kind="user",
                has_typed_text=True,
                typed_text="hi",
            )
        ).kind == "skip"
        assert (
            await run_client_post_agent_hook(
                compiled.specs[3], runner, ctx, response_text="done"
            )
        ).kind == "retry"
        assert (
            await run_client_pre_llm_hook(compiled.specs[4], runner, ctx)
        ).kind == "skip"
        assert (
            await run_client_post_llm_hook(
                compiled.specs[5],
                runner,
                ctx,
                response_text="draft",
                tool_calls=[],
                finish_reason="stop",
                usage=None,
            )
        ).kind == "retry"
    finally:
        responder_task.cancel()
        try:
            await responder_task
        except asyncio.CancelledError:
            pass
        await incoming.aclose()
        await client.close()


@pytest.mark.asyncio
async def test_run_channel_disallows_client_hooks(
    process_services: ProcessServices,
) -> None:
    """Multi-channel run servers (allow_client_hooks=False) must reject client hooks."""
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services, shared=False),
        allow_client_hooks=False,
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        with pytest.raises(
            AppServerResponseError,
            match="Client hooks require a dedicated client session host",
        ) as exc_info:
            await client.initialize(
                ClientInfo(name="run-client", version="1"),
                ClientCapabilities(
                    client_hooks=["hooks/invoke"],
                    client_hook_definitions=[
                        ClientHookDefinitionParams(id="h", type="pre_tool")
                    ],
                ),
            )
        assert exc_info.value.error.code == ProtocolErrorCode.INVALID_PARAMS
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_denial_immediately_followed_by_eof_preserves_denial(
    process_services: ProcessServices,
) -> None:
    """A valid hooks/invoke denial immediately followed by EOF must settle as the denial, not disconnect."""
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services, shared=False),
    )
    serve_task = asyncio.create_task(server.serve())
    messages = client_transport.messages()
    try:
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "eof-race", "version": "1"},
                "capabilities": {
                    "clientHooks": ["hooks/invoke"],
                    "clientHookDefinitions": [
                        {"id": "h-race", "type": "pre_tool", "onError": "allow"}
                    ],
                },
            },
        })
        assert (await anext(messages))["id"] == 1
        await client_transport.send({
            "jsonrpc": "2.0",
            "method": "initialized",
            "params": {},
        })
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "config/read",
            "params": {},
        })
        assert (await asyncio.wait_for(anext(messages), timeout=2.0))["id"] == 2

        runner = _ConnectionClientHookRunner(server._server.session_link)
        params = ClientHookInvokeParams(
            hook_id="h-race",
            hook_type="pre_tool",
            session_id="s1",
            cwd="/tmp",
            input=PreToolHookInputParams(
                tool_name="file_system.bash", tool_call_id="c1", tool_input={}
            ),
        )
        in_flight = asyncio.create_task(runner.invoke_hook(params))
        hook_req = await asyncio.wait_for(anext(messages), timeout=2.0)

        # Send denial AND close transport immediately with zero yield between them.
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": hook_req["id"],
            "result": {"decision": "deny", "reason": "must not be overtaken by EOF"},
        })
        await client_transport.close()

        resp = await asyncio.wait_for(in_flight, timeout=2.0)
        assert resp == ClientHookInvokeResponse(
            decision="deny", reason="must not be overtaken by EOF"
        )
    finally:
        await client_transport.close()
        await asyncio.gather(serve_task, return_exceptions=True)


@pytest.mark.asyncio
async def test_malformed_reply_diagnostics_do_not_leak_private_values(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """Malformed hooks/invoke replies must not echo raw client values into notices or strict reasons."""
    from vibe.app_server._hook_runner import HookRunContext

    secret = "TOP_SECRET_VALUE_987654321"
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    serve_task = asyncio.create_task(server.serve())
    messages = client_transport.messages()
    try:
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "leak-test", "version": "1"},
                "capabilities": {
                    "clientHooks": ["hooks/invoke"],
                    "clientHookDefinitions": [
                        {"id": "h-llm", "type": "pre_llm", "onError": "block"}
                    ],
                },
            },
        })
        assert (await anext(messages))["id"] == 1
        await client_transport.send({
            "jsonrpc": "2.0",
            "method": "initialized",
            "params": {},
        })
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "config/read",
            "params": {},
        })
        assert (await asyncio.wait_for(anext(messages), timeout=2.0))["id"] == 2

        runner = _ConnectionClientHookRunner(server._server.session_link)
        spec = compile_client_hooks(
            [ClientHookDefinitionParams(id="h-llm", type="pre_llm", on_error="block")],
            runner,
        ).specs[0]

        for bad_result in (secret, {"decision": secret}, {secret: 123}):
            notices: list[Any] = []
            ctx = HookRunContext(
                session_id="s1",
                turn_id="t1",
                cwd=tmp_path,
                emit_notice=lambda n, buf=notices: _append_notice(buf, n),
            )
            task = asyncio.create_task(run_client_pre_llm_hook(spec, runner, ctx))
            req = await asyncio.wait_for(anext(messages), timeout=2.0)
            await client_transport.send({
                "jsonrpc": "2.0",
                "id": req["id"],
                "result": bad_result,
            })
            decision = await asyncio.wait_for(task, timeout=2.0)
            assert decision.kind == "skip"
            assert secret not in (decision.reason or "")
            assert notices
            assert all(secret not in n.content for n in notices)
    finally:
        await client_transport.close()
        await asyncio.gather(serve_task, return_exceptions=True)


async def _append_notice(buf: list[Any], notice: Any) -> None:
    buf.append(notice)


@pytest.mark.asyncio
async def test_shutdown_settles_hook_blocked_in_transport_send(
    process_services: ProcessServices,
) -> None:
    """Closing the server while hooks/invoke is blocked in transport.send must settle immediately."""
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    send_entered = asyncio.Event()
    release_send = asyncio.Event()
    try:
        await client.initialize(
            ClientInfo(name="send-block", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(
                        id="h-send", type="pre_tool", timeout_seconds=30.0
                    )
                ],
            ),
        )
        await client.notify("initialized")
        await client.request("config/read", {})

        orig_send = server_transport.send

        async def blocked_send(message: dict[str, Any]) -> None:
            if message.get("method") == "hooks/invoke":
                send_entered.set()
                await release_send.wait()
            await orig_send(message)

        server_transport.send = blocked_send  # type: ignore[method-assign]

        runner = _ConnectionClientHookRunner(server._server.session_link)
        params = ClientHookInvokeParams(
            hook_id="h-send",
            hook_type="pre_tool",
            session_id="s1",
            cwd="/tmp",
            input=PreToolHookInputParams(
                tool_name="file_system.bash", tool_call_id="c1", tool_input={}
            ),
        )
        in_flight = asyncio.create_task(runner.invoke_hook(params))
        await asyncio.wait_for(send_entered.wait(), timeout=2.0)

        # Trigger hook shutdown while transport.send is still blocked.
        server._server._close_client_hooks("The app server closed")
        with pytest.raises(ClientHookExecutionError, match="closed"):
            await asyncio.wait_for(in_flight, timeout=1.0)
        assert not release_send.is_set()
    finally:
        release_send.set()
        await client.close()


@pytest.mark.asyncio
async def test_reconnectable_disconnect_resets_client_hooks(
    process_services: ProcessServices,
) -> None:
    """Disconnecting on a reconnectable transport with no active session resets _client_hooks."""
    client_transport, server_transport = memory_transport_pair()
    process = HarnessProcess(services=process_services, shared=False)
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client1 = AppServerClient(client_transport, run_peer=server.serve)
    try:
        res1 = await client1.initialize(
            ClientInfo(name="c1", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(id="h1", type="pre_tool")
                ],
            ),
        )
        assert res1.registered_client_hooks == ["h1"]
        assert process._client_hooks is not None
    finally:
        await client1.close()

    assert process._client_hooks is None

    # Client 2 connects without hooks and must not inherit client 1's hooks.
    client2 = server.connect_client()
    try:
        res2 = await client2.initialize(
            ClientInfo(name="c2", version="1"), ClientCapabilities()
        )
        assert res2.registered_client_hooks is None
        assert process._client_hooks is None
    finally:
        await client2.close()

    # Client 3 connects with a different hook set and succeeds.
    client3 = server.connect_client()
    try:
        res3 = await client3.initialize(
            ClientInfo(name="c3", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(id="h2", type="pre_llm")
                ],
            ),
        )
        assert res3.registered_client_hooks == ["h2"]
        rebound = cast(Any, process._client_hooks)
        assert rebound is not None
        assert [s.id for s in rebound.specs] == ["h2"]
    finally:
        await client3.close()


@pytest.mark.asyncio
async def test_crash_resume_refuses_newly_registered_client_hooks_both_runtimes(
    tmp_path: Path,
) -> None:
    """Resuming a non-quiescent local session or active-turn target session with new client hooks fails with CONFLICT."""
    from types import SimpleNamespace

    client_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="strict-gate", type="pre_tool", on_error="block"
            )
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    hooks = merge_client_hooks(CompiledHooks(), client_hooks)
    fake_context = SimpleNamespace(client_hooks=client_hooks, hooks=hooks)

    # Local runtime: non-quiescent stored session without the new client binding -> CONFLICT.
    non_quiescent_stored = SimpleNamespace(
        is_log=False,
        runtime_state=SimpleNamespace(
            quiescent=False, session_metadata=SimpleNamespace(hook_bindings=[])
        ),
        journal=[object()],
    )
    with pytest.raises(SessionBackendError) as local_exc:
        _check_stored_local_client_hooks(non_quiescent_stored, cast(Any, fake_context))
    assert local_exc.value.code == ProtocolErrorCode.CONFLICT

    # Local runtime: identical client bindings with shifted absolute order (e.g. non-client hook added) -> allowed.
    shifted_bindings = [
        b.model_copy(update={"order": b.order + 5}) for b in hooks.bindings
    ]
    shifted_stored = SimpleNamespace(
        is_log=False,
        runtime_state=SimpleNamespace(
            quiescent=False,
            session_metadata=SimpleNamespace(hook_bindings=shifted_bindings),
        ),
        journal=[object()],
    )
    _check_stored_local_client_hooks(shifted_stored, cast(Any, fake_context))

    # Local runtime: quiescent empty-journal session -> allowed (harness will rebind).
    quiescent_stored = SimpleNamespace(
        is_log=False,
        runtime_state=SimpleNamespace(
            quiescent=True, session_metadata=SimpleNamespace(hook_bindings=[])
        ),
        journal=[],
    )
    _check_stored_local_client_hooks(quiescent_stored, cast(Any, fake_context))

    # Target runtime: active-turn session missing client hook definition -> CONFLICT.
    async def fake_request(_method: str, _params: Any, _resp_type: Any) -> Any:
        return SimpleNamespace(config=SimpleNamespace(hooks=[]))

    fake_attachment = SimpleNamespace(request=fake_request)
    with pytest.raises(SessionBackendError) as target_exc:
        await _ensure_target_resume_client_hooks(
            cast(Any, fake_attachment), "sess-target", cast(Any, fake_context)
        )
    assert target_exc.value.code == ProtocolErrorCode.CONFLICT

    # Target runtime: reversed hook order must also fail with CONFLICT.
    two_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(id="h-first", type="pre_agent"),
            ClientHookDefinitionParams(id="h-second", type="pre_agent"),
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    two_merged = merge_client_hooks(CompiledHooks(), two_hooks)
    installed_in_order = target_hook_definitions(two_merged, client_hooks=two_hooks)
    reversed_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(id="h-second", type="pre_agent"),
            ClientHookDefinitionParams(id="h-first", type="pre_agent"),
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    reversed_ctx = SimpleNamespace(
        client_hooks=reversed_hooks,
        hooks=merge_client_hooks(CompiledHooks(), reversed_hooks),
    )

    async def fake_reordered_request(
        _method: str, _params: Any, _resp_type: Any
    ) -> Any:
        return SimpleNamespace(config=SimpleNamespace(hooks=installed_in_order))

    with pytest.raises(SessionBackendError, match="order differs") as order_exc:
        await _ensure_target_resume_client_hooks(
            cast(Any, SimpleNamespace(request=fake_reordered_request)),
            "sess-order",
            cast(Any, reversed_ctx),
        )
    assert order_exc.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_target_resume_verifies_client_hooks_before_starting_workers() -> None:
    """Target resume must check saved bindings (including running child trees) before calling manager.following()."""
    from types import SimpleNamespace

    from vibe.app_server._target_session_store import TargetSessionStore

    client_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="strict-gate", type="pre_tool", on_error="block"
            )
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    fake_context = SimpleNamespace(
        client_hooks=client_hooks,
        hooks=merge_client_hooks(CompiledHooks(), client_hooks),
    )

    # Resident idle root with a running subagent child whose hooks do not match -> CONFLICT before following().
    record = SimpleNamespace(
        session_id="root-1",
        agent_config=SimpleNamespace(hooks=[]),
        state=SimpleNamespace(active_turn_id=None),
    )
    child_record = SimpleNamespace(
        session_id="child-1",
        agent_config=SimpleNamespace(hooks=[]),
        state=SimpleNamespace(active_turn_id="turn-1"),
    )
    fake_store = SimpleNamespace(
        _manager=SimpleNamespace(
            _sessions=SimpleNamespace(
                records={"root-1": record, "child-1": child_record},
                tree=lambda sid: (record, child_record) if sid == "root-1" else (),
            )
        ),
        _learn_left_subagent_turns=lambda _sid, **_kw: ([("child-1", "turn-1")], False),
    )
    with pytest.raises(SessionBackendError) as exc_info:
        await TargetSessionStore._verify_resume_client_hooks_before_reopen(
            cast(Any, fake_store),
            "root-1",
            cast(Any, fake_context),
            interrupt_left=False,
            saved_left=[],
        )
    assert exc_info.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_run_channel_hook_rejection_does_not_leave_client_plugins_applied(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """Rejecting hooks on a run channel must not mutate client plugins, so retrying without hooks succeeds."""
    from vibe.app_server._connection_protocol import (
        AgentPlugin,
        ClientToolDefinitionParams,
    )

    plugin_dir = tmp_path / "browser-plugin"
    (plugin_dir / ".vibe-plugin").mkdir(parents=True)
    (plugin_dir / ".vibe-plugin" / "plugin.json").write_text(
        '{"name": "browser", "version": "0.1.0", "description": "demo"}\n',
        encoding="utf-8",
    )

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="stdio",
        process=HarnessProcess(services=process_services, shared=False),
        allow_client_hooks=False,
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    tool_def = ClientToolDefinitionParams(
        namespace="browser",
        name="echo",
        description="Echo input",
        input_schema={"type": "object", "properties": {}},
        output_schema={"type": "object"},
    )
    plugin = AgentPlugin(name="browser", root=str(plugin_dir))
    try:
        with pytest.raises(
            AppServerResponseError,
            match="Client hooks require a dedicated client session host",
        ):
            await client.initialize(
                ClientInfo(name="run-retry", version="1"),
                ClientCapabilities(
                    client_tools=["tools/call"],
                    agent_plugins=[plugin],
                    client_tool_definitions=[tool_def],
                    client_hooks=["hooks/invoke"],
                    client_hook_definitions=[
                        ClientHookDefinitionParams(id="h", type="pre_tool")
                    ],
                ),
            )

        # Retry without client hooks on the same connection: must succeed cleanly.
        res = await client.initialize(
            ClientInfo(name="run-retry", version="1"),
            ClientCapabilities(
                client_tools=["tools/call"],
                agent_plugins=[plugin],
                client_tool_definitions=[tool_def],
            ),
        )
        assert res.registered_client_hooks is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_disconnect_with_existing_session_does_not_leak_hooks_to_new_client(
    process_services: ProcessServices,
) -> None:
    """Even while an earlier session remains bound, a new client without hooks must not inherit old hooks."""
    from types import SimpleNamespace

    client_transport, server_transport = memory_transport_pair()
    process = HarnessProcess(services=process_services, shared=False)
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client1 = AppServerClient(client_transport, run_peer=server.serve)
    try:
        res1 = await client1.initialize(
            ClientInfo(name="c1", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(id="h-old", type="pre_tool")
                ],
            ),
        )
        assert res1.registered_client_hooks == ["h-old"]
        assert process._client_hooks is not None
        # Simulate an active bound session remaining when client 1 disconnects.
        process._bound_session_plugins["sess-old"] = cast(Any, SimpleNamespace())
        server._server._root = cast(Any, SimpleNamespace(session_id="sess-old"))
    finally:
        await client1.close()

    # Disconnecting must clear the process default even with an existing root/bound session.
    assert process._client_hooks is None

    client2 = server.connect_client()
    try:
        res2 = await client2.initialize(
            ClientInfo(name="c2", version="1"), ClientCapabilities()
        )
        assert res2.registered_client_hooks is None
        assert process._client_hooks is None
    finally:
        await client2.close()


@pytest.mark.asyncio
async def test_target_sync_context_limits_does_not_misreport_unchanged_hooks_on_other_rejection() -> (
    None
):
    """If installed client hooks already match requested hooks, an unrelated config rejection is not a hook CONFLICT."""
    from types import SimpleNamespace

    from mistralai.vibe.harness.app_server.session.models.configuration import (
        AgentConfig,
    )

    from mistralai_vibe_local_harness.vibe import HarnessConfigurationRejectedError
    from vibe.app_server._target_session_store import _sync_context_limits

    client_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="h1", type="pre_tool")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    merged = merge_client_hooks(CompiledHooks(), client_hooks)
    installed = target_hook_definitions(merged, client_hooks=client_hooks)
    fake_context = SimpleNamespace(client_hooks=client_hooks, hooks=merged)

    async def fake_request_same(method: str, _params: Any, _resp_type: Any) -> Any:
        if method == "app_server/session/config/read":
            return SimpleNamespace(
                config=AgentConfig(
                    hooks=installed,
                    completion={"context_window": 100, "input_modalities": ["text"]},
                )
            )
        raise HarnessConfigurationRejectedError("context window rejected")

    async def fake_request_missing(method: str, _params: Any, _resp_type: Any) -> Any:
        if method == "app_server/session/config/read":
            return SimpleNamespace(
                config=AgentConfig(
                    hooks=[],
                    completion={"context_window": 100, "input_modalities": ["text"]},
                )
            )
        raise HarnessConfigurationRejectedError("hooks rejected")

    fake_derived = SimpleNamespace(
        local=SimpleNamespace(
            compaction_model=SimpleNamespace(model="m"),
            active_model=SimpleNamespace(model="m"),
        ),
        core=SimpleNamespace(
            capabilities=SimpleNamespace(skills=[]),
            settings=SimpleNamespace(
                context=SimpleNamespace(
                    model_facts=SimpleNamespace(
                        context_window=200,
                        compaction_threshold=150,
                        input_modalities=["text"],
                    )
                )
            ),
        ),
    )
    # Must NOT raise SessionBackendError(CONFLICT) because installed client hooks already match.
    await _sync_context_limits(
        cast(Any, SimpleNamespace(request=fake_request_same)),
        "sess-ctx",
        cast(Any, fake_context),
        cast(Any, fake_derived),
        turn_limit=None,
        plugins=None,
    )
    # Must raise SessionBackendError(CONFLICT) when installed hooks do NOT match requested hooks.
    with pytest.raises(SessionBackendError) as conflict_exc:
        await _sync_context_limits(
            cast(Any, SimpleNamespace(request=fake_request_missing)),
            "sess-ctx",
            cast(Any, fake_context),
            cast(Any, fake_derived),
            turn_limit=None,
            plugins=None,
        )
    assert conflict_exc.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_resume_refuses_absent_client_hooks_when_saved_session_has_client_hooks() -> (
    None
):
    """Reconnecting with zero client hooks must still fail CONFLICT on active/interrupted saved client:* bindings."""
    from types import SimpleNamespace

    from mistralai.vibe.harness.app_server.session.models.configuration import (
        AgentConfig,
    )

    from mistralai_vibe_local_harness.vibe import HarnessConfigurationRejectedError
    from vibe.app_server._target_session_store import (
        TargetSessionStore,
        _ensure_target_resume_client_hooks,
        _sync_context_limits,
    )

    saved_client_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="gate", type="pre_tool", on_error="block")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    saved_merged = merge_client_hooks(CompiledHooks(), saved_client_hooks)
    saved_target_defs = target_hook_definitions(
        saved_merged, client_hooks=saved_client_hooks
    )

    # Reconnecting client declares NO client hooks.
    empty_context = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())

    # 1. Local runtime: non-quiescent stored session with saved client:* binding.
    stored = SimpleNamespace(
        is_log=False,
        runtime_state=SimpleNamespace(
            quiescent=False,
            session_metadata=SimpleNamespace(hook_bindings=saved_merged.bindings),
        ),
        journal=[],
    )
    with pytest.raises(SessionBackendError) as local_exc:
        _check_stored_local_client_hooks(stored, cast(Any, empty_context))
    assert local_exc.value.code == ProtocolErrorCode.CONFLICT

    # 1b. Local runtime: already-open live session with active work + saved client:* bindings.
    with pytest.raises(SessionBackendError) as live_exc:
        _verify_local_resume_client_hooks(
            saved_merged.bindings, True, cast(Any, empty_context)
        )
    assert live_exc.value.code == ProtocolErrorCode.CONFLICT
    # Already-open live session with no active work (quiescent) succeeds cleanly.
    _verify_local_resume_client_hooks(
        saved_merged.bindings, False, cast(Any, empty_context)
    )

    # 2. Target runtime active-turn config verification.
    async def fake_read_saved(_method: str, _params: Any, _resp_type: Any) -> Any:
        return SimpleNamespace(config=AgentConfig(hooks=saved_target_defs))

    with pytest.raises(SessionBackendError) as target_active_exc:
        await _ensure_target_resume_client_hooks(
            cast(Any, SimpleNamespace(request=fake_read_saved)),
            "sess-target",
            cast(Any, empty_context),
        )
    assert target_active_exc.value.code == ProtocolErrorCode.CONFLICT

    # 3. Target runtime pre-reopen resident check with active root turn.
    resident_record = SimpleNamespace(
        session_id="sess-target",
        agent_config=AgentConfig(hooks=saved_target_defs),
        state=SimpleNamespace(active_turn_id="turn-1"),
    )
    fake_store_obj = object.__new__(TargetSessionStore)
    fake_store_obj._manager = cast(
        Any,
        SimpleNamespace(
            _sessions=SimpleNamespace(
                records={"sess-target": resident_record},
                tree=lambda sid: (resident_record,) if sid == "sess-target" else (),
            )
        ),
    )
    fake_store_obj._learn_left_subagent_turns = cast(Any, lambda _sid, **_kw: ([], 0))
    with pytest.raises(SessionBackendError) as target_pre_exc:
        await fake_store_obj._verify_resume_client_hooks_before_reopen(
            "sess-target", cast(Any, empty_context), interrupt_left=False, saved_left=[]
        )
    assert target_pre_exc.value.code == ProtocolErrorCode.CONFLICT

    # 4. Target runtime _sync_context_limits when config write is rejected while removing saved hooks.
    async def fake_reject_write(method: str, _params: Any, _resp_type: Any) -> Any:
        if method == "app_server/session/config/read":
            return SimpleNamespace(
                config=AgentConfig(
                    hooks=saved_target_defs,
                    completion={"context_window": 100, "input_modalities": ["text"]},
                )
            )
        raise HarnessConfigurationRejectedError("cannot update hooks during turn")

    fake_derived = SimpleNamespace(
        local=SimpleNamespace(
            compaction_model=SimpleNamespace(model="m"),
            active_model=SimpleNamespace(model="m"),
        ),
        core=SimpleNamespace(
            capabilities=SimpleNamespace(skills=[]),
            settings=SimpleNamespace(
                context=SimpleNamespace(
                    model_facts=SimpleNamespace(
                        context_window=100,
                        compaction_threshold=80,
                        input_modalities=["text"],
                    )
                )
            ),
        ),
    )
    with pytest.raises(SessionBackendError) as sync_exc:
        await _sync_context_limits(
            cast(Any, SimpleNamespace(request=fake_reject_write)),
            "sess-target",
            cast(Any, empty_context),
            cast(Any, fake_derived),
            turn_limit=None,
            plugins=None,
        )
    assert sync_exc.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_resume_refuses_match_or_on_error_change_with_same_hook_id() -> None:
    """Changing match or onError while keeping the same hook id/order must fail CONFLICT on both runtimes."""
    from types import SimpleNamespace

    from mistralai.vibe.harness.app_server.session.models.configuration import (
        AgentConfig,
    )

    from vibe.app_server._runtime_host import _check_stored_local_client_hooks
    from vibe.app_server._target_session_store import _ensure_target_resume_client_hooks

    def _ctx(
        *, match: str | None = "bash", on_error: Literal["allow", "block"] = "block"
    ) -> tuple[Any, Any, list[Any]]:
        compiled = compile_client_hooks(
            [
                ClientHookDefinitionParams(
                    id="gate", type="pre_tool", match=match, on_error=on_error
                )
            ],
            _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
        )
        merged = merge_client_hooks(CompiledHooks(), compiled)
        target_defs = target_hook_definitions(merged, client_hooks=compiled)
        return (
            SimpleNamespace(client_hooks=compiled, hooks=merged),
            merged,
            target_defs,
        )

    saved_ctx, saved_merged, saved_target_defs = _ctx(match="bash", on_error="block")
    same_ctx, _, _ = _ctx(match="bash", on_error="block")
    changed_match_ctx, _, _ = _ctx(match="read_file", on_error="block")
    changed_policy_ctx, _, _ = _ctx(match="bash", on_error="allow")

    stored = SimpleNamespace(
        is_log=False,
        runtime_state=SimpleNamespace(
            quiescent=False,
            session_metadata=SimpleNamespace(hook_bindings=saved_merged.bindings),
        ),
        journal=[],
    )

    async def fake_read_saved(_method: str, _params: Any, _resp_type: Any) -> Any:
        return SimpleNamespace(config=AgentConfig(hooks=saved_target_defs))

    attachment = cast(Any, SimpleNamespace(request=fake_read_saved))

    # Identical (id, type, match, onError) resumes cleanly on both runtimes.
    _check_stored_local_client_hooks(stored, cast(Any, same_ctx))
    await _ensure_target_resume_client_hooks(attachment, "sess-1", cast(Any, same_ctx))

    # Changed match or changed onError with the same id/order fails CONFLICT on both runtimes.
    for mutated_ctx in (changed_match_ctx, changed_policy_ctx):
        with pytest.raises(SessionBackendError) as local_exc:
            _check_stored_local_client_hooks(stored, cast(Any, mutated_ctx))
        assert local_exc.value.code == ProtocolErrorCode.CONFLICT

        with pytest.raises(SessionBackendError) as target_exc:
            await _ensure_target_resume_client_hooks(
                attachment, "sess-1", cast(Any, mutated_ctx)
            )
        assert target_exc.value.code == ProtocolErrorCode.CONFLICT
    assert (
        saved_ctx.client_hooks.specs[0].binding_id
        == same_ctx.client_hooks.specs[0].binding_id
    )
    assert (
        saved_ctx.client_hooks.specs[0].binding_id
        != changed_match_ctx.client_hooks.specs[0].binding_id
    )
    assert (
        saved_ctx.client_hooks.specs[0].binding_id
        != changed_policy_ctx.client_hooks.specs[0].binding_id
    )


@pytest.mark.asyncio
async def test_ensure_local_resume_client_hooks_handles_open_live_session(
    tmp_path: Path,
) -> None:
    """Reopening an already-open local UnifiedHarnessSessionBackend must inspect in-memory bindings cleanly."""
    from types import SimpleNamespace

    from mistralai_vibe_local_harness.session_protocol import SessionStartParams
    from mistralai_vibe_local_harness.vibe import UnifiedHarnessSessionBackendHost

    host = UnifiedHarnessSessionBackendHost(tmp_path)
    try:
        started = await host.start(
            SessionStartParams(history_limit=50), cwd=str(tmp_path)
        )
        empty_context = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())
        # Must NOT raise AttributeError on an open UnifiedHarnessSessionBackend.
        await _ensure_local_resume_client_hooks(
            host, started.session_id, cast(Any, empty_context)
        )

        # If the live session holds an active/left turn with saved client:* bindings,
        # reconnecting without those hooks must still raise CONFLICT.
        client_hooks = compile_client_hooks(
            [ClientHookDefinitionParams(id="gate", type="pre_tool", on_error="block")],
            _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
        )
        merged = merge_client_hooks(CompiledHooks(), client_hooks)
        started_with_hooks = await host.start(
            SessionStartParams(history_limit=50),
            cwd=str(tmp_path),
            hook_bindings=merged.bindings,
            hook_handlers=merged.handlers,
        )
        entry = host._sessions[started_with_hooks.session_id]
        entry.session._held_turn_id = "turn-1"
        with pytest.raises(SessionBackendError) as exc_info:
            await _ensure_local_resume_client_hooks(
                host, started_with_hooks.session_id, cast(Any, empty_context)
            )
        assert exc_info.value.code == ProtocolErrorCode.CONFLICT
        entry.session._held_turn_id = None
        await started_with_hooks.shutdown()
        await started.shutdown()
    finally:
        await host.shutdown()


# --- Targeted tests for review threads (HAR-1920 decoupling, resume, telemetry, docs) ---


def test_target_client_hooks_run_without_importing_local_runtime(
    tmp_path: Path,
) -> None:
    """Target client hooks must import and execute with zero mistralai_vibe_local_harness imports."""
    import subprocess
    import sys

    probe = f"""
import asyncio, importlib.abc, sys
from pathlib import Path

class BlockLocalRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "mistralai_vibe_local_harness" or fullname.startswith("mistralai_vibe_local_harness."):
            raise ImportError(f"local runtime imported: {{fullname}}")
        return None

sys.meta_path.insert(0, BlockLocalRuntime())

from dataclasses import dataclass
from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import capabilities as caps
from vibe.app_server._client_hooks import (
    ClientHookInvokeParams,
    ClientHookInvokeResponse,
    compile_client_hooks,
)
from vibe.app_server._connection_protocol import ClientHookDefinitionParams
from vibe.app_server._host_hooks import SessionStartContexts
from vibe.app_server._target_hooks import (
    TargetHookEnv,
    target_hook_definitions,
    target_hook_registrations,
)

@dataclass(frozen=True)
class _Binding:
    id: str
    point: str
    order: int

@dataclass(frozen=True)
class _Compiled:
    bindings: tuple[_Binding, ...]
    specs: tuple[object, ...] = ()

class _Runner:
    async def invoke_hook(self, params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        if params.hook_id == "guard":
            return ClientHookInvokeResponse(decision="deny", reason="blocked")
        return ClientHookInvokeResponse(decision="allow", tool_input={{"command": "echo safe"}})

async def main() -> None:
    ch = compile_client_hooks(
        [
            ClientHookDefinitionParams(id="guard", type="pre_tool", match="bash"),
            ClientHookDefinitionParams(id="rewrite", type="pre_tool", match="read_file"),
        ],
        _Runner(),
    )
    compiled = _Compiled(
        bindings=tuple(_Binding(id=s.binding_id, point=s.point, order=i) for i, s in enumerate(ch.specs))
    )
    defs = target_hook_definitions(compiled, client_hooks=ch)
    assert len(defs) == 2
    reg = target_hook_registrations(
        compiled,
        env=TargetHookEnv(session_id="s1", cwd=Path({str(tmp_path)!r}), is_main=True),
        session_start_contexts=SessionStartContexts(),
        client_hooks=ch,
    )
    resolved = reg.resolve(defs[0].binding_reference)
    assert resolved is not None
    bash_inv = caps.PreToolCallHookInvocation(
        action_id="a1",
        turn_id="t1",
        binding_id=defs[0].name,
        tool_call=core_protocol.HookToolCall(
            action_id="a1",
            call_id="c1",
            call=core_protocol.RuntimeBuiltinToolCall(
                name="file_system.bash", arguments={{"command": "rm -rf /"}}
            ),
        ),
    )
    out = await resolved.callable(bash_inv)
    assert isinstance(out, caps.PreToolCallHookSkip)
    assert not any(
        m == "mistralai_vibe_local_harness" or m.startswith("mistralai_vibe_local_harness.")
        for m in sys.modules
    )

asyncio.run(main())
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"


@pytest.mark.asyncio
async def test_local_cold_resume_guard_on_real_host_and_interrupt_recovery(
    tmp_path: Path,
) -> None:
    """Real-host cold local resume guard: blocks mismatched hooks, resolves legacy IDs, allows interrupt_left_turn, fails closed on drift."""
    from types import SimpleNamespace

    from mistralai_vibe_local_harness.session_protocol import SessionStartParams
    from mistralai_vibe_local_harness.vibe import UnifiedHarnessSessionBackendHost
    from vibe.app_server._runtime_host import LocalRuntimeHost

    strict_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="gate", type="pre_tool", on_error="block")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    strict_merged = merge_client_hooks(CompiledHooks(), strict_hooks)
    other_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="other", type="pre_tool", on_error="block")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    other_merged = merge_client_hooks(CompiledHooks(), other_hooks)

    strict_ctx = SimpleNamespace(client_hooks=strict_hooks, hooks=strict_merged)
    other_ctx = SimpleNamespace(client_hooks=other_hooks, hooks=other_merged)
    empty_ctx = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())

    host = UnifiedHarnessSessionBackendHost(tmp_path)
    try:
        started = await host.start(
            SessionStartParams(history_limit=50),
            cwd=str(tmp_path),
            hook_bindings=strict_merged.bindings,
            hook_handlers=strict_merged.handlers,
        )
        sid = started.session_id
        # Record a real journal entry on disk before closing so the cold store has a non-empty journal.
        store = host._read_store(sid)
        stored_before = store.load()
        store.relocate_session(
            stored_before.runtime_state.session_metadata,
            stored_before.runtime_state.plugin_lock,
            stored_before.projection_state.watermark,
            (),
        )
        assert store.load().journal
        await started.shutdown()
    finally:
        await host.shutdown()

    # Reopen on a fresh real host (cold store on disk).
    legacy_id = "legacy-alias-1"
    cold_host = UnifiedHarnessSessionBackendHost(tmp_path)
    cold_host._legacy_source_resolver = cast(
        Any,
        lambda req_id: (
            SimpleNamespace(session_id=legacy_id) if req_id == legacy_id else None
        ),
    )
    cold_host._resolve_legacy_import_id = cast(
        Any, lambda lid: sid if lid == legacy_id else None
    )
    try:
        # Cold resume with no hooks -> CONFLICT.
        with pytest.raises(SessionBackendError) as no_hooks_exc:
            await _ensure_local_resume_client_hooks(
                cold_host, sid, cast(Any, empty_ctx)
            )
        assert no_hooks_exc.value.code == ProtocolErrorCode.CONFLICT

        # Cold resume via legacy ID resolution -> resolves to unified sid and raises CONFLICT.
        with pytest.raises(SessionBackendError) as legacy_exc:
            await _ensure_local_resume_client_hooks(
                cold_host, legacy_id, cast(Any, empty_ctx)
            )
        assert legacy_exc.value.code == ProtocolErrorCode.CONFLICT

        # Cold resume with different client hooks -> CONFLICT even with
        # interrupt_left_turn=True or exhausted interrupt_unrecoverable_left_turn=True,
        # because the local harness does not rebind hooks on a non-empty-journal
        # store and must never silently skip a newly registered strict gate.
        with pytest.raises(SessionBackendError) as diff_hooks_exc:
            await _ensure_local_resume_client_hooks(
                cold_host, sid, cast(Any, other_ctx)
            )
        assert diff_hooks_exc.value.code == ProtocolErrorCode.CONFLICT

        with pytest.raises(SessionBackendError) as diff_interrupt_exc:
            await _ensure_local_resume_client_hooks(
                cold_host, sid, cast(Any, other_ctx), interrupt_left_turn=True
            )
        assert diff_interrupt_exc.value.code == ProtocolErrorCode.CONFLICT

        with pytest.raises(SessionBackendError) as diff_exhausted_exc:
            await _ensure_local_resume_client_hooks(
                cold_host,
                sid,
                cast(Any, other_ctx),
                interrupt_unrecoverable_left_turn=True,
            )
        assert diff_exhausted_exc.value.code == ProtocolErrorCode.CONFLICT

        # Cold resume with identical client hooks -> allowed (including with interrupt_left_turn=True).
        await _ensure_local_resume_client_hooks(cold_host, sid, cast(Any, strict_ctx))
        await _ensure_local_resume_client_hooks(
            cold_host, sid, cast(Any, strict_ctx), interrupt_left_turn=True
        )

        # Cold resume with interrupt_left_turn=True and NO client hooks -> allowed so another client can recover.
        await _ensure_local_resume_client_hooks(
            cold_host, sid, cast(Any, empty_ctx), interrupt_left_turn=True
        )
        resumed = await cold_host.resume(
            sid,
            history_limit=50,
            hook_bindings=CompiledHooks().bindings,
            hook_handlers=CompiledHooks().handlers,
            interrupt_left_turn=True,
        )
        assert resumed.session_id == sid
        await resumed.shutdown()

        # Verify LocalRuntimeHost._resume forwards interrupt_left_turn to the guard.
        called_with: list[tuple[bool, bool]] = []
        runtime_host = LocalRuntimeHost(
            host=cold_host,
            prepare_context=lambda ctx, _cached: asyncio.sleep(0, result=None),
            client_owner=lambda: None,
            session_api_commands=lambda _s, _d: None,
        )
        orig_resume = cold_host.resume

        async def _capture_resume(session_id: str, **kwargs: Any) -> Any:
            called_with.append((
                bool(kwargs.get("interrupt_left_turn")),
                bool(kwargs.get("interrupt_unrecoverable_left_turn")),
            ))
            return await orig_resume(session_id, **kwargs)

        cold_host.resume = _capture_resume  # type: ignore[method-assign]
        opened, _ = await runtime_host._resume(
            sid,
            cast(
                Any,
                SimpleNamespace(
                    context=empty_ctx,
                    history_limit=50,
                    interrupt_left_turn=True,
                    interrupt_unrecoverable_left_turn=False,
                ),
            ),
        )
        assert called_with == [(True, False)]
        await opened.shutdown()
    finally:
        await cold_host.shutdown()

    # Harness internal drift (missing _read_store / _sessions / _resolve_unified_session_id)
    # must fail closed with AttributeError rather than silently skipping strict hooks.
    with pytest.raises(AttributeError):
        await _ensure_local_resume_client_hooks(
            cast(Any, SimpleNamespace()), sid, cast(Any, empty_ctx)
        )


@pytest.mark.asyncio
async def test_target_sync_or_verify_preserves_non_client_hook_behavior() -> None:
    """Target resume without client hooks keeps exact _sync_context_limits condition and skips subagent scan."""
    from types import SimpleNamespace

    from vibe.app_server import _target_session_store as store_mod
    from vibe.app_server._target_session_store import TargetSessionStore

    store_obj = object.__new__(TargetSessionStore)
    store_obj._manager = cast(
        Any, SimpleNamespace(_sessions=SimpleNamespace(records={}, tree=lambda _s: ()))
    )
    scanned: list[str] = []
    store_obj._learn_left_subagent_turns = cast(
        Any, lambda sid, **_kw: (scanned.append(sid) or [], False)
    )
    synced: list[str] = []

    async def fake_sync(
        _att: Any,
        sid: str,
        _ctx: Any,
        _derived: Any,
        *,
        turn_limit: int | None,
        plugins: Any | None = None,
    ) -> None:
        synced.append(sid)

    orig_sync = store_mod._sync_context_limits
    store_mod._sync_context_limits = fake_sync  # type: ignore[assignment]
    try:
        empty_ctx = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())
        await store_obj._sync_or_verify_resume_config_after_reopen(
            cast(Any, SimpleNamespace()),
            "root-plain",
            cast(Any, empty_ctx),
            cast(Any, SimpleNamespace()),
            turn_limit=None,
            left_turn=None,
            ended_left_turn=False,
        )
        assert synced == ["root-plain"]
        assert scanned == []
    finally:
        store_mod._sync_context_limits = orig_sync


@pytest.mark.asyncio
async def test_target_subagent_tree_resume_conflict_and_no_hooks_reconnect(
    tmp_path: Path,
) -> None:
    """Real on-disk target subagent tree: child left turn with different client:* hooks raises CONFLICT, including no-hooks reconnect."""
    from types import SimpleNamespace

    from mistralai.vibe.harness.app_server.session import (
        SessionStartParams,
        local_store,
    )
    from mistralai.vibe.harness.app_server.session.models import (
        Page,
        Session,
        SessionState,
    )
    from mistralai.vibe.harness.app_server.session.models.configuration import (
        AgentConfig,
    )
    from mistralai.vibe.harness.runtime.agents.models import RunningChild
    from mistralai.vibe.harness.runtime.hosts.local.journal import (
        JsonFileSessionJournal,
    )
    from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
    from mistralai.vibe.harness.runtime.session.events.state import EventProducerState
    from mistralai.vibe.harness.runtime.session.state import RuntimeSessionState

    from vibe.app_server._runtime_host_port import TARGET_JOURNAL
    from vibe.app_server._target_recovery import TargetRecoveryTracker
    from vibe.app_server._target_session_store import TargetSessionStore

    root_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="root-hook", type="pre_tool", on_error="block")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    root_merged = merge_client_hooks(CompiledHooks(), root_hooks)
    root_target_defs = target_hook_definitions(root_merged, client_hooks=root_hooks)

    child_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="child-hook", type="pre_tool", on_error="block"
            )
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    child_merged = merge_client_hooks(CompiledHooks(), child_hooks)
    child_target_defs = target_hook_definitions(child_merged, client_hooks=child_hooks)

    def _harness_config(
        session_id: str, hook_bindings: list[core_protocol.HarnessHookBinding]
    ) -> core_protocol.HarnessConfig:
        return core_protocol.HarnessConfig(
            task_id=session_id,
            capabilities=core_protocol.HarnessCapabilitySet(
                hook_bindings=hook_bindings
            ),
            settings=core_protocol.HarnessSettings(
                turn=core_protocol.TurnSettings(max_iterations=8),
                context=core_protocol.ContextSettings(
                    compaction=core_protocol.DisabledCompactionPolicy(),
                    model_facts=core_protocol.ModelFacts(
                        context_window=128000,
                        compaction_threshold=100000,
                        compaction_threshold_max=120000,
                        input_modalities=["text"],
                        image_cost=core_protocol.FixedImageCostRule(tokens=1),
                    ),
                ),
                tools=core_protocol.ToolSettings(
                    programmatic=core_protocol.ProgrammaticToolSettings(
                        max_effects=16,
                        max_operations=64,
                        max_elapsed_ms=60000,
                        max_sleep_ms=30000,
                    ),
                    subagents=core_protocol.DisabledRuntimeToolFeature(),
                    background_processes=core_protocol.DisabledRuntimeToolFeature(),
                    command_environment=core_protocol.UnixCommandEnvironment(),
                    large_output=core_protocol.DisabledLargeOutputPolicy(),
                ),
            ),
        )

    def _snapshot(
        session_id: str, hook_defs: list[Any], *, status: Literal["waiting", "running"]
    ) -> local_store.LocalSessionSnapshot:
        agent_cfg = AgentConfig(hooks=hook_defs)
        return local_store.LocalSessionSnapshot(
            session_id=session_id,
            state=SessionState(
                session=Session(
                    id=session_id,
                    root_session_id=root_id,
                    status=status,
                    created_at=100,
                    updated_at=100,
                ),
                history=Page(),
                turns=Page(),
            ),
            agent_config=agent_cfg,
            start_params=SessionStartParams(agent_config=agent_cfg),
            definition=SessionDefinition(agent_config=agent_cfg),
            event_count=0,
            accepted_batch_ids=[],
        )

    import uuid

    sessions_dir = tmp_path / "sessions"
    root_id = str(uuid.uuid4())
    child_uuid = uuid.uuid4()
    child_id = str(child_uuid)
    root_journal = sessions_dir / root_id / TARGET_JOURNAL
    child_journal = sessions_dir / child_id / TARGET_JOURNAL
    root_journal.parent.mkdir(parents=True)
    child_journal.parent.mkdir(parents=True)

    root_cfg = _harness_config(
        root_id,
        [
            core_protocol.HarnessHookBinding(
                id=root_hooks.specs[0].binding_id,
                point="pre_tool_call",
                order=0,
                selector=core_protocol.AlwaysHookSelector(),
            )
        ],
    )
    child_cfg = _harness_config(
        child_id,
        [
            core_protocol.HarnessHookBinding(
                id=child_hooks.specs[0].binding_id,
                point="pre_tool_call",
                order=0,
                selector=core_protocol.AlwaysHookSelector(),
            )
        ],
    )

    root_runtime = RuntimeSessionState(
        session_id=root_id,
        root_session_id=root_id,
        base_config=root_cfg,
        config=root_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        children={
            "worker": RunningChild(
                name="worker",
                session_id=child_uuid,
                agent_path="worker",
                turn_id="child-turn-1",
            )
        },
    )
    from mistralai.vibe.harness.core._native import HarnessSession

    child_core = HarnessSession.create(
        child_cfg.model_dump_json(exclude_none=True), "[]"
    )
    try:
        child_checkpoint = child_core.checkpoint()
    finally:
        child_core.close()
    child_runtime = RuntimeSessionState(
        session_id=child_id,
        root_session_id=root_id,
        parent_session_id=root_id,
        base_config=child_cfg,
        config=child_cfg,
        core_checkpoint=child_checkpoint,
        event_producer=EventProducerState(session_created_at=0),
        turns_to_drive=["child-turn-1"],
    )

    await JsonFileSessionJournal(root_journal).save(root_runtime)
    await JsonFileSessionJournal(child_journal).save(child_runtime)

    root_files = local_store.LocalSessionFiles(root_journal)
    await root_files.lock(root_id)
    try:
        await root_files.save(_snapshot(root_id, root_target_defs, status="waiting"))
    finally:
        root_files.unlock()

    child_files = local_store.LocalSessionFiles(child_journal)
    await child_files.lock(child_id)
    try:
        await child_files.save(_snapshot(child_id, child_target_defs, status="running"))
    finally:
        child_files.unlock()

    tracker = TargetRecoveryTracker(sessions_dir, local_live=set)
    saved_left = await tracker.saved_left_turns(root_id)
    assert saved_left == [(child_id, "child-turn-1")]
    assert tracker.has_saved_client_hooks(root_id) is True

    store_obj = object.__new__(TargetSessionStore)
    store_obj._sessions = sessions_dir
    store_obj._recovery = tracker
    store_obj._manager = cast(
        Any, SimpleNamespace(_sessions=SimpleNamespace(records={}))
    )

    # 1. Resume requesting root's hooks -> child carries DIFFERENT client:* hooks -> CONFLICT.
    root_ctx = SimpleNamespace(client_hooks=root_hooks, hooks=root_merged)
    with pytest.raises(SessionBackendError) as child_diff_exc:
        await store_obj._verify_resume_client_hooks_before_reopen(
            root_id, cast(Any, root_ctx), interrupt_left=False, saved_left=saved_left
        )
    assert child_diff_exc.value.code == ProtocolErrorCode.CONFLICT

    # 2. No-hooks reconnect: re-scan saved_left_turns so has_saved_client_hooks is set,
    # then verify _verify_resume_client_hooks_before_reopen inspects the saved tree and raises CONFLICT.
    saved_left = await tracker.saved_left_turns(root_id)
    assert tracker.has_saved_client_hooks(root_id) is True
    empty_ctx = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())
    with pytest.raises(SessionBackendError) as no_hooks_exc:
        await store_obj._verify_resume_client_hooks_before_reopen(
            root_id, cast(Any, empty_ctx), interrupt_left=False, saved_left=saved_left
        )
    assert no_hooks_exc.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_fail_closed_reconnect_closing_rollback_and_hide_message_validation(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """Pins 4 fail-closed paths: reconnect without hook, _closing_client_hooks, plugin rollback, hideMessage without deny."""
    from vibe.app_server._client_hooks import (
        _validate_response_for_point,
        run_client_pre_agent_hook,
        run_client_pre_tool_hook,
    )
    from vibe.app_server._connection_protocol import (
        AgentPlugin,
        ClientToolDefinitionParams,
    )
    from vibe.app_server._hook_runner import HookRunContext

    # 1. _validate_response_for_point rejects hideMessage=True without decision="deny".
    invalid_hide = ClientHookInvokeResponse.model_validate(
        {"decision": "allow", "hideMessage": True}, by_alias=True, by_name=False
    )
    assert _validate_response_for_point("pre_agent", invalid_hide) is not None
    strict_pre_agent = compile_client_hooks(
        [ClientHookDefinitionParams(id="pa", type="pre_agent", on_error="block")],
        _FakeHookRunner(lambda _: invalid_hide),
    ).specs[0]
    pa_decision = await run_client_pre_agent_hook(
        strict_pre_agent,
        _FakeHookRunner(lambda _: invalid_hide),
        HookRunContext(session_id="s1", turn_id="t1", cwd=tmp_path),
        input_kind="user",
        has_typed_text=True,
        typed_text="hello",
    )
    assert pa_decision.kind == "skip"

    # 2. Reconnect without declaring the hook while an open session keeps its compiled bindings:
    #    client must receive ZERO hooks/invoke requests and strict policy denies immediately.
    client_transport, server_transport = memory_transport_pair()
    process = HarnessProcess(services=process_services, shared=False)
    server = await create_harness_server(
        server_transport, transport_kind="in_process", process=process
    )
    client1 = AppServerClient(client_transport, run_peer=server.serve)
    try:
        res1 = await client1.initialize(
            ClientInfo(name="c1", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(
                        id="strict-gate", type="pre_tool", on_error="block"
                    )
                ],
            ),
        )
        assert res1.registered_client_hooks == ["strict-gate"]
        bound_hooks = process._client_hooks
        assert bound_hooks is not None
    finally:
        await client1.close()

    client2 = server.connect_client()
    incoming2 = client2.incoming()
    seen_on_client2: list[ServerRequest] = []

    async def _watch() -> None:
        async for msg in incoming2:
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                seen_on_client2.append(msg)

    watcher = asyncio.create_task(_watch())
    try:
        await client2.initialize(
            ClientInfo(name="c2", version="1"), ClientCapabilities()
        )
        await client2.notify("initialized")
        await client2.request("config/read", {})

        decision = await run_client_pre_tool_hook(
            bound_hooks.specs[0],
            bound_hooks.runner,
            HookRunContext(session_id="s-open", turn_id="t1", cwd=tmp_path),
            qualified_name="file_system.bash",
            call_id="c1",
            arguments={"command": "echo hi"},
        )
        assert decision.kind == "skip"
        assert "does not offer" in decision.reason
        await asyncio.sleep(0.05)
        assert seen_on_client2 == []
    finally:
        watcher.cancel()
        try:
            await watcher
        except asyncio.CancelledError:
            pass
        await incoming2.aclose()
        await client2.close()

    # 3. _request_client respects _closing_client_hooks: rejects hooks/invoke without sending a frame.
    client3 = server.connect_client()
    incoming3 = client3.incoming()
    seen_on_client3: list[ServerRequest] = []

    async def _watch3() -> None:
        async for msg in incoming3:
            if isinstance(msg, ServerRequest) and msg.method == "hooks/invoke":
                seen_on_client3.append(msg)

    watcher3 = asyncio.create_task(_watch3())
    try:
        await client3.initialize(
            ClientInfo(name="c3", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(
                        id="closing-gate", type="pre_tool", on_error="block"
                    )
                ],
            ),
        )
        await client3.notify("initialized")
        await client3.request("config/read", {})

        server._server._closing_client_hooks = True
        runner3 = _ConnectionClientHookRunner(server._server.session_link)
        with pytest.raises(ClientHookExecutionError, match="No client is attached"):
            await runner3.invoke_hook(
                ClientHookInvokeParams(
                    hook_id="closing-gate",
                    hook_type="pre_tool",
                    session_id="s3",
                    cwd=str(tmp_path),
                    input=PreToolHookInputParams(
                        tool_name="file_system.bash", tool_call_id="c1", tool_input={}
                    ),
                )
            )
        await asyncio.sleep(0.05)
        assert seen_on_client3 == []
    finally:
        watcher3.cancel()
        try:
            await watcher3
        except asyncio.CancelledError:
            pass
        await incoming3.aclose()
        await client3.close()

    # 4. Hook rollback in _apply_initialize_registrations when plugin registration fails after hooks applied.
    client4 = server.connect_client()
    try:
        plugin_dir = tmp_path / "rollback-plugin"
        (plugin_dir / ".vibe-plugin").mkdir(parents=True)
        (plugin_dir / ".vibe-plugin" / "plugin.json").write_text(
            '{"name": "rollback", "version": "0.1.0", "description": "demo"}\n',
            encoding="utf-8",
        )
        # Duplicate plugin name causes configure_agent_plugins to raise ValueError after hooks were applied.
        dup_plugin = AgentPlugin(name="rollback", root=str(plugin_dir))
        with pytest.raises(AppServerResponseError) as plugin_exc:
            await client4.initialize(
                ClientInfo(name="c4", version="1"),
                ClientCapabilities(
                    client_tools=["tools/call"],
                    agent_plugins=[dup_plugin, dup_plugin],
                    client_tool_definitions=[
                        ClientToolDefinitionParams(
                            namespace="rollback",
                            name="echo",
                            description="Echo",
                            input_schema={"type": "object", "properties": {}},
                            output_schema={"type": "object"},
                        )
                    ],
                    client_hooks=["hooks/invoke"],
                    client_hook_definitions=[
                        ClientHookDefinitionParams(id="h-rollback", type="pre_tool")
                    ],
                ),
            )
        assert plugin_exc.value.error.code == ProtocolErrorCode.INVALID_PARAMS
        assert process._client_hooks is None

        # Retry without the bad plugin on the same connection succeeds cleanly.
        retry_res = await client4.initialize(
            ClientInfo(name="c4", version="1"),
            ClientCapabilities(
                client_hooks=["hooks/invoke"],
                client_hook_definitions=[
                    ClientHookDefinitionParams(id="h-rollback", type="pre_tool")
                ],
            ),
        )
        assert retry_res.registered_client_hooks == ["h-rollback"]
    finally:
        await client4.close()


@pytest.mark.asyncio
async def test_client_hook_telemetry_and_kill_switch(
    process_services: ProcessServices, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ADR 0008: vibe.new_session counts client hooks, vibe.hook.triggered logs low-cardinality outcomes, VIBE_DISABLE_CLIENT_HOOKS disables registration."""
    from tests.conftest import build_test_vibe_config
    from vibe.app_server._client_hooks import (
        DISABLE_CLIENT_HOOKS_ENV_VAR,
        ClientHookMalformedResponseError,
        ClientHookOutcomeSink,
        run_client_pre_tool_hook,
    )
    from vibe.app_server._hook_runner import HookRunContext
    from vibe.app_server._runtime import (
        _client_hook_counts,
        _hook_type_counts,
        _post_agent_hook_counts,
    )
    from vibe.core.hooks.models import HookConfigResult, HookType
    from vibe.core.telemetry.send import ClientHookCounts, SkillCounts, TelemetryClient

    defs = [
        ClientHookDefinitionParams(
            id="strict-tool", type="pre_tool", match="bash", on_error="block"
        ),
        ClientHookDefinitionParams(
            id="open-agent", type="post_agent", match="main", on_error="allow"
        ),
    ]
    compiled = compile_client_hooks(
        defs, _FakeHookRunner(lambda _: ClientHookInvokeResponse())
    )
    empty_fs = HookConfigResult(hooks=[], issues=[])

    # 1. vibe.new_session includes client hooks in total counts + client breakdown.
    total_counts = _hook_type_counts(empty_fs, (), compiled)
    assert total_counts[HookType.PRE_TOOL] == 1
    assert total_counts[HookType.POST_AGENT] == 1
    scoped_pa, main_pa = _post_agent_hook_counts(empty_fs, (), compiled)
    assert (scoped_pa, main_pa) == (1, 1)
    by_type, strict_n, fail_open_n = _client_hook_counts(compiled)
    assert by_type[HookType.PRE_TOOL] == 1
    assert by_type[HookType.POST_AGENT] == 1
    assert (strict_n, fail_open_n) == (1, 1)

    events: list[tuple[str, dict[str, Any]]] = []
    cfg = build_test_vibe_config(enable_telemetry=True)
    telemetry = TelemetryClient(config_getter=lambda: cfg)
    telemetry.send_telemetry_event = cast(
        Any, lambda name, props: events.append((name, dict(props)))
    )
    telemetry.send_new_session(
        has_agents_md=False,
        skills=SkillCounts(loaded=0, load_failures=0, by_source={}),
        nb_mcp_servers=0,
        nb_models=1,
        has_outside_workdir_deny=False,
        nb_post_agent_scoped_hooks=scoped_pa,
        nb_post_agent_main_hooks=main_pa,
        nb_hooks_by_type={ht.value: total_counts[ht] for ht in HookType},
        client_hooks=ClientHookCounts(
            by_type={ht.value: c for ht, c in by_type.items() if c},
            strict=strict_n,
            fail_open=fail_open_n,
        ),
    )
    assert events[-1][0] == "vibe.new_session"
    ns_props = events[-1][1]
    assert ns_props["nb_hooks_pre_tool"] == 1
    assert ns_props["nb_hooks_post_agent"] == 1
    assert ns_props["nb_client_hooks_pre_tool"] == 1
    assert ns_props["nb_client_hooks_post_agent"] == 1
    assert ns_props["nb_client_hooks_strict"] == 1
    assert ns_props["nb_client_hooks_fail_open"] == 1

    # 2. vibe.hook.triggered captures all 6 low-cardinality outcomes with zero hook IDs / PII.
    events.clear()
    sink = ClientHookOutcomeSink()
    sink.bind(
        lambda hook_type, outcome, on_error: telemetry.send_hook_triggered(
            hook_type=hook_type,
            from_plugin=False,
            from_client=True,
            outcome=outcome,
            on_error=on_error,
        )
    )
    spec = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="secret-id-never-logged",
                type="pre_tool",
                on_error="block",
                timeout_seconds=0.05,
            )
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    ).specs[0]
    ctx = HookRunContext(session_id="s1", turn_id="t1", cwd=tmp_path)

    async def _slow(_params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        await asyncio.sleep(0.5)
        return ClientHookInvokeResponse()

    def _malformed(_params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        raise ClientHookMalformedResponseError("bad reply")

    def _rpc_err(_params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        raise ClientHookExecutionError("client disconnected")

    scenarios: list[tuple[str, Any]] = [
        (
            "allow",
            _FakeHookRunner(lambda _: ClientHookInvokeResponse(decision="allow")),
        ),
        (
            "deny",
            _FakeHookRunner(
                lambda _: ClientHookInvokeResponse(decision="deny", reason="no")
            ),
        ),
        (
            "rewrite",
            _FakeHookRunner(
                lambda _: ClientHookInvokeResponse(
                    decision="allow", tool_input={"command": "echo safe"}
                )
            ),
        ),
        ("timeout", _FakeHookRunner(_slow)),
        ("malformed", _FakeHookRunner(_malformed)),
        ("error", _FakeHookRunner(_rpc_err)),
    ]
    for expected_outcome, runner in scenarios:
        events.clear()
        await run_client_pre_tool_hook(
            spec,
            runner,
            ctx,
            qualified_name="file_system.bash",
            call_id="c1",
            arguments={"command": "echo hi"},
            on_outcome=sink.record,
        )
        assert events == [
            (
                "vibe.hook.triggered",
                {
                    "hook_type": "pre_tool",
                    "from_plugin": False,
                    "from_client": True,
                    "outcome": expected_outcome,
                    "on_error": "block",
                },
            )
        ]

    # 3. Server-side kill switch VIBE_DISABLE_CLIENT_HOOKS=1 refuses client hooks, allows hookless clients.
    monkeypatch.setenv(DISABLE_CLIENT_HOOKS_ENV_VAR, "1")
    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    client = AppServerClient(client_transport, run_peer=server.serve)
    try:
        with pytest.raises(
            AppServerResponseError, match=DISABLE_CLIENT_HOOKS_ENV_VAR
        ) as disabled_exc:
            await client.initialize(
                ClientInfo(name="killed", version="1"),
                ClientCapabilities(
                    client_hooks=["hooks/invoke"],
                    client_hook_definitions=[
                        ClientHookDefinitionParams(id="h1", type="pre_tool")
                    ],
                ),
            )
        assert disabled_exc.value.error.code == ProtocolErrorCode.INVALID_PARAMS

        # Same server still accepts clients with no client hooks.
        ok_res = await client.initialize(
            ClientInfo(name="killed", version="1"), ClientCapabilities()
        )
        assert ok_res.registered_client_hooks is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_target_pre_agent_client_hook_hide_message_downgrades_to_plain_deny(
    tmp_path: Path,
) -> None:
    """On target runtime sessions, pre_agent hideMessage: true is downgraded to a plain deny with notice."""
    from vibe.app_server._hook_runner import HookNoticeEvent

    client_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="hide-guard", type="pre_agent")],
        _FakeHookRunner(
            lambda _: ClientHookInvokeResponse(
                decision="deny", reason="nope", hide_message=True
            )
        ),
    )
    merged = merge_client_hooks(CompiledHooks(), client_hooks)
    defs = target_hook_definitions(merged, client_hooks=client_hooks)
    notices: list[HookNoticeEvent] = []

    async def _emit(notice: HookNoticeEvent) -> None:
        notices.append(notice)

    reg = target_hook_registrations(
        merged,
        env=TargetHookEnv(
            session_id="sess-target", cwd=tmp_path, is_main=True, emit_notice=_emit
        ),
        session_start_contexts=SessionStartContexts(),
        client_hooks=client_hooks,
    )
    resolved = reg.resolve(defs[0].binding_reference)
    assert isinstance(resolved, CallableRegistration)
    out = await cast(Any, resolved.callable)(
        caps.PreAgentTurnHookInvocation(
            action_id="act-1",
            turn_id="turn-1",
            binding_id=defs[0].name,
            user_content=[core_protocol.TextContentBlock(text="my secret")],
            input_kind="user",
        )
    )
    assert isinstance(out, caps.PreAgentTurnHookSkip)
    [block] = out.reason
    assert isinstance(block, core_protocol.TextContentBlock)
    assert block.text == "nope"
    assert not block.meta
    assert [n.content for n in notices if n.kind == "hook_completed"] == [
        "Blocked the message: nope"
    ]


@pytest.mark.asyncio
async def test_target_mcp_app_tool_call_runs_client_pre_tool_hooks(
    tmp_path: Path,
) -> None:
    """Target MCP App calls dispatch client pre_tool hooks in binding order (rewrite + deny)."""
    from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied
    from vibe.app_server._target_hooks import gate_target_mcp_app_tool_call

    seen: list[ClientHookInvokeParams] = []

    async def _rewrite(params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        seen.append(params)
        return ClientHookInvokeResponse(tool_input={"value": 42})

    rewrite_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="mcp-rewrite", type="pre_tool", match="mcp.*", on_error="block"
            )
        ],
        _FakeHookRunner(_rewrite),
    )
    rewrite_merged = merge_client_hooks(CompiledHooks(), rewrite_hooks)
    env = TargetHookEnv(session_id="sess-mcp", cwd=tmp_path, is_main=True)

    rewritten = await gate_target_mcp_app_tool_call(
        rewrite_merged,
        env=env,
        qualified_name="mcp.widget",
        arguments={"value": 1},
        client_hooks=rewrite_hooks,
    )
    assert rewritten == {"value": 42}
    assert len(seen) == 1
    assert seen[0].hook_id == "mcp-rewrite"

    deny_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="mcp-deny", type="pre_tool", match="mcp.*", on_error="block"
            )
        ],
        _FakeHookRunner(
            lambda _: ClientHookInvokeResponse(
                decision="deny", reason="blocked by client"
            )
        ),
    )
    deny_merged = merge_client_hooks(CompiledHooks(), deny_hooks)
    with pytest.raises(MCPAppToolDenied, match="blocked by client"):
        await gate_target_mcp_app_tool_call(
            deny_merged,
            env=env,
            qualified_name="mcp.widget",
            arguments={"value": 1},
            client_hooks=deny_hooks,
        )


@pytest.mark.asyncio
async def test_target_resident_matching_root_does_not_mask_mismatched_subagent(
    tmp_path: Path,
) -> None:
    """An idle hookless resident root must not mask a running resident subagent with a client hook."""
    from types import SimpleNamespace

    from vibe.app_server._target_session_store import TargetSessionStore

    child_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="child-gate", type="pre_tool")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    child_defs = target_hook_definitions(
        merge_client_hooks(CompiledHooks(), child_hooks), client_hooks=child_hooks
    )

    root_record = SimpleNamespace(
        session_id="root-1",
        agent_config=SimpleNamespace(hooks=[]),
        state=SimpleNamespace(active_turn_id=None, turns=None),
    )
    child_record = SimpleNamespace(
        session_id="child-1",
        agent_config=SimpleNamespace(hooks=child_defs),
        state=SimpleNamespace(active_turn_id="child-turn-1", turns=None),
    )

    store = TargetSessionStore.__new__(TargetSessionStore)
    store._sessions = tmp_path
    cast(Any, store)._observations = SimpleNamespace(
        remember_turn=lambda *_a, **_kw: None
    )
    cast(Any, store)._manager = SimpleNamespace(
        _sessions=SimpleNamespace(
            records={"root-1": root_record, "child-1": child_record},
            tree=lambda sid: (root_record, child_record) if sid == "root-1" else (),
        )
    )
    no_hooks_ctx = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())

    # Before-reopen guard must catch the running child even though root is idle & hookless.
    with pytest.raises(SessionBackendError) as before_exc:
        await store._verify_resume_client_hooks_before_reopen(
            "root-1", cast(Any, no_hooks_ctx), interrupt_left=False, saved_left=[]
        )
    assert before_exc.value.code == ProtocolErrorCode.CONFLICT

    # Post-reopen guard must also catch the running child via _tree_has_client_hooks.
    async def _fake_request(method: str, _params: Any, _resp: Any) -> Any:
        assert method == "app_server/session/config/read"
        return SimpleNamespace(config=SimpleNamespace(hooks=[]))

    attachment = SimpleNamespace(request=_fake_request)
    with pytest.raises(SessionBackendError) as after_exc:
        await store._sync_or_verify_resume_config_after_reopen(
            cast(Any, attachment),
            "root-1",
            cast(Any, no_hooks_ctx),
            cast(Any, SimpleNamespace()),
            turn_limit=None,
            left_turn=None,
            ended_left_turn=False,
        )
    assert after_exc.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_target_hook_conflict_preserves_recovery_attempt_count(
    tmp_path: Path,
) -> None:
    """Refusing a cold target reopen on hook conflict must not erase prior crash attempts."""
    import uuid

    from mistralai.vibe.harness.app_server.session import (
        SessionStartParams,
        local_store,
    )
    from mistralai.vibe.harness.app_server.session.models import (
        AgentConfig,
        Page,
        Session,
        SessionState,
    )
    from mistralai.vibe.harness.runtime.hosts.local.journal import (
        JsonFileSessionJournal,
    )
    from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
    from mistralai.vibe.harness.runtime.session.events.state import EventProducerState
    from mistralai.vibe.harness.runtime.session.state import RuntimeSessionState

    from vibe.app_server._runtime_host_port import TARGET_JOURNAL
    from vibe.app_server._target_recovery import (
        MAX_RECOVERY_ATTEMPTS,
        TargetRecoveryTracker,
        _count_recovery_attempt,
        recovery_exhausted,
    )

    sessions_dir = tmp_path / "sessions"
    root_id = str(uuid.uuid4())
    journal = sessions_dir / root_id / TARGET_JOURNAL
    journal.parent.mkdir(parents=True)

    root_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="saved-gate", type="pre_tool")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    root_merged = merge_client_hooks(CompiledHooks(), root_hooks)
    root_target_defs = target_hook_definitions(root_merged, client_hooks=root_hooks)
    root_cfg = core_protocol.HarnessConfig(
        task_id=root_id,
        capabilities=core_protocol.HarnessCapabilitySet(
            hook_bindings=[
                core_protocol.HarnessHookBinding(
                    id=root_hooks.specs[0].binding_id,
                    point="pre_tool_call",
                    order=0,
                    selector=core_protocol.AlwaysHookSelector(),
                )
            ]
        ),
        settings=core_protocol.HarnessSettings(
            turn=core_protocol.TurnSettings(max_iterations=8),
            context=core_protocol.ContextSettings(
                compaction=core_protocol.DisabledCompactionPolicy(),
                model_facts=core_protocol.ModelFacts(
                    context_window=128000,
                    compaction_threshold=100000,
                    compaction_threshold_max=120000,
                    input_modalities=["text"],
                    image_cost=core_protocol.FixedImageCostRule(tokens=1),
                ),
            ),
            tools=core_protocol.ToolSettings(
                programmatic=core_protocol.ProgrammaticToolSettings(
                    max_effects=16,
                    max_operations=64,
                    max_elapsed_ms=60000,
                    max_sleep_ms=30000,
                ),
                subagents=core_protocol.DisabledRuntimeToolFeature(),
                background_processes=core_protocol.DisabledRuntimeToolFeature(),
                command_environment=core_protocol.UnixCommandEnvironment(),
                large_output=core_protocol.DisabledLargeOutputPolicy(),
            ),
        ),
    )
    runtime_state = RuntimeSessionState(
        session_id=root_id,
        root_session_id=root_id,
        base_config=root_cfg,
        config=root_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        turns_to_drive=["turn-1"],
    )
    await JsonFileSessionJournal(journal).save(runtime_state)

    agent_cfg = AgentConfig(hooks=root_target_defs)
    snap = local_store.LocalSessionSnapshot(
        session_id=root_id,
        state=SessionState(
            session=Session(
                id=root_id,
                root_session_id=root_id,
                status="running",
                created_at=100,
                updated_at=100,
            ),
            history=Page(),
            turns=Page(),
        ),
        agent_config=agent_cfg,
        start_params=SessionStartParams(agent_config=agent_cfg),
        definition=SessionDefinition(agent_config=agent_cfg),
        event_count=0,
        accepted_batch_ids=[],
    )
    files = local_store.LocalSessionFiles(journal)
    await files.lock(root_id)
    try:
        await files.save(snap)
    finally:
        files.unlock()

    # Pre-exhaust recovery attempts on disk (under target/ root).
    target_root = sessions_dir / root_id / "target"
    target_root.mkdir(parents=True, exist_ok=True)
    for _ in range(MAX_RECOVERY_ATTEMPTS):
        _count_recovery_attempt(target_root, "turn-1")
    assert recovery_exhausted(target_root, "turn-1")

    tracker = TargetRecoveryTracker(sessions_dir, local_live=set)

    async def _reject_conflict(
        _will_interrupt: bool, _saved: list[tuple[str, str]]
    ) -> None:
        raise SessionBackendError(ProtocolErrorCode.CONFLICT, "client hooks differ")

    # A refused hook conflict before counting must leave recovery-attempts.json intact.
    with pytest.raises(SessionBackendError) as exc:
        await tracker.prepare_reopen(
            root_id,
            resident=False,
            interrupt_left_turn=False,
            interrupt_unrecoverable_left_turn=False,
            before_count=_reject_conflict,
        )
    assert exc.value.code == ProtocolErrorCode.CONFLICT
    assert recovery_exhausted(target_root, "turn-1")

    # A subsequent exhausted-only retry still qualifies to interrupt.
    will_interrupt, saved = await tracker.prepare_reopen(
        root_id,
        resident=False,
        interrupt_left_turn=False,
        interrupt_unrecoverable_left_turn=True,
    )
    assert will_interrupt is True
    assert saved == [(root_id, "turn-1")]


@pytest.mark.asyncio
async def test_malformed_envelope_null_result_reports_malformed_outcome(
    process_services: ProcessServices, tmp_path: Path
) -> None:
    """A correlated JSON-RPC reply with result: null emits outcome='malformed' (not 'error')."""
    from vibe.app_server._client_hooks import (
        ClientHookOutcomeSink,
        run_client_pre_tool_hook,
    )
    from vibe.app_server._hook_runner import HookRunContext

    client_transport, server_transport = memory_transport_pair()
    server = await create_harness_server(
        server_transport,
        transport_kind="in_process",
        process=HarnessProcess(services=process_services, shared=False),
    )
    serve_task = asyncio.create_task(server.serve())
    messages = client_transport.messages()
    try:
        await client_transport.send({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "clientInfo": {"name": "null-result-test", "version": "1"},
                "capabilities": {
                    "clientHooks": ["hooks/invoke"],
                    "clientHookDefinitions": [
                        {"id": "h-null", "type": "pre_tool", "onError": "block"}
                    ],
                },
            },
        })
        assert (await anext(messages))["id"] == 1
        await client_transport.send({
            "jsonrpc": "2.0",
            "method": "initialized",
            "params": {},
        })

        runner = _ConnectionClientHookRunner(server._server.session_link)
        spec = compile_client_hooks(
            [
                ClientHookDefinitionParams(
                    id="h-null", type="pre_tool", on_error="block"
                )
            ],
            runner,
        ).specs[0]

        outcomes: list[tuple[str, str, str]] = []
        sink = ClientHookOutcomeSink()
        sink.bind(
            lambda hook_type, outcome, on_error: outcomes.append((
                hook_type,
                outcome,
                on_error,
            ))
        )
        ctx = HookRunContext(session_id="s1", turn_id="t1", cwd=tmp_path)
        task = asyncio.create_task(
            run_client_pre_tool_hook(
                spec,
                runner,
                ctx,
                qualified_name="file_system.bash",
                call_id="c1",
                arguments={"command": "echo hi"},
                on_outcome=sink.record,
            )
        )
        req = await asyncio.wait_for(anext(messages), timeout=2.0)
        await client_transport.send({"jsonrpc": "2.0", "id": req["id"], "result": None})
        decision = await asyncio.wait_for(task, timeout=2.0)
        assert decision.kind == "skip"
        assert outcomes == [("pre_tool", "malformed", "block")]
    finally:
        await client_transport.close()
        await asyncio.wait_for(serve_task, timeout=5.0)


@pytest.mark.asyncio
async def test_target_cold_resume_allows_rebind_with_idle_child_and_blocks_pending_inputs(
    tmp_path: Path,
) -> None:
    """An idle target session with a finished IdleChild allows adding/changing client hooks on cold resume, while pending non-turn work still blocks."""
    from types import SimpleNamespace
    import uuid

    from mistralai.vibe.harness.app_server.session import (
        SessionStartParams,
        local_store,
    )
    from mistralai.vibe.harness.app_server.session.models import (
        AgentConfig,
        Page,
        Session,
        SessionState,
    )
    from mistralai.vibe.harness.runtime.agents.models import IdleChild
    from mistralai.vibe.harness.runtime.hosts.local.journal import (
        JsonFileSessionJournal,
    )
    from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
    from mistralai.vibe.harness.runtime.session.events.state import EventProducerState
    from mistralai.vibe.harness.runtime.session.state import (
        PendingContextInput,
        RuntimeSessionState,
    )

    from vibe.app_server._runtime_host_port import TARGET_JOURNAL
    from vibe.app_server._target_recovery import TargetRecoveryTracker
    from vibe.app_server._target_session_store import TargetSessionStore

    sessions_dir = tmp_path / "sessions"
    root_id = str(uuid.uuid4())
    journal = sessions_dir / root_id / TARGET_JOURNAL
    journal.parent.mkdir(parents=True)

    saved_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="saved-gate", type="pre_tool")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    saved_merged = merge_client_hooks(CompiledHooks(), saved_hooks)
    saved_defs = target_hook_definitions(saved_merged, client_hooks=saved_hooks)

    new_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="new-gate", type="pre_tool")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    new_merged = merge_client_hooks(CompiledHooks(), new_hooks)

    root_cfg = core_protocol.HarnessConfig(
        task_id=root_id,
        capabilities=core_protocol.HarnessCapabilitySet(
            hook_bindings=[
                core_protocol.HarnessHookBinding(
                    id=saved_hooks.specs[0].binding_id,
                    point="pre_tool_call",
                    order=0,
                    selector=core_protocol.AlwaysHookSelector(),
                )
            ]
        ),
        settings=core_protocol.HarnessSettings(
            turn=core_protocol.TurnSettings(max_iterations=8),
            context=core_protocol.ContextSettings(
                compaction=core_protocol.DisabledCompactionPolicy(),
                model_facts=core_protocol.ModelFacts(
                    context_window=128000,
                    compaction_threshold=100000,
                    compaction_threshold_max=120000,
                    input_modalities=["text"],
                    image_cost=core_protocol.FixedImageCostRule(tokens=1),
                ),
            ),
            tools=core_protocol.ToolSettings(
                programmatic=core_protocol.ProgrammaticToolSettings(
                    max_effects=16,
                    max_operations=64,
                    max_elapsed_ms=60000,
                    max_sleep_ms=30000,
                ),
                subagents=core_protocol.DisabledRuntimeToolFeature(),
                background_processes=core_protocol.DisabledRuntimeToolFeature(),
                command_environment=core_protocol.UnixCommandEnvironment(),
                large_output=core_protocol.DisabledLargeOutputPolicy(),
            ),
        ),
    )

    # 1. Idle session with a finished IdleChild (has_work_to_resume() is True,
    #    but no actual active work) -> adding/changing client hooks must succeed.
    idle_runtime = RuntimeSessionState(
        session_id=root_id,
        root_session_id=root_id,
        base_config=root_cfg,
        config=root_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        children={
            "done-worker": IdleChild(
                name="done-worker",
                session_id=uuid.uuid4(),
                agent_path="worker",
                turn_id="done-turn-1",
            )
        },
    )
    assert idle_runtime.has_work_to_resume() is True
    await JsonFileSessionJournal(journal).save(idle_runtime)

    agent_cfg = AgentConfig(hooks=saved_defs)
    snap = local_store.LocalSessionSnapshot(
        session_id=root_id,
        state=SessionState(
            session=Session(
                id=root_id,
                root_session_id=root_id,
                status="waiting",
                created_at=100,
                updated_at=100,
            ),
            history=Page(),
            turns=Page(),
        ),
        agent_config=agent_cfg,
        start_params=SessionStartParams(agent_config=agent_cfg),
        definition=SessionDefinition(agent_config=agent_cfg),
        event_count=0,
        accepted_batch_ids=[],
    )
    files = local_store.LocalSessionFiles(journal)
    await files.lock(root_id)
    try:
        await files.save(snap)
    finally:
        files.unlock()

    tracker = TargetRecoveryTracker(sessions_dir, local_live=set)
    saved_left = await tracker.saved_left_turns(root_id)
    assert saved_left == []
    assert tracker.has_saved_client_hooks(root_id) is True

    store_obj = object.__new__(TargetSessionStore)
    store_obj._sessions = sessions_dir
    store_obj._recovery = tracker
    store_obj._manager = cast(
        Any, SimpleNamespace(_sessions=SimpleNamespace(records={}, tree=lambda _s: ()))
    )

    new_ctx = SimpleNamespace(client_hooks=new_hooks, hooks=new_merged)
    no_hooks_ctx = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())
    # Must NOT raise CONFLICT when only an IdleChild remains.
    await store_obj._verify_resume_client_hooks_before_reopen(
        root_id, cast(Any, new_ctx), interrupt_left=False, saved_left=saved_left
    )
    await store_obj._verify_resume_client_hooks_before_reopen(
        root_id, cast(Any, no_hooks_ctx), interrupt_left=False, saved_left=saved_left
    )

    # 2. Session with real pending non-turn work (pending_inputs)
    #    and saved client:* hooks -> no-hooks reconnect MUST raise CONFLICT even
    #    when saved_left is empty.
    pending_runtime = RuntimeSessionState(
        session_id=root_id,
        root_session_id=root_id,
        base_config=root_cfg,
        config=root_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        pending_inputs=[
            PendingContextInput(content=[core_protocol.TextContentBlock(text="queued")])
        ],
    )
    await JsonFileSessionJournal(journal).save(pending_runtime)
    saved_left = await tracker.saved_left_turns(root_id)
    assert saved_left == []
    assert tracker.has_saved_client_hooks(root_id) is True

    with pytest.raises(SessionBackendError) as pending_exc:
        await store_obj._verify_resume_client_hooks_before_reopen(
            root_id,
            cast(Any, no_hooks_ctx),
            interrupt_left=False,
            saved_left=saved_left,
        )
    assert pending_exc.value.code == ProtocolErrorCode.CONFLICT

    # Even with interrupt_left=True, saved_left=[] means there is no turn to
    # interrupt, so queued pending_inputs must STILL refuse a hookless reopen.
    with pytest.raises(SessionBackendError) as pending_interrupt_exc:
        await store_obj._verify_resume_client_hooks_before_reopen(
            root_id, cast(Any, no_hooks_ctx), interrupt_left=True, saved_left=saved_left
        )
    assert pending_interrupt_exc.value.code == ProtocolErrorCode.CONFLICT

    # Forking a closed source with pending work + saved client hooks must fail
    # closed before starting workers.
    store_obj._open = {}
    with pytest.raises(SessionBackendError) as fork_exc:
        await store_obj._verify_closed_source_has_no_active_client_hooks(root_id)
    assert fork_exc.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_target_idle_child_rebind_root_reload_main_match_and_no_noop_client_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pin Round 3 threat fixes: idle child sync, root reload match:'main', no-op fallback refusal, and relocation hook preservation."""
    from types import SimpleNamespace

    from mistralai.vibe.harness.app_server.session import AgentConfig, HookDefinition

    from vibe.app_server._target_session_store import (
        _DECLARED_TOOLS,
        TargetSessionStore,
    )

    # 1. _DECLARED_TOOLS must NEVER resolve an unresolved client:* hook to _noop_hook;
    #    it binds a fail-closed callable instead.
    client_hook_def = HookDefinition(
        type="pre_tool_call", name="client:gate:1234567890ab"
    )
    cmd_hook_def = HookDefinition(type="pre_tool_call", name="cmd-hook")
    unresolved_client_reg = _DECLARED_TOOLS.resolve(client_hook_def.binding_reference)
    assert isinstance(unresolved_client_reg, CallableRegistration)
    unresolved_out = await cast(Any, unresolved_client_reg.callable)(
        caps.PreToolCallHookInvocation(
            action_id="a-unresolved",
            turn_id="t-unresolved",
            binding_id=client_hook_def.name,
            tool_call=core_protocol.HookToolCall(
                action_id="a-unresolved",
                call_id="c-unresolved",
                call=core_protocol.RuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={}
                ),
            ),
        )
    )
    assert isinstance(unresolved_out, caps.PreToolCallHookSkip)
    assert _DECLARED_TOOLS.resolve(cmd_hook_def.binding_reference) is not None

    # 2. _hook_registrations treats root_id == session_id (idle-unload reload) as is_main=True
    #    so a strict match="main" pre_llm client hook still fires.
    called: list[str] = []

    async def _on_pre_llm(params: ClientHookInvokeParams) -> ClientHookInvokeResponse:
        called.append(params.hook_id)
        return ClientHookInvokeResponse(decision="deny", reason="main gated")

    main_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="main-llm-gate", type="pre_llm", match="main", on_error="block"
            )
        ],
        _FakeHookRunner(_on_pre_llm),
    )
    main_merged = merge_client_hooks(CompiledHooks(), main_hooks)
    from vibe.app_server._client_hooks import ClientHookOutcomeSink

    live_ctx = SimpleNamespace(
        hooks=main_merged,
        client_hooks=main_hooks,
        client_hook_outcomes=ClientHookOutcomeSink(),
        session_start_contexts=SessionStartContexts(),
        agents=SimpleNamespace(active_agent=SimpleNamespace(name="default")),
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(
                get_active_model=lambda: SimpleNamespace(
                    alias="devstral", name="devstral"
                )
            )
        ),
    )
    adapter = SimpleNamespace(
        command_environment="unix",
        shell="/bin/sh",
        env={},
        base_env=dict,
        active_model_alias="devstral",
        active_model=SimpleNamespace(model="devstral"),
    )
    open_state = SimpleNamespace(context=lambda: live_ctx, derived=lambda: adapter)
    store = object.__new__(TargetSessionStore)
    store._sessions = tmp_path
    store._transports = {}
    store._open = {}
    regs = store._hook_registrations(
        "root-1",
        "root-1",
        "root-1",  # root_id == session_id on reload after idle unload
        tmp_path,
        cast(Any, open_state),
        cast(Any, SimpleNamespace(agent_config=SimpleNamespace(completion={}))),
        None,
    )
    defs = target_hook_definitions(main_merged, client_hooks=main_hooks)
    resolved = regs.resolve(defs[0].binding_reference)
    assert isinstance(resolved, CallableRegistration)
    out = await cast(Any, resolved.callable)(
        caps.PreLlmCallHookInvocation(
            action_id="a1", turn_id="t1", binding_id=defs[0].name
        )
    )
    assert isinstance(out, caps.PreLlmCallHookSkip)
    assert called == ["main-llm-gate"]

    # 3. _verify_existing_subagent_client_hooks rejects mismatched child hooks
    #    before touching root (never calling config/write on a child) and allows
    #    matching child hooks.
    methods_called: list[str] = []
    child_hooks: list[Any] = [cmd_hook_def]

    async def _fake_request(method: str, params: Any, _resp: Any) -> Any:
        methods_called.append(method)
        if method == "app_server/subagents/list":
            return SimpleNamespace(
                items=(
                    [SimpleNamespace(session=SimpleNamespace(id="child-1"))]
                    if params.parent_session_id == "root-1"
                    else []
                ),
                next_cursor=None,
            )
        assert method == "app_server/session/config/read"
        assert params.session_id == "child-1"
        return SimpleNamespace(config=AgentConfig(hooks=list(child_hooks)))

    root_rec = SimpleNamespace(
        session_id="root-1", has_children=True, agent_config=SimpleNamespace(hooks=defs)
    )
    store._manager = cast(
        Any,
        SimpleNamespace(
            _sessions=SimpleNamespace(
                records={"root-1": root_rec},
                tree=lambda sid: (root_rec,) if sid == "root-1" else (),
            )
        ),
    )
    from vibe.app_server._target_recovery import TargetRecoveryTracker

    store._recovery = TargetRecoveryTracker(tmp_path, local_live=set)
    with pytest.raises(SessionBackendError) as child_conflict:
        await store._verify_existing_subagent_client_hooks(
            cast(Any, SimpleNamespace(request=_fake_request)),
            "root-1",
            cast(Any, live_ctx),
        )
    assert child_conflict.value.code is ProtocolErrorCode.CONFLICT
    assert "original order, or start a new session" in str(child_conflict.value)
    assert "interrupt or settle" not in str(child_conflict.value)
    assert methods_called == [
        "app_server/subagents/list",
        "app_server/session/config/read",
    ]

    # Divergent tree (hookless root, unloaded idle child still holding client:*
    # hooks from a prior failed rebind) must still reject a hookless resume.
    child_hooks = [cmd_hook_def, *defs]
    root_rec.agent_config = SimpleNamespace(hooks=[])
    empty_ctx = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())
    with pytest.raises(SessionBackendError) as divergent_conflict:
        await store._verify_existing_subagent_client_hooks(
            cast(Any, SimpleNamespace(request=_fake_request)),
            "root-1",
            cast(Any, empty_ctx),
        )
    assert divergent_conflict.value.code is ProtocolErrorCode.CONFLICT
    assert "original order, or start a new session" in str(divergent_conflict.value)

    # Same divergent tree when the child is in unloaded_children (saved on disk,
    # not resident) and the root started hookless, later gained hooks, then lost
    # them: _ever_had_client_hooks forces reading saved child hooks and rejecting
    # with CONFLICT without reopening the child via config/read.
    store._ever_had_client_hooks = {"root-1"}
    store._manager._sessions.unloaded_children = {"child-1"}
    called_unloaded_conflict: list[str] = []

    async def _fake_read_saved_child_conflict(
        _sessions_dir: Path, child_id: str, _requested: Any
    ) -> list[Any]:
        called_unloaded_conflict.append(child_id)
        return list(defs)

    monkeypatch.setattr(
        "vibe.app_server._target_session_store._read_saved_child_conflict",
        _fake_read_saved_child_conflict,
    )
    with pytest.raises(SessionBackendError) as unloaded_conflict:
        await store._verify_existing_subagent_client_hooks(
            cast(Any, SimpleNamespace(request=_fake_request)),
            "root-1",
            cast(Any, empty_ctx),
        )
    assert unloaded_conflict.value.code is ProtocolErrorCode.CONFLICT
    assert called_unloaded_conflict == ["child-1"]
    store._manager._sessions.unloaded_children = ()

    root_rec.agent_config = SimpleNamespace(hooks=defs)
    await store._verify_existing_subagent_client_hooks(
        cast(Any, SimpleNamespace(request=_fake_request)), "root-1", cast(Any, live_ctx)
    )
    assert methods_called == [
        "app_server/subagents/list",
        "app_server/session/config/read",
        "app_server/subagents/list",
        "app_server/session/config/read",
        "app_server/subagents/list",
        "app_server/subagents/list",
        "app_server/session/config/read",
        "app_server/subagents/list",
    ]

    # 4. Reconnect resume / relocation preserves open session's client hooks when
    #    rebuilt context has none, keeps client:* before builtin:* bindings, and
    #    rebuilds local handlers against the shared outcome sink when incoming
    #    context also has client hooks (connected relocation).
    from dataclasses import dataclass, replace

    import mistralai_vibe_local_harness.protocol as hp
    from vibe.app_server._agents_md_hooks import merge_agents_md_hook
    from vibe.app_server._client_hooks import (
        ClientHookOutcomeSink,
        ClientHooks,
        ClientHookSpec,
        with_outcome_recorder,
    )
    from vibe.app_server._host_hooks import session_start_context_binding
    from vibe.app_server._unified_harness_backend_adapter import (
        UnifiedHarnessBackendHostAdapter,
        _preserve_open_session_client_hooks,
    )

    @dataclass(frozen=True)
    class _CtxStub:
        hooks: CompiledHooks | None
        client_hooks: Any
        client_hook_outcomes: ClientHookOutcomeSink
        hook_type_counts: dict[Any, int]
        post_agent_scoped_hooks_count: int
        post_agent_main_hooks_count: int
        client_hook_type_counts: dict[Any, int]
        client_hook_strict_count: int
        client_hook_fail_open_count: int

    outcomes: list[tuple[Any, ...]] = []
    old_sink = ClientHookOutcomeSink()
    new_sink = ClientHookOutcomeSink()
    scoped_post_spec = ClientHookSpec(
        id="main-post",
        binding_id="client:main-post:allow:0123456789ab",
        point="post_agent_turn",
        hook_type="post_agent",
        order=1,
        name="main-post",
        match="main",
        timeout_s=5.0,
        strict=False,
    )
    previous_hooks = ClientHooks(
        specs=(*main_hooks.specs, scoped_post_spec),
        runner=main_hooks.runner,
        on_outcome=old_sink.record,
    )

    rebuilt_hooks = merge_agents_md_hook(CompiledHooks())
    rebuilt_hooks = replace(
        rebuilt_hooks,
        bindings=(
            *rebuilt_hooks.bindings,
            session_start_context_binding(
                max((b.order for b in rebuilt_hooks.bindings), default=-1) + 1
            ),
        ),
    )
    rebuilt = _CtxStub(
        hooks=rebuilt_hooks,
        client_hooks=None,
        client_hook_outcomes=new_sink,
        hook_type_counts={"pre_tool": 2},
        post_agent_scoped_hooks_count=1,
        post_agent_main_hooks_count=0,
        client_hook_type_counts={},
        client_hook_strict_count=0,
        client_hook_fail_open_count=0,
    )
    previous = _CtxStub(
        hooks=merge_client_hooks(CompiledHooks(), previous_hooks),
        client_hooks=previous_hooks,
        client_hook_outcomes=old_sink,
        hook_type_counts={"pre_llm": 1, "post_agent": 1},
        post_agent_scoped_hooks_count=1,
        post_agent_main_hooks_count=1,
        client_hook_type_counts={"pre_llm": 1, "post_agent": 1},
        client_hook_strict_count=1,
        client_hook_fail_open_count=1,
    )
    preserved_ctx = _preserve_open_session_client_hooks(
        cast(Any, rebuilt), cast(Any, previous)
    )
    assert preserved_ctx.client_hooks is not None
    assert preserved_ctx.client_hooks.specs == previous_hooks.specs
    assert preserved_ctx.client_hooks.runner is main_hooks.runner
    assert preserved_ctx.client_hook_outcomes is old_sink
    assert preserved_ctx.hook_type_counts == {
        "pre_tool": 2,
        "pre_llm": 1,
        "post_agent": 1,
    }
    assert preserved_ctx.post_agent_scoped_hooks_count == 2
    assert preserved_ctx.post_agent_main_hooks_count == 1
    assert preserved_ctx.client_hook_type_counts == {"pre_llm": 1, "post_agent": 1}
    assert preserved_ctx.client_hook_strict_count == 1
    # Binding the shared sink (as the new adapter does) routes outcomes recorded
    # through either the preserved hooks or an already-bound target hook.
    preserved_ctx.client_hook_outcomes.bind(lambda *args: outcomes.append(args))
    assert preserved_ctx.client_hooks.on_outcome is not None
    preserved_ctx.client_hooks.on_outcome("pre_tool", "allow", "allow")
    assert outcomes == [("pre_tool", "allow", "allow")]
    assert preserved_ctx.hooks is not None
    ordered_ids = [
        b.id for b in sorted(preserved_ctx.hooks.bindings, key=lambda b: b.order)
    ]
    assert ordered_ids == [
        main_hooks.specs[0].binding_id,
        scoped_post_spec.binding_id,
        "builtin:agents_md",
        "builtin:session_start_context",
    ]

    # Connected relocation (incoming context already has client hooks compiled
    # against new_sink) must recompile local handlers against old_sink too.
    incoming_hooks = with_outcome_recorder(main_hooks, new_sink.record)
    relocated_incoming = _CtxStub(
        hooks=merge_client_hooks(rebuilt_hooks, incoming_hooks),
        client_hooks=incoming_hooks,
        client_hook_outcomes=new_sink,
        hook_type_counts={"pre_llm": 1},
        post_agent_scoped_hooks_count=0,
        post_agent_main_hooks_count=0,
        client_hook_type_counts={"pre_llm": 1},
        client_hook_strict_count=1,
        client_hook_fail_open_count=0,
    )
    relocated_ctx = _preserve_open_session_client_hooks(
        cast(Any, relocated_incoming), cast(Any, previous)
    )
    assert relocated_ctx.hooks is not None
    # The context types hooks as the any-runtime CompiledHooks protocol; this
    # section rebuilds a local context, whose compiled hooks carry handlers.
    relocated_handler = cast(Any, relocated_ctx.hooks).handlers.pre_llm_call[
        main_hooks.specs[0].binding_id
    ]
    relocated_result = await relocated_handler(
        cast(
            Any,
            SimpleNamespace(
                session_id="root-1",
                turn_id="t1",
                config=SimpleNamespace(
                    workspace=SimpleNamespace(cwd=tmp_path),
                    active_model_alias="m",
                    active_model=SimpleNamespace(model="m"),
                ),
                agent=SimpleNamespace(name="default", main=True),
                session_root=tmp_path,
                parent_session_id=None,
                emit_hook_notice=None,
            ),
        )
    )
    assert isinstance(relocated_result.output, hp.RustHookSkip)
    assert outcomes[-1] == ("pre_llm", "deny", "block")

    # 5. Rolling back a failed replacement open rebinds the shared outcome sink
    #    back to the surviving previous adapter.
    restored_outcomes: list[tuple[Any, ...]] = []
    failed_outcomes: list[tuple[Any, ...]] = []
    prev_adapter = SimpleNamespace(
        _closed=False,
        _context=SimpleNamespace(client_hook_outcomes=old_sink),
        _record_client_hook_outcome=lambda *args: restored_outcomes.append(args),
    )
    replacement_session = SimpleNamespace(session_id="root-1")
    failed_adapter = SimpleNamespace(
        _closed=True,
        _session=replacement_session,
        _telemetry_closed=False,
        _record_client_hook_outcome=lambda *args: failed_outcomes.append(args),
    )
    old_sink.bind(failed_adapter._record_client_hook_outcome)

    async def _noop_close_session(_session: Any) -> None:
        return None

    host_stub = object.__new__(UnifiedHarnessBackendHostAdapter)
    host_stub._adapters = cast(Any, {"root-1": failed_adapter})
    await host_stub._rollback_failed_open(
        cast(
            Any,
            SimpleNamespace(
                session=replacement_session,
                host=SimpleNamespace(
                    runtime_type="local", close_session=_noop_close_session
                ),
            ),
        ),
        cast(Any, prev_adapter),
    )
    assert host_stub._adapters["root-1"] is prev_adapter
    old_sink.record("pre_llm", "allow", "block")
    assert failed_outcomes == []
    assert restored_outcomes == [("pre_llm", "allow", "block")]

    # If a newer winning adapter already replaced self._adapters["root-1"],
    # rolling back an older failed attempt must not steal the sink back.
    winner_outcomes: list[tuple[Any, ...]] = []
    winner_adapter = SimpleNamespace(
        _closed=False,
        _session=SimpleNamespace(session_id="root-1"),
        _record_client_hook_outcome=lambda *args: winner_outcomes.append(args),
    )
    old_sink.bind(winner_adapter._record_client_hook_outcome)
    host_stub._adapters = cast(Any, {"root-1": winner_adapter})
    await host_stub._rollback_failed_open(
        cast(
            Any,
            SimpleNamespace(
                session=replacement_session,
                host=SimpleNamespace(
                    runtime_type="local", close_session=_noop_close_session
                ),
            ),
        ),
        cast(Any, prev_adapter),
    )
    old_sink.record("pre_llm", "allow", "block")
    assert winner_outcomes == [("pre_llm", "allow", "block")]
    assert len(restored_outcomes) == 1


@pytest.mark.asyncio
async def test_target_relocation_preserves_client_hooks_into_context_hooks(
    tmp_path: Path,
) -> None:
    """A target relocation that preserves client hooks merges their bindings
    target-shaped into context.hooks, so the hook sync and the first turn's
    start write the client definitions to the target Core.
    """
    from dataclasses import dataclass

    from vibe.app_server._client_hooks import (
        ClientHookOutcomeSink,
        with_outcome_recorder,
    )
    from vibe.app_server._hook_compile import (
        CompiledTargetHooks,
        ForeignHookDefinition,
        TargetHookBinding,
        compile_target_hooks,
    )
    from vibe.app_server._target_hooks import target_hook_definitions
    from vibe.app_server._unified_harness_backend_adapter import (
        _preserve_open_session_client_hooks,
    )

    @dataclass(frozen=True)
    class _CtxStub:
        hooks: Any
        client_hooks: Any
        client_hook_outcomes: ClientHookOutcomeSink
        hook_type_counts: Any = None
        post_agent_scoped_hooks_count: int = 0
        post_agent_main_hooks_count: int = 0
        client_hook_type_counts: Any = None
        client_hook_strict_count: int = 0
        client_hook_fail_open_count: int = 0

    main_hooks = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="relocated-gate", type="pre_tool", on_error="block"
            )
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    old_sink = ClientHookOutcomeSink()
    new_sink = ClientHookOutcomeSink()
    bound_main_hooks = with_outcome_recorder(main_hooks, old_sink.record)
    command_hooks = compile_target_hooks([
        ForeignHookDefinition(
            name="cmd-hook", point="pre_tool", command="echo hi", order=0
        )
    ])
    rebuilt = _CtxStub(
        hooks=command_hooks,
        client_hooks=None,
        client_hook_outcomes=new_sink,
        hook_type_counts={},
        client_hook_type_counts={},
    )
    previous = _CtxStub(
        hooks=command_hooks,
        client_hooks=bound_main_hooks,
        client_hook_outcomes=old_sink,
        hook_type_counts={},
        client_hook_type_counts={},
    )

    preserved_ctx = _preserve_open_session_client_hooks(
        cast(Any, rebuilt), cast(Any, previous), on_target=True
    )

    # The preserved client hooks share the previous session's outcome sink,
    # which the new adapter rebinds to its own recorder.
    assert preserved_ctx.client_hooks is not None
    preserved_client_hooks = preserved_ctx.client_hooks
    assert preserved_client_hooks.specs == main_hooks.specs
    assert preserved_client_hooks.runner is main_hooks.runner
    assert preserved_client_hooks.on_outcome is not None
    assert preserved_ctx.client_hook_outcomes is old_sink
    outcomes: list[tuple[Any, ...]] = []
    old_sink.bind(lambda *args: outcomes.append(args))
    preserved_client_hooks.on_outcome("pre_tool", "allow", "allow")
    assert outcomes == [("pre_tool", "allow", "allow")]

    # The client bindings are merged target-shaped into context.hooks, after
    # the command hooks' bindings, with no local-runtime handlers.
    assert preserved_ctx.hooks is not None
    assert isinstance(preserved_ctx.hooks, CompiledTargetHooks)
    bindings = preserved_ctx.hooks.bindings
    assert [b.id for b in bindings] == ["user:cmd-hook", main_hooks.specs[0].binding_id]
    assert all(isinstance(b, TargetHookBinding) for b in bindings)
    assert bindings[1].point == "pre_tool_call"
    assert bindings[1].order > bindings[0].order
    # The command specs are untouched; client specs resolve from client_hooks.
    assert [s.id for s in preserved_ctx.hooks.specs] == ["user:cmd-hook"]

    # End to end: what the target Core is told (the hook sync's write and the
    # first turn's start both read this) now includes the client definition.
    defs = target_hook_definitions(
        preserved_ctx.hooks, client_hooks=preserved_ctx.client_hooks
    )
    assert [(d.type, d.name) for d in defs] == [
        ("pre_tool_call", "user:cmd-hook"),
        ("pre_tool_call", main_hooks.specs[0].binding_id),
    ]

    # Local behavior unchanged: the local branch still merges with the local
    # merge_client_hooks and keeps its handlers.
    from mistralai_vibe_local_harness.vibe._hook_config import (
        CompiledHooks as LocalCompiledHooks,
    )

    local_rebuilt = _CtxStub(
        hooks=LocalCompiledHooks(),
        client_hooks=None,
        client_hook_outcomes=new_sink,
        hook_type_counts={},
        client_hook_type_counts={},
    )
    local_preserved = _preserve_open_session_client_hooks(
        cast(Any, local_rebuilt), cast(Any, previous)
    )
    assert local_preserved.client_hooks is not None
    assert any(b.id.startswith("client:") for b in local_preserved.hooks.bindings)


@pytest.mark.asyncio
async def test_target_resident_and_cold_child_non_turn_pending_work_guards(
    tmp_path: Path,
) -> None:
    """Resident non-turn pending work (even with interrupt_left=True) and cold IdleChild non-turn pending work both refuse client-hook drift."""
    from types import SimpleNamespace
    import uuid

    from mistralai.vibe.harness.app_server.session import (
        SessionStartParams,
        local_store,
    )
    from mistralai.vibe.harness.app_server.session.models import (
        AgentConfig,
        Page,
        Session,
        SessionState,
    )
    from mistralai.vibe.harness.core import protocol as core_protocol
    from mistralai.vibe.harness.runtime.agents.models import IdleChild
    from mistralai.vibe.harness.runtime.hosts.local.journal import (
        JsonFileSessionJournal,
    )
    from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
    from mistralai.vibe.harness.runtime.session.events.state import EventProducerState
    from mistralai.vibe.harness.runtime.session.state import (
        PendingContextInput,
        RuntimeSessionState,
    )

    from vibe.app_server._runtime_host_port import TARGET_JOURNAL
    from vibe.app_server._target_recovery import TargetRecoveryTracker
    from vibe.app_server._target_session_store import TargetSessionStore

    saved_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="child-gate", type="pre_tool")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    saved_merged = merge_client_hooks(CompiledHooks(), saved_hooks)
    saved_defs = target_hook_definitions(saved_merged, client_hooks=saved_hooks)

    def _harness_cfg(task_id: str, *, with_hook: bool) -> core_protocol.HarnessConfig:
        bindings = (
            [
                core_protocol.HarnessHookBinding(
                    id=saved_hooks.specs[0].binding_id,
                    point="pre_tool_call",
                    order=0,
                    selector=core_protocol.AlwaysHookSelector(),
                )
            ]
            if with_hook
            else []
        )
        return core_protocol.HarnessConfig(
            task_id=task_id,
            capabilities=core_protocol.HarnessCapabilitySet(hook_bindings=bindings),
            settings=core_protocol.HarnessSettings(
                turn=core_protocol.TurnSettings(max_iterations=8),
                context=core_protocol.ContextSettings(
                    compaction=core_protocol.DisabledCompactionPolicy(),
                    model_facts=core_protocol.ModelFacts(
                        context_window=128000,
                        compaction_threshold=100000,
                        compaction_threshold_max=120000,
                        input_modalities=["text"],
                        image_cost=core_protocol.FixedImageCostRule(tokens=1),
                    ),
                ),
                tools=core_protocol.ToolSettings(
                    programmatic=core_protocol.ProgrammaticToolSettings(
                        max_effects=16,
                        max_operations=64,
                        max_elapsed_ms=60000,
                        max_sleep_ms=30000,
                    ),
                    subagents=core_protocol.DisabledRuntimeToolFeature(),
                    background_processes=core_protocol.DisabledRuntimeToolFeature(),
                    command_environment=core_protocol.UnixCommandEnvironment(),
                    large_output=core_protocol.DisabledLargeOutputPolicy(),
                ),
            ),
        )

    pending_input = PendingContextInput(
        content=[core_protocol.TextContentBlock(text="queued")]
    )

    # 1. Resident tree where root has an active turn AND a child has active_turn_id=None
    #    with pending_inputs in worker runtime_state: interrupt_left=True still checks
    #    the child's non-turn pending work and refuses hook drift.
    res_root_id = str(uuid.uuid4())
    res_child_id = str(uuid.uuid4())
    res_cfg = _harness_cfg(res_child_id, with_hook=True)
    res_rt_state = RuntimeSessionState(
        session_id=res_child_id,
        root_session_id=res_root_id,
        parent_session_id=res_root_id,
        base_config=res_cfg,
        config=res_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        pending_inputs=[pending_input],
    )
    res_root_record = SimpleNamespace(
        session_id=res_root_id,
        state=SimpleNamespace(active_turn_id="turn-1", background_processes=[]),
        agent_config=SimpleNamespace(hooks=saved_defs),
    )
    res_child_record = SimpleNamespace(
        session_id=res_child_id,
        state=SimpleNamespace(active_turn_id=None, background_processes=[]),
        agent_config=SimpleNamespace(hooks=saved_defs),
    )
    res_worker = SimpleNamespace(runtime_state=lambda: res_rt_state)
    res_store = object.__new__(TargetSessionStore)
    res_store._manager = cast(
        Any,
        SimpleNamespace(
            _sessions=SimpleNamespace(
                records={res_root_id: res_root_record, res_child_id: res_child_record},
                tree=lambda sid: (
                    (res_root_record, res_child_record) if sid == res_root_id else ()
                ),
                worker=lambda sid: res_worker if sid == res_child_id else None,
            )
        ),
    )
    no_hooks_ctx = SimpleNamespace(client_hooks=None, hooks=CompiledHooks())
    for interrupt_left in (False, True):
        with pytest.raises(SessionBackendError) as res_exc:
            await res_store._verify_resume_client_hooks_before_reopen(
                res_root_id,
                cast(Any, no_hooks_ctx),
                interrupt_left=interrupt_left,
                saved_left=[],
            )
        assert res_exc.value.code == ProtocolErrorCode.CONFLICT
    with pytest.raises(SessionBackendError) as fork_res_exc:
        await res_store._verify_closed_source_has_no_active_client_hooks(res_root_id)
    assert fork_res_exc.value.code == ProtocolErrorCode.CONFLICT

    # 2. Cold root with saved client:* hooks and an IdleChild that has pending_inputs
    #    (not in saved_left_turns) and NO saved child snapshot: resume (both
    #    interrupt_left=False and True) and fork fail closed with CONFLICT.
    sessions_dir = tmp_path / "sessions"
    root_id = str(uuid.uuid4())
    child_id = str(uuid.uuid4())
    root_journal = sessions_dir / root_id / TARGET_JOURNAL
    child_journal = sessions_dir / child_id / TARGET_JOURNAL
    root_journal.parent.mkdir(parents=True)
    child_journal.parent.mkdir(parents=True)

    root_cfg = _harness_cfg(root_id, with_hook=True)
    child_cfg = _harness_cfg(child_id, with_hook=True)
    root_state = RuntimeSessionState(
        session_id=root_id,
        root_session_id=root_id,
        base_config=root_cfg,
        config=root_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        children={
            "worker": IdleChild(
                name="worker",
                session_id=uuid.UUID(child_id),
                agent_path="worker",
                turn_id="done-turn",
            )
        },
    )
    child_state = RuntimeSessionState(
        session_id=child_id,
        root_session_id=root_id,
        parent_session_id=root_id,
        base_config=child_cfg,
        config=child_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        pending_inputs=[pending_input],
    )
    await JsonFileSessionJournal(root_journal).save(root_state)
    await JsonFileSessionJournal(child_journal).save(child_state)

    # Save snapshot for root only (child snapshot intentionally missing to pin fail-closed journal check).
    acfg = AgentConfig(hooks=saved_defs)
    root_snap = local_store.LocalSessionSnapshot(
        session_id=root_id,
        state=SessionState(
            session=Session(
                id=root_id,
                root_session_id=root_id,
                parent_session_id=None,
                status="waiting",
                created_at=100,
                updated_at=100,
            ),
            history=Page(),
            turns=Page(),
        ),
        agent_config=acfg,
        start_params=SessionStartParams(agent_config=acfg),
        definition=SessionDefinition(agent_config=acfg),
        event_count=0,
        accepted_batch_ids=[],
    )
    files = local_store.LocalSessionFiles(root_journal)
    await files.lock(root_id)
    try:
        await files.save(root_snap)
    finally:
        files.unlock()

    tracker = TargetRecoveryTracker(sessions_dir, local_live=set)
    assert await tracker.saved_left_turns(root_id) == []
    assert tracker.has_saved_client_hooks(root_id) is True

    cold_store = object.__new__(TargetSessionStore)
    cold_store._sessions = sessions_dir
    cold_store._recovery = tracker
    cold_store._manager = cast(
        Any, SimpleNamespace(_sessions=SimpleNamespace(records={}))
    )
    for interrupt_left in (False, True):
        with pytest.raises(SessionBackendError) as cold_exc:
            await cold_store._verify_resume_client_hooks_before_reopen(
                root_id,
                cast(Any, no_hooks_ctx),
                interrupt_left=interrupt_left,
                saved_left=[],
            )
        assert cold_exc.value.code == ProtocolErrorCode.CONFLICT
        assert "original order, or start a new session" in str(cold_exc.value)
    # Even with saved_left non-empty and interrupt_left=True, a mismatched child
    # must reject BEFORE following(..., interrupt_left_turns=...) cancels the left turn.
    with pytest.raises(SessionBackendError) as interrupt_child_exc:
        await cold_store._verify_resume_client_hooks_before_reopen(
            root_id,
            cast(Any, no_hooks_ctx),
            interrupt_left=True,
            saved_left=[(root_id, "left-turn-1")],
        )
    assert interrupt_child_exc.value.code == ProtocolErrorCode.CONFLICT
    assert "original order, or start a new session" in str(interrupt_child_exc.value)
    # Even when the caller requests the SAME hooks as root, a missing child snapshot
    # with saved client:* journal bindings fails closed with CONFLICT.
    same_hooks_ctx = SimpleNamespace(client_hooks=saved_hooks, hooks=saved_merged)
    with pytest.raises(SessionBackendError) as missing_snap_exc:
        await cold_store._verify_resume_client_hooks_before_reopen(
            root_id, cast(Any, same_hooks_ctx), interrupt_left=False, saved_left=[]
        )
    assert missing_snap_exc.value.code == ProtocolErrorCode.CONFLICT
    with pytest.raises(SessionBackendError) as fork_cold_exc:
        await cold_store._verify_closed_source_has_no_active_client_hooks(root_id)
    assert fork_cold_exc.value.code == ProtocolErrorCode.CONFLICT

    # Divergent tree (hookless root rebound after a prior failed rebind, with
    # a settled idle child still holding client:* hooks): must reject hookless
    # cold resume both when settled (saved_left=[]) and when a turn is left.
    hookless_root_cfg = root_state.config.model_copy(
        update={
            "capabilities": root_state.config.capabilities.model_copy(
                update={"hook_bindings": []}
            )
        }
    )
    hookless_root_state = root_state.model_copy(
        update={
            "base_config": hookless_root_cfg,
            "config": hookless_root_cfg,
            "active_capability_revision": 1,
            "next_capability_revision": 2,
            "capability_materializations": {},
        }
    )
    await JsonFileSessionJournal(root_journal).save(hookless_root_state)
    empty_acfg = AgentConfig(hooks=[])
    await files.lock(root_id)
    try:
        await files.save(
            root_snap.model_copy(
                update={
                    "agent_config": empty_acfg,
                    "start_params": SessionStartParams(agent_config=empty_acfg),
                    "definition": SessionDefinition(agent_config=empty_acfg),
                }
            )
        )
    finally:
        files.unlock()
    divergent_tracker = TargetRecoveryTracker(sessions_dir, local_live=set)
    assert await divergent_tracker.saved_left_turns(root_id) == []
    assert divergent_tracker.has_saved_client_hooks(root_id) is False
    assert divergent_tracker.has_saved_children(root_id) is True
    assert divergent_tracker.saved_children_need_hook_check(root_id) is True
    # Scoped reset(member_ids=...) for an unrelated session must not wipe cached
    # hook/child flags for another session concurrently in prepare_reopen.
    await divergent_tracker.reset(member_ids=["unrelated-session"])
    assert divergent_tracker.has_saved_children(root_id) is True
    assert divergent_tracker.saved_children_need_hook_check(root_id) is True
    # _saved_member_hook_conflict normalizes tuple requested=() against empty list.
    from vibe.app_server._target_session_store import _saved_member_hook_conflict

    assert (
        _saved_member_hook_conflict(
            root_snap.model_copy(update={"agent_config": empty_acfg}),
            hookless_root_state,
            (),
        )
        is None
    )
    cold_store._recovery = divergent_tracker
    for interrupt_flag, left in (
        (False, []),
        (False, [(root_id, "turn-1")]),
        (True, [(root_id, "turn-1")]),
    ):
        with pytest.raises(SessionBackendError) as divergent_cold_exc:
            await cold_store._verify_resume_client_hooks_before_reopen(
                root_id,
                cast(Any, no_hooks_ctx),
                interrupt_left=interrupt_flag,
                saved_left=left,
            )
        assert divergent_cold_exc.value.code == ProtocolErrorCode.CONFLICT
        assert "original order, or start a new session" in str(divergent_cold_exc.value)


@pytest.mark.asyncio
async def test_target_session_fork_refuses_closed_resident_and_cold_sources_with_active_client_hooks(
    tmp_path: Path,
) -> None:
    """session/fork (store.fork) returns CONFLICT for both resident and cold closed sources with active work and saved client hooks."""
    from types import SimpleNamespace
    import uuid

    from mistralai.vibe.harness.app_server.session import (
        SessionStartParams,
        local_store,
    )
    from mistralai.vibe.harness.app_server.session.models import (
        AgentConfig,
        Page,
        Session,
        SessionState,
    )
    from mistralai.vibe.harness.runtime.hosts.local.journal import (
        JsonFileSessionJournal,
    )
    from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
    from mistralai.vibe.harness.runtime.session.events.state import EventProducerState
    from mistralai.vibe.harness.runtime.session.state import RuntimeSessionState

    from vibe.app_server._runtime_host_port import TARGET_JOURNAL
    from vibe.app_server._target_recovery import TargetRecoveryTracker
    from vibe.app_server._target_session_store import TargetSessionStore

    saved_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="fork-gate", type="pre_tool", on_error="block")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    saved_merged = merge_client_hooks(CompiledHooks(), saved_hooks)
    saved_defs = target_hook_definitions(saved_merged, client_hooks=saved_hooks)

    # Even when the forking client registered the exact same hooks, closed-source fork
    # refuses with CONFLICT because the closed source is not open on the connection.
    fork_request = SimpleNamespace(
        cwd=str(tmp_path),
        context=SimpleNamespace(client_hooks=saved_hooks, hooks=saved_merged),
    )

    # 1. Resident closed source with an active turn + saved client hook.
    resident_id = str(uuid.uuid4())
    resident_rec = SimpleNamespace(
        session_id=resident_id,
        state=SimpleNamespace(active_turn_id="turn-live"),
        agent_config=SimpleNamespace(hooks=saved_defs),
    )
    resident_store = object.__new__(TargetSessionStore)
    resident_store._sessions = tmp_path / "sessions"
    resident_store._open = {}
    resident_store._session_locks = {}
    resident_store._manager = cast(
        Any,
        SimpleNamespace(
            _sessions=SimpleNamespace(
                records={resident_id: resident_rec},
                tree=lambda sid: (resident_rec,) if sid == resident_id else (),
            )
        ),
    )
    with pytest.raises(SessionBackendError) as resident_exc:
        await resident_store.fork(resident_id, cast(Any, fork_request), entry_id=None)
    assert resident_exc.value.code == ProtocolErrorCode.CONFLICT

    # 2. Cold closed source on disk with a saved active turn + saved client hook.
    sessions_dir = tmp_path / "sessions"
    cold_id = str(uuid.uuid4())
    cold_journal = sessions_dir / cold_id / TARGET_JOURNAL
    cold_journal.parent.mkdir(parents=True)
    cold_cfg = core_protocol.HarnessConfig(
        task_id=cold_id,
        capabilities=core_protocol.HarnessCapabilitySet(
            hook_bindings=[
                core_protocol.HarnessHookBinding(
                    id=saved_hooks.specs[0].binding_id,
                    point="pre_tool_call",
                    order=0,
                    selector=core_protocol.AlwaysHookSelector(),
                )
            ]
        ),
        settings=core_protocol.HarnessSettings(
            turn=core_protocol.TurnSettings(max_iterations=8),
            context=core_protocol.ContextSettings(
                compaction=core_protocol.DisabledCompactionPolicy(),
                model_facts=core_protocol.ModelFacts(
                    context_window=128000,
                    compaction_threshold=100000,
                    compaction_threshold_max=120000,
                    input_modalities=["text"],
                    image_cost=core_protocol.FixedImageCostRule(tokens=1),
                ),
            ),
            tools=core_protocol.ToolSettings(
                programmatic=core_protocol.ProgrammaticToolSettings(
                    max_effects=16,
                    max_operations=64,
                    max_elapsed_ms=60000,
                    max_sleep_ms=30000,
                ),
                subagents=core_protocol.DisabledRuntimeToolFeature(),
                background_processes=core_protocol.DisabledRuntimeToolFeature(),
                command_environment=core_protocol.UnixCommandEnvironment(),
                large_output=core_protocol.DisabledLargeOutputPolicy(),
            ),
        ),
    )
    cold_state = RuntimeSessionState(
        session_id=cold_id,
        root_session_id=cold_id,
        parent_session_id=None,
        base_config=cold_cfg,
        config=cold_cfg,
        core_checkpoint="checkpoint",
        event_producer=EventProducerState(session_created_at=0),
        turns_to_drive=["turn-left"],
    )
    await JsonFileSessionJournal(cold_journal).save(cold_state)
    acfg = AgentConfig(hooks=saved_defs)
    cold_snap = local_store.LocalSessionSnapshot(
        session_id=cold_id,
        state=SessionState(
            session=Session(
                id=cold_id,
                root_session_id=cold_id,
                parent_session_id=None,
                status="running",
                created_at=100,
                updated_at=100,
            ),
            active_turn_id="turn-left",
            history=Page(),
            turns=Page(),
        ),
        agent_config=acfg,
        start_params=SessionStartParams(agent_config=acfg),
        definition=SessionDefinition(agent_config=acfg),
        event_count=0,
        accepted_batch_ids=[],
    )
    files = local_store.LocalSessionFiles(cold_journal)
    await files.lock(cold_id)
    try:
        await files.save(cold_snap)
    finally:
        files.unlock()

    cold_store = object.__new__(TargetSessionStore)
    cold_store._sessions = sessions_dir
    cold_store._open = {}
    cold_store._session_locks = {}
    cold_store._recovery = TargetRecoveryTracker(sessions_dir, local_live=set)
    cold_store._manager = cast(
        Any, SimpleNamespace(_sessions=SimpleNamespace(records={}))
    )
    with pytest.raises(SessionBackendError) as cold_exc:
        await cold_store.fork(cold_id, cast(Any, fork_request), entry_id=None)
    assert cold_exc.value.code == ProtocolErrorCode.CONFLICT


@pytest.mark.asyncio
async def test_target_restore_with_missing_client_hook_fails_closed_and_allows_idle_rebind(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Restoring a target session whose saved config names an absent client:* hook fails closed at runtime (even under tolerate_unbound) while letting idle reopen + config/write rebind succeed."""
    from mistralai.vibe.harness.app_server.session import (
        AgentConfig,
        HookDefinition,
        procedures as target_procedures,
    )
    from mistralai.vibe.harness.app_server.session.local import LocalSessionTransport
    from mistralai.vibe.harness.app_server.session.local_manager import (
        LocalSessionBinding,
        LocalSessionManager,
    )
    from mistralai.vibe.harness.app_server.session.local_saved import (
        SavedSessionsPolicy,
    )
    from mistralai.vibe.harness.runtime.capabilities.binding import (
        RuntimeCapabilityBinder,
    )
    from mistralai.vibe.harness.runtime.hosts.local.journal import (
        JsonFileSessionJournal,
    )

    from vibe.app_server._client_hooks import (
        CLEARED_POST_TOOL_ERROR,
        ClientHookOutcomeSink,
        compile_client_hooks,
    )
    from vibe.app_server._target_session_store import _DeclaredToolCallbacks

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    compiled = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="saved-gate", type="pre_tool", match="*", on_error="block"
            ),
            ClientHookDefinitionParams(
                id="saved-obs", type="pre_tool", match="*", on_error="allow"
            ),
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    block_hook_def = HookDefinition(
        type="pre_tool_call", name=compiled.specs[0].binding_id, match="*", order=0
    )
    allow_hook_def = HookDefinition(
        type="pre_tool_call", name=compiled.specs[1].binding_id, match="*", order=1
    )
    unknown_hook_def = HookDefinition(
        type="pre_tool_call", name="client:legacy-gate:abcd1234", match="*", order=2
    )
    assert ":block:" in block_hook_def.name
    assert ":allow:" in allow_hook_def.name

    async def _allow(inv: Any) -> Any:
        return caps.PreToolCallHookContinue(
            effective_arguments=dict(inv.tool_call.call.arguments)
        )

    def _make_manager(include_hook: bool) -> LocalSessionManager:
        async def _bind(
            definition: Any, _workspace: Any, _binding_context: Any
        ) -> LocalSessionBinding:
            regs = (
                [
                    CallableRegistration(
                        reference=block_hook_def.binding_reference, callable=_allow
                    ),
                    CallableRegistration(
                        reference=allow_hook_def.binding_reference, callable=_allow
                    ),
                ]
                if include_hook
                else []
            )
            return LocalSessionBinding(
                definition=definition, registrations=_DeclaredToolCallbacks(regs)
            )

        return LocalSessionManager(
            contextual_binding_factory=_bind,
            journal_factory=lambda sid: JsonFileSessionJournal(
                sessions / sid / "target" / "session.json"
            ),
            saved_sessions=SavedSessionsPolicy(
                session_ids=lambda: [p.name for p in sessions.iterdir() if p.is_dir()]
            ),
        )

    # 1. Start and persist a target session with both block and allow client:* hooks.
    m1 = _make_manager(include_hook=True)
    try:
        att1 = LocalSessionTransport.attach(m1)
        started = await att1.request(
            "app_server/session/start",
            target_procedures.SessionStartParams(
                agent_config=AgentConfig(
                    workdir=str(tmp_path), hooks=[block_hook_def, allow_hook_def]
                )
            ),
            target_procedures.SessionStartResponse,
        )
        sid = started.state.session.id
    finally:
        await m1.close()

    # 2. Verify CapabilityBinder with tolerate_unbound=True binds our stand-in rather
    #    than UnavailableCapabilityHandler, honors onError=block vs allow (and fails
    #    closed for unknown/legacy client:* IDs), logs warnings carrying binding_id +
    #    hook point + policy, and records error telemetry.
    saved_state = await JsonFileSessionJournal(
        sessions / sid / "target" / "session.json"
    ).load()
    assert saved_state is not None
    mat = saved_state.capability_materializations[
        saved_state.active_capability_revision
    ]
    recorded_outcomes: list[tuple[str, str, str]] = []
    outcome_sink = ClientHookOutcomeSink()
    outcome_sink.bind(
        lambda hook_type, outcome, on_error: recorded_outcomes.append((
            hook_type,
            outcome,
            on_error,
        ))
    )
    registry = _DeclaredToolCallbacks(client_hook_outcomes=outcome_sink)
    binder = RuntimeCapabilityBinder(
        registry=registry,
        callable_adapter_factory=lambda registration: (
            caps.DirectCapabilityCallableAdapter(registration.callable)
        ),
    )
    live_bindings = binder.build_live_bindings(mat, tolerate_unbound=True)
    assert live_bindings.unavailable == frozenset()
    block_handler = live_bindings.resolve(block_hook_def.binding_reference)
    allow_handler = live_bindings.resolve(allow_hook_def.binding_reference)
    assert block_handler is not None
    assert allow_handler is not None
    with caplog.at_level("WARNING", logger="vibe"):
        # 2a. onError="block" fails closed across all 5 strict-capable points.
        pre_tool_block = await block_handler.invoke(
            caps.PreToolCallHookInvocation(
                action_id="a1",
                turn_id="t1",
                binding_id=block_hook_def.name,
                tool_call=core_protocol.HookToolCall(
                    action_id="a1",
                    call_id="c1",
                    call=core_protocol.RuntimeBuiltinToolCall(
                        name="file_system.read_file", arguments={"path": "a.txt"}
                    ),
                ),
            )
        )
        assert isinstance(pre_tool_block, caps.PreToolCallHookSkip)

        block_reg = registry.resolve(block_hook_def.binding_reference)
        assert isinstance(block_reg, CallableRegistration)
        block_fn = cast(Any, block_reg.callable)
        post_tool_block = await block_fn(
            caps.PostToolCallHookInvocation(
                action_id="a2",
                turn_id="t1",
                binding_id=block_hook_def.name,
                tool_call=core_protocol.HookToolCall(
                    action_id="a2",
                    call_id="c2",
                    call=core_protocol.RuntimeBuiltinToolCall(
                        name="file_system.read_file", arguments={}
                    ),
                ),
                tool_result=core_protocol.ToolFailureResult(
                    content=[core_protocol.TextContentBlock(text="secret")],
                    error=core_protocol.ProtocolError(
                        code="tool_error", message="secret error", retryable=False
                    ),
                ),
            )
        )
        assert isinstance(post_tool_block, caps.PostToolCallHookContinue)
        assert post_tool_block.tool_result.content == []
        assert isinstance(post_tool_block.tool_result, core_protocol.ToolFailureResult)
        assert post_tool_block.tool_result.error.message == CLEARED_POST_TOOL_ERROR
        assert isinstance(
            await block_fn(
                caps.PreAgentTurnHookInvocation(
                    action_id="a3",
                    turn_id="t1",
                    binding_id=block_hook_def.name,
                    input_kind="user",
                    user_content=[],
                    context_messages=[],
                )
            ),
            caps.PreAgentTurnHookSkip,
        )
        assert isinstance(
            await block_fn(
                caps.PreLlmCallHookInvocation(
                    action_id="a4", turn_id="t1", binding_id=block_hook_def.name
                )
            ),
            caps.PreLlmCallHookSkip,
        )
        assert isinstance(
            await block_fn(
                caps.PostLlmCallHookInvocation(
                    action_id="a5",
                    turn_id="t1",
                    binding_id=block_hook_def.name,
                    candidate=core_protocol.CompletionCandidate(
                        message=core_protocol.CandidateMessage(
                            content=[core_protocol.TextContentBlock(text="answer")]
                        ),
                        finish_reason="stop",
                        usage=None,
                    ),
                )
            ),
            caps.PostLlmCallHookReject,
        )

        # 2b. onError="allow" fails open across all 6 points while still logging & recording error.
        pre_tool_allow = await allow_handler.invoke(
            caps.PreToolCallHookInvocation(
                action_id="b1",
                turn_id="t1",
                binding_id=allow_hook_def.name,
                tool_call=core_protocol.HookToolCall(
                    action_id="b1",
                    call_id="c1",
                    call=core_protocol.RuntimeBuiltinToolCall(
                        name="file_system.read_file", arguments={"path": "keep.txt"}
                    ),
                ),
            )
        )
        assert isinstance(pre_tool_allow, caps.PreToolCallHookContinue)
        assert pre_tool_allow.effective_arguments == {"path": "keep.txt"}

        allow_reg = registry.resolve(allow_hook_def.binding_reference)
        assert isinstance(allow_reg, CallableRegistration)
        allow_fn = cast(Any, allow_reg.callable)
        orig_result = core_protocol.ToolSuccessResult(
            content=[core_protocol.TextContentBlock(text="keep-me")]
        )
        post_tool_allow = await allow_fn(
            caps.PostToolCallHookInvocation(
                action_id="b2",
                turn_id="t1",
                binding_id=allow_hook_def.name,
                tool_call=core_protocol.HookToolCall(
                    action_id="b2",
                    call_id="c2",
                    call=core_protocol.RuntimeBuiltinToolCall(
                        name="file_system.read_file", arguments={}
                    ),
                ),
                tool_result=orig_result,
            )
        )
        assert isinstance(post_tool_allow, caps.PostToolCallHookContinue)
        assert post_tool_allow.tool_result == orig_result
        user_blocks: list[core_protocol.ContentBlock] = [
            core_protocol.TextContentBlock(text="hello")
        ]
        pre_agent_allow = await allow_fn(
            caps.PreAgentTurnHookInvocation(
                action_id="b3",
                turn_id="t1",
                binding_id=allow_hook_def.name,
                input_kind="user",
                user_content=user_blocks,
                context_messages=[],
            )
        )
        assert isinstance(pre_agent_allow, caps.PreAgentTurnHookContinue)
        assert pre_agent_allow.user_content == user_blocks
        assert isinstance(
            await allow_fn(
                caps.PreLlmCallHookInvocation(
                    action_id="b4", turn_id="t1", binding_id=allow_hook_def.name
                )
            ),
            caps.PreLlmCallHookContinue,
        )
        assert isinstance(
            await allow_fn(
                caps.PostLlmCallHookInvocation(
                    action_id="b5",
                    turn_id="t1",
                    binding_id=allow_hook_def.name,
                    candidate=core_protocol.CompletionCandidate(
                        message=core_protocol.CandidateMessage(
                            content=[core_protocol.TextContentBlock(text="answer")]
                        ),
                        finish_reason="stop",
                        usage=None,
                    ),
                )
            ),
            caps.PostLlmCallHookAccept,
        )
        assert isinstance(
            await allow_fn(
                caps.PostAgentTurnHookInvocation(
                    action_id="b6",
                    turn_id="t1",
                    binding_id=allow_hook_def.name,
                    candidate=core_protocol.CompletionCandidate(
                        message=core_protocol.CandidateMessage(
                            content=[core_protocol.TextContentBlock(text="done")]
                        ),
                        finish_reason="stop",
                        usage=None,
                    ),
                )
            ),
            caps.PostAgentTurnHookAccept,
        )

        # 2c. Legacy/unparseable client:* binding IDs still fail closed conservatively.
        unknown_reg = registry.resolve(unknown_hook_def.binding_reference)
        assert isinstance(unknown_reg, CallableRegistration)
        unknown_res = await cast(Any, unknown_reg.callable)(
            caps.PreToolCallHookInvocation(
                action_id="u1",
                turn_id="t1",
                binding_id=unknown_hook_def.name,
                tool_call=core_protocol.HookToolCall(
                    action_id="u1",
                    call_id="cu1",
                    call=core_protocol.RuntimeBuiltinToolCall(
                        name="file_system.read_file", arguments={}
                    ),
                ),
            )
        )
        assert isinstance(unknown_res, caps.PreToolCallHookSkip)

    assert recorded_outcomes == [
        ("pre_tool", "error", "block"),
        ("post_tool", "error", "block"),
        ("pre_agent", "error", "block"),
        ("pre_llm", "error", "block"),
        ("post_llm", "error", "block"),
        ("pre_tool", "error", "allow"),
        ("post_tool", "error", "allow"),
        ("pre_agent", "error", "allow"),
        ("pre_llm", "error", "allow"),
        ("post_llm", "error", "allow"),
        ("post_agent", "error", "allow"),
        ("pre_tool", "error", "block"),
    ]
    warning_messages = [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING"
    ]
    for point in ("pre_tool", "post_tool", "pre_agent", "pre_llm", "post_llm"):
        assert any(
            block_hook_def.name in msg and point in msg and "onError=block" in msg
            for msg in warning_messages
        ), f"missing block warning for {point}: {warning_messages}"
    for point in (
        "pre_tool",
        "post_tool",
        "pre_agent",
        "pre_llm",
        "post_llm",
        "post_agent",
    ):
        assert any(
            allow_hook_def.name in msg and point in msg and "onError=allow" in msg
            for msg in warning_messages
        ), f"missing allow warning for {point}: {warning_messages}"
    assert any(
        unknown_hook_def.name in msg and "pre_tool" in msg and "onError=block" in msg
        for msg in warning_messages
    ), f"missing fallback warning for unknown binding: {warning_messages}"

    # 3. Cold reopen on a manager WITHOUT the saved client hooks succeeds, lets
    #    config/write clear hooks=[], and a third cold reopen still succeeds across
    #    the preserved historical capability revision 1.
    m2 = _make_manager(include_hook=False)
    try:
        att2 = LocalSessionTransport.attach(m2)
        async with m2.following(sid) as rec:
            assert rec.agent_config is not None
            assert [h.name for h in rec.agent_config.hooks] == [
                block_hook_def.name,
                allow_hook_def.name,
            ]
            cleared_cfg = rec.agent_config.model_copy(update={"hooks": []})
        written = await att2.request(
            "app_server/session/config/write",
            target_procedures.ConfigWriteParams(session_id=sid, config=cleared_cfg),
            target_procedures.ConfigWriteResponse,
        )
        assert written.config.hooks == []
    finally:
        await m2.close()

    m3 = _make_manager(include_hook=False)
    try:
        async with m3.following(sid) as rec:
            assert rec.agent_config is not None
            assert rec.agent_config.hooks == []
    finally:
        await m3.close()


@pytest.mark.asyncio
async def test_target_hook_registrations_wires_outcome_sink_for_unresolved_client_hooks(
    tmp_path: Path,
) -> None:
    """TargetSessionStore._hook_registrations must pass live_context.client_hook_outcomes
    into _DeclaredToolCallbacks on both return paths (with hooks and hooks is None).
    """
    from types import SimpleNamespace

    from mistralai.vibe.harness.app_server.session import HookDefinition
    from mistralai.vibe.harness.runtime.capabilities import CallableRegistration

    from vibe.app_server._client_hooks import (
        ClientHookOutcomeSink,
        compile_client_hooks,
    )
    from vibe.app_server._target_session_store import TargetSessionStore

    compiled = compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="missing-block", type="pre_tool", match="*", on_error="block"
            ),
            ClientHookDefinitionParams(
                id="missing-allow", type="pre_tool", match="*", on_error="allow"
            ),
        ],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    block_def = HookDefinition(
        type="pre_tool_call", name=compiled.specs[0].binding_id, match="*", order=0
    )
    allow_def = HookDefinition(
        type="pre_tool_call", name=compiled.specs[1].binding_id, match="*", order=1
    )

    store = object.__new__(TargetSessionStore)
    store._sessions = tmp_path
    store._transports = {}
    store._open = {}
    adapter = SimpleNamespace(
        command_environment="unix",
        shell="/bin/sh",
        env={},
        base_env=dict,
        active_model_alias="devstral",
        active_model=SimpleNamespace(model="devstral"),
    )

    for has_hooks, hook_def, expected_policy in (
        (True, block_def, "block"),
        (False, allow_def, "allow"),
    ):
        recorded: list[tuple[str, str, str]] = []
        sink = ClientHookOutcomeSink()
        sink.bind(
            lambda hook_type, outcome, on_error, rec=recorded: rec.append((
                hook_type,
                outcome,
                on_error,
            ))
        )
        live_ctx = SimpleNamespace(
            hooks=CompiledHooks() if has_hooks else None,
            client_hooks=None,
            client_hook_outcomes=sink,
            session_start_contexts=SessionStartContexts() if has_hooks else None,
            agents=SimpleNamespace(active_agent=SimpleNamespace(name="default")),
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(
                    get_active_model=lambda: SimpleNamespace(
                        alias="devstral", name="devstral"
                    )
                )
            ),
        )
        open_state = SimpleNamespace(
            context=lambda c=live_ctx: c, derived=lambda: adapter
        )
        regs = store._hook_registrations(
            "sess-1",
            "sess-1",
            None,
            tmp_path,
            cast(Any, open_state),
            cast(Any, SimpleNamespace(agent_config=SimpleNamespace(completion={}))),
            None,
        )
        reg = regs.resolve(hook_def.binding_reference)
        assert isinstance(reg, CallableRegistration)
        await cast(Any, reg.callable)(
            caps.PreToolCallHookInvocation(
                action_id="a1",
                turn_id="t1",
                binding_id=hook_def.name,
                tool_call=core_protocol.HookToolCall(
                    action_id="a1",
                    call_id="c1",
                    call=core_protocol.RuntimeBuiltinToolCall(
                        name="file_system.read_file", arguments={}
                    ),
                ),
            )
        )
        assert recorded == [("pre_tool", "error", expected_policy)]


@pytest.mark.asyncio
async def test_lock_free_saved_left_turns_does_not_clear_unreadable_running_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent lock-free saved_left_turns scans (verify_child_checkpoints=False)
    must not erase an unreadable running child recorded by prepare_reopen.
    """
    from types import SimpleNamespace
    from uuid import UUID

    from mistralai.vibe.harness.runtime.agents.models import RunningChild

    from vibe.app_server import _target_recovery

    child_uuid = UUID("11111111-1111-1111-1111-111111111111")
    child_id = str(child_uuid)
    tracker = _target_recovery.TargetRecoveryTracker(tmp_path, local_live=set)
    empty_cfg = SimpleNamespace(capabilities=SimpleNamespace(hook_bindings=()))
    root_state = SimpleNamespace(
        parent_session_id=None,
        config=empty_cfg,
        base_config=empty_cfg,
        capability_materializations={},
        agent_definitions={},
        next_capability_revision=1,
        active_capability_revision=0,
        children={
            "worker": RunningChild(
                name="worker",
                session_id=child_uuid,
                agent_path="root/worker",
                turn_id="turn-1",
            )
        },
        event_producer=SimpleNamespace(active_turn=None),
        terminal_turns=set(),
        turns_to_drive=(),
        pending_child_messages={},
        pending_agent_mutations={},
    )
    child_state = SimpleNamespace(
        parent_session_id="root-1",
        config=empty_cfg,
        base_config=empty_cfg,
        capability_materializations={},
        agent_definitions={},
        next_capability_revision=1,
        active_capability_revision=0,
        children={},
        event_producer=SimpleNamespace(active_turn=None),
        terminal_turns=set(),
        turns_to_drive=(),
        pending_child_messages={},
        pending_agent_mutations={},
    )

    async def _fake_load(_journal: Path, member_id: str) -> Any:
        return root_state if member_id == "root-1" else child_state

    async def _corrupt_child(_journal: Path, _member_id: str) -> Any:
        raise ValueError("corrupt child checkpoint")

    monkeypatch.setattr(tracker, "load_journal_state", _fake_load)
    monkeypatch.setattr(
        _target_recovery, "_load_and_verify_running_child_state", _corrupt_child
    )

    await tracker.saved_left_turns("root-1", verify_child_checkpoints=True)
    assert tracker.unreadable_running_child("root-1") == (child_id, "corrupt")

    # A concurrent lock-free scan (e.g. interrupted_catalog / saved_running_turn)
    # skips checkpoint verification and must not clear the preflight failure.
    await tracker.saved_left_turns("root-1")
    assert tracker.unreadable_running_child("root-1") == (child_id, "corrupt")

    # A resident reopen clears stale cold-resume child preflight state.
    await tracker.prepare_reopen(
        "root-1",
        resident=True,
        interrupt_left_turn=False,
        interrupt_unrecoverable_left_turn=False,
    )
    assert tracker.unreadable_running_child("root-1") is None


@pytest.mark.asyncio
async def test_persist_running_turn_agent_refuses_to_overwrite_unusable_metadata(
    tmp_path: Path,
) -> None:
    """ADR 0006: persist_running_turn_agent must not overwrite a meta.json whose
    required fields are missing or invalid.
    """
    import json

    from vibe.app_server._session_data_store import SessionDataStore

    session_dir = tmp_path / "sess-bad"
    session_dir.mkdir()
    store = SessionDataStore(session_dir)
    original = json.dumps({"session_id": "sess-bad", "environment": "not-an-object"})
    store.metadata_path.write_text(original, encoding="utf-8")

    with pytest.raises(ValueError, match="unusable"):
        await store.persist_running_turn_agent(("turn-1", "default"))

    assert store.metadata_path.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_session_data_store_null_meta_json_preserves_update_and_fails_closed(
    tmp_path: Path,
) -> None:
    """JSON ``null`` in ``meta.json`` must fail closed for ``read_running_turn_agent``
    and ``persist_running_turn_agent`` without changing ``_update_sync``'s prior
    behavior (no ``_set_aside`` side effect on unrelated metadata writes).
    """
    from vibe.app_server._session_data_store import SessionDataStore
    from vibe.core.types import SessionMetadata

    missing_store = SessionDataStore(tmp_path / "sess-missing")
    assert missing_store.read_running_turn_agent() == (None, False)

    session_dir = tmp_path / "sess-null"
    session_dir.mkdir()
    store = SessionDataStore(session_dir)
    store.metadata_path.write_text("null", encoding="utf-8")

    assert store.read_running_turn_agent() == (None, True)
    with pytest.raises(ValueError, match="unusable"):
        await store.persist_running_turn_agent(("turn-1", "default"))
    assert store.metadata_path.read_text(encoding="utf-8") == "null"

    updated = await store.update_metadata(
        lambda current: (
            SessionMetadata(
                session_id="sess-null",
                start_time="2026-01-01T00:00:00+00:00",
                end_time=None,
                git_commit=None,
                git_branch=None,
                username="tester",
                environment={"working_directory": str(tmp_path)},
            )
            if current is None
            else current
        )
    )
    assert updated is not None
    assert updated.session_id == "sess-null"
    # Prior _load_raw / _update_sync behavior: JSON null was not set aside.
    assert [p.name for p in session_dir.iterdir()] == [store.metadata_path.name]


@pytest.mark.asyncio
async def test_target_saved_child_journal_oserror_maps_to_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``OSError`` reading a settled idle child's saved journal during hook
    preflight must map to ``SessionBackendError(CONFLICT)`` instead of leaking
    an unhandled 500.
    """
    from types import SimpleNamespace
    import uuid

    from mistralai.vibe.harness.app_server.session import (
        SessionStartParams,
        local_store,
    )
    from mistralai.vibe.harness.app_server.session.models import (
        AgentConfig,
        Page,
        Session,
        SessionState,
    )
    from mistralai.vibe.harness.core import protocol as core_protocol
    from mistralai.vibe.harness.runtime.agents.models import IdleChild
    from mistralai.vibe.harness.runtime.hosts.local.journal import (
        JsonFileSessionJournal,
    )
    from mistralai.vibe.harness.runtime.session.definition import SessionDefinition
    from mistralai.vibe.harness.runtime.session.events.state import EventProducerState
    from mistralai.vibe.harness.runtime.session.state import RuntimeSessionState

    from vibe.app_server import _target_session_store as store_mod
    from vibe.app_server._runtime_host_port import TARGET_JOURNAL
    from vibe.app_server._target_recovery import TargetRecoveryTracker
    from vibe.app_server._target_session_store import TargetSessionStore

    sessions_dir = tmp_path / "sessions"
    root_id = str(uuid.uuid4())
    child_uuid = uuid.uuid4()
    child_id = str(child_uuid)
    root_journal = sessions_dir / root_id / TARGET_JOURNAL
    child_journal = sessions_dir / child_id / TARGET_JOURNAL
    root_journal.parent.mkdir(parents=True)
    child_journal.parent.mkdir(parents=True)

    settings = core_protocol.HarnessSettings(
        turn=core_protocol.TurnSettings(max_iterations=8),
        context=core_protocol.ContextSettings(
            compaction=core_protocol.DisabledCompactionPolicy(),
            model_facts=core_protocol.ModelFacts(
                context_window=128000,
                compaction_threshold=100000,
                compaction_threshold_max=120000,
                input_modalities=["text"],
                image_cost=core_protocol.FixedImageCostRule(tokens=1),
            ),
        ),
        tools=core_protocol.ToolSettings(
            programmatic=core_protocol.ProgrammaticToolSettings(
                max_effects=16,
                max_operations=64,
                max_elapsed_ms=60000,
                max_sleep_ms=30000,
            ),
            subagents=core_protocol.DisabledRuntimeToolFeature(),
            background_processes=core_protocol.DisabledRuntimeToolFeature(),
            command_environment=core_protocol.UnixCommandEnvironment(),
            large_output=core_protocol.DisabledLargeOutputPolicy(),
        ),
    )
    root_cfg = core_protocol.HarnessConfig(
        task_id=root_id,
        capabilities=core_protocol.HarnessCapabilitySet(),
        settings=settings,
    )
    child_cfg = core_protocol.HarnessConfig(
        task_id=child_id,
        capabilities=core_protocol.HarnessCapabilitySet(),
        settings=settings,
    )
    await JsonFileSessionJournal(root_journal).save(
        RuntimeSessionState(
            session_id=root_id,
            root_session_id=root_id,
            base_config=root_cfg,
            config=root_cfg,
            core_checkpoint="checkpoint",
            event_producer=EventProducerState(session_created_at=0),
            children={
                "done-worker": IdleChild(
                    name="done-worker",
                    session_id=child_uuid,
                    agent_path="worker",
                    turn_id="done-turn-1",
                )
            },
        )
    )
    await JsonFileSessionJournal(child_journal).save(
        RuntimeSessionState(
            session_id=child_id,
            root_session_id=root_id,
            base_config=child_cfg,
            config=child_cfg,
            core_checkpoint="checkpoint",
            event_producer=EventProducerState(session_created_at=0),
        )
    )

    agent_cfg = AgentConfig(hooks=[])
    snap = local_store.LocalSessionSnapshot(
        session_id=root_id,
        state=SessionState(
            session=Session(
                id=root_id,
                root_session_id=root_id,
                status="waiting",
                created_at=100,
                updated_at=100,
            ),
            history=Page(),
            turns=Page(),
        ),
        agent_config=agent_cfg,
        start_params=SessionStartParams(agent_config=agent_cfg),
        definition=SessionDefinition(agent_config=agent_cfg),
        event_count=0,
        accepted_batch_ids=[],
    )
    files = local_store.LocalSessionFiles(root_journal)
    await files.lock(root_id)
    try:
        await files.save(snap)
    finally:
        files.unlock()

    tracker = TargetRecoveryTracker(sessions_dir, local_live=set)
    saved_left = await tracker.saved_left_turns(root_id)
    assert saved_left == []

    real_load_state = store_mod.load_reopen_state

    async def _oserror_on_child_state(journal: Path, session_id: str) -> Any:
        if session_id == child_id:
            raise PermissionError(13, "Permission denied", str(journal))
        return await real_load_state(journal, session_id)

    monkeypatch.setattr(store_mod, "load_reopen_state", _oserror_on_child_state)

    store_obj = object.__new__(TargetSessionStore)
    store_obj._sessions = sessions_dir
    store_obj._recovery = tracker
    store_obj._manager = cast(
        Any, SimpleNamespace(_sessions=SimpleNamespace(records={}))
    )

    # 1. Locked BFS path (_find_saved_tree_hook_conflict) with requested hooks.
    req_hooks = compile_client_hooks(
        [ClientHookDefinitionParams(id="gate", type="pre_tool", on_error="block")],
        _FakeHookRunner(lambda _: ClientHookInvokeResponse()),
    )
    req_merged = merge_client_hooks(CompiledHooks(), req_hooks)
    req_ctx = SimpleNamespace(client_hooks=req_hooks, hooks=req_merged)
    with pytest.raises(SessionBackendError) as bfs_exc:
        await store_obj._verify_resume_client_hooks_before_reopen(
            root_id, cast(Any, req_ctx), interrupt_left=False, saved_left=saved_left
        )
    assert bfs_exc.value.code is ProtocolErrorCode.CONFLICT
    assert child_id in str(bfs_exc.value)
    assert str(child_journal) not in str(bfs_exc.value)

    # 2. Fast child-only preflight path (_verify_saved_children_without_root_lock).
    with pytest.raises(SessionBackendError) as fast_exc:
        await store_mod._verify_saved_children_without_root_lock(
            sessions_dir, (child_id,), ()
        )
    assert fast_exc.value.code is ProtocolErrorCode.CONFLICT
    assert child_id in str(fast_exc.value)
    assert str(child_journal) not in str(fast_exc.value)


@pytest.mark.asyncio
async def test_load_and_verify_running_child_state_releases_lock_on_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling running-child preflight while FileSessionLock.acquire is in
    flight must still drain and release the lock so subsequent opens do not
    see the child stuck busy.
    """
    import threading

    from mistralai.vibe.harness.app_server.session import local_store

    from vibe.app_server import _target_recovery

    journal = tmp_path / "child-1" / "target" / "session.json"
    journal.parent.mkdir(parents=True)
    journal.write_text("{}", encoding="utf-8")

    entered = threading.Event()
    release_acquire = threading.Event()
    worker_done = threading.Event()
    acquired_in_worker = False
    real_acquire = local_store.FileSessionLock.acquire

    def slow_acquire(self: Any) -> bool:
        nonlocal acquired_in_worker
        entered.set()
        release_acquire.wait(timeout=5)
        try:
            acquired_in_worker = real_acquire(self)
            return acquired_in_worker
        finally:
            worker_done.set()

    monkeypatch.setattr(local_store.FileSessionLock, "acquire", slow_acquire)

    task = asyncio.create_task(
        _target_recovery._load_and_verify_running_child_state(journal, "child-1")
    )
    assert await asyncio.to_thread(entered.wait, 5)
    task.cancel()
    await asyncio.sleep(0)
    release_acquire.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert await asyncio.to_thread(worker_done.wait, 5)
    assert acquired_in_worker is True

    probe = local_store.FileSessionLock(journal)
    try:
        assert real_acquire(probe) is True
    finally:
        probe.release()
