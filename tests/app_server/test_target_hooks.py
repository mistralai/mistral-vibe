from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import shlex
import sys
from types import SimpleNamespace
from typing import Any, cast

from mistralai.vibe.harness.core import protocol as core_protocol
from mistralai.vibe.harness.runtime import capabilities as caps
from mistralai.vibe.harness.runtime.capabilities.registrations import (
    CallableRegistration,
)
import pytest

from mistralai_vibe_local_harness.vibe._hook_config import (
    CompiledHooks,
    ForeignHookDefinition,
    compile_foreign_hooks,
)
from mistralai_vibe_local_harness.vibe._runtime_config import LocalRuntimeAdapterConfig
from vibe.app_server._host_hooks import (
    SessionStartContexts,
    session_start_context_binding,
)
from vibe.app_server._runtime_host_port import context_capabilities
from vibe.app_server._target_hooks import (
    TargetHookEnv,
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
            session_start_contexts=SessionStartContexts(),
            agents=SimpleNamespace(
                active_agent=SimpleNamespace(name=ctx_state["agent"])
            ),
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(
                    get_active_model=lambda: active_model, models={"m": active_model}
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
    root_ws = cast(Any, SimpleNamespace(definition=root_def))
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
