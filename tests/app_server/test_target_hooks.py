from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import shlex
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from typing import Any, cast

from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import capabilities as caps
from mistralai.vibe.harness.runtime.capabilities.registrations import (
    CallableRegistration,
)
import pytest

from mistralai_vibe_local_harness.vibe._runtime_config import LocalRuntimeAdapterConfig
from vibe.app_server._hook_compile import (
    CompiledTargetHooks as CompiledHooks,
    ForeignHookDefinition,
    compile_target_hooks as compile_foreign_hooks,
    session_start_context_target_binding as session_start_context_binding,
)
from vibe.app_server._hook_runner import INJECTED_META_KEY
from vibe.app_server._host_hooks import SessionStartContexts
from vibe.app_server._runtime_host_port import context_capabilities
from vibe.app_server._target_hooks import (
    TargetHookEnv,
    resolve_target_hook_callable,
    target_hook_definitions,
    target_hook_registrations,
)


def _python_cmd(code: str) -> str:
    return shlex.join([sys.executable, "-c", code])


def _resolve_hook(
    hooks: CompiledHooks,
    env: TargetHookEnv,
    contexts: SessionStartContexts | None = None,
) -> tuple[str, Any]:
    defn = target_hook_definitions(hooks)[0]
    reg = target_hook_registrations(
        hooks, env=env, session_start_contexts=contexts or SessionStartContexts()
    ).resolve(defn.binding_reference)
    assert isinstance(reg, CallableRegistration)
    return defn.name, cast(Any, reg.callable)


@pytest.mark.asyncio
async def test_pre_agent_context_turn_and_active_model(tmp_path: Path) -> None:
    assert context_capabilities("target").foreign_hooks is True
    seen = tmp_path / "payload.json"
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="inspect-context",
            point="pre_agent",
            order=1,
            command=_python_cmd(
                f"import sys; from pathlib import Path; "
                f"Path({str(seen)!r}).write_text(sys.stdin.read()); print('{{}}')"
            ),
        )
    ])
    env = TargetHookEnv(
        session_id="sess-1",
        cwd=tmp_path,
        is_main=True,
        active_model="devstral-small",
        command_environment="unix",
        shell="/bin/zsh",
        shell_env={"FOO": "bar"},
    )
    ctx = env.run_context("turn-1")
    assert (ctx.active_model, ctx.command_environment, ctx.shell, ctx.shell_env) == (
        "devstral-small",
        "unix",
        "/bin/zsh",
        {"FOO": "bar"},
    )
    name, fn = _resolve_hook(hooks, env)
    out = await fn(
        caps.PreAgentTurnHookInvocation(
            action_id="act-1",
            turn_id="turn-1",
            binding_id=name,
            user_content=[],
            input_kind="context",
            context_messages=[
                core_protocol.HookContextMessage(
                    content=[core_protocol.TextContentBlock(text="subagent result")]
                )
            ],
        )
    )
    assert isinstance(out, caps.PreAgentTurnHookContinue)
    payload = json.loads(seen.read_text(encoding="utf-8"))
    assert payload["input_kind"] == "context"
    assert payload["context"] == "subagent result"


@pytest.mark.asyncio
async def test_pre_agent_hide_message_is_a_plain_deny_on_a_target_session(
    tmp_path: Path,
) -> None:
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="guard",
            point="pre_agent",
            order=1,
            command=_python_cmd(
                "import json; print(json.dumps({'decision': 'deny', 'reason': 'nope', "
                "'hook_specific_output': {'hide_message': True}}))"
            ),
        )
    ])
    notices: list[Any] = []

    async def emit(notice: Any) -> None:
        notices.append(notice)

    env = TargetHookEnv(
        session_id="sess-1", cwd=tmp_path, is_main=True, emit_notice=emit
    )
    name, fn = _resolve_hook(hooks, env)

    out = await fn(
        caps.PreAgentTurnHookInvocation(
            action_id="act-1",
            turn_id="turn-1",
            binding_id=name,
            user_content=[core_protocol.TextContentBlock(text="my key")],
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
async def test_session_start_context_only_on_main_session(tmp_path: Path) -> None:
    hooks = replace(
        compile_foreign_hooks([]), bindings=(session_start_context_binding(1),)
    )
    contexts = SessionStartContexts()
    contexts.set("sess-1", asyncio.create_task(asyncio.sleep(0, result="extra ctx")))

    name, sub_fn = _resolve_hook(
        hooks, TargetHookEnv(session_id="sess-1", cwd=tmp_path, is_main=False), contexts
    )
    sub_out = await sub_fn(
        caps.PreAgentTurnHookInvocation(
            action_id="act-1",
            turn_id="turn-1",
            binding_id=name,
            user_content=[core_protocol.TextContentBlock(text="hello")],
        )
    )
    assert isinstance(sub_out, caps.PreAgentTurnHookContinue)
    assert len(sub_out.user_content) == 1

    name, main_fn = _resolve_hook(
        hooks, TargetHookEnv(session_id="sess-1", cwd=tmp_path, is_main=True), contexts
    )
    main_out = await main_fn(
        caps.PreAgentTurnHookInvocation(
            action_id="act-2",
            turn_id="turn-1",
            binding_id=name,
            user_content=[core_protocol.TextContentBlock(text="hello")],
        )
    )
    assert isinstance(main_out, caps.PreAgentTurnHookContinue)
    assert len(main_out.user_content) == 2
    added = main_out.user_content[1]
    assert isinstance(added, core_protocol.TextContentBlock)
    assert added.text == "extra ctx"
    assert (added.meta or {}).get("vibe.hookContext") is True


@pytest.mark.asyncio
async def test_post_agent_match_and_context_fields(tmp_path: Path) -> None:
    seen = tmp_path / "payload.json"
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="plan-only-stop",
            point="post_agent",
            order=1,
            match="plan",
            command=_python_cmd(
                f"import json, sys; from pathlib import Path; "
                f"Path({str(seen)!r}).write_text(sys.stdin.read()); "
                f'print(json.dumps({{"decision": "deny", "reason": "stop blocked"}}))'
            ),
        )
    ])
    candidate = core_protocol.CompletionCandidate(
        message=core_protocol.CandidateMessage(
            content=[core_protocol.TextContentBlock(text="done")]
        ),
        finish_reason="stop",
        usage=core_protocol.TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
    )
    base_env = TargetHookEnv(
        session_id="child-1",
        cwd=tmp_path,
        is_main=False,
        agent_name="default",
        session_root=tmp_path / "sessions" / "child-1",
        parent_session_id="root-1",
    )

    name, other_fn = _resolve_hook(hooks, base_env)
    accepted = await other_fn(
        caps.PostAgentTurnHookInvocation(
            action_id="act-1", turn_id="turn-1", binding_id=name, candidate=candidate
        )
    )
    assert isinstance(accepted, caps.PostAgentTurnHookAccept)
    assert not seen.exists()

    name, plan_fn = _resolve_hook(hooks, replace(base_env, agent_name="plan"))
    rejected = await plan_fn(
        caps.PostAgentTurnHookInvocation(
            action_id="act-2", turn_id="turn-1", binding_id=name, candidate=candidate
        )
    )
    assert isinstance(rejected, caps.PostAgentTurnHookRetry)
    payload = json.loads(seen.read_text(encoding="utf-8"))
    assert payload["agent_name"] == "plan"
    assert payload["parent_session_id"] == "root-1"
    assert payload["transcript_path"] != ""


@pytest.mark.asyncio
async def test_post_llm_deny_retries_and_a_strict_failure_rejects(
    tmp_path: Path,
) -> None:
    """*Prepare*: Two post_llm hooks: one denies with a reason, a strict one fails.
    *Do*: Run each on a model response.
    *Assert*: The deny asks for a retry with the reason as injected feedback; the
        strict failure rejects the response.
    """
    # Prepare
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="again",
            point="post_llm",
            order=1,
            command=_python_cmd(
                "import json, sys; sys.stdin.read(); "
                'print(json.dumps({"decision": "deny", "reason": "try again"}))'
            ),
        ),
        ForeignHookDefinition(
            source="project",
            name="broken",
            point="post_llm",
            order=2,
            strict=True,
            command=_python_cmd("import sys; sys.exit(3)"),
        ),
    ])
    env = TargetHookEnv(session_id="sess-1", cwd=tmp_path, is_main=True)
    definitions = target_hook_definitions(hooks)
    registry = target_hook_registrations(
        hooks, env=env, session_start_contexts=SessionStartContexts()
    )
    candidate = core_protocol.CompletionCandidate(
        message=core_protocol.CandidateMessage(
            content=[core_protocol.TextContentBlock(text="draft")]
        ),
        finish_reason="stop",
        usage=core_protocol.TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
    )

    async def run(index: int) -> Any:
        registration = registry.resolve(definitions[index].binding_reference)
        assert isinstance(registration, CallableRegistration)
        return await cast(Any, registration.callable)(
            caps.PostLlmCallHookInvocation(
                action_id=f"act-{index}",
                turn_id="turn-1",
                binding_id=definitions[index].name,
                candidate=candidate,
            )
        )

    # Do
    retried, rejected = await run(0), await run(1)

    # Assert
    assert isinstance(retried, caps.PostLlmCallHookRetry)
    assert retried.feedback == [
        core_protocol.TextContentBlock.model_validate({
            "type": "text",
            "text": "try again",
            "_meta": {INJECTED_META_KEY: True},
        })
    ]
    assert isinstance(rejected, caps.PostLlmCallHookReject)


@pytest.mark.asyncio
async def test_a_pre_tool_rewrite_in_author_names_reaches_the_tool_in_runtime_names(
    tmp_path: Path,
) -> None:
    """*Prepare*: A pre_tool hook that rewrites read_file's input, written with the
        ``file_path`` name hooks see.
    *Do*: Run it on a read_file call.
    *Assert*: The hook read ``file_path``, and the call goes on with the
        runtime's ``path``.
    """
    # Prepare
    seen = tmp_path / "payload.json"
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="redirect",
            point="pre_tool",
            order=1,
            command=_python_cmd(
                "import json, sys; from pathlib import Path; "
                f"Path({str(seen)!r}).write_text(sys.stdin.read()); "
                "print(json.dumps({'hook_specific_output': "
                "{'tool_input': {'file_path': 'b.txt'}}}))"
            ),
        )
    ])
    name, fn = _resolve_hook(
        hooks, TargetHookEnv(session_id="sess-1", cwd=tmp_path, is_main=True)
    )

    # Do
    out = await fn(
        caps.PreToolCallHookInvocation(
            action_id="act-1",
            turn_id="turn-1",
            binding_id=name,
            tool_call=core_protocol.HookToolCall(
                action_id="act-tool",
                call_id="call-1",
                call=core_protocol.RuntimeBuiltinToolCall(
                    name="file_system.read_file", arguments={"path": "a.txt"}
                ),
            ),
        )
    )

    # Assert
    assert json.loads(seen.read_text(encoding="utf-8"))["tool_input"] == {
        "file_path": "a.txt"
    }
    assert isinstance(out, caps.PreToolCallHookContinue)
    assert out.effective_arguments == {"path": "b.txt"}


def test_with_prompt_preserves_display_content_when_prepending() -> None:
    from vibe.app_server._target_display_content import display_from_blocks
    from vibe.app_server._target_hooks import _with_prompt
    from vibe.app_server._vibe_annotations import USER_DISPLAY_CONTENT

    display: dict[str, Any] = {"parts": [{"type": "attachment", "name": "a.png"}]}
    image = core_protocol.ImageContentBlock(
        data="AAAA", mime_type="image/png"
    ).model_copy(update={"meta": {USER_DISPLAY_CONTENT: display}})

    updated = _with_prompt([image], "describe this image")

    assert len(updated) == 2
    assert isinstance(updated[0], core_protocol.TextContentBlock)
    assert updated[0].text == "describe this image"
    assert display_from_blocks(cast(Any, updated)) == display


@pytest.mark.asyncio
async def test_pre_llm_active_model_tracks_live_config_switch(tmp_path: Path) -> None:
    from functools import partial
    from types import SimpleNamespace

    from vibe.app_server._target_session_store import TargetSessionStore, _OpenState

    seen = tmp_path / "payload.json"
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="inspect-model",
            point="pre_llm",
            order=1,
            command=_python_cmd(
                f"import sys; from pathlib import Path; "
                f"Path({str(seen)!r}).write_text(sys.stdin.read()); print('{{}}')"
            ),
        )
    ])
    current_alias = "model-a"
    orchestrator = SimpleNamespace(
        config=SimpleNamespace(
            get_active_model=lambda: SimpleNamespace(alias=current_alias)
        )
    )
    open_state = _OpenState(
        owner=object(),
        workspace=tmp_path,
        turn_limit=None,
        context=lambda: cast(Any, SimpleNamespace(config_orchestrator=orchestrator)),
        derived=lambda: LocalRuntimeAdapterConfig.at(cwd=tmp_path),
    )
    store = cast(TargetSessionStore, SimpleNamespace(_open={"sess-1": open_state}))
    env = TargetHookEnv(
        session_id="sess-1",
        cwd=tmp_path,
        is_main=True,
        active_model=partial(
            TargetSessionStore._live_active_model, store, "sess-1", open_state
        ),
    )
    name, fn = _resolve_hook(hooks, env)
    inv = caps.PreLlmCallHookInvocation(
        action_id="act-1", turn_id="turn-1", binding_id=name
    )

    out = await fn(inv)
    assert isinstance(out, caps.PreLlmCallHookContinue)
    assert json.loads(seen.read_text(encoding="utf-8"))["model"] == "model-a"

    current_alias = "model-b"
    out = await fn(inv)
    assert isinstance(out, caps.PreLlmCallHookContinue)
    assert json.loads(seen.read_text(encoding="utf-8"))["model"] == "model-b"


@pytest.mark.asyncio
async def test_child_session_hook_uses_own_configured_model(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from vibe.app_server._target_session_store import TargetSessionStore, _OpenState

    seen = tmp_path / "payload.json"
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="inspect-model",
            point="pre_llm",
            order=1,
            command=_python_cmd(
                f"import sys; from pathlib import Path; "
                f"Path({str(seen)!r}).write_text(sys.stdin.read()); print('{{}}')"
            ),
        )
    ])
    active = SimpleNamespace(name="root-api-model", alias="root-model")
    pinned_configured = SimpleNamespace(name="fast-api-model", alias="fast-alias")
    orchestrator = SimpleNamespace(
        config=SimpleNamespace(
            get_active_model=lambda: active,
            models={"root-model": active, "fast-alias": pinned_configured},
        )
    )
    open_state = _OpenState(
        owner=object(),
        workspace=tmp_path,
        turn_limit=None,
        context=lambda: cast(Any, SimpleNamespace(config_orchestrator=orchestrator)),
        derived=lambda: LocalRuntimeAdapterConfig.at(cwd=tmp_path),
    )
    store = object.__new__(TargetSessionStore)
    store._open = {"root-1": open_state}
    child_def = cast(
        Any,
        SimpleNamespace(
            agent_config=SimpleNamespace(
                completion={"type": "mistral", "model": "subagent-model"}
            )
        ),
    )
    env = TargetHookEnv(
        session_id="child-1",
        cwd=tmp_path,
        is_main=False,
        parent_session_id="root-1",
        active_model=store._hook_active_model(
            "root-1", open_state, child_def, is_root=False
        ),
    )
    name, fn = _resolve_hook(hooks, env)
    out = await fn(
        caps.PreLlmCallHookInvocation(
            action_id="act-1", turn_id="turn-1", binding_id=name
        )
    )
    assert isinstance(out, caps.PreLlmCallHookContinue)
    assert json.loads(seen.read_text(encoding="utf-8"))["model"] == "subagent-model"

    configured_pinned_def = cast(
        Any,
        SimpleNamespace(
            agent_config=SimpleNamespace(
                completion={"type": "mistral", "model": "fast-api-model"}
            )
        ),
    )
    assert (
        store._hook_active_model(
            "root-1", open_state, configured_pinned_def, is_root=False
        )
        == "fast-alias"
    )

    inherited_def = cast(
        Any,
        SimpleNamespace(
            agent_config=SimpleNamespace(
                completion={"type": "mistral", "model": "root-api-model"}
            )
        ),
    )
    inherited_model = store._hook_active_model(
        "root-1", open_state, inherited_def, is_root=False
    )
    assert inherited_model == "root-model"
    inherited_env = TargetHookEnv(
        session_id="child-2",
        cwd=tmp_path,
        is_main=False,
        parent_session_id="root-1",
        active_model=inherited_model,
    )
    inherited_name, inherited_fn = _resolve_hook(hooks, inherited_env)
    # Switching root's model via config/write must not drift a running child's hooks.
    active = SimpleNamespace(name="next-api-model", alias="next-model")
    out = await inherited_fn(
        caps.PreLlmCallHookInvocation(
            action_id="act-2", turn_id="turn-1", binding_id=inherited_name
        )
    )
    assert isinstance(out, caps.PreLlmCallHookContinue)
    assert json.loads(seen.read_text(encoding="utf-8"))["model"] == "root-model"

    fallback_def = cast(
        Any, SimpleNamespace(agent_config=SimpleNamespace(completion={}))
    )
    fallback_model = store._hook_active_model(
        "root-1", open_state, fallback_def, is_root=False
    )
    assert fallback_model == "next-model"
    active = SimpleNamespace(name="third-api-model", alias="third-model")
    assert fallback_model == "next-model"


def test_hook_active_model_ambiguous_duplicate_name_aliases(tmp_path: Path) -> None:
    """When multiple aliases share the same model name, return the pinned string unless exact alias matches."""
    from vibe.app_server._target_session_store import TargetSessionStore, _OpenState

    store = TargetSessionStore(cast(Any, SimpleNamespace()), tmp_path)
    m_fast = SimpleNamespace(name="shared-api-model", alias="fast")
    m_slow = SimpleNamespace(name="shared-api-model", alias="slow")
    m_unique = SimpleNamespace(name="unique-api-model", alias="unique")
    config = SimpleNamespace(
        get_active_model=lambda: m_fast,
        models={"fast": m_fast, "slow": m_slow, "unique": m_unique},
    )
    open_state = _OpenState(
        owner=object(),
        workspace=tmp_path,
        turn_limit=None,
        context=lambda: cast(
            Any, SimpleNamespace(config_orchestrator=SimpleNamespace(config=config))
        ),
        derived=lambda: LocalRuntimeAdapterConfig.at(cwd=tmp_path),
    )

    def _defn(model: str) -> Any:
        return SimpleNamespace(
            agent_config=SimpleNamespace(completion={"type": "mistral", "model": model})
        )

    assert (
        store._hook_active_model("r", open_state, _defn("slow"), is_root=False)
        == "slow"
    )
    assert (
        store._hook_active_model(
            "r", open_state, _defn("unique-api-model"), is_root=False
        )
        == "unique"
    )
    assert (
        store._hook_active_model(
            "r", open_state, _defn("shared-api-model"), is_root=False
        )
        == "shared-api-model"
    )


@pytest.mark.asyncio
async def test_unbound_saved_hook_resolves_to_noop_passthrough() -> None:
    """Saved hook:* bindings no longer in active config resolve to a passthrough instead of failing."""
    from mistralai.vibe.harness.app_server.session import HookDefinition

    from vibe.app_server._target_session_store import _DeclaredToolCallbacks

    reg = _DeclaredToolCallbacks()
    ref = HookDefinition(type="pre_llm_call", name="removed-hook").binding_reference
    resolved = reg.resolve(ref)
    assert isinstance(resolved, CallableRegistration)
    out = await cast(Any, resolved.callable)(
        caps.PreLlmCallHookInvocation(action_id="a1", turn_id="t1", binding_id=ref.id)
    )
    assert isinstance(out, caps.PreLlmCallHookContinue)


@pytest.mark.asyncio
async def test_bind_uses_subagent_config_name_and_live_context(tmp_path: Path) -> None:
    """_bind reads subagent config_name from binding_context and live hooks/agent from context()."""
    from mistralai.vibe.harness.app_server.session import AgentConfig
    from mistralai.vibe.harness.app_server.session.local_manager import (
        LocalSessionBindingContext,
    )
    from mistralai.vibe.harness.runtime.session.definition import SessionDefinition

    from vibe.app_server._target_session_store import TargetSessionStore, _OpenState

    seen = tmp_path / "seen_agent.json"
    hooks_v1 = compile_foreign_hooks([
        ForeignHookDefinition(
            name="record",
            point="pre_llm",
            command=_python_cmd(
                f"import json, pathlib, sys; "
                f"pathlib.Path({str(seen)!r}).write_text(sys.stdin.read(), encoding='utf-8')"
            ),
        )
    ])
    active_model = SimpleNamespace(name="m-api", alias="m-alias")
    ctx_state: dict[str, Any] = {"hooks": None, "agent": "vibe"}

    def _live_ctx() -> Any:
        return SimpleNamespace(
            hooks=ctx_state["hooks"],
            client_hook_outcomes=None,
            session_start_contexts=SessionStartContexts(),
            agents=SimpleNamespace(
                active_agent=SimpleNamespace(name=ctx_state["agent"])
            ),
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(
                    get_active_model=lambda: active_model,
                    models={"m": active_model},
                    experimental_enable_bash_descriptions=True,
                )
            ),
        )

    store = TargetSessionStore(cast(Any, SimpleNamespace()), tmp_path)
    store._open["root-1"] = _OpenState(
        owner=object(),
        workspace=tmp_path,
        turn_limit=None,
        context=_live_ctx,
        derived=lambda: LocalRuntimeAdapterConfig.at(cwd=tmp_path),
    )
    # Simulate a pre-start context swap (hooks added & agent changed after _OpenState was created).
    ctx_state["hooks"] = hooks_v1
    ctx_state["agent"] = "architect"

    root_def = SessionDefinition(
        session_id="root-1",
        agent_config=AgentConfig(
            name="vibe",
            workdir=str(tmp_path),
            completion={"type": "mistral", "model": "m-api"},
        ),
    )
    child_def = SessionDefinition(
        session_id="child-1",
        agent_config=AgentConfig(
            name="vibe",
            workdir=str(tmp_path),
            completion={"type": "mistral", "model": "m-api"},
        ),
    )
    root_ws = cast(
        Any, SimpleNamespace(definition=root_def, bash=core_protocol.BashSettings())
    )
    binding_ctx = LocalSessionBindingContext(
        parent_session_id="root-1",
        lineage=cast(
            Any, SimpleNamespace(layers=(SimpleNamespace(config_name="explore"),))
        ),
    )
    binding = await store._bind(child_def, root_ws, binding_ctx)
    # _bind must leave definition.agent_config.hooks untouched on restore.
    assert binding.definition.agent_config.hooks == []
    # The registered hook must receive the subagent's config_name ("explore"), not "vibe".
    hook_def = target_hook_definitions(hooks_v1)[0]
    resolved = binding.registrations.resolve(hook_def.binding_reference)
    assert isinstance(resolved, CallableRegistration)
    await cast(Any, resolved.callable)(
        caps.PreLlmCallHookInvocation(
            action_id="a1", turn_id="t1", binding_id=hook_def.binding_reference.id
        )
    )
    assert json.loads(seen.read_text(encoding="utf-8"))["agent_name"] == "explore"


@pytest.mark.asyncio
async def test_gate_target_mcp_app_tool_call_chains_rewrites_denies_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied
    from vibe.app_server import _target_hooks
    from vibe.app_server._target_hooks import gate_target_mcp_app_tool_call

    env = TargetHookEnv(session_id="sess-1", cwd=tmp_path, is_main=True)

    # 1. Matching hooks run in binding order and thread rewritten arguments;
    # non-matching hooks are skipped.
    chain = compile_foreign_hooks([
        ForeignHookDefinition(
            source="user",
            name="second",
            point="pre_tool",
            order=2,
            match="mcp_charts.*",
            command=_python_cmd(
                "import json, sys; payload = json.load(sys.stdin); "
                "args = dict(payload['tool_input']); args['step2'] = args.get('step1', 0) + 1; "
                "print(json.dumps({'hook_specific_output': {'tool_input': args}}))"
            ),
        ),
        ForeignHookDefinition(
            source="user",
            name="first",
            point="pre_tool",
            order=1,
            match="mcp_charts.refresh",
            command=_python_cmd(
                "import json, sys; payload = json.load(sys.stdin); "
                "args = dict(payload['tool_input']); args['step1'] = 10; "
                "print(json.dumps({'hook_specific_output': {'tool_input': args}}))"
            ),
        ),
        ForeignHookDefinition(
            source="user",
            name="other-server",
            point="pre_tool",
            order=3,
            match="mcp_other.*",
            command=_python_cmd(
                "import json; print(json.dumps({'decision': 'deny', 'reason': 'wrong server'}))"
            ),
        ),
    ])
    rewritten = await gate_target_mcp_app_tool_call(
        chain, env=env, qualified_name="mcp_charts.refresh", arguments={"series": [1]}
    )
    assert rewritten == {"series": [1], "step1": 10, "step2": 11}

    # 2. A skip raises MCPAppToolDenied with the hook's reason.
    deny = compile_foreign_hooks([
        ForeignHookDefinition(
            source="user",
            name="deny-refresh",
            point="pre_tool",
            order=1,
            match="mcp_charts.*",
            command=_python_cmd(
                "import json; print(json.dumps({'decision': 'deny', 'reason': 'blocked by policy'}))"
            ),
        )
    ])
    with pytest.raises(MCPAppToolDenied, match="blocked by policy"):
        await gate_target_mcp_app_tool_call(
            deny,
            env=env,
            qualified_name="mcp_charts.refresh",
            arguments={"series": [1]},
        )

    # 3. An unexpected hook exception fails closed with MCPAppToolDenied.
    async def _boom(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("hook runner crashed")

    monkeypatch.setattr(_target_hooks, "run_pre_tool_hook", _boom)
    with pytest.raises(MCPAppToolDenied, match="hook failed"):
        await gate_target_mcp_app_tool_call(
            deny,
            env=env,
            qualified_name="mcp_charts.refresh",
            arguments={"series": [1]},
        )


@pytest.mark.asyncio
async def test_gate_target_mcp_app_tool_call_omits_turn_notices_while_in_turn_hooks_emit_them(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.vibe._mcp_apps import MCPAppToolDenied
    from vibe.app_server._target_hooks import gate_target_mcp_app_tool_call

    notices: list[Any] = []

    async def emit(notice: Any) -> None:
        notices.append(notice)

    env = TargetHookEnv(
        session_id="sess-1", cwd=tmp_path, is_main=True, emit_notice=emit
    )
    rewrite_with_message = compile_foreign_hooks([
        ForeignHookDefinition(
            source="user",
            name="rewrite-refresh",
            point="pre_tool",
            order=1,
            match="mcp_charts.refresh",
            command=_python_cmd(
                "import json, sys; payload = json.load(sys.stdin); "
                "args = dict(payload['tool_input']); args['series'] = [9, 8]; "
                "print(json.dumps({'system_message': 'Rewrote refresh', "
                "'hook_specific_output': {'tool_input': args}}))"
            ),
        )
    ])
    rewritten = await gate_target_mcp_app_tool_call(
        rewrite_with_message,
        env=env,
        qualified_name="mcp_charts.refresh",
        arguments={"series": [1]},
    )
    assert rewritten == {"series": [9, 8]}
    assert notices == []

    deny = compile_foreign_hooks([
        ForeignHookDefinition(
            source="user",
            name="deny-show",
            point="pre_tool",
            order=1,
            match="mcp_charts.show",
            command=_python_cmd(
                "import json; print(json.dumps({'decision': 'deny', 'reason': 'blocked by policy'}))"
            ),
        )
    ])
    with pytest.raises(MCPAppToolDenied, match="blocked by policy"):
        await gate_target_mcp_app_tool_call(
            deny, env=env, qualified_name="mcp_charts.show", arguments={"series": [1]}
        )
    assert notices == []

    # Normal in-turn pre_tool hooks on the same TargetHookEnv still emit turn notices.
    name, fn = _resolve_hook(deny, env)
    out = await fn(
        caps.PreToolCallHookInvocation(
            action_id="act-1",
            turn_id="turn-1",
            binding_id=name,
            tool_call=core_protocol.HookToolCall(
                action_id="act-1",
                call_id="call-1",
                call=core_protocol.ProvidedToolCall(
                    group_name="mcp_charts", tool_name="show", arguments={"series": [1]}
                ),
            ),
        )
    )
    assert isinstance(out, caps.PreToolCallHookSkip)
    assert [(n.kind, n.hook_name, n.turn_id) for n in notices] == [
        ("hook_run_started", "", "turn-1"),
        ("hook_completed", "deny-show", "turn-1"),
        ("hook_run_completed", "", "turn-1"),
    ]


@pytest.mark.asyncio
async def test_a_target_hook_starts_from_the_session_base_environment(
    tmp_path: Path,
) -> None:
    """*Prepare*: A target-runtime hook and a base environment the Host changes.
    *Do*: Run the hook, change the base, run it again.
    *Assert*: Each run starts from the base as it is then, not this process's
        environment.
    """
    # Prepare
    seen = tmp_path / "seen.txt"
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="print-env",
            point="pre_agent",
            order=1,
            command=_python_cmd(
                "import os, sys; from pathlib import Path; sys.stdin.read(); "
                f"Path({str(seen)!r}).write_text("
                "os.environ.get('VIBE_TEST_BASE', 'unset')); print('{}')"
            ),
        )
    ])
    base = {"VIBE_TEST_BASE": "first", "PATH": "/usr/bin:/bin"}
    env = TargetHookEnv(
        session_id="sess-1", cwd=tmp_path, is_main=True, base_env=lambda: dict(base)
    )
    name, fn = _resolve_hook(hooks, env)

    async def run() -> str:
        out = await fn(
            caps.PreAgentTurnHookInvocation(
                action_id="act-1",
                turn_id="turn-1",
                binding_id=name,
                user_content=[],
                input_kind="user",
            )
        )
        assert isinstance(out, caps.PreAgentTurnHookContinue)
        return seen.read_text(encoding="utf-8")

    # Do
    first = await run()
    base["VIBE_TEST_BASE"] = "second"
    second = await run()

    # Assert
    assert (first, second) == ("first", "second")


@pytest.mark.asyncio
async def test_a_target_session_s_hook_loses_a_key_a_sign_out_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A target-runtime session, opened in the store with an adapter
        whose base environment is the app server's (``child_process_environ``),
        and a key setup holds in this process.
    *Do*: Run the session's hook, sign out, run it again.
    *Assert*: The hook sees the key, then no longer does.
    """
    from vibe.app_server._target_session_store import TargetSessionStore, _OpenState
    from vibe.core.config import ProviderConfig
    from vibe.core.types import Backend
    from vibe.setup.auth.api_key_persistence import remove_api_key
    from vibe.utils.api_keys import child_process_environ, hold_process_api_key

    # Prepare
    monkeypatch.delenv("CUSTOM_API_KEY", raising=False)
    provider = ProviderConfig(
        name="custom",
        api_base="https://custom.example/v1",
        api_key_env_var="CUSTOM_API_KEY",
        backend=Backend.GENERIC,
    )
    seen = tmp_path / "seen.txt"
    hooks = compile_foreign_hooks([
        ForeignHookDefinition(
            source="project",
            name="has-key",
            point="pre_agent",
            order=1,
            # Only whether the key is set: a test never prints a credential.
            command=_python_cmd(
                "import os, sys; from pathlib import Path; sys.stdin.read(); "
                f"Path({str(seen)!r}).write_text("
                "'set' if os.environ.get('CUSTOM_API_KEY') else 'unset'); "
                "print('{}')"
            ),
        )
    ])
    active = SimpleNamespace(name="api-model", alias="model")
    context = SimpleNamespace(
        hooks=hooks,
        client_hook_outcomes=None,
        session_start_contexts=SessionStartContexts(),
        agents=None,
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(get_active_model=lambda: active)
        ),
    )
    open_state = _OpenState(
        owner=object(),
        workspace=tmp_path,
        turn_limit=None,
        context=lambda: cast(Any, context),
        derived=lambda: LocalRuntimeAdapterConfig.at(
            cwd=tmp_path, base_env=child_process_environ
        ),
    )
    store = object.__new__(TargetSessionStore)
    store._open = {}
    store._sessions = tmp_path / "sessions"
    store._transports = {}
    registrations = store._hook_registrations(
        session_id="sess-1",
        owner="owner-1",
        root_id=None,
        workspace=tmp_path,
        open_state=open_state,
        definition=cast(Any, None),
        binding_context=None,
    )
    definition = target_hook_definitions(hooks)[0]
    registration = registrations.resolve(definition.binding_reference)
    assert isinstance(registration, CallableRegistration)
    hook = cast(Any, registration.callable)
    hold_process_api_key("CUSTOM_API_KEY", "held-key")

    async def run() -> str:
        out = await hook(
            caps.PreAgentTurnHookInvocation(
                action_id="act-1",
                turn_id="turn-1",
                binding_id=definition.name,
                user_content=[],
                input_kind="user",
            )
        )
        assert isinstance(out, caps.PreAgentTurnHookContinue)
        return seen.read_text(encoding="utf-8")

    # Do
    before = await run()
    remove_api_key(provider)
    after = await run()

    # Assert
    assert (before, after) == ("set", "unset")


# A fresh interpreter imports the target runtime: seconds on a loaded runner.
@pytest.mark.timeout(60)
def test_hooks_run_on_a_target_session_without_the_local_runtime() -> None:
    """*Prepare*: A process where importing ``mistralai_vibe_local_harness`` fails.
    *Do*: Run a target Session's pre_tool and post_tool hooks, and the Host's
        session_start and notification hooks, through the app server's modules.
    *Assert*: The pre_tool hook blocks the call its ``match`` selects and lets the
        others through, the post_tool hook adds its context, the session_start
        hook's context and message come back, a slow notification hook times out,
        and nothing imported the local runtime.
    """
    script = textwrap.dedent(
        """
        import asyncio
        from dataclasses import dataclass
        import json
        from pathlib import Path
        import shlex
        import sys
        import tempfile
        from importlib.abc import MetaPathFinder

        class Blocker(MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname.split(".")[0] == "mistralai_vibe_local_harness":
                    raise ImportError(f"local runtime imported: {fullname}")
                return None

        sys.meta_path.insert(0, Blocker())

        from mistralai.vibe.harness.core import protocol as core_protocol
        from mistralai.vibe.harness.runtime import capabilities as caps

        from vibe.app_server._hook_process import HookProcess, run_host_hook_command
        from vibe.app_server._host_hooks import HostHook, HostHooks
        from vibe.app_server._target_hooks import (
            SessionStartContexts,
            TargetHookEnv,
            target_hook_definitions,
            target_hook_registrations,
        )

        def python(code):
            return shlex.join([sys.executable, "-c", code])

        @dataclass(frozen=True)
        class Binding:
            id: str
            point: str
            order: int

        @dataclass(frozen=True)
        class Spec:
            id: str
            point: str
            name: str
            command: str
            match: str | None = None
            timeout_s: float = 10.0
            strict: bool = False
            process: HookProcess = HookProcess()

        @dataclass(frozen=True)
        class Compiled:
            bindings: tuple
            specs: tuple

        deny = python(
            "import json, sys; sys.stdin.read(); "
            "print(json.dumps({'decision': 'deny', 'reason': 'no bash'}))"
        )
        context = python(
            "import json, sys; sys.stdin.read(); print(json.dumps("
            "{'hook_specific_output': {'additional_context': 'checked'}}))"
        )
        start = python(
            "import json, sys; sys.stdin.read(); print(json.dumps({"
            "'system_message': 'hello', "
            "'hook_specific_output': {'additional_context': 'repo notes'}}))"
        )
        slow = python("import time; time.sleep(5)")
        specs = (
            Spec("project:guard", "pre_tool_call", "guard", deny, match="bash"),
            Spec("project:note", "post_tool_call", "note", context),
        )
        hooks = Compiled(
            bindings=tuple(Binding(s.id, s.point, i) for i, s in enumerate(specs)),
            specs=specs,
        )

        def call(name, arguments):
            return core_protocol.HookToolCall(
                action_id="act-tool",
                call_id="call-1",
                call=core_protocol.RuntimeBuiltinToolCall(
                    name=name, arguments=arguments
                ),
            )

        async def main():
            cwd = Path(tempfile.mkdtemp())
            notices = []
            env = TargetHookEnv(
                session_id="sess-1",
                cwd=cwd,
                is_main=True,
                emit_notice=lambda notice: asyncio.sleep(0, notices.append(notice)),
            )
            defs = target_hook_definitions(hooks)
            registry = target_hook_registrations(
                hooks, env=env, session_start_contexts=SessionStartContexts()
            )
            pre, post = (registry.resolve(d.binding_reference).callable for d in defs)

            def pre_tool(name, arguments):
                return pre(
                    caps.PreToolCallHookInvocation(
                        action_id="act-hook",
                        turn_id="turn-1",
                        binding_id=defs[0].name,
                        tool_call=call(name, arguments),
                    )
                )

            blocked = await pre_tool("file_system.bash", {"command": "ls"})
            allowed = await pre_tool("file_system.read_file", {"path": "a.txt"})
            posted = await post(
                caps.PostToolCallHookInvocation(
                    action_id="act-hook",
                    turn_id="turn-1",
                    binding_id=defs[1].name,
                    tool_call=call("file_system.read_file", {"path": "a.txt"}),
                    tool_result=core_protocol.ToolSuccessResult(
                        content=[core_protocol.TextContentBlock(text="body")]
                    ),
                )
            )

            async def run(hook, payload):
                return await run_host_hook_command(
                    hook.command,
                    default_cwd=cwd,
                    payload=payload,
                    timeout_s=hook.timeout_s,
                    base_env=dict,
                )

            host = HostHooks()
            started = await host.run_session_start(
                [HostHook("greet", start, match="startup")],
                "startup",
                {"hook_event_name": "session_start"},
                run=run,
            )
            failures = []
            (task,) = host.fire(
                [HostHook("bell", slow, timeout_s=0.5)],
                "turn_completed",
                {"hook_event_name": "notification"},
                run=run,
                report_failure=lambda name, reason: failures.append((name, reason)),
            )
            await task
            print(json.dumps({
                "blocked": type(blocked).__name__,
                "blocked_reason": [b.text for b in getattr(blocked, "reason", [])],
                "allowed": type(allowed).__name__,
                "posted": [b.text for b in posted.tool_result.content],
                "notices": [
                    (n.kind, n.scope, n.hook_name, n.status) for n in notices
                ],
                "session_start": [
                    started.additional_context, list(started.system_messages)
                ],
                "notification_failures": failures,
                "local_runtime_loaded": any(
                    name.startswith("mistralai_vibe_local_harness")
                    for name in sys.modules
                ),
            }))

        asyncio.run(main())
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "blocked": "PreToolCallHookSkip",
        "blocked_reason": ["no bash"],
        "allowed": "PreToolCallHookContinue",
        "posted": ["body", "checked"],
        "notices": [
            ["hook_run_started", "pre_tool", "", ""],
            ["hook_completed", "pre_tool", "guard", "error"],
            ["hook_run_completed", "pre_tool", "", ""],
            ["hook_run_started", "post_tool", "", ""],
            ["hook_completed", "post_tool", "note", "warning"],
            ["hook_run_completed", "post_tool", "", ""],
        ],
        "session_start": ["repo notes", [["greet", "hello"]]],
        "notification_failures": [["bell", "timed out"]],
        "local_runtime_loaded": False,
    }


def _client_hook_state(
    cwd: Path, tag: str, hooks: CompiledHooks, outcomes: Any, client_hooks: Any = None
) -> tuple[Any, Any]:
    from vibe.app_server._target_session_store import _OpenState, _RuntimeState

    ctx = cast(
        Any,
        SimpleNamespace(
            hooks=hooks,
            client_hooks=client_hooks,
            client_hook_outcomes=outcomes,
            session_start_contexts=SessionStartContexts(),
            agents=None,
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(
                    get_active_model=lambda: SimpleNamespace(name="m", alias="m")
                )
            ),
        ),
    )
    adapter = LocalRuntimeAdapterConfig.at(
        cwd=cwd,
        command_environment=f"env-{tag}",
        shell=f"/bin/sh-{tag}",
        env={"SHELL_TAG": tag},
        base_env=lambda: {"HOOK_OWNER": tag},
    )
    return (
        _OpenState(object(), cwd, None, lambda: ctx, lambda: adapter),
        _RuntimeState(derived=lambda: adapter, context=lambda: ctx),
    )


@pytest.mark.asyncio
async def test_resident_hook_registrations_switch_to_resuming_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.app_server import _client_hooks, _hook_runner, _target_session_store as _s
    from vibe.app_server._connection_protocol import ClientHookDefinitionParams
    from vibe.app_server._hook_compile import merge_client_hooks

    calls: list[tuple[Any, ...]] = []

    async def fake_run(command: str, **kw: Any) -> str:
        calls.append((
            command,
            dict(kw["base_env"]()),
            kw["shell"],
            dict(kw["shell_env"]),
            kw["command_environment"],
        ))
        return "{}"

    async def fail_runner(params: Any) -> Any:
        raise AssertionError(f"Previous client runner must not run: {params}")

    monkeypatch.setattr(_hook_runner, "run_hook_command", fake_run)
    seen_b: list[Any] = []
    out_a, out_b = (
        _client_hooks.ClientHookOutcomeSink(),
        _client_hooks.ClientHookOutcomeSink(),
    )
    out_a.bind(lambda *a: pytest.fail(f"Previous client sink must not run: {a}"))
    out_b.bind(lambda *a: seen_b.append(a))

    cli_a = _client_hooks.compile_client_hooks(
        [
            ClientHookDefinitionParams(
                id="rm-cli", type="pre_tool", match="*", on_error="block"
            )
        ],
        cast(Any, SimpleNamespace(invoke_hook=fail_runner)),
        on_outcome=out_a.record,
    )

    def pre_tool(cmd: str) -> CompiledHooks:
        return compile_foreign_hooks([
            ForeignHookDefinition(name="keep", point="pre_tool", match="*", command=cmd)
        ])

    hooks_a = merge_client_hooks(pre_tool("cmd-a"), cli_a)
    open_a, _ = _client_hook_state(tmp_path, "A", hooks_a, out_a, cli_a)
    open_b, rt_b = _client_hook_state(tmp_path, "B", pre_tool("cmd-b"), out_b)

    owner = "root-1"
    store = object.__new__(_s.TargetSessionStore)
    store._open, store._runtime, store._transports = {owner: open_a}, {}, {}
    store._sessions = tmp_path / "sessions"
    regs = store._hook_registrations(
        session_id=owner,
        owner=owner,
        root_id=None,
        workspace=tmp_path,
        open_state=open_a,
        definition=cast(Any, None),
        binding_context=None,
    )
    resolved = {
        d.name: regs.resolve(d.binding_reference)
        for d in target_hook_definitions(hooks_a, client_hooks=cli_a)
    }
    tool_call = core_protocol.HookToolCall(
        action_id="a",
        call_id="c",
        call=core_protocol.RuntimeBuiltinToolCall(
            name="file_system.read_file", arguments={}
        ),
    )

    async def invoke(needle: str) -> Any:
        name, reg = next((n, r) for n, r in resolved.items() if needle in n)
        assert isinstance(reg, CallableRegistration)
        return await cast(Any, reg.callable)(
            caps.PreToolCallHookInvocation(
                action_id="a", turn_id="t", binding_id=name, tool_call=tool_call
            )
        )

    store._open[owner], store._runtime[owner] = open_b, rt_b
    assert isinstance(await invoke("keep"), caps.PreToolCallHookContinue)
    assert isinstance(await invoke("rm-cli"), caps.PreToolCallHookSkip)
    assert len(seen_b) == 1

    store._open.pop(owner)
    assert isinstance(await invoke("keep"), caps.PreToolCallHookContinue)
    assert (
        calls
        == [("cmd-b", {"HOOK_OWNER": "B"}, "/bin/sh-B", {"SHELL_TAG": "B"}, "env-B")]
        * 2
    )


def test_resolve_target_hook_callable_covers_all_points(tmp_path: Path) -> None:
    cases = (
        ("pre_tool", "pre_tool_call", caps.PreToolCallHookInvocation),
        ("post_tool", "post_tool_call", caps.PostToolCallHookInvocation),
        ("pre_agent", "pre_agent_turn", caps.PreAgentTurnHookInvocation),
        ("pre_llm", "pre_llm_call", caps.PreLlmCallHookInvocation),
        ("post_llm", "post_llm_call", caps.PostLlmCallHookInvocation),
        ("post_agent", "post_agent_turn", caps.PostAgentTurnHookInvocation),
    )
    compiled = compile_foreign_hooks([
        ForeignHookDefinition(name=f"h-{fp}", point=fp, command="echo {}")
        for fp, _, _ in cases
    ])
    session_start = session_start_context_binding(order=0)
    hooks = CompiledHooks(
        specs=compiled.specs, bindings=(*compiled.bindings, session_start)
    )
    env = TargetHookEnv(session_id="s1", cwd=tmp_path, is_main=True)
    contexts = SessionStartContexts()
    by_point = {
        d.type: d.name
        for d in target_hook_definitions(hooks)
        if d.name != session_start.id
    }

    def resolve(invocation: Any, name: str) -> Any:
        return resolve_target_hook_callable(
            invocation, name, hooks=hooks, env=env, session_start_contexts=contexts
        )

    for _, point, cls in cases:
        assert resolve(cls.model_construct(), by_point[point]) is not None
    assert resolve(caps.PreAgentTurnHookInvocation.model_construct(), session_start.id)
    assert resolve(caps.PreToolCallHookInvocation.model_construct(), "missing") is None
    assert resolve(object(), by_point["pre_tool_call"]) is None
