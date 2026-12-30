"""The credential a target subagent's binding gets, by the provider it runs on."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
import os
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

from mistralai.vibe.harness.runtime.capabilities import CapabilitySourceNotFoundError
from mistralai.vibe.harness.runtime.capabilities.models import McpToolCallSucceeded
from mistralai.vibe.harness.runtime.errors import ToolNameCollisionError
import pytest

from mistralai_vibe_local_harness.session_api.app_server.session import models as api_m
from tests.app_server import test_target_mcp as mcp_t, test_target_mcp_http as http_t
from vibe.app_server import (
    _session_backend_port as port,
    _target_bash_runner,
    _target_mcp,
    _target_tail_reads as _tail,
    _unified_harness_backend_adapter as _adapter,
)
from vibe.core.config.models import ProviderConfig
from vibe.core.types import Backend
from vibe.utils import platform as platform_utils
from vibe.utils.session_environment import SessionEnvironment, using_session_environment

_store = pytest.importorskip("vibe.app_server._target_session_store")

_PROVIDERS = [
    ProviderConfig(
        name="gateway",
        api_base="https://gateway.test/v1",
        api_key_env_var="GATEWAY_API_KEY",
        api_style="openai",
    ),
    ProviderConfig(
        name="mistral",
        api_base="https://api.mistral.ai/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    ),
]
_GATEWAY = {
    "type": "openai",
    "base_url": "https://gateway.test/v1",
    "api_key_env_var": "GATEWAY_API_KEY",
}
_MISTRAL = {
    "type": "mistral",
    "base_url": "https://api.mistral.ai",
    "api_key_env_var": "MISTRAL_API_KEY",
}


_ANTHROPIC_PROVIDER = ProviderConfig(
    name="anthropic",
    api_base="https://api.anthropic.com",
    api_key_env_var="ANTHROPIC_API_KEY",
    api_style="anthropic",
)
_ANTHROPIC = {
    "type": "anthropic",
    "base_url": "https://api.anthropic.com",
    "api_key_env_var": "ANTHROPIC_API_KEY",
}
_OTHER_MISTRAL = {
    "type": "mistral",
    "base_url": "https://mistral.example.test",
    "api_key_env_var": "MISTRAL_API_KEY",
}


@dataclass
class _FakeOwner:
    token: str
    revision: str = "rev-1"
    rejected: list[tuple[str, str]] = field(default_factory=list)

    async def resolve(self) -> Any:
        return _store.target_credentials.ProviderCredentialSnapshot(
            token=self.token, headers={}, revision=self.revision
        )

    async def reject(self, *, observed_revision: str, reason: str) -> None:
        self.rejected.append((observed_revision, reason))


class _FakeContext:
    def __init__(
        self, providers: list[ProviderConfig], owners: Callable[[str], _FakeOwner]
    ) -> None:
        self.providers = providers
        self.provider_credentials = owners
        self.config = self.config_orchestrator = self


def _route_cfg(route: dict[str, Any]) -> Any:
    return _store.parse_completion_config({**route, "model": "route-model"})


async def _snapshot(delegate: Any) -> tuple[str, dict[str, str]]:
    res = await delegate.resolve()
    assert isinstance(res, _store.target_credentials.ProviderCredentialSnapshot)
    return res.token, dict(res.headers)


_BARE_MISTRAL = ProviderConfig(name="bare", api_base="", backend=Backend.MISTRAL)
_REKEYED_MISTRAL = _PROVIDERS[1].model_copy(update={"api_key_env_var": "MOVED_KEY"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("route", "root", "providers", "bound_ep", "moved_ep", "expected"),
    [
        (_MISTRAL, "gateway", None, None, None, "mistral"),
        (_ANTHROPIC, "gateway", None, None, None, "anthropic"),
        (_MISTRAL, "gateway", [_BARE_MISTRAL, *_PROVIDERS], None, None, "mistral"),
        (_MISTRAL, "removed-gw", _PROVIDERS, _MISTRAL, None, "removed-gw"),
        (_MISTRAL, "mistral", [_REKEYED_MISTRAL], _MISTRAL, None, "mistral"),
        (
            _GATEWAY,
            "mistral",
            [_PROVIDERS[1]],
            _GATEWAY,
            _MISTRAL,
            ("missing", "openai"),
        ),
        (
            {**_ANTHROPIC, "base_url": "https://foreign.anthropic.test"},
            "mistral",
            None,
            _MISTRAL,
            None,
            ("missing", "anthropic"),
        ),
        (
            _OTHER_MISTRAL,
            "removed-gw",
            _PROVIDERS,
            _MISTRAL,
            None,
            ("missing", "mistral"),
        ),
    ],
)
async def test_session_credentials_match_routes_and_fail_closed(
    route: dict[str, Any],
    root: str,
    providers: list[ProviderConfig] | None,
    bound_ep: dict[str, Any] | None,
    moved_ep: dict[str, Any] | None,
    expected: str | tuple[str, str],
) -> None:
    resolved = [*_PROVIDERS, _ANTHROPIC_PROVIDER] if providers is None else providers
    ctx = cast(Any, _FakeContext(resolved, lambda name: _FakeOwner(token=name)))
    runtime = {
        "root": _store._RuntimeState(
            credentials=_store._target_credentials(ctx, root),
            context=lambda: ctx,
            endpoint=moved_ep,
        )
    }
    delegate = _store.target_credentials.PerProviderCredentials(
        for_completion=_store._SessionCredentials(
            runtime, "root", None, bound_ep
        ).for_completion
    ).for_completion(_route_cfg(route))
    if isinstance(expected, tuple):
        res = await delegate.resolve()
        assert isinstance(res, _store.target_credentials.ProviderAuthRequired)
        assert (res.reason, res.provider) == expected
        await delegate.reject(observed_revision="rev-1", reason="unauthorized")
    else:
        assert (await _snapshot(delegate))[0] == expected


_MISTRAL_A = _PROVIDERS[1].model_copy(
    update={"name": "mistral-a", "extra_headers": {"X-Tenant": "a"}}
)
_MISTRAL_B = _PROVIDERS[1].model_copy(
    update={"name": "mistral-b", "extra_headers": {"X-Tenant": "b"}}
)
_MISTRAL_A_REKEYED = _MISTRAL_A.model_copy(update={"api_key_env_var": "MOVED_KEY_A"})
_MISTRAL_B_REKEYED = _MISTRAL_B.model_copy(update={"api_key_env_var": "MOVED_KEY_B"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("root", "pinned", "providers", "bound_ep", "moved_ep", "expected"),
    [
        # Root on mistral-a, mistral-a rekeyed live, mistral-b colliding -> mistral-a.
        (
            "mistral-a",
            None,
            [_MISTRAL_B, _MISTRAL_A_REKEYED],
            _MISTRAL,
            None,
            ("mistral-a", {"X-Tenant": "a"}),
        ),
        # Subagent pinned to mistral-a, mistral-a rekeyed live, mistral-b colliding -> mistral-a.
        (
            "gateway",
            "mistral-a",
            [_MISTRAL_B, _MISTRAL_A_REKEYED],
            _MISTRAL,
            _GATEWAY,
            ("mistral-a", {"X-Tenant": "a"}),
        ),
        # Subagent pinned to mistral-a, mistral-a removed, mistral-b colliding,
        # root still on mistral-a -> returns state.credentials (mistral-a).
        ("mistral-a", "mistral-a", [_MISTRAL_B], _MISTRAL, None, ("mistral-a", {})),
        # Subagent pinned to mistral-a, mistral-a removed, mistral-b colliding,
        # root moved to gateway -> fails closed (never leaks mistral-b).
        (
            "gateway",
            "mistral-a",
            [_PROVIDERS[0], _MISTRAL_B],
            _MISTRAL,
            _GATEWAY,
            ("missing", "mistral"),
        ),
        # Root moved to mistral-b (state.endpoint set), mistral-b rekeyed while
        # mistral-a claims the written endpoint -> mistral-b.
        (
            "mistral-b",
            None,
            [_MISTRAL_A, _MISTRAL_B_REKEYED],
            _GATEWAY,
            _MISTRAL,
            ("mistral-b", {"X-Tenant": "b"}),
        ),
    ],
)
async def test_session_credentials_prefer_own_endpoint_over_colliding_provider(
    root: str,
    pinned: str | None,
    providers: list[ProviderConfig],
    bound_ep: dict[str, Any],
    moved_ep: dict[str, Any] | None,
    expected: tuple[str, dict[str, str]] | tuple[str, str],
) -> None:
    ctx = cast(Any, _FakeContext(providers, lambda name: _FakeOwner(token=name)))
    runtime = {
        "root": _store._RuntimeState(
            credentials=_store._target_credentials(ctx, root),
            context=lambda: ctx,
            endpoint=moved_ep,
        )
    }
    delegate = _store.target_credentials.PerProviderCredentials(
        for_completion=_store._SessionCredentials(
            runtime, "root", pinned, bound_ep
        ).for_completion
    ).for_completion(_route_cfg(_MISTRAL))
    if isinstance(expected[1], str):
        res = await delegate.resolve()
        assert isinstance(res, _store.target_credentials.ProviderAuthRequired)
        assert (res.reason, res.provider) == expected
    else:
        assert await _snapshot(delegate) == expected


@pytest.mark.asyncio
async def test_root_bind_seeds_endpoint_once_and_preserves_across_relocation(
    tmp_path: Path,
) -> None:
    store = _store.TargetSessionStore(cast(Any, None), tmp_path / "s")
    ctx = cast(
        Any,
        _FakeContext([_MISTRAL_A, _PROVIDERS[0]], lambda name: _FakeOwner(token=name)),
    )
    store._set_credentials("root", ctx, "mistral-a")
    initial_def = _store.SessionDefinition(
        session_id="root",
        agent_config=_store.AgentConfig(
            name="vibe",
            workdir=str(tmp_path),
            completion={**_MISTRAL, "model": "m-api"},
        ),
    )
    await store._bind(initial_def, root=None)
    assert store._runtime["root"].endpoint == initial_def.agent_config.completion

    relocated_def = _store.SessionDefinition(
        session_id="root",
        agent_config=_store.AgentConfig(
            name="vibe",
            workdir=str(tmp_path),
            completion={**_GATEWAY, "model": "gw-api"},
        ),
    )
    await store._bind(relocated_def, root=None)
    assert store._runtime["root"].endpoint == initial_def.agent_config.completion


@pytest.mark.asyncio
async def test_route_credentials_follow_live_provider_switch_and_client_swap(
    tmp_path: Path,
) -> None:
    def make_ctx(tag: str) -> tuple[Any, dict[str, _FakeOwner]]:
        providers = [
            _PROVIDERS[1].model_copy(
                update={
                    "name": f"mistral-{t}",
                    "extra_headers": {"X-Tenant": f"{tag}-{t}"},
                }
            )
            for t in ("a", "b")
        ]
        owners = {p.name: _FakeOwner(f"{tag}-{p.name}") for p in providers}
        return cast(Any, _FakeContext(providers, owners.__getitem__)), owners

    ctx_1, owners_1 = make_ctx("c1")
    ctx_2, owners_2 = make_ctx("c2")
    store = _store.TargetSessionStore(cast(Any, None), tmp_path / "s")
    store._set_credentials("root", ctx_1, "mistral-a")
    delegate = _store._SessionCredentials(store._runtime, "root").for_completion(
        _route_cfg(_MISTRAL)
    )
    assert await _snapshot(delegate) == ("c1-mistral-a", {"X-Tenant": "c1-a"})

    store._set_credentials(
        "root",
        ctx_1,
        "mistral-b",
        endpoint=_store._written_endpoint(ctx_1, "mistral-b") or {},
    )
    assert await _snapshot(delegate) == ("c1-mistral-b", {"X-Tenant": "c1-b"})
    await delegate.reject(observed_revision="rev-1", reason="unauthorized")
    assert owners_1["mistral-a"].rejected == []
    assert owners_1["mistral-b"].rejected == [("rev-1", "unauthorized")]

    store._runtime["root"] = _store._RuntimeState(
        credentials=_store._target_credentials(ctx_2, "mistral-b"),
        context=lambda: ctx_2,
    )
    assert await _snapshot(delegate) == ("c2-mistral-b", {"X-Tenant": "c2-b"})
    await delegate.reject(observed_revision="rev-2", reason="unauthorized")
    assert owners_1["mistral-b"].rejected == [("rev-1", "unauthorized")]
    assert owners_2["mistral-b"].rejected == [("rev-2", "unauthorized")]


def test_a_subagent_on_the_configurations_active_provider_calls_that_provider() -> None:
    """An agent type on the active model's provider, which the profile's route
    leaves out, runs there, also on a Session that keeps running another one.
    """
    from mistralai_vibe_local_harness.vibe import LocalModelRoute

    active = SimpleNamespace(name="mistral-model")
    config = SimpleNamespace(
        providers=_PROVIDERS,
        get_active_model=lambda: active,
        get_provider_for_model=lambda model: (
            _PROVIDERS[1] if model is active else _PROVIDERS[0]
        ),
    )
    profile = SimpleNamespace(
        agent_type="reviewer",
        description="Reviews code",
        instructions=None,
        completion=SimpleNamespace(
            provider=None,
            model=LocalModelRoute(model="mistral-model"),
            model_facts=None,
        ),
        tool_ceiling={},
        enabled_skills=[],
        disabled_skills=[],
    )
    derived = SimpleNamespace(
        core=SimpleNamespace(
            system_instructions="You help.", settings=SimpleNamespace(tools=None)
        ),
        local=SimpleNamespace(agent_max_tokens=None, max_tokens=None),
    )

    subagent = _store._subagent_config(
        cast(Any, profile),
        cast(Any, SimpleNamespace(config_orchestrator=SimpleNamespace(config=config))),
        cast(Any, derived),
        _store._Root(skills=None),
    )

    assert subagent.completion is not None
    assert {key: subagent.completion.get(key) for key in _MISTRAL} == _MISTRAL


def test_the_agent_types_are_resolved_again_only_once_what_they_read_changes() -> None:
    """Each subagent call reads them: a resolve per call would be a catalogue
    and model facts build each time.
    """
    from vibe.app_server._plugins import AgentTypesCache

    resolved: list[object] = []
    subagents: list[object] = [object()]
    context = SimpleNamespace(
        config_orchestrator=SimpleNamespace(config=object()),
        plugins=object(),
        agents=SimpleNamespace(get_subagents=lambda: list(subagents)),
        plugin_provider=SimpleNamespace(
            agent_types=lambda plugins: resolved.append(plugins) or object()
        ),
    )
    agent_types = AgentTypesCache()

    # Do
    first = agent_types(cast(Any, context))
    again = agent_types(cast(Any, context))
    context.config_orchestrator.config = object()
    after_write = agent_types(cast(Any, context))
    subagents.append(object())
    after_rescan = agent_types(cast(Any, context))

    # Assert
    assert again is first
    assert len({id(first), id(after_write), id(after_rescan)}) == 3
    assert len(resolved) == 3


def test_a_dropped_agent_types_model_keeps_its_price() -> None:
    """A subagent of a type a reload dropped still runs, on its model's price."""
    from mistralai_vibe_local_harness.vibe import LocalModelRoute

    route = LocalModelRoute(model="alternate-model")
    profiles: list[object] = [SimpleNamespace(completion=SimpleNamespace(model=route))]
    subagents: list[object] = [object()]
    context = SimpleNamespace(
        config_orchestrator=SimpleNamespace(config=object()),
        plugins=object(),
        agents=SimpleNamespace(get_subagents=lambda: list(subagents)),
        plugin_provider=SimpleNamespace(
            agent_types=lambda _plugins: SimpleNamespace(agent_profiles=list(profiles))
        ),
    )
    declared = _store._declared_routes_of(lambda: cast(Any, context))
    before = declared()

    # Do
    profiles.clear()
    subagents.clear()
    after = declared()

    # Assert
    assert before == after == [route]


_OTHER_MISTRAL_PROVIDER = ProviderConfig(
    name="other-mistral",
    api_base="https://mistral.example.test/v1",
    api_key_env_var="OTHER_MISTRAL_API_KEY",
    backend=Backend.MISTRAL,
)


def _agent_type(provider: str) -> object:
    """A ``reviewer`` agent type on ``child-model`` of ``provider``."""
    from mistralai_vibe_local_harness.vibe import LocalModelRoute

    return SimpleNamespace(
        agent_type="reviewer",
        description="Reviews code",
        instructions=None,
        completion=SimpleNamespace(
            provider=SimpleNamespace(provider=provider),
            model=LocalModelRoute(model="child-model", max_output_tokens=3000),
            model_facts=SimpleNamespace(
                context_window=64_000, compaction_threshold=48_000
            ),
        ),
        tool_ceiling={},
        enabled_skills=[],
        disabled_skills=[],
    )


def _session_config(provider: str) -> object:
    """A root's configuration on ``provider``'s ``root-model``, compacting on
    a separate ``root-compaction-model``.
    """
    from mistralai_vibe_local_harness.vibe import (
        LocalModelRoute,
        LocalRuntimeAdapterConfig,
    )

    return SimpleNamespace(
        core=SimpleNamespace(
            system_instructions="You help.", settings=SimpleNamespace(tools=None)
        ),
        local=LocalRuntimeAdapterConfig(
            provider=provider,
            active_model=LocalModelRoute(model="root-model"),
            compaction_model=LocalModelRoute(model="root-compaction-model"),
            agent_max_tokens=2000,
            compaction_max_tokens=2500,
        ),
    )


def _context(agent_type: object) -> Any:
    """A Session's context whose agents folders declare ``agent_type``."""
    return SimpleNamespace(
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(providers=[*_PROVIDERS, _OTHER_MISTRAL_PROVIDER])
        ),
        plugins=object(),
        plugin_provider=SimpleNamespace(
            agent_types=lambda _plugins: SimpleNamespace(agent_profiles=[agent_type])
        ),
    )


def test_an_agent_type_on_another_mistral_endpoint_than_its_roots_is_offered() -> None:
    """It runs on its own endpoint with its own key variable, whatever endpoint
    the root and its compaction model run on.
    """
    derived = cast(Any, _session_config("other-mistral"))

    # Do
    subagents = _store._subagent_configs(
        _context(_agent_type("mistral")), derived, _store._Root(skills=None)
    )

    # Assert
    completion = subagents["reviewer"].completion
    assert completion is not None
    expected = {**_MISTRAL, "model": "child-model"}
    assert {key: completion.get(key) for key in expected} == expected


def _stub_target_bash(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    captured: list[dict[str, Any]] = []

    async def fake_run_target_bash(payload: dict[str, Any], **_: Any) -> dict[str, Any]:
        captured.append(dict(payload))
        return {
            "outcome": "succeeded",
            "output": {"stdout": "", "stderr": "", "returncode": 0},
        }

    monkeypatch.setattr(_target_bash_runner, "run_target_bash", fake_run_target_bash)
    return captured


@pytest.mark.parametrize(
    ("windows", "bash_path", "expected_mode"),
    [
        pytest.param(False, None, "unix", id="posix"),
        pytest.param(
            True,
            r"C:\Program Files\Git\bin\bash.exe",
            "git_bash",
            id="windows-git-bash",
        ),
        pytest.param(True, None, "powershell", id="windows-powershell"),
    ],
)
@pytest.mark.asyncio
async def test_target_session_binding_selects_host_command_environment(
    windows: bool,
    bash_path: str | None,
    expected_mode: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """Target Session bindings match the host shell a local Session picks,
    and forward Windows shells to ``bash`` tool execution without touching
    non-bash file tools or POSIX execution.
    """
    from mistralai.vibe.harness.core import protocol as core_protocol
    from mistralai.vibe.harness.runtime.tools.sandbox import SandboxToolRequest

    monkeypatch.setattr(platform_utils, "is_windows", lambda: windows)
    monkeypatch.setattr(platform_utils, "get_windows_bash_path", lambda: bash_path)

    bash_calls = _stub_target_bash(monkeypatch)
    read_calls: list[tuple[str, dict[str, Any]]] = []

    def fake_execute(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        read_calls.append((operation, dict(payload)))
        return {
            "outcome": "succeeded",
            "output": {"stdout": "", "stderr": "", "returncode": 0},
        }

    monkeypatch.setattr(_store.sandbox_helpers, "execute", fake_execute)

    # Do
    mode = platform_utils.host_command_environment_mode()
    environment = _store._command_environment(mode)

    async def empty_bash_env() -> dict[str, str]:
        return {}

    tools = _store._HostTools(
        tmp_path,
        bash_env=empty_bash_env,
        windows_shell=None if mode == "unix" else mode,
    )
    await tools.execute(
        SandboxToolRequest(name="file_system.bash", arguments={"command": "echo hi"})
    )
    await tools.execute(
        SandboxToolRequest(name="file_system.read_file", arguments={"path": "a.txt"})
    )

    # Assert
    expected_cls = {
        "unix": core_protocol.UnixCommandEnvironment,
        "git_bash": core_protocol.GitBashCommandEnvironment,
        "powershell": core_protocol.PowerShellCommandEnvironment,
    }[expected_mode]
    assert isinstance(environment, expected_cls)

    bash_payload = bash_calls[0]
    read_op, read_payload = read_calls[0]
    assert read_op == "read_file"
    if expected_mode == "unix":
        assert "command_environment" not in bash_payload
    else:
        assert bash_payload["command_environment"] == expected_mode
    assert "command_environment" not in read_payload


def _session_def(session_id: str, workspace: Path) -> Any:
    return _store.SessionDefinition(
        session_id=session_id,
        agent_config=_store.AgentConfig(
            name="vibe",
            workdir=str(workspace),
            completion={"type": "mistral", "model": "m-api"},
        ),
    )


def _root_ws(definition: Any, mode: Any) -> Any:
    return _store.LocalSessionWorkspace(
        definition=definition,
        registrations=_store._DECLARED_TOOLS,
        runtime_builtin_tools={},
        command_environment=_store._command_environment(mode),
    )


async def _assert_bound_mode(
    binding: Any, bash_calls: list[dict[str, Any]], mode: Any
) -> None:
    assert binding.command_environment == _store._command_environment(mode)
    before = len(bash_calls)
    await binding.runtime_builtin_tools["file_system.bash"].execute(
        _store.core_protocol.RuntimeBuiltinToolCallAction(
            action_id="a1",
            turn_id="t1",
            call_id="c1",
            call=_store.core_protocol.RuntimeBuiltinToolCall(
                name="file_system.bash", arguments={"command": "echo hi"}
            ),
        )
    )
    assert len(bash_calls) == before + 1
    assert bash_calls[-1].get("command_environment") == mode


@pytest.mark.asyncio
async def test_target_session_bind_preserves_each_windows_clients_derived_shell_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two Windows clients keep their derived shell mode across root, subagent,
    and idle-eviction reload binds under empty or opposing ambient context, and
    prefer open_state over an opposing root workspace mode.
    """
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    git_bash_dir, empty_dir = tmp_path / "git-bash", tmp_path / "no-git-bash"
    git_bash_dir.mkdir()
    empty_dir.mkdir()
    for name in ("bash", "bash.exe"):
        (git_bash_dir / name).write_text("#!/bin/sh\n", encoding="utf-8")
        (git_bash_dir / name).chmod(0o755)
    monkeypatch.setattr(platform_utils, "is_windows", lambda: True)
    for var in (
        "ProgramFiles",
        "ProgramFiles(x86)",
        "LOCALAPPDATA",
        "GIT_PYTHON_GIT_EXECUTABLE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PATH", str(empty_dir))

    bash_calls = _stub_target_bash(monkeypatch)
    client_a = SessionEnvironment.from_client({"PATH": str(git_bash_dir)})
    client_b = SessionEnvironment.from_client({"PATH": str(empty_dir)})
    with using_session_environment(client_a):
        mode_a = platform_utils.host_command_environment_mode()
    with using_session_environment(client_b):
        mode_b = platform_utils.host_command_environment_mode()
    assert (mode_a, mode_b) == ("git_bash", "powershell")

    store = _store.TargetSessionStore(cast(Any, SimpleNamespace()), tmp_path / "s")
    clients = [
        ("a", mode_a, mode_b, empty_dir, client_b),
        ("b", mode_b, mode_a, git_bash_dir, client_a),
    ]
    roots: dict[str, tuple[Path, Any, Any]] = {}
    for tag, mode, opposing_mode, _, _ in clients:
        ws = tmp_path / f"ws-{tag}"
        ws.mkdir()
        derived = partial(
            LocalRuntimeAdapterConfig.at, cwd=ws, command_environment=mode
        )
        store._open[f"root-{tag}"] = _store._OpenState(
            owner=object(),
            workspace=ws,
            turn_limit=None,
            context=lambda: cast(
                Any,
                SimpleNamespace(
                    hooks=None,
                    client_hook_outcomes=None,
                    session_start_contexts=None,
                    config_orchestrator=SimpleNamespace(
                        config=SimpleNamespace(
                            experimental_enable_bash_descriptions=True
                        )
                    ),
                ),
            ),
            derived=derived,
        )
        store._runtime[f"root-{tag}"] = _store._RuntimeState(derived=derived)
        root_def = _session_def(f"root-{tag}", ws)
        roots[tag] = (ws, root_def, _root_ws(root_def, opposing_mode))

    for bind_kind in ("root", "subagent", "reload"):
        for use_other_ctx in (False, True):
            for tag, mode, _, opposing_dir, other_client in clients:
                ws, root_def, opposing_root = roots[tag]
                target = (
                    _session_def(f"child-{tag}", ws)
                    if bind_kind == "subagent"
                    else root_def
                )
                monkeypatch.setenv("PATH", str(opposing_dir))
                ctx = (
                    using_session_environment(other_client)
                    if use_other_ctx
                    else nullcontext()
                )
                with ctx:
                    binding = await store._bind(
                        target, root=None if bind_kind == "root" else opposing_root
                    )
                await _assert_bound_mode(binding, bash_calls, mode)


@pytest.mark.parametrize(
    ("root_mode", "host_mode"), [("git_bash", "powershell"), ("powershell", "git_bash")]
)
@pytest.mark.asyncio
async def test_target_session_bind_closed_session_uses_root_then_host_fallback(
    root_mode: str, host_mode: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When open_state is None, _bind uses root.command_environment before host mode."""
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    monkeypatch.setattr(_store, "host_command_environment_mode", lambda: host_mode)
    bash_calls = _stub_target_bash(monkeypatch)
    store = _store.TargetSessionStore(cast(Any, SimpleNamespace()), tmp_path / "s")
    store._runtime["root-closed"] = _store._RuntimeState(
        derived=partial(LocalRuntimeAdapterConfig.at, cwd=tmp_path)
    )
    root_def = _session_def("root-closed", tmp_path)

    with_root = await store._bind(
        _session_def("child-closed", tmp_path), root=_root_ws(root_def, root_mode)
    )
    await _assert_bound_mode(with_root, bash_calls, root_mode)

    without_root = await store._bind(root_def, root=None)
    await _assert_bound_mode(without_root, bash_calls, host_mode)


def _cold_history_class() -> Any:
    assert _tail.TAIL_READS is not None
    return _tail.TAIL_READS.cold_history


def _history_entry(index: int, role: str) -> Any:
    from mistralai.vibe.harness.app_server.session.models.history import (
        MessageHistoryEntry,
    )

    return MessageHistoryEntry.model_validate({
        "id": f"m{index}",
        "index": index,
        "role": role,
        "generation_status": "complete",
        "created_at": 0,
        "updated_at": 0,
        "content": [{"type": "text", "text": f"hello {index}"}],
    })


def _write_record(path: Path, header: str, entries: list[Any]) -> list[tuple[int, int]]:
    """Save ``entries`` as a record's history after ``header``; the byte span of each."""
    head = f'{{"x":"{header}","history":{{"items":['.encode()
    body = b""
    spans = []
    for entry in entries:
        encoded = entry.model_dump_json(by_alias=True).encode()
        if body:
            body += b","
        spans.append((len(head) + len(body), len(head) + len(body) + len(encoded)))
        body += encoded
    path.write_bytes(head + body + b"]}}")
    return spans


def _save_record_again(
    path: Path, header: str, entries: list[Any], *, mtime_ns: int
) -> None:
    """Save the record as the harness saves it: a new file replaces the old one, here with the
    old file's modification time, as a coarse clock gives a save made right after another.
    """
    saved = path.with_name(path.name + ".saved")
    _write_record(saved, header, entries)
    os.utime(saved, ns=(mtime_ns, mtime_ns))
    os.replace(saved, path)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("none", ("m18", True)),
        ("moved", (None, False)),
        ("same_length", (None, False)),
        ("deleted", (None, False)),
    ],
)
@pytest.mark.target_tail_reads
def test_a_cold_user_message_is_named_only_while_its_record_is_unchanged(
    tmp_path: Path, change: str, expected: tuple[str | None, bool]
) -> None:
    """*Prepare*: A saved record read without its lock, whose entries all stayed on disk and
        whose newest user message is among them.
    *Do*: Leave the record, save it again (its entries moved or not) or delete it, then look
        up its last user message.
    *Assert*: Only the unchanged record names it; a changed or deleted one names none.
    """
    # Prepare
    entries = [
        _history_entry(i, "user" if i % 2 == 0 else "assistant") for i in range(20)
    ]
    path = tmp_path / "session.record.json"
    spans = _write_record(path, "a", entries)
    signature = _store.file_signature(path)
    cold = _cold_history_class()(
        path, spans, [entry.id for entry in entries], list(range(20))
    )

    # Do
    stamp = path.stat().st_mtime_ns
    if change == "moved":
        _save_record_again(path, "abc", entries, mtime_ns=stamp)
    elif change == "same_length":
        _save_record_again(path, "b", entries, mtime_ns=stamp)
    elif change == "deleted":
        path.unlink()
    found = _store._scan_saved_cold(cold, path, signature)

    # Assert
    assert found == expected


class _RetiringCold:
    """Cold entries read back into ``record``'s history while they are looked up."""

    count = 1

    def __init__(self, record: Any, user: Any) -> None:
        self._record = record
        self._user = user

    def entries(self, start: int = 0, stop: int | None = None) -> list[Any]:
        self._record.state.history.items.insert(0, self._user)
        self._record.cold = None
        raise _tail.retired_error()


class _FailingCold:
    count = 1

    def __init__(self, error: Exception) -> None:
        self._error = error

    def entries(self, start: int = 0, stop: int | None = None) -> list[Any]:
        raise self._error


@pytest.mark.asyncio
@pytest.mark.target_tail_reads
async def test_an_open_sessions_cold_user_message_is_found_once_read_back() -> None:
    """*Prepare*: An open Session whose last user message is cold; its cold entries are read
        back into its history while they are looked up.
    *Do*: Look up its last user message.
    *Assert*: It is found in the history they were read back into.
    """
    # Prepare
    record = SimpleNamespace(
        session_id="session-1",
        state=SimpleNamespace(
            history=SimpleNamespace(items=[_history_entry(1, "assistant")])
        ),
        cold=None,
    )
    record.cold = _RetiringCold(record, _history_entry(0, "user"))

    # Do
    found = await _store._open_last_user_message_id(cast(Any, record))

    # Assert
    assert found == "m0"


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [OSError("gone"), ValueError("moved")])
@pytest.mark.target_tail_reads
async def test_an_open_sessions_unreadable_cold_entries_name_no_message(
    error: Exception,
) -> None:
    """*Prepare*: An open Session whose last user message is cold, and whose cold entries can
        no longer be read (the file is gone, or another holder saved over it).
    *Do*: Look up its last user message.
    *Assert*: It names none instead of failing.
    """
    # Prepare
    record = SimpleNamespace(
        session_id="session-1",
        state=SimpleNamespace(
            history=SimpleNamespace(items=[_history_entry(1, "assistant")])
        ),
        cold=_FailingCold(error),
    )

    # Do
    found = await _store._open_last_user_message_id(cast(Any, record))

    # Assert
    assert found is None


class _ColdWithANewerMessage:
    """Cold entries holding an old user message, while a newer one lands in ``record``'s
    history as they are read.
    """

    count = 1

    def __init__(self, record: Any, old: Any, newer: Any) -> None:
        self._record = record
        self._old = old
        self._newer = newer

    def entries(self, start: int = 0, stop: int | None = None) -> list[Any]:
        self._record.state.history.items.append(self._newer)
        return [self._old]


@pytest.mark.asyncio
@pytest.mark.target_tail_reads
async def test_a_user_message_sent_during_the_cold_scan_is_the_last_one() -> None:
    """*Prepare*: An open Session whose last user message is cold, and a newer user message
        that reaches its history while the cold entries are read.
    *Do*: Look up its last user message.
    *Assert*: It is the newer one, not the one the scan found on disk.
    """
    # Prepare
    record = SimpleNamespace(
        session_id="session-1",
        state=SimpleNamespace(
            history=SimpleNamespace(items=[_history_entry(1, "assistant")])
        ),
        cold=None,
    )
    record.cold = _ColdWithANewerMessage(
        record, _history_entry(0, "user"), _history_entry(2, "user")
    )

    # Do
    found = await _store._open_last_user_message_id(cast(Any, record))

    # Assert
    assert found == "m2"


class _FailingColdWithANewerMessage:
    """Cold entries that cannot be read, while a newer user message lands in ``record``'s
    history as they are read.
    """

    count = 1

    def __init__(
        self, record: Any, newer: Any, error: Exception, *, read_back: bool = False
    ) -> None:
        self._record = record
        self._newer = newer
        self._error = error
        self._read_back = read_back

    def entries(self, start: int = 0, stop: int | None = None) -> list[Any]:
        self._record.state.history.items.append(self._newer)
        if self._read_back:
            self._record.cold = None
        raise self._error


@pytest.mark.asyncio
@pytest.mark.parametrize("read_back", [False, True])
@pytest.mark.parametrize("error", [OSError("gone"), ValueError("moved")])
@pytest.mark.target_tail_reads
async def test_a_user_message_sent_during_a_failed_cold_scan_is_the_last_one(
    error: Exception, read_back: bool
) -> None:
    """*Prepare*: An open Session whose cold entries cannot be read, and a user message that
        reaches its history while they are read, with or without the cold entries read back.
    *Do*: Look up its last user message.
    *Assert*: It is the message that reached the history, not none.
    """
    # Prepare
    record = SimpleNamespace(
        session_id="session-1",
        state=SimpleNamespace(
            history=SimpleNamespace(items=[_history_entry(1, "assistant")])
        ),
        cold=None,
    )
    record.cold = _FailingColdWithANewerMessage(
        record, _history_entry(2, "user"), error, read_back=read_back
    )

    # Do
    found = await _store._open_last_user_message_id(cast(Any, record))

    # Assert
    assert found == "m2"
    assert (record.cold is None) == read_back


class _ColdReadBackThenRewound:
    """Cold entries read back into ``record``'s history while they are read, then rewound to
    before every user message.
    """

    count = 1

    def __init__(self, record: Any, user: Any) -> None:
        self._record = record
        self._user = user

    def entries(self, start: int = 0, stop: int | None = None) -> list[Any]:
        self._record.state.history.items.clear()
        self._record.cold = None
        return [self._user]


@pytest.mark.asyncio
@pytest.mark.target_tail_reads
async def test_a_cold_user_message_rewound_during_the_scan_is_not_named() -> None:
    """*Prepare*: An open Session whose last user message is cold; while the cold entries are
        read, they are read back into its history and rewound away.
    *Do*: Look up its last user message.
    *Assert*: None is named: the message the scan found no longer exists.
    """
    # Prepare
    record = SimpleNamespace(
        session_id="session-1",
        state=SimpleNamespace(
            history=SimpleNamespace(items=[_history_entry(1, "assistant")])
        ),
        cold=None,
    )
    record.cold = _ColdReadBackThenRewound(record, _history_entry(0, "user"))

    # Do
    found = await _store._open_last_user_message_id(cast(Any, record))

    # Assert
    assert found is None


@pytest.mark.target_tail_reads
def test_a_summary_read_while_its_record_changed_is_not_cached() -> None:
    """*Prepare*: A store that cached a Session's summary.
    *Do*: Remember a summary read while the record changed.
    *Assert*: It is answered, and the cache no longer holds the Session.
    """
    # Prepare
    store = object.__new__(_store.TargetSessionStore)
    store._snapshot_summaries = {"session": cast(Any, object())}
    snapshot = SimpleNamespace(
        agent_config=SimpleNamespace(completion={"model": "model"}),
        state=SimpleNamespace(active_turn_id=None),
    )

    # Do
    summary = store._remember_snapshot(
        "session", cast(Any, ("signature",)), cast(Any, snapshot), None, current=False
    )

    # Assert
    assert summary is not None
    assert summary.running_model == "model"
    assert "session" not in store._snapshot_summaries


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "api_style", "expected_type"),
    [
        (Backend.MISTRAL, "openai", "mistral"),
        (Backend.GENERIC, "openai", "openai"),
        (Backend.GENERIC, "openai-responses", "openai_responses"),
        (Backend.GENERIC, "anthropic", "anthropic"),
    ],
    ids=["mistral", "openai", "openai-responses", "anthropic"],
)
async def test_target_credentials_carry_env_headers_of_the_owners_session(
    monkeypatch: pytest.MonkeyPatch,
    backend: Backend,
    api_style: str,
    expected_type: str,
) -> None:
    from mistralai.vibe.harness.runtime.completion import (
        credentials as target_credentials,
    )

    from mistralai_vibe_local_harness.vibe import ProviderCredentialSnapshot
    from vibe.utils.session_environment import SessionEnvironment

    monkeypatch.setenv("CLIENT_PROJECT_ID", "ambient-process")
    provider = ProviderConfig(
        name="gateway",
        api_base="https://gateway.example.com/v1",
        api_key_env_var="GATEWAY_API_KEY",
        backend=backend,
        api_style=api_style,
        extra_headers={"X-Static": "keep", "X-Project-Id": "fallback"},
        env_http_headers={"x-project-id": "CLIENT_PROJECT_ID"},
    )
    assert _store._endpoint(provider)["type"] == expected_type

    class _FakeOwner:
        session_environment = SessionEnvironment.from_client({
            "CLIENT_PROJECT_ID": "client-project"
        })

        async def resolve(self) -> ProviderCredentialSnapshot:
            return ProviderCredentialSnapshot(
                token="tok",
                headers={"X-Project-Id": "from-cred", "X-Cred": "1"},
                revision="rev-1",
            )

        async def reject(self, **kwargs: Any) -> None:
            del kwargs

    context = cast(
        Any,
        SimpleNamespace(
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(providers=[provider])
            ),
            provider_credentials=lambda _name: _FakeOwner(),
            environment=None,
        ),
    )
    snapshot = await _store._target_credentials(context, "gateway").resolve()
    assert isinstance(snapshot, target_credentials.ProviderCredentialSnapshot)
    assert snapshot.headers == {
        "X-Cred": "1",
        "X-Static": "keep",
        "x-project-id": "client-project",
    }


async def _file_tool_outcome(tool: Any, name: str, args: dict[str, Any]) -> str:
    p = _store.core_protocol
    call = p.RuntimeBuiltinToolCall(name=name, arguments=args)
    action = p.RuntimeBuiltinToolCallAction(
        action_id="a2", turn_id="t1", call_id="c1", call=call
    )
    return str((await tool.execute(action)).outcome)


async def _read_file_outcome(tool: Any, args: dict[str, Any]) -> str:
    return await _file_tool_outcome(tool, "file_system.read_file", args)


@pytest.mark.asyncio
async def test_bind_isolates_filesystem_handler_and_strips_payload_extra_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai.vibe.harness.sandbox_helpers import path_policy

    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    fake_tmp = tmp_path / "sandbox-tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(path_policy, "_TEMPORARY_PATH", fake_tmp)
    cwd, ex, out = tmp_path / "cwd", tmp_path / "extra", tmp_path / "out"
    for d in (cwd, ex, out):
        d.mkdir()
    (ex / "n.txt").write_text("ok\n")
    (out / "s.txt").write_text("secret\n")

    store = _store.TargetSessionStore(cast(Any, object()), tmp_path / "sessions")
    ctx = cast(
        Any,
        SimpleNamespace(
            hooks=None,
            client_hook_outcomes=None,
            session_start_contexts=None,
            config_orchestrator=SimpleNamespace(
                config=SimpleNamespace(experimental_enable_bash_descriptions=True)
            ),
        ),
    )
    cur: list[tuple[Path, ...]] = [(cwd, ex)]
    store._open["s1"] = _store._OpenState(
        object(), cwd, None, lambda: ctx, partial(LocalRuntimeAdapterConfig.at, cwd=cwd)
    )
    store._runtime["s1"] = _store._RuntimeState(workspace_roots=lambda: cur[0])
    cfg = _store.AgentConfig(
        completion={"type": "mistral", "model": "test"}, workdir=str(cwd)
    )
    defn = _store.SessionDefinition(session_id="s1", agent_config=cfg)
    b = await store._bind(defn, None)
    p = _store.core_protocol
    assert b.filesystem is not None
    op = p.FilesystemWriteOperation(workspace_path=str(ex / "no.txt"), content="x")
    act = p.FilesystemAction(action_id="a1", turn_id="t1", operation=op)
    with pytest.raises(ValueError, match="relative"):
        await b.filesystem.execute(act)
    saved = await b.filesystem.execute(
        p.FilesystemAction(
            action_id="a1b",
            turn_id="t1",
            operation=p.FilesystemWriteOperation(
                workspace_path="tool-results/saved.txt", content="big\n"
            ),
        )
    )
    rh = b.runtime_builtin_tools["file_system.read_file"]
    wh = b.runtime_builtin_tools["file_system.write_file"]
    assert isinstance(rh, _store.SandboxToolHandler)
    assert isinstance(wh, _store.SandboxToolHandler)

    assert (
        rh.is_outside_default_scope_path(str(ex / "n.txt"), (ex / "n.txt").resolve())
        is False
    )
    assert (
        wh.is_outside_default_scope_path(str(ex / "n.txt"), (ex / "n.txt").resolve())
        is False
    )
    assert rh.is_outside_default_scope_path(saved, Path(saved).resolve()) is False
    assert wh.is_outside_default_scope_path(saved, Path(saved).resolve()) is True
    assert (
        rh.is_outside_default_scope_path(str(out / "s.txt"), (out / "s.txt").resolve())
        is True
    )
    assert (
        wh.is_outside_default_scope_path(str(out / "s.txt"), (out / "s.txt").resolve())
        is True
    )

    assert await _read_file_outcome(rh, {"path": str(ex / "n.txt")}) == "succeeded"
    assert await _read_file_outcome(rh, {"path": saved}) == "succeeded"
    assert (
        await _file_tool_outcome(
            wh, "file_system.write_file", {"path": saved, "content": "nope"}
        )
        == "failed"
    )
    assert await _read_file_outcome(rh, {"path": str(out / "s.txt")}) == "failed"
    smuggled = {"path": str(out / "s.txt"), "extra_roots": [str(out)]}
    assert await _read_file_outcome(rh, smuggled) == "failed"
    assert not (ex / "no.txt").exists()
    cur[0] = (cwd,)
    assert (
        rh.is_outside_default_scope_path(str(ex / "n.txt"), (ex / "n.txt").resolve())
        is True
    )
    assert (
        wh.is_outside_default_scope_path(str(ex / "n.txt"), (ex / "n.txt").resolve())
        is True
    )
    assert rh.is_outside_default_scope_path(saved, Path(saved).resolve()) is False
    assert await _read_file_outcome(rh, {"path": str(ex / "n.txt")}) == "failed"
    assert await _read_file_outcome(rh, {"path": saved}) == "succeeded"


@pytest.mark.asyncio
async def test_resident_turn_keeps_extra_roots_after_clear_open_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai.vibe.harness.sandbox_helpers import path_policy

    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    fake_tmp = tmp_path / "sandbox-tmp"
    fake_tmp.mkdir()
    monkeypatch.setattr(path_policy, "_TEMPORARY_PATH", fake_tmp)
    cwd, extra, widened = tmp_path / "cwd", tmp_path / "extra", tmp_path / "widened"
    for d in (cwd, extra, widened):
        d.mkdir()
    (extra / "a.txt").write_text("a\n")
    (widened / "b.txt").write_text("b\n")

    store, context = _bash_env_store(tmp_path)
    roots: list[Path] = [cwd, extra]
    request = SimpleNamespace(
        context=context,
        owner=None,
        derivation=SimpleNamespace(
            adapter_config=SimpleNamespace(completion_budget=None)
        ),
    )
    await store._admit_open_record(
        "s1",
        request=cast(Any, request),
        cwd=str(cwd),
        observations=_store.TargetObservationQueue(),
        attribution=dict,
        context=lambda: context,
        derived=partial(LocalRuntimeAdapterConfig.at, cwd=cwd),
        workspace_roots=lambda: tuple(roots),
        turn_limit=None,
        credentials=None,
        mcp=None,
        connectors=cast(Any, None),
        prior_runtime=None,
    )
    cfg = _store.AgentConfig(
        completion={"type": "mistral", "model": "test"}, workdir=str(cwd)
    )
    binding = await store._bind(
        _store.SessionDefinition(session_id="s1", agent_config=cfg), None
    )
    rh = binding.runtime_builtin_tools["file_system.read_file"]
    roots.append(widened)
    monkeypatch.setattr(
        store._manager, "_sessions", SimpleNamespace(records={"s1": object()})
    )

    store._clear_open_state("s1")
    assert "s1" not in store._open
    assert await _read_file_outcome(rh, {"path": str(extra / "a.txt")}) == "succeeded"
    assert await _read_file_outcome(rh, {"path": str(widened / "b.txt")}) == "succeeded"

    store._drop_bound_state("s1", force=True)
    assert "s1" not in store._runtime
    assert await _read_file_outcome(rh, {"path": str(extra / "a.txt")}) == "failed"
    assert await _read_file_outcome(rh, {"path": str(widened / "b.txt")}) == "failed"


@pytest.mark.parametrize("fold", [False, True])
def test_merge_env_case_folding(monkeypatch: pytest.MonkeyPatch, fold: bool) -> None:
    monkeypatch.setattr(_store, "names_ignore_case", lambda: fold)
    base = MappingProxyType({"PythonPath": "/old", "KEEP": "1"})
    out = _store._merge_env(base, {"PYTHONPATH": "/new", "VIBE_SESSION": "1"})
    assert type(out) is dict and out["PYTHONPATH"] == "/new" and out["KEEP"] == "1"
    assert ("PythonPath" in out) is (not fold) and out["VIBE_SESSION"] == "1"


_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX shell integration test")


def _bash_env_store(tmp_path: Path) -> tuple[Any, Any]:
    store = _store.TargetSessionStore(
        cast(Any, SimpleNamespace()), tmp_path / "sessions"
    )
    config_orchestrator = SimpleNamespace(
        config=SimpleNamespace(
            providers=_PROVIDERS,
            enable_telemetry=False,
            experimental_enable_bash_descriptions=True,
        )
    )
    context = SimpleNamespace(
        hooks=None,
        client_hook_outcomes=None,
        session_start_contexts=None,
        config_orchestrator=config_orchestrator,
        provider_credentials=lambda name: SimpleNamespace(provider=name),
        completion_budget=SimpleNamespace(target=None),
    )
    return store, context


async def _bind_bash_tool(
    store: Any,
    context: Any,
    tmp_path: Path,
    session_id: str,
    derived: Any,
    root_id: str | None = None,
) -> tuple[Any, Any]:
    observations = _store.TargetObservationQueue() if derived is not None else None
    if observations is not None:
        request = SimpleNamespace(context=context, owner=None)
        await store._admit_open_record(
            session_id,
            request=request,
            cwd=str(tmp_path),
            observations=observations,
            attribution=dict,
            context=lambda: context,
            derived=derived,
            turn_limit=None,
            credentials=None,
            mcp=None,
            connectors=None,
            prior_runtime=store._runtime.get(session_id),
        )
    agent_config = _store.AgentConfig(workdir=str(tmp_path))
    root = (
        None
        if root_id is None
        else SimpleNamespace(
            definition=_store.SessionDefinition(
                session_id=root_id, agent_config=agent_config
            ),
            bash=_store.core_protocol.BashSettings(),
        )
    )
    binding = await store._bind(
        _store.SessionDefinition(session_id=session_id, agent_config=agent_config),
        cast(Any, root),
    )
    return binding.runtime_builtin_tools["file_system.bash"], observations


async def _run_bash_tool(tool: Any, command: str) -> Any:
    call = _store.core_protocol.RuntimeBuiltinToolCall(
        name="file_system.bash", arguments={"command": command}
    )
    action = _store.core_protocol.RuntimeBuiltinToolCallAction(
        action_id="a", turn_id="t", call_id="c", call=call
    )
    return await tool.execute(action)


async def _run_bash_stdout(tool: Any, command: str) -> str:
    result = await _run_bash_tool(tool, command)
    assert result.outcome == "succeeded"
    return str(cast(dict[str, Any], result.output)["stdout"]).strip()


def _client_base_env(tmp_path: Path, label: str) -> Any:
    from vibe.utils.session_environment import base_environ_for

    bin_dir = tmp_path / f"bin-{label}"
    bin_dir.mkdir()
    script = bin_dir / "whoami-client"
    script.write_text(f"#!/bin/sh\nprintf 'bin{label}'\n")
    script.chmod(0o755)
    env = {"CLIENT_ID": label, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    return base_environ_for(SessionEnvironment.from_client(env))


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_isolates_concurrent_sessions_and_custom_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    monkeypatch.setenv("VIBE_SERVER_SECRET", "server-only")
    store, context = _bash_env_store(tmp_path)
    base_a, base_b = _client_base_env(tmp_path, "A"), _client_base_env(tmp_path, "B")
    adapter_a = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=base_a, env={"VIBE_SESSION": "1", "P": "v1"}
    )
    adapter_b = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=base_b, env={"VIBE_SESSION": "1"}
    )
    tool_a, _ = await _bind_bash_tool(
        store, context, tmp_path, "sess-a", lambda: adapter_a
    )
    tool_b, _ = await _bind_bash_tool(
        store, context, tmp_path, "sess-b", lambda: adapter_b
    )

    command = (
        'printf "%s|%s|%s|%s" "$CLIENT_ID" "$(whoami-client)" '
        '"${VIBE_SERVER_SECRET:-u}" "${P:-u}"'
    )
    got = await asyncio.gather(
        _run_bash_stdout(tool_a, command), _run_bash_stdout(tool_b, command)
    )
    assert got == ["A|binA|u|v1", "B|binB|u|u"]

    adapter_a = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=base_a, env={"VIBE_SESSION": "1", "P": "v2"}
    )
    assert await _run_bash_stdout(tool_a, 'printf "%s" "$P"') == "v2"


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_subagent_inherits_root_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    monkeypatch.setenv("VIBE_SERVER_SECRET", "server-only")
    store, context = _bash_env_store(tmp_path)
    adapter = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path,
        base_env=_client_base_env(tmp_path, "A"),
        env={"VIBE_SESSION": "1", "P": "v1"},
    )
    await _bind_bash_tool(store, context, tmp_path, "sess-a", lambda: adapter)
    subagent_tool, _ = await _bind_bash_tool(
        store, context, tmp_path, "sub-a", None, root_id="sess-a"
    )

    command = (
        'printf "%s|%s|%s|%s" "$CLIENT_ID" "$(whoami-client)" '
        '"${VIBE_SERVER_SECRET:-u}" "${P:-u}"'
    )
    assert await _run_bash_stdout(subagent_tool, command) == "A|binA|u|v1"


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_hot_reopen_and_resident_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    store, context = _bash_env_store(tmp_path)
    adapter_a = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=_client_base_env(tmp_path, "A")
    )
    adapter_b = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=_client_base_env(tmp_path, "B")
    )
    tool_a, _ = await _bind_bash_tool(
        store, context, tmp_path, "sess-a", lambda: adapter_a
    )
    _, reopen_obs = await _bind_bash_tool(
        store, context, tmp_path, "sess-a", lambda: adapter_b
    )

    assert await _run_bash_stdout(tool_a, 'printf "%s" "$CLIENT_ID"') == "B"
    assert not store._pop_open_record("sess-a", reopen_obs)
    assert await _run_bash_stdout(tool_a, 'printf "%s" "$CLIENT_ID"') == "A"

    monkeypatch.setattr(
        store._manager, "_sessions", SimpleNamespace(records={"sess-a": object()})
    )
    store._clear_open_state("sess-a")
    assert await _run_bash_stdout(tool_a, 'printf "%s" "$CLIENT_ID"') == "A"


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_set_credentials_and_expose_mcp_preserve_derived(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    store, context = _bash_env_store(tmp_path)
    adapter = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=_client_base_env(tmp_path, "A"), env={"P": "kept"}
    )
    tool_a, observations = await _bind_bash_tool(
        store, context, tmp_path, "sess-a", lambda: adapter
    )

    store._set_credentials("sess-a", cast(Any, context), "mistral")
    store._expose_mcp(
        "sess-a", observations, cast(Any, SimpleNamespace(namespaces_verified=False))
    )
    assert (
        await _run_bash_stdout(tool_a, 'printf "%s|%s" "$CLIENT_ID" "$P"') == "A|kept"
    )


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_logout_removes_env_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig
    from vibe.setup.auth.api_key_persistence import remove_api_key
    from vibe.utils.api_keys import child_process_environ, hold_process_api_key

    monkeypatch.delenv("GATEWAY_API_KEY", raising=False)
    store, context = _bash_env_store(tmp_path)
    adapter = LocalRuntimeAdapterConfig.at(cwd=tmp_path, base_env=child_process_environ)
    cli_tool, _ = await _bind_bash_tool(
        store, context, tmp_path, "cli", lambda: adapter
    )

    probe = 'printf "%s" "${GATEWAY_API_KEY:+set}"'
    hold_process_api_key("GATEWAY_API_KEY", "ephemeral-secret")
    try:
        assert await _run_bash_stdout(cli_tool, probe) == "set"
        remove_api_key(_PROVIDERS[0])
        assert await _run_bash_stdout(cli_tool, probe) == ""
    finally:
        remove_api_key(_PROVIDERS[0])


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_desktop_strips_ambient_mistral_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig
    from vibe.app_server._runtime import _desktop_child_environ
    from vibe.utils.api_keys import child_process_environ

    monkeypatch.setenv("MISTRAL_API_KEY", "ambient-secret")
    store, context = _bash_env_store(tmp_path)
    cli_adapter = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=child_process_environ
    )
    desktop_adapter = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=_desktop_child_environ
    )
    cli_tool, _ = await _bind_bash_tool(
        store, context, tmp_path, "cli", lambda: cli_adapter
    )
    desktop_tool, _ = await _bind_bash_tool(
        store, context, tmp_path, "desk", lambda: desktop_adapter
    )

    probe = 'printf "%s" "${MISTRAL_API_KEY:+set}"'
    assert await _run_bash_stdout(cli_tool, probe) == "set"
    assert await _run_bash_stdout(desktop_tool, probe) == ""


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_fails_closed_when_session_not_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    monkeypatch.setenv("VIBE_SERVER_SECRET", "server-only")
    store, context = _bash_env_store(tmp_path)
    adapter = LocalRuntimeAdapterConfig.at(
        cwd=tmp_path, base_env=_client_base_env(tmp_path, "A")
    )
    tool_a, _ = await _bind_bash_tool(
        store, context, tmp_path, "sess-a", lambda: adapter
    )

    store._runtime.pop("sess-a", None)
    result = await _run_bash_tool(tool_a, 'printf "%s" "$VIBE_SERVER_SECRET"')
    assert result.outcome == "failed"
    assert result.failure is not None
    assert result.failure.code == "session_not_open"
    assert "is not open" in result.failure.message
    assert result.output is None

    store._clear_open_state("sess-a")
    closed_result = await _run_bash_tool(tool_a, 'printf "%s" "$VIBE_SERVER_SECRET"')
    assert closed_result.outcome == "failed"
    assert closed_result.failure is not None
    assert closed_result.failure.code == "session_not_open"
    assert "is not open" in closed_result.failure.message
    assert closed_result.output is None


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_bash_env_wraps_base_env_error_in_failure_envelope(
    tmp_path: Path,
) -> None:
    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    def broken_base_env() -> dict[str, str]:
        raise OSError("env read failed")

    store, context = _bash_env_store(tmp_path)
    adapter = LocalRuntimeAdapterConfig.at(cwd=tmp_path, base_env=broken_base_env)
    tool_a, _ = await _bind_bash_tool(
        store, context, tmp_path, "sess-a", lambda: adapter
    )

    result = await _run_bash_tool(tool_a, "printf ok")
    assert result.outcome == "failed"
    assert result.failure is not None
    assert result.failure.code == "bash_env_unavailable"
    assert "env read failed" in result.failure.message
    assert result.output is None


@pytest.mark.asyncio
async def test_store_http_pool_and_relist_scenarios(tmp_path, monkeypatch):
    pool, ns = cast(Any, object()), SimpleNamespace
    st = _store.TargetSessionStore(cast(Any, ns()), tmp_path, http_transport_pool=pool)
    spy = MagicMock(side_effect=RuntimeError("stop"))
    monkeypatch.setattr(_store, "TargetSessionMCP", spy)
    monkeypatch.setattr(st, "_prepare_open", AsyncMock(return_value=(None, None)))
    c = ns(http_transport_pool=object(), plugin_provider=None, plugin_store=None)
    dv = ns(adapter_config=ns(), core_config=ns(system_instructions=None))
    req = ns(cwd=str(tmp_path), options=ns(max_turns=None), context=c, derivation=dv)
    with pytest.raises(RuntimeError, match="stop"):
        await st._open_locked("s-pool", cast(Any, req), create=True)
    assert spy.call_args.kwargs["http_transport_pool"] is pool

    calls, seq = [], []
    rt = ns(_closing=False, _closed=False, _disposing=False)
    sup, ok = ns(outcome="superseded"), ns(outcome="installed")
    nf = CapabilitySourceNotFoundError(frozenset({"ghost"}), connectors=False)

    async def relist(_rt, ids):
        calls.append(frozenset(ids))
        nxt = seq.pop(0)
        if nxt == "close":
            rt._closing = True
            raise RuntimeError("closed")
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    host = ns(relist_capability_sources=relist)
    rh, rr = (lambda: host), (lambda _: rt)
    w = ns(
        _host=host,
        _runtime=rt,
        _require_host=rh,
        _require_runtime=rr,
        closing=False,
        closed=False,
        record=ns(closed=False),
    )
    sess = ns(worker=lambda s: w if s == "s1" else None)
    st._manager = cast(Any, ns(_sessions=sess))
    W, G, WG = frozenset({"web"}), frozenset({"ghost"}), frozenset({"web", "ghost"})
    for sid, ids, outs, closed, want, want_c in (
        ("s1", WG, [nf, ok], False, True, [WG, W]),
        ("s1", G, [nf], False, True, [G]),
        ("missing", W, [], False, True, []),
        ("s1", W, [sup, ok], False, True, [W, W]),
        ("s1", W, [sup, sup, sup], False, False, [W, W, W]),
        ("s1", W, [], True, True, []),
        ("s1", W, ["close"], False, True, [W]),
    ):
        calls.clear()
        seq[:] = outs
        rt._closed = rt._closing = closed
        assert await st._relist_mcps(sid, ids) is want and calls == want_c
    rt._closed = rt._closing = False
    seq[:] = [RuntimeError("Client connection closed")]
    with pytest.raises(RuntimeError, match="Client connection closed"):
        await st._relist_mcps("s1", W)


@pytest.mark.asyncio
async def test_target_http_wiring_and_selective_relist(tmp_path, monkeypatch):
    ctor, ns = MagicMock(side_effect=AssertionError("MCPRuntime")), SimpleNamespace
    monkeypatch.setattr(_target_mcp, "MCPRuntime", ctor)
    auth = http_t._FakeAuth()
    w0 = http_t._srv("web", "static", "plugin")
    web = replace(w0, authorization=replace(w0.authorization, principal_scope="t1"))
    docs = http_t._srv("docs", "none", url="https://docs.test/v1")
    m, meth, ctx = mcp_t._http_mcp(tmp_path, web, docs, auth=auth, scope="t1")
    sess = mcp_t._http_session(tmp_path, m, sid="s-relist")
    relist = AsyncMock(side_effect=[True] * 5 + [RuntimeError("boom"), False, True])
    sess.write_mcps, sess.relist_mcps = AsyncMock(), relist
    U, fn = _adapter.UnifiedHarnessBackendAdapter, lambda *_: None
    ad, rh = U.__new__(U), cast(Any, ns(runtime_type="target"))
    ad.runtime_host, ad._session, ad._context = rh, sess, ctx
    noop = cast(Any, ns(update_mcp_routes=fn, source=fn, plugin_name=fn))
    ad._mcp_apps = ad._plugin_owners = ad._mcp_app_sources = noop
    cat, H = port.ResolvedMCPCatalog, api_m.McpHttpSourceConfiguration
    rc = lambda r, s, f=False: ad.reconfigure_mcp(cat(r, s), force_remote_discovery=f)
    await rc("r1", (web, docs))
    assert isinstance(sess.write_mcps.call_args.args[0]["web"], H)
    a2 = replace(web.authorization, descriptor_revision="d2")
    w2 = replace(web, authorization=a2)
    wp = replace(w2, prompt="be brief")
    await rc("r2", (w2, docs))
    await rc("r2b", (wp, docs))
    ctx.config_orchestrator.config.enabled_tools = ("*_echo",)
    await rc("r2c", (wp, docs))
    st = m._http_states["web"]
    m._http_states["web"] = replace(st, fetched_at=1.0, refresh_due=True)
    await sess.discover_pending_mcp(refresh=True)
    ex = http_t._srv("extra", "none", url="https://ex.test/v1")
    await rc("r3", (wp, docs, ex), True)
    got_sc = {(c.owner, c.principal_scope) for c in auth.resolve_calls}
    assert "tools/list" in meth and ("plugin", "t1") in got_sc
    with pytest.raises(RuntimeError, match="boom"):
        await sess.authorization_changed(name="web", descriptor_revision="d3")
    assert "web" in sess._pending_http_relist
    await sess.push_mcp_capabilities()
    assert "web" in sess._pending_http_relist and sess._mcps_dirty
    await sess.push_mcp_capabilities()
    W, WD = frozenset({"web"}), frozenset({"web", "docs"})
    assert "web" not in sess._pending_http_relist
    assert [c.args[0] for c in relist.call_args_list] == [W, W, WD, W, WD, W, W, W]
    await m.aclose()
    ctor.assert_not_called()


@pytest.mark.asyncio
async def test_note_core_mcps_clears_prestart_pending_relist(tmp_path):
    live = http_t._srv("live", "none", url="https://live.test/mcp")
    peer = http_t._srv("peer", "none", url="https://peer.test/mcp")
    m, _, _ = mcp_t._http_mcp(tmp_path, live, peer)
    sess = mcp_t._http_session(tmp_path, m, sid="s-prestart", started=False)
    sess.write_mcps, sess.relist_mcps = AsyncMock(), AsyncMock(return_value=True)
    await sess.discover_pending_mcp()
    assert sess._pending_http_relist == {"live", "peer"}
    cast(Any, sess._transport).started = True
    sess.note_core_mcps({"live", "peer"})
    assert not sess._pending_http_relist
    assert set(sess._synced_http_fingerprints) == {"live", "peer"}
    cat = port.ResolvedMCPCatalog("r2", (replace(live, prompt="v2"), peer))
    await sess.reconfigure_mcp(
        m._catalog, force_remote_discovery=False, port_catalog=cat
    )
    assert [c.args[0] for c in sess.relist_mcps.call_args_list] == [frozenset({"live"})]
    await m.aclose()


@pytest.mark.asyncio
async def test_resume_unreadable_pins_http_and_host_placeholders(tmp_path):
    sdir, sid, u = tmp_path / "s", "s-res", "https://rem.test/mcp"
    p = sdir / sid / "target" / "pins.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("{corrupt", encoding="utf-8")
    store = _store.TargetSessionStore(cast(Any, SimpleNamespace()), sdir)
    mcp, _, _ = mcp_t._http_mcp(
        tmp_path,
        http_t._srv("mem", "none", disabled=True),
        http_t._srv("mem_http", "none", disabled=True),
    )
    cat = port.ResolvedMCPCatalog("r2", ())
    await mcp.reconfigure(mcp._catalog, force_remote_discovery=False, port_catalog=cat)
    obs, prep = cast(Any, object()), store._prepare_resumed_mcp
    pins, saved, restore = await prep(sid, observations=obs, mcp=mcp, create=False)
    assert pins.mcp_namespaces_unreadable and restore is not None
    http, host = _store.McpHttpSourceConfiguration, _store.McpHostSourceConfiguration
    mcps = {
        "web": http(id="web", name="web", namespace="mcp_web_s", url=u),
        "fb": http.model_construct(id="", name="fb", namespace="mcp_fb", url=u),
        "skip": http.model_construct(id="x", name="x", namespace="", url=u),
        "local": host(id="l", name="l", namespace="mcp_local_s", source_ref="local"),
        "mem": host(id="m", name="m", namespace="mcp_mem_s", source_ref="mem"),
        "mem_http": http.model_construct(
            id="mem_http", name="mem_http", namespace="mcp_mem_http_s", url=""
        ),
    }
    restore(cast(Any, SimpleNamespace(mcps=mcps)))
    assert mcp.api_sources() == {}
    sess = mcp_t._http_session(tmp_path, mcp, sid=sid, pins=pins, obs=obs)
    wm, sync = AsyncMock(), _store._sync_resumed_mcps
    await sync(sess, mcp=mcp, pins=pins, saved_mcps=saved, write_mcps=wm)
    H, S = api_m.McpHttpSourceConfiguration, api_m.McpHostSourceConfiguration
    val = lambda v: (type(v), getattr(v, "url", "") or v.source_ref, v.namespace)
    assert {k: val(v) for k, v in wm.call_args.args[0].items()} == {
        "web": (H, u, "mcp_web_s"),
        "fb": (H, u, "mcp_fb"),
        "mem": (S, "mem", "mcp_mem_s"),
        "mem_http": (H, http_t.URL, "mcp_mem_http_s"),
        "local": (S, "local", "mcp_local_s"),
    }
    assert _store._mcp_namespaces_from_config(None) == {}
    assert _store._mcp_http_urls_from_config(None) == {}
    await mcp.aclose()


@pytest.mark.asyncio
async def test_session_credentials_switch_to_resuming_client_for_subagents() -> None:
    from mistralai.vibe.harness.runtime.completion.credentials import (
        ProviderAuthRequired,
    )

    other = _PROVIDERS[1].model_copy(
        update={"name": "other", "api_base": "https://mistral.example.test/v1"}
    )
    renamed = _PROVIDERS[1].model_copy(update={"name": "mistral-renamed"})
    owners: dict[tuple[str, str], _FakeOwner] = {}

    def client_state(tag: str, providers: list[ProviderConfig]) -> Any:
        tagged = [
            p.model_copy(update={"extra_headers": {"x-client": tag}}) for p in providers
        ]

        def cred(name: str) -> _FakeOwner:
            return owners.setdefault((tag, name), _FakeOwner(f"{name}-key-{tag}"))

        ctx = cast(Any, _FakeContext(tagged, cred))
        return _store._RuntimeState(
            credentials=_store._target_credentials(ctx, "gateway"), context=lambda: ctx
        )

    runtime_store = {"s1": client_state("a", [*_PROVIDERS, other])}
    subagent = _store._SessionCredentials(runtime_store, "s1", "mistral", _MISTRAL)
    pinned = subagent.for_completion(_route_cfg(_MISTRAL))
    compaction = subagent.for_completion(_route_cfg(_OTHER_MISTRAL))

    for creds, tag, providers, expected in (
        (pinned, "b", _PROVIDERS, "mistral"),
        (compaction, "b", [*_PROVIDERS, other], "other"),
    ):
        runtime_store["s1"] = client_state(tag, providers)
        assert await _snapshot(creds) == (f"{expected}-key-{tag}", {"x-client": tag})
        await creds.reject(observed_revision=f"{tag}-rev", reason="unauthorized")
        assert owners[(tag, expected)].rejected == [(f"{tag}-rev", "unauthorized")]
    assert owners.get(("a", "mistral")) is None

    for creds, providers in (
        (pinned, [_PROVIDERS[0]]),
        (pinned, [_PROVIDERS[0], renamed]),
        (compaction, _PROVIDERS),
    ):
        runtime_store["s1"] = client_state("c", providers)
        missing = await creds.resolve()
        assert isinstance(missing, ProviderAuthRequired) and missing.reason == "missing"


@pytest.mark.asyncio
async def test_by_completion_routes_vertex_with_headers_and_preserves_fallbacks(
    tmp_path: Path,
) -> None:
    from vibe.app_server._vertex_credentials import GOOGLE_TOKEN_CREDENTIAL

    vertex_provider = ProviderConfig(
        name="vertex",
        api_base="https://us-east5-aiplatform.googleapis.com/v1",
        api_style="vertex-anthropic",
        project_id="a-project",
        region="us-east5",
        extra_headers={"X-Vertex": "1"},
    )
    store = _store.TargetSessionStore(cast(Any, None), tmp_path / "s")
    ctx = cast(
        Any,
        _FakeContext(
            [*_PROVIDERS, _ANTHROPIC_PROVIDER, vertex_provider],
            lambda name: _FakeOwner(token=name),
        ),
    )
    store._set_credentials("root", ctx, "mistral")
    definition = _store.SessionDefinition(
        session_id="root",
        agent_config=_store.AgentConfig(
            name="vibe",
            workdir=str(tmp_path),
            completion={**_MISTRAL, "model": "m-api"},
        ),
    )
    binding = await store._bind(definition, root=None)
    assert isinstance(
        binding.provider_credentials, _store.target_credentials.PerProviderCredentials
    )
    vertex_cfg = _route_cfg({
        "type": "vertex_anthropic",
        "project_id": "a-project",
        "region": "us-east5",
    })
    assert await _snapshot(binding.provider_credentials.for_completion(vertex_cfg)) == (
        "vertex",
        {"X-Vertex": "1"},
    )
    unconfigured = binding.provider_credentials.for_completion(
        _route_cfg({
            "type": "vertex_anthropic",
            "project_id": "other",
            "region": "us-east5",
        })
    )
    assert unconfigured is not None and isinstance(
        await unconfigured.resolve(), _store.target_credentials.ProviderAuthRequired
    )
    assert (
        _store._by_completion(None).for_completion(vertex_cfg)
        is GOOGLE_TOKEN_CREDENTIAL
    )
    mistral_delegate = binding.provider_credentials.for_completion(_route_cfg(_MISTRAL))
    anthropic_delegate = binding.provider_credentials.for_completion(
        _route_cfg(_ANTHROPIC)
    )
    assert mistral_delegate is not None and anthropic_delegate is not None
    assert (await _snapshot(mistral_delegate))[0] == "mistral"
    assert (await _snapshot(anthropic_delegate))[0] == "anthropic"


@pytest.mark.asyncio
@_POSIX_ONLY
async def test_target_process_base_env_subagent_and_closed(tmp_path: Path) -> None:
    from mistralai.vibe.harness.runtime import processes as _p

    from mistralai_vibe_local_harness.vibe import LocalRuntimeAdapterConfig

    store, ctx = _bash_env_store(tmp_path)
    base = _client_base_env(tmp_path, "A")
    cfg, sd = _store.AgentConfig(workdir=str(tmp_path)), _store.SessionDefinition
    adapter = LocalRuntimeAdapterConfig.at(cwd=tmp_path, base_env=base, env={"P": "v1"})
    await _bind_bash_tool(store, ctx, tmp_path, "a", lambda: adapter)
    root = SimpleNamespace(
        definition=sd(session_id="a", agent_config=cfg),
        bash=_store.core_protocol.BashSettings(),
    )
    sub = await store._bind(sd(session_id="s", agent_config=cfg), cast(Any, root))
    adapter = LocalRuntimeAdapterConfig.at(cwd=tmp_path, base_env=base, env={"P": "v2"})
    cast(Any, store._manager)._sessions = SimpleNamespace(records={"a": 1})
    store._clear_open_state("a")
    assert sub.background_process_handler is not None
    gw = sub.background_process_handler.gateway
    req = partial(
        _p.ProcessStartRequest,
        action_id="a",
        call_id="c",
        command='test "$CLIENT_ID|$P" = "A|v2"',
        command_environment="unix",
    )
    try:
        pid = (await gw.start(req(session_id="s"))).process_id
        o = _p.ProcessOutputRequest(session_id="s", process_id=pid, wait_ms=5000)
        async with asyncio.timeout(10):
            while (res := await gw.output(o)).status == "running":
                o = o.model_copy(update={"cursor": res.next_cursor})
        assert (res.status, res.exit_code) == ("completed", 0)
        store._drop_bound_state("a", force=True)
        closed = await store._bind(sd(session_id="c", agent_config=cfg), None)
        assert closed.background_process_handler is not None
        for g, sid in ((gw, "s"), (closed.background_process_handler.gateway, "c")):
            with pytest.raises(_p.BackgroundProcessOperationError) as e:
                await g.start(req(session_id=sid))
            assert e.value.code == "tool_execution_unavailable"
            assert not e.value.retryable
    finally:
        await gw.dispose_session(_p.ProcessDisposeRequest(session_id="s", targets={}))


def _collision_error(name="web", url=http_t.URL, old="", new=""):
    left, right = old or f"host source {name!r}", new or f"http source {url!r}"
    msg = f"tool namespace 'mcp_{name}' cannot hold tools of {left} and of {right}: x"
    return ToolNameCollisionError(msg)


def _saved_host_cfg(name="web", ns=""):
    return _store.McpHostSourceConfiguration(
        id=name, name=name, namespace=ns or f"mcp_{name}", source_ref=name
    )


async def _resume_mcp(store, sid: str, mcp, mcps=None, *, fresh_fork=False):
    obs = cast(Any, object())
    pins, saved, restore = await store._prepare_resumed_mcp(
        sid, observations=obs, mcp=mcp, create=False, fresh_fork=fresh_fork
    )
    assert restore is not None
    restore(cast(Any, SimpleNamespace(mcps=mcps or {})))
    sess = mcp_t._http_session(store._sessions, mcp, sid=sid, pins=pins, obs=obs)
    return sess, pins, saved


def _empty_store(tmp_path: Path) -> Any:
    mgr: Any = SimpleNamespace(_sessions=SimpleNamespace(records={}, tree=lambda _: ()))
    return _store.TargetSessionStore(mgr, tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("left_turn", [False, True])
async def test_legacy_host_http_idle_and_left_turn_resume(
    tmp_path, monkeypatch, left_turn
):
    ctor = MagicMock(side_effect=AssertionError("MCPRuntime"))
    monkeypatch.setattr(_target_mcp, "MCPRuntime", ctor)
    mcp, methods, _ = mcp_t._http_mcp(
        tmp_path, http_t._srv("web", "none"), tools=("ok",)
    )
    sess, pins, saved = await _resume_mcp(
        _empty_store(tmp_path), "s-leg", mcp, {"web": _saved_host_cfg()}
    )
    sess.write_mcps = write_mcps = AsyncMock()
    host_src = mcp_t._host_source("web")
    if left_turn:
        await mcp.discover_pending()
    else:
        await _store._sync_resumed_mcps(
            sess, mcp=mcp, pins=pins, saved_mcps=saved, write_mcps=write_mcps
        )
        assert [tool.name for tool in (await mcp.list_tools(host_src)).tools] == ["ok"]
    result = await mcp.call_tool(mcp_t._call_request(host_src, tool="ok"))
    assert isinstance(result, McpToolCallSucceeded) and "tools/call" in methods
    if left_turn:
        await sess._sync_mcps()
    written = write_mcps.call_args.args[0]["web"]
    assert isinstance(written, api_m.McpHostSourceConfiguration)
    await mcp.aclose()
    ctor.assert_not_called()


@pytest.mark.asyncio
async def test_legacy_host_collision_fallback_ordering_auth_and_multi_http(
    tmp_path, monkeypatch
):
    http_cls = api_m.McpHttpSourceConfiguration
    host_cls = api_m.McpHostSourceConfiguration
    urls = {"web": "https://a.test/mcp", "docs": "https://b.test/mcp"}
    servers = tuple(http_t._srv(name, "static", url=url) for name, url in urls.items())
    make_mcp = lambda: mcp_t._http_mcp(
        tmp_path, *servers, allow_legacy_host_fallback=True
    )[0]
    pair = lambda srcs: (type(srcs["web"]), type(srcs["docs"]))
    mcp, reopened, auth_mcp = make_mcp(), make_mcp(), make_mcp()
    store, events, history, saved_cfg = _empty_store(tmp_path), [], [], {}
    sess, pins, saved = await _resume_mcp(store, "s-col", mcp)

    async def write_mcps(sources):
        history.append(pair(sources))
        for name, url in urls.items():
            if isinstance(sources[name], http_cls):
                raise _collision_error(name, url)
        events.append("mcps")
        for name, cfg in sources.items():
            saved_cfg[name] = _saved_host_cfg(name, cfg.namespace)

    limits = AsyncMock(side_effect=lambda *_, **__: events.append("limits"))
    monkeypatch.setattr(_store, "_sync_context_limits", limits)
    before_write = lambda: _store._sync_resumed_mcps(
        sess, mcp=mcp, pins=pins, saved_mcps=saved, write_mcps=write_mcps
    )
    opts = {"turn_limit": None, "left_turn": None, "ended_left_turn": False}
    await store._sync_or_verify_resume_config_after_reopen(
        None, "s-col", None, None, **opts, before_config_write=before_write
    )
    assert history == [(http_cls, http_cls), (host_cls, http_cls), (host_cls, host_cls)]
    assert events == ["mcps", "limits"]
    await _resume_mcp(store, "s-col", reopened, saved_cfg)
    assert pair(reopened.api_sources()) == (host_cls, host_cls)

    auth_pins = await _store.TargetSessionPins.load(tmp_path / "s-rel", create=True)
    await auth_pins.save_started(mcp_namespaces={"web": "mcp_web", "docs": "mcp_docs"})
    auth_sess, _, _ = await _resume_mcp(store, "s-rel", auth_mcp)
    auth_sess.note_core_mcps({"web", "docs"})
    relist_calls = []

    async def relist_mcps(names):
        relist_calls.append(frozenset(names))
        if "web" in names:
            raise _collision_error("web", urls["web"])
        return True

    auth_sess.write_mcps, auth_sess.relist_mcps = AsyncMock(), relist_mcps
    auth_sess._queue_http_relist(("web", "docs"))
    await auth_sess.authorization_changed(name="web", descriptor_revision="d2")
    assert relist_calls == [frozenset({"web", "docs"}), frozenset({"docs"})]
    assert pair(auth_sess.write_mcps.call_args.args[0]) == (host_cls, http_cls)
    bad = _collision_error(
        "docs", old=f"http source {urls['docs']!r}", new="http source 'https://x'"
    )
    auth_sess.write_mcps = AsyncMock(side_effect=bad)
    with pytest.raises(ToolNameCollisionError, match="https://x"):
        await auth_sess._sync_mcps()
    await asyncio.gather(mcp.aclose(), reopened.aclose(), auth_mcp.aclose())


@pytest.mark.asyncio
async def test_fork_and_create_disable_legacy_host_fallback(tmp_path, monkeypatch):
    store = _empty_store(tmp_path)
    mcp_ctor = MagicMock(side_effect=RuntimeError("stop"))
    monkeypatch.setattr(_store, "TargetSessionMCP", mcp_ctor)
    monkeypatch.setattr(store, "_prepare_open", AsyncMock(return_value=(None, None)))
    ns = SimpleNamespace
    ctx = ns(http_transport_pool=None, plugin_provider=None, plugin_store=None)
    deriv = ns(adapter_config=ns(), core_config=ns(system_instructions=None))
    req = ns(
        cwd=str(tmp_path), options=ns(max_turns=None), context=ctx, derivation=deriv
    )
    cases = ((True, False, False), (False, True, False), (False, False, True))
    for create, fresh_fork, expected in cases:
        with pytest.raises(RuntimeError, match="stop"):
            await store._open_locked("s", req, create=create, fresh_fork=fresh_fork)
        assert mcp_ctor.call_args.kwargs["allow_legacy_host_fallback"] is expected

    open_spy = AsyncMock(return_value="ok")
    fork_src = ns(state=ns(session=ns(id="fk")))
    monkeypatch.setattr(store, "_fork_source", AsyncMock(return_value=fork_src))
    monkeypatch.setattr(store, "_open_locked", open_spy)
    hooks = "_copy_host_effects _unload_session _take_lease _release_lease_if_closed"
    for attr in hooks.split():
        monkeypatch.setattr(store, attr, AsyncMock())
    assert await store.fork("s", req, entry_id=None) == "ok"
    open_spy.assert_awaited_once_with("fk", req, create=False, fresh_fork=True)

    mcp = mcp_t._http_mcp(tmp_path, http_t._srv("web", "none"))[0]
    sess, _, _ = await _resume_mcp(
        store, "fk", mcp, {"web": _saved_host_cfg()}, fresh_fork=True
    )
    assert isinstance(mcp.api_sources()["web"], api_m.McpHttpSourceConfiguration)
    sess.write_mcps = AsyncMock(side_effect=_collision_error())
    with pytest.raises(ToolNameCollisionError):
        await sess._sync_mcps()
    assert sess.write_mcps.await_count == 1
    await mcp.aclose()


def test_bash_settings_resolves_root_then_open_state_then_default() -> None:
    """*Prepare*: Root workspaces and open states with enabled and disabled bash descriptions.
    *Do*: Resolve `_bash_settings(open_state, root)` across each combination.
    *Assert*: A root workspace's `bash` wins over live `open_state`, `open_state` drives new roots, and `(None, None)` defaults to disabled.
    """
    enabled = _store.core_protocol.BashSettings(
        descriptions=_store.core_protocol.EnabledRuntimeToolFeature()
    )
    disabled = _store.core_protocol.BashSettings()

    def _open_state(flag: bool) -> Any:
        return SimpleNamespace(
            context=lambda: SimpleNamespace(
                config_orchestrator=SimpleNamespace(
                    config=SimpleNamespace(experimental_enable_bash_descriptions=flag)
                )
            )
        )

    assert _store._bash_settings(_open_state(True), None) == enabled
    assert _store._bash_settings(_open_state(False), None) == disabled
    # Root workspace wins over a reloaded open_state and works after client detach.
    assert (
        _store._bash_settings(
            _open_state(True), cast(Any, SimpleNamespace(bash=disabled))
        )
        == disabled
    )
    assert (
        _store._bash_settings(None, cast(Any, SimpleNamespace(bash=enabled))) == enabled
    )
    assert _store._bash_settings(None, None) == disabled
