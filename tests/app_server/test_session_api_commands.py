"""The commands the adapter sends through the Session API."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import fields, replace
import json
from pathlib import Path
import time
from typing import Any, cast

import pytest

from mistralai_vibe_local_harness.protocol import (
    RustCompletionResult,
    RustCompletionResultToolCallPart,
    RustCompletionSucceededEvent,
    RustContextSettings,
    RustEnabledAgentTools,
    RustHarnessCapabilitySet,
    RustHarnessConfig,
    RustHarnessSettings,
    RustProvidedToolDefinition,
    RustRuntimeBuiltinToolCall,
    RustRuntimeBuiltinToolCallAction,
    RustTextContentBlock,
    RustTokenUsage,
    RustToolGroupDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.models import (
    ToolDefinition,
)
from mistralai_vibe_local_harness.session_api.app_server.session.transport import (
    SessionTurnConflictError,
    UnsupportedSessionProcedureError,
)
from mistralai_vibe_local_harness.session_protocol import (
    SessionReadParams,
    SessionStartParams,
)
from mistralai_vibe_local_harness.vibe import (
    CompletionPricing,
    SharedCompletionBudget,
    UnifiedHarnessSessionBackendHost,
    _completion,
    _local_actions,
)
from mistralai_vibe_local_harness.vibe._host import _core_config
from mistralai_vibe_local_harness.vibe._runtime_config import (
    LocalModelRoute,
    LocalRuntimeAdapterConfig,
    SessionConfig,
)
from mistralai_vibe_local_harness.vibe._session_api_state import SessionApiView
from mistralai_vibe_local_harness.vibe._session_api_transport import (
    LocalSessionApiTransport,
)
from tests.app_server._session_api_harness import use_model_calling_one_tool
from vibe.app_server._session_api_commands import SessionApiCommands, _is_model_switch
from vibe.app_server.models import TextContentBlock
from vibe.app_server.protocol import (
    CallbackResult,
    CallbackResultParams,
    TurnStartParams,
)

USAGE = RustTokenUsage(input_tokens=10, output_tokens=5, total_tokens=15)


def _view(commands: SessionApiCommands) -> SessionApiView:
    assert isinstance(commands.transport, LocalSessionApiTransport)
    return commands.transport.view


def _start(session_id: str, text: str) -> TurnStartParams:
    return TurnStartParams(
        session_id=session_id,
        message=[TextContentBlock(text=text)],
        client_user_message_id="user-entry-1",
    )


@pytest.fixture
def model_using_one_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    use_model_calling_one_tool(monkeypatch, call_id="call-model-1")


@pytest.mark.asyncio
async def test_a_model_switch_goes_through_config_write_with_its_limits(
    tmp_path: Path, model_using_one_tool: None
) -> None:
    """*Prepare*: A session promoted by one Turn, with its Session API commands.
    *Do*: Apply a configuration that switches to a smaller, text-only model and
        carries the app server's template task ID, as a Vibe ``/model`` switch
        does. Then apply one that also changes the request headers.
    *Assert*: The first goes through ``config/write`` with the new limits; the
        template task ID does not count as a change. The second changes more
        than the model, so it goes to the Runtime directly.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)
    await commands.start_turn(_start(session.session_id, "Read a"))
    await session._wait_for_pending_turns()
    core, local = session.core_config, session.adapter_config
    assert core is not None
    assert local is not None
    context = core.settings.context
    small_facts = context.model_facts.model_copy(
        update={
            "context_window": 65_536,
            "compaction_threshold": 32_768,
            "compaction_threshold_max": 40_000,
            "input_modalities": ["text"],
        }
    )
    switched_core = core.model_copy(
        update={
            "task_id": "app-server-template",
            "settings": core.settings.model_copy(
                update={
                    "context": context.model_copy(update={"model_facts": small_facts})
                }
            ),
        }
    )
    small_route = replace(local.active_model, model="small-model")

    # Do
    await commands.apply_config(
        SessionConfig(
            core=switched_core,
            local=replace(
                local,
                active_model=small_route,
                # The alias the user knows the new model by moves with it.
                active_model_alias="small",
                compaction_model=small_route,
            ),
        )
    )
    after_write = session.adapter_config
    assert after_write is not None
    alias_after_write = after_write.active_model_alias
    await commands.apply_config(
        SessionConfig(
            core=switched_core,
            local=replace(
                after_write,
                active_model=replace(after_write.active_model, model="model-c"),
                extra_headers={"x-team": "qa"},
            ),
        )
    )

    # Assert
    view = _view(commands)
    assert view.agent_config is not None
    written = cast(dict[str, Any], view.agent_config["completion"])
    assert written["model"] == "small-model"
    assert written["context_window"] == 65_536
    assert written["input_modalities"] == ["text"]
    assert alias_after_write == "small"
    assert session.adapter_config is not None
    assert session.adapter_config.active_model.model == "model-c"
    assert session.adapter_config.extra_headers == {"x-team": "qa"}
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_classifier_pricing_change_is_not_part_of_a_model_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A resident session with classifier pricing on a large model.
    *Do*: Apply a smaller active model together with different classifier pricing.
    *Assert*: The combined change goes directly to the Runtime, because classifier
        pricing is independent utility-completion configuration.
    """
    # Prepare
    original_pricing = CompletionPricing(input_per_million=1, output_per_million=2)
    changed_pricing = CompletionPricing(input_per_million=3, output_per_million=4)
    host, session, commands, _provider = await _session_on_a_large_model(
        tmp_path, monkeypatch, classifier_pricing=original_pricing
    )
    core, local = session.core_config, session.adapter_config
    assert core is not None
    assert local is not None
    small = _route("small-model", 65_536, 32_768)
    switched = _switch(core, local, small, 65_536)

    # Do
    await commands.apply_config(
        replace(
            switched, local=replace(switched.local, classifier_pricing=changed_pricing)
        )
    )

    # Assert
    view = _view(commands)
    assert view.agent_config is None
    assert session.adapter_config is not None
    assert session.adapter_config.active_model.model == "small-model"
    assert session.adapter_config.classifier_pricing == changed_pricing
    await commands.close()
    await host.shutdown()


class _Policy:
    """A Smart Approve policy: each derivation builds a new one."""

    async def decide(self, call: Any, rules: Any, facts: Any) -> Any:
        raise AssertionError("not decided in this test")

    async def settled(self, call: Any, settlement: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_a_model_switch_with_a_rebuilt_smart_approve_policy_goes_through_config_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A resident session decided by one Smart Approve policy.
    *Do*: Apply a model switch that carries the policy its new derivation built.
    *Assert*: The switch goes through ``config/write`` and nothing else: the
        running policy reads the adopted classifier route from the context.
    """
    # Prepare
    running = _Policy()
    host, session, commands, _provider = await _session_on_a_large_model(
        tmp_path, monkeypatch, tool_policy=running
    )
    core, local = session.core_config, session.adapter_config
    assert core is not None
    assert local is not None
    small = _route("small-model", 65_536, 32_768)
    switched = _switch(core, local, small, 65_536)
    rebuilt = _Policy()

    # Do
    await commands.apply_config(
        replace(switched, local=replace(switched.local, tool_policy=rebuilt))
    )

    # Assert
    view = _view(commands)
    assert view.agent_config is not None
    assert view.agent_config["completion"]["model"] == "small-model"  # type: ignore[index]
    assert session.adapter_config is not None
    assert session.adapter_config.tool_policy is running
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limits", "through_config_write"),
    [({"max_price": 10}, False), ({"max_total_tokens": 1_000}, True)],
    ids=["price-budget", "token-budget"],
)
async def test_a_priced_model_switch_under_a_price_budget_keeps_the_new_price(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limits: dict[str, Any],
    through_config_write: bool,
) -> None:
    """*Prepare*: A resident budgeted session on a large priced model.
    *Do*: Switch to a smaller model with a different price.
    *Assert*: Under a price budget the switch goes to the Runtime directly, so
        the route keeps the new price ``config/write`` cannot carry; under a
        token budget it still goes through ``config/write``.
    """
    # Prepare
    budget = SharedCompletionBudget(**limits)
    large_price = CompletionPricing(input_per_million=3, output_per_million=9)
    small_price = CompletionPricing(input_per_million=1, output_per_million=2)
    host, session, commands, _provider = await _session_on_a_large_model(
        tmp_path, monkeypatch, pricing=large_price, completion_budget=budget
    )
    core, local = session.core_config, session.adapter_config
    assert core is not None
    assert local is not None
    small = _route("small-model", 65_536, 32_768, pricing=small_price)

    # Do
    await commands.apply_config(_switch(core, local, small, 65_536))

    # Assert
    assert (_view(commands).agent_config is not None) is through_config_write
    assert session.adapter_config is not None
    assert session.adapter_config.active_model.model == "small-model"
    if not through_config_write:
        assert session.adapter_config.active_model.pricing == small_price
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_tools_write_while_a_turn_runs_is_refused_as_a_turn_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A Session on the Session API path whose Turn runs, its model
        call held, as when a reopened Session's Turn waits on an approval.
    *Do*: Write the app server's tools.
    *Assert*: The write is refused with the Session API's Turn conflict, which
        the tool bridge waits out to write between Turns.
    """
    # Prepare
    called = asyncio.Event()
    release = asyncio.Event()

    async def held(*_args: Any, **_kwargs: Any) -> Any:
        called.set()
        await release.wait()
        raise RuntimeError("released")

    monkeypatch.setattr(_local_actions, "execute_completion", held)
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)
    await commands.start_turn(_start(session.session_id, "Wait"))
    await asyncio.wait_for(called.wait(), timeout=5)

    # Do
    with pytest.raises(SessionTurnConflictError):
        await commands.write_tools([
            ToolDefinition(namespace="vibe", name="todo", model_access="direct")
        ])

    # Assert
    release.set()
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_start_reply_without_a_start_time_gets_the_current_time(
    tmp_path: Path, model_using_one_tool: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Session API commands whose ``turn/start`` reply leaves out the
        Turn's start time, as a runtime may while its pre-turn Hook decides.
    *Do*: Start a Turn.
    *Assert*: The started Turn carries the current time, not 0.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)
    request = commands.transport.request

    async def without_start_time(method: str, params: Any, result_type: Any) -> Any:
        response = await request(method, params, result_type)
        if method != "app_server/session/turn/start":
            return response
        turn = response.turn.model_copy(update={"started_at": None})
        return response.model_copy(update={"turn": turn})

    monkeypatch.setattr(commands.transport, "request", without_start_time)
    before = int(time.time() * 1000)

    # Do
    result = await commands.start_turn(_start(session.session_id, "Read a"))

    # Assert
    assert result.response.started_at >= before
    await session._wait_for_pending_turns()
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_turn_start_with_content_meta_reaches_the_session(
    tmp_path: Path, model_using_one_tool: None
) -> None:
    """*Prepare*: Session API commands of a session another one started.
    *Do*: Start a Turn whose content meta names that starter, which the API's
        Turn start has no field for.
    *Assert*: The Turn reaches the Session with its meta, so smart approve
        takes it as the starter's delegated request.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)

    # Do
    result = await commands.start_turn(
        _start(session.session_id, "Read a"),
        content_meta={
            "vibe.fromSession": {"sessionId": "starter-1", "role": "starter"}
        },
    )
    if result.after_response is not None:
        result.after_response()
    await session._wait_for_pending_turns()

    # Assert
    request = session.request_in_force()
    assert request is not None
    assert (request.text, request.delegated) == ("Read a", True)
    await commands.close()
    await host.shutdown()


class _ProviderRequests:
    """Stand in for the Mistral adapter and record what each request carries."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, float | None, int | None]] = []

    async def __call__(
        self,
        _messages: Any,
        _tools: Any,
        config: LocalRuntimeAdapterConfig,
        _credential: Any,
        route: LocalModelRoute,
        **_kwargs: Any,
    ) -> RustCompletionResult:
        self.sent.append((route.model, route.top_p, config.max_tokens))
        return RustCompletionResult(
            parts=[RustTextContentBlock(text="ok")], finish_reason="stop", usage=USAGE
        )


def _route(model: str, window: int, threshold: int, **knobs: Any) -> LocalModelRoute:
    """A model route as the app server derives it, with its output room."""
    return LocalModelRoute(model=model, output_room=window - threshold, **knobs)


def _switch(
    core: Any, local: LocalRuntimeAdapterConfig, route: LocalModelRoute, window: int
) -> SessionConfig:
    """The configuration a Vibe ``/model`` switch pushes: route and facts move."""
    context = core.settings.context
    facts = context.model_facts.model_copy(
        update={
            "context_window": window,
            "compaction_threshold": window // 2,
            "compaction_threshold_max": window // 2,
        }
    )
    return SessionConfig(
        core=core.model_copy(
            update={
                "settings": core.settings.model_copy(
                    update={
                        "context": context.model_copy(update={"model_facts": facts})
                    }
                )
            }
        ),
        local=replace(local, active_model=route, compaction_model=route),
    )


async def _session_on_a_large_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    pricing: CompletionPricing | None = None,
    **config: Any,
) -> tuple[
    UnifiedHarnessSessionBackendHost, Any, SessionApiCommands, _ProviderRequests
]:
    provider = _ProviderRequests()
    monkeypatch.setattr(_completion, "execute_mistral_completion", provider)
    large = _route("large-model", 262_144, 131_072, pricing=pricing)
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(
            cwd=tmp_path,
            session_api=True,
            active_model=large,
            compaction_model=large,
            **config,
        ),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)
    await commands.start_turn(_start(session.session_id, "first"))
    await session._wait_for_pending_turns()
    return host, session, commands, provider


async def _turn(commands: SessionApiCommands, session: Any, text: str) -> None:
    await commands.start_turn(_start(session.session_id, text))
    await session._wait_for_pending_turns()


@pytest.mark.asyncio
async def test_a_model_switch_during_a_turn_is_refused_as_a_turn_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session on a large model whose second Turn waits on its model.
    *Do*: Apply a model switch, which goes through ``config/write``.
    *Assert*: It is refused with ``SessionTurnConflictError``, which the
        adapter's deferred configuration parks until the Turn ends.
    """
    # Prepare
    host, session, commands, _provider = await _session_on_a_large_model(
        tmp_path, monkeypatch
    )
    asked = asyncio.Event()
    release = asyncio.Event()

    async def held(action: Any, *_args: Any, **_kwargs: Any) -> Any:
        asked.set()
        await release.wait()
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[RustTextContentBlock(text="done")],
                finish_reason="stop",
                usage=USAGE,
            ),
        )

    monkeypatch.setattr(_local_actions, "execute_completion", held)
    await commands.start_turn(_start(session.session_id, "second"))
    await asyncio.wait_for(asked.wait(), timeout=10)
    core, local = session.core_config, session.adapter_config
    assert core is not None
    assert local is not None

    # Do
    try:
        with pytest.raises(SessionTurnConflictError):
            await commands.apply_config(
                _switch(core, local, _route("small-model", 65_536, 32_768), 65_536)
            )
    finally:
        release.set()
        await session._wait_for_pending_turns()
        await commands.close()
        await host.shutdown()


@pytest.mark.asyncio
async def test_a_switch_back_drops_what_only_the_other_model_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session on a large model that sets no ``top_p`` and no
        output cap, switched through ``config/write`` to a small model that
        sets both.
    *Do*: Switch back to the large model, as a Vibe ``/model`` switch does,
        and run a Turn.
    *Assert*: The request on the large model carries neither the small
        model's ``top_p`` nor its output cap, and the configuration the
        Session API reads back carries neither key.
    """
    # Prepare
    host, session, commands, provider = await _session_on_a_large_model(
        tmp_path, monkeypatch
    )
    core, local = session.core_config, session.adapter_config
    large = local.active_model
    small = _route("small-model", 65_536, 32_768, top_p=0.5, max_output_tokens=1_234)
    await commands.apply_config(_switch(core, local, small, 65_536))
    await _turn(commands, session, "on small")

    # Do
    await commands.apply_config(_switch(core, local, large, 262_144))
    await _turn(commands, session, "back on large")

    # Assert
    assert provider.sent[1] == ("small-model", 0.5, None)
    assert provider.sent[-1] == ("large-model", None, None)
    view = _view(commands)
    assert view.agent_config is not None
    written = cast(dict[str, Any], view.agent_config["completion"])
    assert written["model"] == "large-model"
    assert "top_p" not in written
    assert "max_tokens" not in written
    assert "max_output_tokens" not in written
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_switch_to_a_smaller_model_clamps_the_output_cap_to_its_room(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session with a 50,000-token output cap for agent and
        compaction requests, on a large model whose window leaves 131,072
        tokens of room at the compaction threshold.
    *Do*: Switch through ``config/write`` to a model with a 65,536-token
        window and a 32,768-token threshold, then run a Turn.
    *Assert*: The request's ``max_tokens`` is held to the 32,768 tokens the
        small model leaves, and compaction, which follows the model, is held
        the same way.
    """
    # Prepare
    host, session, commands, provider = await _session_on_a_large_model(
        tmp_path, monkeypatch, agent_max_tokens=50_000, compaction_max_tokens=50_000
    )
    core, local = session.core_config, session.adapter_config
    small = _route("small-model", 65_536, 32_768)

    # Do
    await commands.apply_config(_switch(core, local, small, 65_536))
    await _turn(commands, session, "on small")

    # Assert
    assert provider.sent[0] == ("large-model", None, 50_000)
    assert provider.sent[-1] == ("small-model", None, 32_768)
    after = session.adapter_config
    assert after is not None
    assert after.active_model.output_room == 32_768
    assert after.compaction_model.output_room == 32_768
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_a_model_switch_goes_through_config_write_with_connector_tools_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A resident session whose Core advertises a connector tool
        group, which the Session adds from its own connector snapshot and an
        app server derivation never carries.
    *Do*: Apply a model switch derived without that group, as a Vibe ``/model``
        switch is.
    *Assert*: The switch goes through ``config/write``, and the Core keeps the
        connector group.
    """
    # Prepare
    host, session, commands, _provider = await _session_on_a_large_model(
        tmp_path, monkeypatch
    )
    derived_core, local = session.core_config, session.adapter_config
    runtime = session._runtime
    connector = RustToolGroupDefinition(
        name="connector_demo",
        description="A connector's tools",
        tools=[
            RustProvidedToolDefinition(
                name="search",
                description="Search",
                input_schema={"type": "object"},
                exposure="programmatic",
            )
        ],
    )
    await runtime.reconfigure_capability_dimension(
        lambda live: live.model_copy(
            update={"tool_groups": [*live.tool_groups, connector]}, deep=True
        )
    )
    small = _route("small-model", 65_536, 32_768)

    # Do
    await commands.apply_config(_switch(derived_core, local, small, 65_536))

    # Assert
    view = _view(commands)
    assert view.agent_config is not None
    assert view.agent_config["completion"]["model"] == "small-model"  # type: ignore[index]
    live = session.core_config
    assert live is not None
    assert "connector_demo" in [group.name for group in live.capabilities.tool_groups]
    await commands.close()
    await host.shutdown()


class _RootSpawnsWaitingChild:
    """The root spawns one subagent; the subagent waits until released."""

    def __init__(self) -> None:
        self.child_started = asyncio.Event()
        self.child_release = asyncio.Event()
        self.root_completions = 0

    async def __call__(
        self, action: Any, _messages: Any, _tools: Any, _config: Any, **_kwargs: Any
    ) -> RustCompletionSucceededEvent:
        if action.turn_id is not None and action.turn_id.startswith("child-"):
            self.child_started.set()
            await self.child_release.wait()
            return _answer(action, "child done")
        self.root_completions += 1
        if self.root_completions > 1:
            return _answer(action, "done")
        spawn = (
            "async function main() { await tools.agents.spawn("
            '{name: "researcher", instructions: "Follow the message.",'
            ' message: "Investigate"}); return "spawned"; }'
        )
        return RustCompletionSucceededEvent(
            action_id=action.action_id,
            result=RustCompletionResult(
                parts=[
                    RustCompletionResultToolCallPart(
                        id="program-1",
                        name="run_typescript",
                        arguments_json=json.dumps({"code": spawn}),
                    )
                ],
                finish_reason="tool_call",
                usage=USAGE,
            ),
        )


def _answer(action: Any, text: str) -> RustCompletionSucceededEvent:
    return RustCompletionSucceededEvent(
        action_id=action.action_id,
        result=RustCompletionResult(
            parts=[RustTextContentBlock(text=text)], finish_reason="stop", usage=USAGE
        ),
    )


def _subagents_enabled_config() -> Any:
    config = _core_config("runtime-template")
    tools = config.settings.tools.model_copy(
        update={"subagents": RustEnabledAgentTools()}, deep=True
    )
    return config.model_copy(
        update={"settings": config.settings.model_copy(update={"tools": tools})},
        deep=True,
    )


@pytest.mark.asyncio
async def test_a_subagent_approval_is_answered_through_the_session_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A root whose subagent waits on an approval for `bash`.
    *Do*: Answer the approval through the root's commands, addressed to the
        subagent.
    *Assert*: The answer reaches the subagent through the Session API transport:
        its tool call is approved and its callback closes.
    """
    # Prepare
    model = _RootSpawnsWaitingChild()
    monkeypatch.setattr(_local_actions, "execute_completion", model)
    host = UnifiedHarnessSessionBackendHost(tmp_path / "sessions")
    host.configure_runtime(
        _subagents_enabled_config(),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, roots=(tmp_path,), session_api=True),
    )
    root = await host.start(SessionStartParams(history_limit=20), cwd=str(tmp_path))
    commands = SessionApiCommands.local(root, host)
    await commands.start_turn(_start(root.session_id, "Delegate"))
    await asyncio.wait_for(model.child_started.wait(), timeout=5)
    [record] = host.child_session_records(root.session_id)
    child = host.live_child(root.session_id, record.child_session_id)
    assert child is not None
    child_turn = child.active_turn_id
    assert child_turn is not None
    approval = asyncio.create_task(
        child._request_approval(
            RustRuntimeBuiltinToolCallAction(
                action_id="approval-action",
                turn_id=child_turn,
                call_id="approval-call",
                call=RustRuntimeBuiltinToolCall(
                    name="file_system.bash", arguments={"command": "echo hi"}
                ),
            )
        )
    )
    while not child.open_callbacks():
        await asyncio.sleep(0)
    [callback] = child.open_callbacks()

    # Do
    await commands.respond_to_callback(
        CallbackResultParams(
            session_id=record.child_session_id,
            result=CallbackResult(
                callback_id=str(callback["callbackId"]),
                output={"decision": {"type": "approve"}},
            ),
        )
    )

    # Assert
    assert (await asyncio.wait_for(approval, timeout=5)).approved
    assert child.open_callbacks() == ()
    model.child_release.set()
    await commands.close()
    await host.shutdown()


@pytest.mark.parametrize("change", ["model", "budget", "both"])
def test_execution_metadata_policy_is_not_a_model_switch(change: str) -> None:
    core = _core_config("policy-model-switch")
    local = LocalRuntimeAdapterConfig(execution_metadata_limit=7)
    pushed = replace(
        local,
        active_model=replace(local.active_model, model="changed-model")
        if change != "budget"
        else local.active_model,
        execution_metadata_limit=8 if change != "model" else 7,
    )
    assert _is_model_switch(core, local, SessionConfig(core=core, local=pushed)) == (
        change == "model"
    )


# What a model switch through ``config/write`` was designed against. Model
# switches are recognised by comparing the pushed configuration with the
# running one (``_is_model_switch``), so a new field decides, by default, that
# every model switch goes to the runtime directly. Add a field here only once
# you know whether a model switch changes it, and update ``_is_model_switch``
# to match.
_KNOWN_LOCAL_FIELDS = frozenset({
    "active_agent",
    "active_model",
    "active_model_alias",
    "affinity_id",
    "agent_max_tokens",
    "api_style",
    "backend",
    "base_url",
    "bypass_approval",
    "classifier_model",
    "classifier_pricing",
    "classifier_provider",
    "client_certificate",
    "command_environment",
    "compaction_max_tokens",
    "compaction_model",
    "compaction_reasoning_limit_tokens",
    "completion_budget",
    "completion_metadata",
    "correlation_id_sink",
    "credentials",
    "emits_finish_reason",
    "enable_system_trust_store",
    "env",
    "extra_headers",
    "execution_metadata_limit",
    "helper_crashes",
    "http_transport_pool",
    "idle_starts",
    "malformed_tool_calls_sink",
    "max_tokens",
    "model",
    "model_request_sink",
    "permission_resolver",
    "tool_policy",
    "process_authority",
    "project_id",
    "provided_tool_mode",
    "declared_tool_mode",
    "provider",
    "reasoning_field_name",
    "region",
    "request_sent_sink",
    "retry_max_elapsed_time_s",
    "credential_wait_s",
    "sandbox",
    "session_api",
    "shell",
    "skills",
    "stream_idle_timeout_s",
    "subagent_max_children",
    "subagent_max_concurrent_turns",
    "temperature",
    "thinking",
    "timeout_s",
    "tool_modes",
    "tool_result_images",
    "wake_idle_on_commands",
    "workspace",
})
_KNOWN_CORE_FIELDS = {
    "config": frozenset({
        "capabilities",
        "plugins",
        "settings",
        "system_instructions",
        "task_id",
    }),
    "capabilities": frozenset({
        "agent_types",
        "hook_bindings",
        "knowledge_folders",
        "skills",
        "tool_groups",
    }),
    "settings": frozenset({"context", "prompts", "tools", "turn"}),
    "context": frozenset({
        # Where requests carry the Session's catalogs (`RustCatalogPlacement`,
        # ADR 0041). The app server never writes it and it does not follow the
        # model: a model switch keeps it, and a push that changes it goes to
        # the runtime directly, which is right.
        "catalogs",
        "compaction",
        "compaction_model_input_modalities",
        "compaction_model_window",
        # The bound on live instructions, relative to the compaction threshold,
        # so a model switch keeps it; any other change of it is no model switch.
        "instructions",
        "model_facts",
        "notifications",
    }),
}


def test_the_model_switch_check_knows_every_runtime_config_field() -> None:
    """*Prepare*: The fields of the runtime configuration a push carries.
    *Do*: Compare them with the fields the model-switch check was written for.
    *Assert*: They match, so a new field cannot silently change whether model
        switches go through ``config/write``.
    """
    # Prepare
    local = {field.name for field in fields(LocalRuntimeAdapterConfig)}
    core = {
        "config": set(RustHarnessConfig.model_fields),
        "capabilities": set(RustHarnessCapabilitySet.model_fields),
        "settings": set(RustHarnessSettings.model_fields),
        "context": set(RustContextSettings.model_fields),
    }

    # Do
    new_local = sorted(local - _KNOWN_LOCAL_FIELDS)
    gone_local = sorted(_KNOWN_LOCAL_FIELDS - local)
    changed_core = {
        name: sorted(core[name] ^ known)
        for name, known in _KNOWN_CORE_FIELDS.items()
        if core[name] != known
    }

    # Assert
    assert (new_local, gone_local, changed_core) == ([], [], {})


@pytest.mark.asyncio
async def test_rename_through_the_local_transport_is_refused(tmp_path: Path) -> None:
    """*Prepare*: A local Session with its Session API commands.
    *Do*: Rename it through ``SessionApiCommands.rename``.
    *Assert*: The local transport does not serve the catalog, so the rename is
        refused and the title stays unset: a local Session is renamed through
        its Host.
    """
    # Prepare
    host = UnifiedHarnessSessionBackendHost(tmp_path)
    host.configure_runtime(
        _core_config("runtime-template"),
        LocalRuntimeAdapterConfig.at(cwd=tmp_path, session_api=True),
    )
    session = await host.start(SessionStartParams(history_limit=50))
    commands = SessionApiCommands.local(session)

    # Do
    with pytest.raises(UnsupportedSessionProcedureError):
        await commands.rename("Billing retries")

    # Assert
    snapshot = await host.read(
        SessionReadParams(session_id=session.session_id, history_limit=1)
    )
    assert snapshot.snapshot.state.session.title is None
    await commands.close()
    await host.shutdown()


@pytest.mark.asyncio
async def test_interrupt_turn_forwards_reason_and_defaults_to_client_interrupt(
    tmp_path: Path,
) -> None:
    """*Prepare*: ``SessionApiCommands`` over a fake transport and
        ``DirectCommands`` over a fake runtime Session.
    *Do*: Interrupt a Turn without a reason and with an explicit reason on
        both command paths.
    *Assert*: Without a reason, the Session API path sends ``CLIENT_INTERRUPT``
        and the direct path forwards the params unchanged; with an explicit
        reason, both paths forward that reason.
    """
    # Prepare
    from vibe.app_server._session_commands import DirectCommands
    from vibe.app_server._session_projection import CLIENT_INTERRUPT
    from vibe.app_server.protocol import TurnInterruptParams

    sent_api: list[Any] = []

    class _FakeTransport:
        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, params: Any, result_type: Any) -> Any:
            sent_api.append((method, params))
            return result_type(last_event_id="e1")

    sent_direct: list[object] = []

    class _FakeSession:
        session_id = "s1"

        async def interrupt_turn(self, params: object) -> object:
            sent_direct.append(params)
            return type(
                "_Reply",
                (),
                {
                    "response": {"accepted": True, "last_event_id": 1},
                    "after_response": None,
                    "on_response_abandoned": None,
                },
            )()

    params = TurnInterruptParams(session_id="s1", expected_turn_id="t1")
    api_commands = SessionApiCommands(
        _FakeSession(),  # type: ignore[arg-type]
        transport=_FakeTransport(),  # type: ignore[arg-type]
    )
    direct_commands = DirectCommands(_FakeSession())  # type: ignore[arg-type]

    # Do
    await api_commands.interrupt_turn(params)
    await api_commands.interrupt_turn(params, reason="approval rejected")
    await direct_commands.interrupt_turn(params)
    await direct_commands.interrupt_turn(params, reason="approval rejected")

    # Assert
    assert [p.reason for _, p in sent_api] == [CLIENT_INTERRUPT, "approval rejected"]
    assert sent_direct[0] is params
    assert (
        sent_direct[1].session_id,  # type: ignore[attr-defined]
        sent_direct[1].expected_turn_id,  # type: ignore[attr-defined]
        sent_direct[1].reason,  # type: ignore[attr-defined]
    ) == ("s1", "t1", "approval rejected")


def test_a_question_answer_is_the_tool_result_the_direct_path_gives() -> None:
    """*Prepare*: A client's answer to a question.
    *Do*: Build the tool result it answers the question's callback with.
    *Assert*: The answer is the structured output, and its JSON the text.
    """
    # Prepare
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        TextContentBlock as ApiTextContentBlock,
    )
    from vibe.app_server._session_api_commands import question_answer
    from vibe.app_server.protocol import CallbackResult

    answer = {
        "answers": [{"question": "Ship?", "answer": "Yes", "isOther": False}],
        "cancelled": False,
    }
    result = CallbackResult(
        callback_id="user-input-call-1", output={"type": "user_input", "result": answer}
    )

    # Do
    api_result = question_answer("api-callback-1", result)

    # Assert
    assert api_result.callback_id == "api-callback-1"
    assert api_result.output == answer
    [block] = api_result.content or []
    assert isinstance(block, ApiTextContentBlock)
    assert json.loads(block.text) == api_result.output
    assert api_result.error is None


def test_a_question_answer_without_its_result_is_refused() -> None:
    """*Prepare*: An answer that is not a ``user_input`` answer.
    *Do*: Build its tool result.
    *Assert*: It is refused rather than sent to the model as nothing.
    """
    # Prepare
    from pydantic import ValidationError

    from vibe.app_server._session_api_commands import question_answer
    from vibe.app_server.protocol import CallbackResult

    result = CallbackResult(callback_id="user-input-call-1", output={"answers": []})

    # Do / Assert
    with pytest.raises(ValidationError):
        question_answer("api-callback-1", result)


@pytest.mark.parametrize(
    "answer",
    [
        {"answers": [], "canceled": True},
        {
            "answers": [{"question": "Ship?", "answer": "Yes", "isOtherr": True}],
            "cancelled": False,
        },
    ],
    ids=["misspelled-cancelled", "misspelled-answer-field"],
)
def test_a_question_answer_with_unknown_fields_is_refused(
    answer: dict[str, Any],
) -> None:
    from pydantic import ValidationError

    from vibe.app_server._session_api_commands import question_answer
    from vibe.app_server.protocol import CallbackResult

    result = CallbackResult(
        callback_id="user-input-call-1", output={"type": "user_input", "result": answer}
    )

    with pytest.raises(ValidationError):
        question_answer("api-callback-1", result)


def test_a_refused_question_fails_its_call_with_a_fixed_code() -> None:
    """*Prepare*: A client's refusal of a question, with a code of its own.
    *Do*: Build the tool result.
    *Assert*: The call fails with the direct path's code and the client's message.
    """
    # Prepare
    from vibe.app_server._session_api_commands import (
        QUESTION_DELIVERY_FAILED,
        question_answer,
    )
    from vibe.app_server.protocol import CallbackResult, CallbackResultError

    result = CallbackResult(
        callback_id="user-input-call-1",
        error=CallbackResultError(code="client_code", message="Cannot show it"),
    )

    # Do
    api_result = question_answer("api-callback-1", result)

    # Assert
    assert api_result.error is not None
    assert (api_result.error.code, api_result.error.message) == (
        QUESTION_DELIVERY_FAILED,
        "Cannot show it",
    )


@pytest.mark.asyncio
async def test_target_session_api_commands_forward_content_meta_over_transport(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.session_api.app_server.session.models import (
        ImageContentBlock as ApiImageContentBlock,
        TextContentBlock as ApiTextContentBlock,
        TurnState,
    )
    from vibe.app_server._session_api_projection import INJECTED
    from vibe.app_server._session_backend_port import SessionBackendError
    from vibe.app_server._target_runtime_session import TargetRuntimeSession
    from vibe.app_server.models import (
        ImageAttachment,
        ImageContentBlock,
        InlineImageSource,
    )
    from vibe.app_server.protocol import TurnSteerParams
    from vibe.user_content import UserDisplayContent

    sent: list[tuple[str, Any]] = []

    class _FakeTargetTransport:
        session_id = "s-target"
        idle_admission = staticmethod(contextlib.nullcontext)

        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, params: Any, result_type: Any) -> Any:
            sent.append((method, params))
            if method == "app_server/session/turn/start":
                return result_type(
                    turn=TurnState(id="turn-1", status="running", started_at=100),
                    last_event_id="e1",
                )
            return result_type(last_event_id="e2")

    transport = _FakeTargetTransport()
    session = TargetRuntimeSession(
        cast(Any, transport),
        cwd=str(tmp_path),
        ephemeral=False,
        started_by_session_id="starter-1",
        ended_left_turn=False,
        on_shutdown=lambda: None,
        derived=cast(Any, object()),
        provider=None,
        pins=cast(Any, None),
        observations=cast(Any, object()),
    )
    commands = SessionApiCommands.for_target(
        session, cast(Any, transport), cast(Any, object()), lambda _: None
    )
    sender_meta: dict[str, Any] = {
        "vibe.fromSession": {"sessionId": "starter-1", "role": "starter"}
    }

    started = await commands.start_turn(
        TurnStartParams(
            session_id="s-target",
            message=[TextContentBlock(text="handed task")],
            injected=True,
        ),
        content_meta=sender_meta,
    )
    assert started.response.id == "turn-1"

    image_only = ImageContentBlock(
        attachment=ImageAttachment(
            alias="shot",
            source=InlineImageSource(data="aW1hZ2U="),
            mime_type="image/png",
        )
    )
    await commands.start_turn(
        TurnStartParams(session_id="s-target", message=[image_only]),
        content_meta=sender_meta,
    )

    await commands.steer_turn(
        TurnSteerParams(
            session_id="s-target",
            expected_turn_id="turn-1",
            message=[TextContentBlock(text="follow-up from starter")],
        ),
        content_meta=sender_meta,
    )

    assert [method for method, _ in sent] == [
        "app_server/session/turn/start",
        "app_server/session/turn/start",
        "app_server/session/turn/steer",
    ]
    start_text_block = sent[0][1].message[0]
    assert isinstance(start_text_block, ApiTextContentBlock)
    assert start_text_block.meta == {INJECTED: True, **sender_meta}

    start_image_block = sent[1][1].message[0]
    assert isinstance(start_image_block, ApiImageContentBlock)
    assert start_image_block.meta == sender_meta

    steer_text_block = sent[2][1].message[0]
    assert isinstance(steer_text_block, ApiTextContentBlock)
    assert steer_text_block.meta == sender_meta

    with pytest.raises(SessionBackendError):
        await commands.start_turn(
            TurnStartParams(
                session_id="s-target",
                message=[TextContentBlock(text="with display")],
                user_display_content=UserDisplayContent(
                    version="1", host="vibe", content=[]
                ),
            ),
            content_meta=sender_meta,
        )


@pytest.mark.asyncio
async def test_interrupt_turn_treats_unloaded_known_child_as_stale_turn_on_both_command_paths() -> (
    None
):
    """*Prepare*: A root session whose child is known by the host but not
    currently loaded (``live_child`` returns ``None``).
    *Do*: Call ``interrupt_turn`` for that child on both ``DirectSessionCommands``
    and ``SessionApiCommands``.
    *Assert*: Both raise ``HarnessStaleTurnError`` with ``active_turn_id=None``
    rather than reporting the child as not found or unsupported.
    """
    from types import SimpleNamespace

    from mistralai_vibe_local_harness.session_api.app_server.session import (
        UnsupportedSessionProcedureError,
    )
    from mistralai_vibe_local_harness.vibe import HarnessStaleTurnError
    from vibe.app_server._session_commands import DirectCommands
    from vibe.app_server.protocol import TurnInterruptParams

    class _UnloadedChildHost:
        def references_child(self, root_session_id: str, child_session_id: str) -> bool:
            return root_session_id == "root" and child_session_id == "child-unloaded"

        def live_child(self, root_session_id: str, child_session_id: str) -> None:
            del root_session_id, child_session_id
            return None

    class _UnloadedChildTransport:
        async def open(self) -> None:
            return None

        async def close(self) -> None:
            return None

        async def request(self, method: str, _params: Any, _result_type: Any) -> Any:
            raise UnsupportedSessionProcedureError(
                method=method,
                backend="local",
                reason="subagent Session 'child-unloaded' is not loaded",
            )

    root = SimpleNamespace(session_id="root")
    host = _UnloadedChildHost()
    params = TurnInterruptParams(
        session_id="child-unloaded", expected_turn_id="child-turn-1"
    )

    direct = DirectCommands(cast(Any, root), host=cast(Any, host))
    api = SessionApiCommands(
        cast(Any, root), cast(Any, host), transport=cast(Any, _UnloadedChildTransport())
    )

    with pytest.raises(HarnessStaleTurnError) as direct_error:
        await direct.interrupt_turn(params)
    with pytest.raises(HarnessStaleTurnError) as api_error:
        await api.interrupt_turn(params)

    assert direct_error.value.details == {"active_turn_id": None}
    assert api_error.value.details == {"active_turn_id": None}
