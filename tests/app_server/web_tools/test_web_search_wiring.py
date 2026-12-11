from __future__ import annotations

from dataclasses import replace
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server import (
    _runtime as runtime_module,
    _unified_harness_backend_adapter as adapter_module,
)
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._provided_tools import (
    VIBE_PROVIDED_TOOL_MODES,
    VIBE_PROVIDED_TOOL_NAMES,
    VIBE_SMART_APPROVE_EXCLUDED_MODES,
    VIBE_TOOL_GROUP,
    WEB_SEARCH_TOOL_NAME,
    VibeProvidedTools,
    vibe_tool_groups,
)
from vibe.app_server._session_hosts import SessionHosts
from vibe.app_server._tool_calls import ToolCall, ToolFailed, ToolSucceeded
from vibe.app_server._unified_harness_backend_adapter import (
    UnifiedSessionSettings,
    adapt_harness_host,
)
from vibe.app_server._unified_permissions import (
    ProvidedToolNames,
    UnifiedPermissionResolver,
)
from vibe.app_server.approvals._rules import ResolverApprovalRules
from vibe.app_server.approvals._tools import TOOL_NAME_ALIASES, vibe_tool_name
from vibe.app_server.approvals.gate import (
    ApprovalGate,
    OpenApproval,
    SessionMode,
    UserAnswer,
)
from vibe.app_server.approvals.policy import Allow, ConversationFacts, PolicyAnswer
from vibe.app_server.protocol import SessionOptions
from vibe.app_server.web_tools import WebSearchError
from vibe.core.config import (
    DefaultConfigLayer,
    ModelConfig,
    ProviderConfig,
    VibeConfigSchema,
)
from vibe.core.config.builder import ConfigBuilder
from vibe.core.config.layers.admin import AdminConfigLayer
from vibe.core.platform_auth import (
    ApiKeyPlatformCredentialProvider,
    PlatformCredentialIdentity,
    PlatformCredentialRequired,
    PlatformCredentialResult,
    PlatformCredentialSnapshot,
    PlatformCredentialTarget,
)
from vibe.core.tools.builtins.web_search import (
    WebSearchArgs,
    WebSearchResult,
    WebSearchSource,
)
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.permissions import PermissionStore
from vibe.core.types import Backend
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


def _vibe_tool_names(groups: Any) -> dict[str, Any]:
    for group in groups:
        if group.name == VIBE_TOOL_GROUP:
            return {tool.name: tool for tool in group.tools}
    return {}


def test_vibe_tool_groups_exposes_web_search_direct_only_when_enabled() -> None:
    off = _vibe_tool_names(vibe_tool_groups(set(), web_search=False))
    assert WEB_SEARCH_TOOL_NAME not in off

    on = _vibe_tool_names(vibe_tool_groups(set(), web_search=True))
    assert WEB_SEARCH_TOOL_NAME in on
    assert on[WEB_SEARCH_TOOL_NAME].exposure == "direct"

    filtered = _vibe_tool_names(
        vibe_tool_groups(set(), disabled_tools=["web_search"], web_search=True)
    )
    assert WEB_SEARCH_TOOL_NAME not in filtered

    not_in_enabled = _vibe_tool_names(
        vibe_tool_groups(set(), enabled_tools=["todo"], web_search=True)
    )
    assert WEB_SEARCH_TOOL_NAME not in not_in_enabled


def test_web_search_tool_modes_names_and_aliases() -> None:
    route = f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}"
    assert VIBE_PROVIDED_TOOL_NAMES[route] == WEB_SEARCH_TOOL_NAME
    assert VIBE_PROVIDED_TOOL_MODES[WEB_SEARCH_TOOL_NAME] == "ask"
    assert TOOL_NAME_ALIASES[route] == WEB_SEARCH_TOOL_NAME
    assert vibe_tool_name(route) == WEB_SEARCH_TOOL_NAME


@pytest.mark.asyncio
async def test_vibe_provided_tools_runs_web_search_and_surfaces_errors(
    tmp_path: Path,
) -> None:
    async def ok_search(args: WebSearchArgs, *, session_id: str) -> WebSearchResult:
        assert session_id == "sess-1"
        return WebSearchResult(
            query=args.query,
            answer="Sunny in Paris.",
            sources=[WebSearchSource(title="Weather", url="https://weather.example")],
        )

    runner = VibeProvidedTools().runner_factory(
        tmp_path,
        max_todos=lambda: 20,
        session_hosts=SessionHosts(),
        web_search=ok_search,
    )("sess-1")

    outcome = await runner(
        ToolCall(
            tool_call_id="tc-1",
            group=VIBE_TOOL_GROUP,
            tool=WEB_SEARCH_TOOL_NAME,
            arguments={"query": "paris weather"},
            invocation_id="inv-1",
            turn_id="turn-1",
        )
    )
    assert isinstance(outcome, ToolSucceeded)
    assert outcome.text.startswith('<untrusted_web_content source="web_search">\n')
    assert outcome.text.endswith("\n</untrusted_web_content>")
    assert "Sunny in Paris." in outcome.text
    assert outcome.output == {
        "query": "paris weather",
        "answer": "Sunny in Paris.",
        "sources": [{"title": "Weather", "url": "https://weather.example"}],
    }

    async def failing_search(
        args: WebSearchArgs, *, session_id: str
    ) -> WebSearchResult:
        del args, session_id
        raise WebSearchError("Web search rate-limited (HTTP 429).")

    failing_runner = VibeProvidedTools().runner_factory(
        tmp_path,
        max_todos=lambda: 20,
        session_hosts=SessionHosts(),
        web_search=failing_search,
    )("sess-1")
    failed = await failing_runner(
        ToolCall(
            tool_call_id="tc-2",
            group=VIBE_TOOL_GROUP,
            tool=WEB_SEARCH_TOOL_NAME,
            arguments={"query": "paris weather"},
            invocation_id="inv-2",
            turn_id="turn-1",
        )
    )
    assert isinstance(failed, ToolFailed)
    assert "HTTP 429" in failed.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tools_cfg", "expected_decision"),
    [
        ({}, "allow"),
        ({"web_search": {"permission": "always"}}, "allow"),
        ({"web_search": {"permission": "ask"}}, "ask"),
        ({"web_search": {"permission": "never"}}, "deny"),
    ],
)
async def test_permission_resolver_handles_always_ask_and_never(
    tools_cfg: dict[str, Any], expected_decision: str
) -> None:
    config = build_test_vibe_config(enable_connectors=True, tools=tools_cfg)
    orchestrator = FakeConfigOrchestrator(config)
    provided = ProvidedToolNames()
    provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    resolver = UnifiedPermissionResolver(
        ToolManager(lambda: config), PermissionStore(), orchestrator, provided
    )

    outcome = await resolver.resolve(
        f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "mistral"}
    )
    assert outcome.decision == expected_decision


@pytest.mark.asyncio
async def test_managed_admin_permission_overrides_allowed_by_default() -> None:
    """Admin-layer [tools.web_search].permission overrides _ALLOWED_BY_DEFAULT."""
    for perm, expected in (("ask", "ask"), ("never", "deny")):
        admin = AdminConfigLayer(data={"tools": {"web_search": {"permission": perm}}})
        builder = ConfigBuilder(VibeConfigSchema)
        builder.add_layers([DefaultConfigLayer(schema=VibeConfigSchema), admin])
        config = await builder.build()
        orchestrator = FakeConfigOrchestrator(config)
        provided = ProvidedToolNames()
        provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
        resolver = UnifiedPermissionResolver(
            ToolManager(lambda cfg=config: cfg),
            PermissionStore(),
            orchestrator,
            provided,
        )
        outcome = await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "mistral"}
        )
        assert outcome.decision == expected


@pytest.mark.asyncio
async def test_web_search_direct_and_session_api_derivation_and_root_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process = runtime_module.HarnessProcess(
        services=process_services, user_config={"enable_connectors": True}
    )
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), trust_workspace=True)
        )
        for session_api in (False, True):
            derivation = context.derive(UnifiedSessionSettings(session_api=session_api))
            tools = _vibe_tool_names(derivation.app_server_tool_groups)
            assert WEB_SEARCH_TOOL_NAME in tools
            assert tools[WEB_SEARCH_TOOL_NAME].exposure == "direct"
            # Session API path uses declared_tool_mode="ask" so the permission
            # resolver (not Smart Approve) governs declared tools.
            assert derivation.adapter_config.declared_tool_mode == "ask"

        # Subagents must also be able to call vibe.web_search (not in root_only).
        host = adapt_harness_host(
            None,
            AsyncMock(),
            AsyncMock(),
            session_leases=process_services.session_leases,
            listed_rows=process_services.listed_rows,
            session_hosts=process_services.session_hosts,
        )
        app_tools = host._app_server_tools(context)  # type: ignore[attr-defined]
        assert f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}" not in app_tools.root_only
    finally:
        await process.close()


@pytest.mark.asyncio
async def test_web_search_withheld_without_platform_auth_or_when_never_or_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)

    # Desktop without sign-in -> no platform auth -> web_search withheld.
    process = runtime_module.HarnessProcess(services=process_services)
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), trust_workspace=True),
            entrypoint="desktop",
            require_api_key=False,
        )
        derivation = context.derive(UnifiedSessionSettings())
        assert WEB_SEARCH_TOOL_NAME not in _vibe_tool_names(
            derivation.app_server_tool_groups
        )
    finally:
        await process.close()

    # Desktop WITH sign-in -> web_search exposed.
    process_signed_in = runtime_module.HarnessProcess(
        services=process_services, user_config={"enable_connectors": True}
    )
    process_signed_in.credentials.bind(
        lambda _env: ApiKeyPlatformCredentialProvider.from_api_key("desktop-token")
    )
    try:
        context = await process_signed_in.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), trust_workspace=True),
            entrypoint="desktop",
            require_api_key=False,
        )
        derivation = context.derive(UnifiedSessionSettings())
        assert WEB_SEARCH_TOOL_NAME in _vibe_tool_names(
            derivation.app_server_tool_groups
        )
    finally:
        await process_signed_in.close()

    # CLI with permission="never" -> web_search withheld.
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    process_never = runtime_module.HarnessProcess(
        services=process_services,
        user_config={"tools": {"web_search": {"permission": "never"}}},
    )
    try:
        context = await process_never.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), trust_workspace=True)
        )
        derivation = context.derive(UnifiedSessionSettings())
        assert WEB_SEARCH_TOOL_NAME not in _vibe_tool_names(
            derivation.app_server_tool_groups
        )
    finally:
        await process_never.close()

    # CLI with disabled_tools=["web_search"] -> web_search withheld.
    process_disabled = runtime_module.HarnessProcess(
        services=process_services, user_config={"disabled_tools": ["web_search"]}
    )
    try:
        context = await process_disabled.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), trust_workspace=True)
        )
        derivation = context.derive(UnifiedSessionSettings())
        assert WEB_SEARCH_TOOL_NAME not in _vibe_tool_names(
            derivation.app_server_tool_groups
        )
    finally:
        await process_disabled.close()

    # CLI without any Mistral credentials -> web_search withheld.
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    process_no_creds = runtime_module.HarnessProcess(
        services=process_services,
        user_config={
            "active_model": "local",
            "models": [
                ModelConfig(
                    name="devstral", provider="llamacpp", alias="local"
                ).model_dump()
            ],
            "providers": [
                ProviderConfig(
                    name="llamacpp",
                    api_base="http://127.0.0.1:8080/v1",
                    backend=Backend.GENERIC,
                ).model_dump()
            ],
        },
    )
    try:
        context = await process_no_creds.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), trust_workspace=True),
            require_api_key=False,
        )
        derivation = context.derive(UnifiedSessionSettings())
        assert WEB_SEARCH_TOOL_NAME not in _vibe_tool_names(
            derivation.app_server_tool_groups
        )
    finally:
        await process_no_creds.close()


@pytest.mark.asyncio
async def test_managed_admin_config_enforces_disabled_web_search() -> None:
    admin = AdminConfigLayer(data={"disabled_tools": ["web_search"]})
    builder = ConfigBuilder(VibeConfigSchema)
    builder.add_layers([DefaultConfigLayer(schema=VibeConfigSchema), admin])
    config = await builder.build()

    assert "web_search" in config.disabled_tools
    tools = _vibe_tool_names(
        vibe_tool_groups(
            set(),
            enabled_tools=config.enabled_tools,
            disabled_tools=config.disabled_tools,
            web_search=True,
        )
    )
    assert WEB_SEARCH_TOOL_NAME not in tools


@pytest.mark.asyncio
async def test_direct_runtime_smart_approve_never_classifies_web_search(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Verify Smart Approve does not intercept ``vibe.web_search`` when permission is
    ``always`` (auto-allows) or ``ask`` (prompts user directly without classifier).
    """
    local_actions_mod = pytest.importorskip(
        "mistralai_vibe_local_harness.vibe._local_actions"
    )
    protocol_mod = pytest.importorskip("mistralai_vibe_local_harness.protocol")
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    # Direct runtime resolves VIBE_PROVIDED_TOOL_MODES[web_search] == "ask"
    # even when the session policy sets provided_tool_mode == "classify".
    config = build_test_vibe_config(tools={"web_search": {"permission": "ask"}})
    orchestrator = FakeConfigOrchestrator(config)
    provided = ProvidedToolNames()
    provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    resolver = UnifiedPermissionResolver(
        ToolManager(lambda: config), PermissionStore(), orchestrator, provided
    )

    from mistralai_vibe_local_harness.vibe import (
        HookHandlers,
        LocalRuntimeAdapterConfig,
    )

    adapter_cfg = LocalRuntimeAdapterConfig(
        provided_tool_mode="classify",
        declared_tool_mode="ask",
        permission_resolver=resolver.resolve,
    )
    executor = local_actions_mod._LocalActionState(
        adapter_cfg,
        request_approval=None,
        provided_tool_executor=None,
        hook_handlers=HookHandlers(),
        provided_tool_modes={VIBE_TOOL_GROUP: VIBE_PROVIDED_TOOL_MODES},
    )
    call = protocol_mod.RustProvidedToolCall(
        group_name=VIBE_TOOL_GROUP,
        tool_name=WEB_SEARCH_TOOL_NAME,
        arguments={"query": "mistral"},
    )
    assert executor._provided_tool_mode(call) == "ask"

    # Under Session API (declared tool group), _provided_tool_mode also returns
    # declared_tool_mode == "ask" (never "classify").
    executor_declared = local_actions_mod._LocalActionState(
        adapter_cfg,
        request_approval=None,
        provided_tool_executor=None,
        hook_handlers=HookHandlers(),
        declared_tool_groups=lambda: frozenset({VIBE_TOOL_GROUP}),
    )
    assert executor_declared._provided_tool_mode(call) == "ask"


@pytest.mark.asyncio
async def test_session_api_approval_gate_bypasses_smart_approve_for_web_search() -> (
    None
):
    """With ``smart_approve=True``, ``ApprovalGate`` must never invoke the Smart
    Approve policy for pinned ``ask`` tool ``vibe.web_search`` across ``always``,
    ``ask``, and ``never`` configurations.
    """

    class _FakeTransport:
        def __init__(self) -> None:
            self.answers: list[tuple[str, str, dict[str, Any]]] = []

        async def answer(self, session_id: str, callback_id: str, output: Any) -> None:
            self.answers.append((session_id, callback_id, dict(output)))

        async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
            del session_id, turn_id, reason

        async def open_approvals(self, root_session_id: str) -> list[OpenApproval]:
            del root_session_id
            return []

        async def subagent_profile(self, root_session_id: str, session_id: str) -> Any:
            del root_session_id, session_id
            return None

    class _FakePrompts:
        def __init__(self) -> None:
            self.asked: list[OpenApproval] = []

        async def ask(
            self, approval: OpenApproval, tool: Any, rules: Any, reason: str | None
        ) -> UserAnswer:
            del tool, rules, reason
            self.asked.append(approval)
            return UserAnswer(choice="approve")

    class _NeverCalledPolicy:
        async def decide(self, *_args: Any, **_kwargs: Any) -> PolicyAnswer:
            pytest.fail("Smart Approve policy must not run for vibe.web_search")
            return PolicyAnswer(Allow(None), None)

        async def settled(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def close_session(self, session_id: str) -> None:
            del session_id
            return None

    async def _run_case(
        tools_cfg: dict[str, Any],
    ) -> tuple[list[Any], list[Any], list[Any]]:
        config = build_test_vibe_config(enable_connectors=True, tools=tools_cfg)
        orchestrator = FakeConfigOrchestrator(config)
        provided = ProvidedToolNames()
        provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
        resolver = UnifiedPermissionResolver(
            ToolManager(lambda: config), PermissionStore(), orchestrator, provided
        )
        transport = _FakeTransport()
        prompts = _FakePrompts()
        recorded: list[Any] = []

        async def record(line: Any) -> None:
            recorded.append(line)

        gate = ApprovalGate(
            root_session_id="root-1",
            transport=transport,  # type: ignore[arg-type]
            rules=ResolverApprovalRules(
                lambda: resolver,
                profile_resolver=lambda _: None,
                builtin_modes=lambda: {},
                provided_modes=lambda: {
                    VIBE_TOOL_GROUP: VIBE_SMART_APPROVE_EXCLUDED_MODES
                },
                provided_default=lambda: "classify",
                roots=lambda: ((), ()),
            ),
            prompts=prompts,
            mode=SessionMode(
                bypass=lambda: False,
                smart_approve=lambda: True,
                can_ask_user=lambda: True,
            ),
            record=record,
            facts=lambda _: ConversationFacts(None, ()),
            policy=_NeverCalledPolicy(),
        )
        gate.opened(
            OpenApproval(
                callback_id="cb-1",
                session_id="root-1",
                turn_id="turn-1",
                tool_call_id="tc-1",
                tool_id=f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}",
                arguments={"query": "mistral"},
                builtin=False,
            )
        )
        await gate.wait_idle()
        await gate.close()
        return transport.answers, prompts.asked, recorded

    # Default (always): auto-allows without prompting or calling Smart Approve.
    answers, asked, _recorded = await _run_case({})
    assert answers == [("root-1", "cb-1", {"decision": "allow", "scope": "once"})]
    assert asked == []

    # Configured ask: prompts user directly without calling Smart Approve,
    # and records reason="plain_ask" on the ApprovalLine.
    answers, asked, recorded = await _run_case({"web_search": {"permission": "ask"}})
    assert len(asked) == 1
    assert answers == [("root-1", "cb-1", {"decision": "allow", "scope": "once"})]
    assert len(recorded) == 1
    assert recorded[0].reason == "plain_ask"

    # Configured never: denies without prompting or calling Smart Approve.
    answers, asked, _recorded = await _run_case({"web_search": {"permission": "never"}})
    assert asked == []
    assert answers[0][2]["decision"] == "deny"


@pytest.mark.asyncio
async def test_adapter_web_search_executor_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """Exercise ``UnifiedHarnessBackendHostAdapter._web_search_executor`` end-to-end:
    OIDC credentials, extra_headers forwarding without leaking Authorization, live
    config reload between calls, and missing credentials returning ToolFailed.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")

    class _FakeOidcProvider:
        def has_credential(self) -> bool:
            return True

        def cached_principal(self) -> str:
            return "oidc:v1:user-e2e"

        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            return PlatformCredentialSnapshot(
                kind="oidc_id_token",
                headers={"Authorization": "Bearer oidc-live-token"},
                cache_namespace="oidc:e2e",
                revision="rev-1",
                principal="oidc:v1:user-e2e",
            )

        async def reject(
            self,
            target: PlatformCredentialTarget,
            *,
            observed: PlatformCredentialIdentity,
            reason: Any,
        ) -> PlatformCredentialResult:
            del target, observed, reason
            return PlatformCredentialRequired(reason="rejected")

    class _EmptyProvider:
        def has_credential(self) -> bool:
            return False

        def cached_principal(self) -> str | None:
            return None

        async def resolve(
            self, target: PlatformCredentialTarget
        ) -> PlatformCredentialResult:
            del target
            return PlatformCredentialRequired(reason="missing")

        async def reject(
            self,
            target: PlatformCredentialTarget,
            *,
            observed: PlatformCredentialIdentity,
            reason: Any,
        ) -> PlatformCredentialResult:
            del target, observed, reason
            return PlatformCredentialRequired(reason="missing")

    oidc_provider = _FakeOidcProvider()
    captured_requests: list[dict[str, Any]] = []

    import json as json_mod

    import httpx2

    from vibe.app_server.web_tools import _web_search as web_search_mod
    from vibe.core.platform_auth import MistralPlatformHTTPClient

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json_mod.loads(request.content.decode("utf-8"))
        captured_requests.append({
            "url": str(request.url),
            "headers": dict(request.headers),
            "body": body,
        })
        return httpx2.Response(
            200,
            json={
                "object": "conversation.response",
                "conversation_id": "conv_e2e",
                "outputs": [
                    {
                        "object": "entry",
                        "type": "tool.execution",
                        "name": "web_search",
                        "arguments": "{}",
                    },
                    {
                        "object": "entry",
                        "type": "message.output",
                        "role": "assistant",
                        "content": [
                            {"type": "text", "text": "Live adapter answer."},
                            {
                                "type": "tool_reference",
                                "tool": "web_search",
                                "title": "Mistral",
                                "url": "https://mistral.ai",
                            },
                        ],
                    },
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            },
        )

    transport = httpx2.MockTransport(handler)
    original_run_web_search = web_search_mod.run_web_search

    async def run_with_mock_transport(
        args: WebSearchArgs, **kwargs: Any
    ) -> WebSearchResult:
        return await original_run_web_search(
            args,
            client_factory=lambda **kw: MistralPlatformHTTPClient(
                transport=transport, **kw
            ),
            **kwargs,
        )

    monkeypatch.setattr(adapter_module, "run_web_search", run_with_mock_transport)
    monkeypatch.setenv("WEB_SEARCH_PROJECT_ID", "server-process")
    client_env = SessionEnvironment.from_client({
        **os.environ,
        "WEB_SEARCH_PROJECT_ID": "project-7",
    })

    process = runtime_module.HarnessProcess(
        services=process_services,
        user_config={
            "providers": [
                {
                    "name": "mistral",
                    "api_base": "https://api.mistral.ai/v1",
                    "api_key_env_var": "MISTRAL_API_KEY",
                    "backend": "mistral",
                    "extra_headers": {
                        "X-Proxy-Trace": "trace-1",
                        "Authorization": "Bearer leaked-header",
                    },
                    "env_http_headers": {"X-Project-Id": "WEB_SEARCH_PROJECT_ID"},
                }
            ],
            "tools": {"web_search": {"model": "mistral-medium-latest", "timeout": 42}},
        },
    )
    process.credentials.bind(lambda _env: oidc_provider)
    try:
        with using_session_environment(client_env):
            context = await process.build_unified_session_context(
                SessionOptions(cwd=str(tmp_path), trust_workspace=True),
                require_api_key=False,
            )
        host = adapt_harness_host(
            None,
            AsyncMock(),
            AsyncMock(),
            session_leases=process_services.session_leases,
            listed_rows=process_services.listed_rows,
            session_hosts=process_services.session_hosts,
        )
        app_tools = host._app_server_tools(context)  # type: ignore[attr-defined]
        runner = app_tools.runners[VIBE_TOOL_GROUP]("sess-root")

        outcome1 = await runner(
            ToolCall(
                tool_call_id="tc-1",
                group=VIBE_TOOL_GROUP,
                tool=WEB_SEARCH_TOOL_NAME,
                arguments={"query": "first query"},
                invocation_id="inv-1",
                turn_id="turn-1",
            )
        )
        assert isinstance(outcome1, ToolSucceeded)
        assert len(captured_requests) == 1
        req1 = captured_requests[0]
        assert req1["url"] == "https://api.mistral.ai/v1/conversations"
        # OIDC token is sent; extra_headers Authorization is stripped and never leaked.
        assert req1["headers"]["authorization"] == "Bearer oidc-live-token"
        assert req1["headers"]["x-proxy-trace"] == "trace-1"
        assert req1["headers"]["x-project-id"] == "project-7"
        assert req1["body"]["model"] == "mistral-medium-latest"
        assert req1["body"]["metadata"]["session_id"] == "sess-root"
        assert req1["body"]["metadata"]["call_type"] == "secondary_call"

        # Live config update on the shared orchestrator takes effect on the next
        # call without rebuilding the executor.
        updated = context.config_orchestrator.config.model_copy(
            update={
                "tools": {
                    **context.config_orchestrator.config.tools,
                    "web_search": {"model": "mistral-large-latest", "timeout": 77},
                }
            }
        )
        context.config_orchestrator._config = updated

        outcome2 = await runner(
            ToolCall(
                tool_call_id="tc-2",
                group=VIBE_TOOL_GROUP,
                tool=WEB_SEARCH_TOOL_NAME,
                arguments={"query": "second query"},
                invocation_id="inv-2",
                turn_id="turn-2",
            )
        )
        assert isinstance(outcome2, ToolSucceeded)
        assert len(captured_requests) == 2
        assert captured_requests[1]["body"]["model"] == "mistral-large-latest"

        # Missing credentials produce a clean ToolFailed outcome.
        no_cred_context = replace(
            context, platform_credentials=lambda _env: _EmptyProvider()
        )
        no_cred_tools = host._app_server_tools(no_cred_context)  # type: ignore[attr-defined]
        no_cred_runner = no_cred_tools.runners[VIBE_TOOL_GROUP]("sess-root")
        failed = await no_cred_runner(
            ToolCall(
                tool_call_id="tc-3",
                group=VIBE_TOOL_GROUP,
                tool=WEB_SEARCH_TOOL_NAME,
                arguments={"query": "no auth"},
                invocation_id="inv-3",
                turn_id="turn-3",
            )
        )
        assert isinstance(failed, ToolFailed)
        assert "authentication" in failed.message.lower()
    finally:
        await process.close()


@pytest.mark.parametrize(
    ("enabled_tools", "disabled_tools", "expected"),
    [
        ([], ["connector_web_search_web_search"], False),
        ([], ["connector_web_search_*"], False),
        ([], [r"re:^connector_web_search\..*"], False),
        ([], ["connector_web_search_open_url"], True),
        (["bash"], [], False),
        (["connector_web_search_web_search"], [], True),
        (
            ["connector_web_search_web_search"],
            ["connector_web_search_web_search"],
            False,
        ),
    ],
)
def test_vibe_tool_groups_honors_legacy_connector_web_search_filters(
    enabled_tools: list[str], disabled_tools: list[str], expected: bool
) -> None:
    groups = vibe_tool_groups(
        available_tools=(),
        web_search=True,
        enabled_tools=enabled_tools,
        disabled_tools=disabled_tools,
    )
    tool_names = [t.name for g in groups for t in g.tools]
    assert (WEB_SEARCH_TOOL_NAME in tool_names) is expected


@pytest.mark.asyncio
async def test_legacy_connector_config_and_tool_permissions_carry_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    from vibe.app_server._runtime import _web_search_available
    from vibe.core.config.models import ConnectorConfig
    from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cred_factory = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
        "test-key"
    )

    def _make_resolver(config: Any) -> UnifiedPermissionResolver:
        store = PermissionStore()
        orchestrator = FakeConfigOrchestrator(config)
        manager = ToolManager(
            lambda: config, permission_getter=store.get_tool_permission
        )
        provided = ProvidedToolNames()
        provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
        return UnifiedPermissionResolver(manager, store, orchestrator, provided)

    # [[connectors]] name = "web_search" disabled = true
    disabled_conn_cfg = build_test_vibe_config(
        connectors=[ConnectorConfig(name="web_search", disabled=True)]
    )
    resolver = _make_resolver(disabled_conn_cfg)
    assert (
        _web_search_available(disabled_conn_cfg, cred_factory, nullcontext()) is False
    )
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "deny"

    # Explicit [tools.web_search].permission overrides [[connectors]] disabled = true
    # (e.g. toggling off the connector in /mcp to disable open_url).
    explicit_override_cfg = build_test_vibe_config(
        connectors=[ConnectorConfig(name="web_search", disabled=True)],
        tools={"web_search": {"permission": "always"}},
    )
    resolver = _make_resolver(explicit_override_cfg)
    assert (
        _web_search_available(explicit_override_cfg, cred_factory, nullcontext())
        is True
    )
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "allow"

    # [[connectors]] name = "web_search" disabled_tools = ["web_search"]
    disabled_tool_cfg = build_test_vibe_config(
        connectors=[ConnectorConfig(name="web_search", disabled_tools=["web_search"])]
    )
    resolver = _make_resolver(disabled_tool_cfg)
    assert (
        _web_search_available(disabled_tool_cfg, cred_factory, nullcontext()) is False
    )
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "deny"

    # [[connectors]] name = "web_search" disabled_tools = ["open_url"] does NOT disable search.
    open_url_only_cfg = build_test_vibe_config(
        enable_connectors=True,
        connectors=[ConnectorConfig(name="web_search", disabled_tools=["open_url"])],
    )
    resolver = _make_resolver(open_url_only_cfg)
    assert _web_search_available(open_url_only_cfg, cred_factory, nullcontext()) is True
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "allow"

    # [tools.connector_web_search_web_search] permission = "ask" carries over and is grantable.
    legacy_ask_cfg = build_test_vibe_config(
        enable_connectors=True,
        tools={"connector_web_search_web_search": {"permission": "ask"}},
    )
    resolver = _make_resolver(legacy_ask_cfg)
    assert _web_search_available(legacy_ask_cfg, cred_factory, nullcontext()) is True
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "ask"
    await resolver.grant(
        f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", (), permanent=False
    )
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "allow"

    # [tools.connector_web_search_web_search] permission = "never" wins even if
    # [tools.web_search] sets permission = "always".
    legacy_never_cfg = build_test_vibe_config(
        enable_connectors=True,
        tools={
            "connector_web_search_web_search": {"permission": "never"},
            "web_search": {"permission": "always"},
        },
    )
    resolver = _make_resolver(legacy_never_cfg)
    assert _web_search_available(legacy_never_cfg, cred_factory, nullcontext()) is False
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "deny"

    # Invalid non-permission fields in [tools.web_search] must not break availability or
    # permission resolution (resolved_web_search_config handles fallback at execution time).
    invalid_field_cfg = build_test_vibe_config(
        enable_connectors=True, tools={"web_search": {"model": "   ", "timeout": -1}}
    )
    resolver = _make_resolver(invalid_field_cfg)
    assert _web_search_available(invalid_field_cfg, cred_factory, nullcontext()) is True
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "allow"


@pytest.mark.asyncio
async def test_web_search_permission_reads_refreshed_permission_config() -> None:
    from vibe.app_server._unified_permissions import PermissionConfig

    initial_cfg = build_test_vibe_config(
        enable_connectors=True,
        tools={"connector_web_search_web_search": {"permission": "ask"}},
    )
    refreshed_cfg = build_test_vibe_config(
        enable_connectors=True,
        tools={
            "connector_web_search_web_search": {"permission": "ask"},
            "web_search": {"permission": "always"},
        },
    )
    orchestrator = FakeConfigOrchestrator(initial_cfg)

    class _FakePermissionConfig(PermissionConfig):
        def __init__(self) -> None:
            super().__init__(orchestrator)
            self._live = initial_cfg

        @property
        def config(self) -> Any:
            return self._live

        async def refresh(self) -> None:
            return None

    perm_config = _FakePermissionConfig()
    store = PermissionStore()
    manager = ToolManager(
        lambda: perm_config.config, permission_getter=store.get_tool_permission
    )
    provided = ProvidedToolNames()
    provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    resolver = UnifiedPermissionResolver(
        manager, store, orchestrator, provided, permission_config=perm_config
    )

    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "ask"

    # Simulate another session persisting [tools.web_search] permission = "always" on disk.
    perm_config._live = refreshed_cfg
    assert (
        await resolver.resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "allow"


@pytest.mark.asyncio
async def test_enable_connectors_false_and_capabilities_connectors_gate_web_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    from vibe.app_server._runtime import _web_search_available
    from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cred_factory = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
        "test-key"
    )

    def _make_resolver(config: Any) -> UnifiedPermissionResolver:
        store = PermissionStore()
        orchestrator = FakeConfigOrchestrator(config)
        manager = ToolManager(
            lambda: config, permission_getter=store.get_tool_permission
        )
        provided = ProvidedToolNames()
        provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
        return UnifiedPermissionResolver(manager, store, orchestrator, provided)

    # enable_connectors = false opts out of native web_search by default.
    off_cfg = build_test_vibe_config(enable_connectors=False)
    assert _web_search_available(off_cfg, cred_factory, nullcontext()) is False
    assert (
        await _make_resolver(off_cfg).resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "deny"

    # Explicit [tools.web_search] permission opts back in despite enable_connectors = false.
    opt_in_cfg = build_test_vibe_config(
        enable_connectors=False, tools={"web_search": {"permission": "always"}}
    )
    assert _web_search_available(opt_in_cfg, cred_factory, nullcontext()) is True
    assert (
        await _make_resolver(opt_in_cfg).resolve(
            f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}", {"query": "q"}
        )
    ).decision == "allow"

    # capabilities.connectors = False also gates native web_search unless explicitly opted in.
    default_cfg = build_test_vibe_config(enable_connectors=True)
    assert (
        _web_search_available(
            default_cfg, cred_factory, nullcontext(), connectors_capable=False
        )
        is False
    )
    assert (
        _web_search_available(
            opt_in_cfg, cred_factory, nullcontext(), connectors_capable=False
        )
        is True
    )

    # A remembered session grant must not bypass a mid-session enable_connectors = false
    # or [[connectors]] opt-out (without explicit [tools.web_search].permission).
    from vibe.app_server._provided_tools import effective_web_search_permission
    from vibe.core.config.models import ConnectorConfig
    from vibe.core.tools.models import ToolPermission

    assert (
        effective_web_search_permission(
            off_cfg, session_permission=ToolPermission.ALWAYS
        )
        is ToolPermission.NEVER
    )
    conn_off_cfg = build_test_vibe_config(
        enable_connectors=True,
        connectors=[ConnectorConfig(name="web_search", disabled=True)],
    )
    assert (
        effective_web_search_permission(
            conn_off_cfg, session_permission=ToolPermission.ALWAYS
        )
        is ToolPermission.NEVER
    )
    # Explicit [tools.web_search] permission = "ask" with enable_connectors = false
    # remains grantable for the session.
    explicit_ask_off_cfg = build_test_vibe_config(
        enable_connectors=False, tools={"web_search": {"permission": "ask"}}
    )
    assert (
        effective_web_search_permission(
            explicit_ask_off_cfg, session_permission=ToolPermission.ALWAYS
        )
        is ToolPermission.ALWAYS
    )


def test_web_search_available_gates_non_mistral_host_unless_explicitly_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import nullcontext

    from vibe.app_server._runtime import _web_search_available
    from vibe.core.config.models import Backend, ProviderConfig
    from vibe.core.platform_auth import ApiKeyPlatformCredentialProvider

    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")
    cred_factory = lambda _env: ApiKeyPlatformCredentialProvider.from_api_key(
        "test-key"
    )

    # Public Mistral host: enabled by default.
    mistral_cfg = build_test_vibe_config(enable_connectors=True)
    assert _web_search_available(mistral_cfg, cred_factory, nullcontext()) is True

    # Self-hosted / custom api_base without explicit [tools.web_search]: disabled.
    custom_provider = ProviderConfig(
        name="mistral",
        api_base="https://mistral.internal.corp/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
    )
    custom_default_cfg = build_test_vibe_config(
        enable_connectors=True, providers=[custom_provider]
    )
    assert (
        _web_search_available(custom_default_cfg, cred_factory, nullcontext()) is False
    )

    # Self-hosted / custom api_base WITH explicit permission or model: enabled.
    custom_perm_cfg = build_test_vibe_config(
        enable_connectors=True,
        providers=[custom_provider],
        tools={"web_search": {"permission": "always"}},
    )
    assert _web_search_available(custom_perm_cfg, cred_factory, nullcontext()) is True

    custom_model_cfg = build_test_vibe_config(
        enable_connectors=True,
        providers=[custom_provider],
        tools={"web_search": {"model": "mistral-medium-onprem"}},
    )
    assert _web_search_available(custom_model_cfg, cred_factory, nullcontext()) is True


def test_web_search_tool_description_includes_secret_and_untrusted_content_guidance() -> (
    None
):
    from vibe.app_server.web_tools import web_search_tool_description

    desc = web_search_tool_description()
    assert "secrets" in desc.lower()
    assert "<untrusted_web_content>" in desc


@pytest.mark.asyncio
async def test_session_api_smart_approve_exclusion_is_narrowed_to_web_search_only() -> (
    None
):
    """Non-web_search vibe.* tools still consult Smart Approve when only
    ``VIBE_SMART_APPROVE_EXCLUDED_MODES`` is passed to ``ApprovalGate``.
    """

    class _FakeTransport:
        def __init__(self) -> None:
            self.answers: list[tuple[str, str, dict[str, Any]]] = []

        async def answer(
            self, session_id: str, callback_id: str, output: dict[str, Any]
        ) -> None:
            self.answers.append((session_id, callback_id, dict(output)))

        async def interrupt(self, session_id: str, turn_id: str, reason: str) -> None:
            del session_id, turn_id, reason

        async def open_approvals(self, root_session_id: str) -> list[Any]:
            del root_session_id
            return []

        async def subagent_profile(self, root_session_id: str, session_id: str) -> Any:
            del root_session_id, session_id
            return None

    class _FakePrompts:
        def __init__(self) -> None:
            self.asked: list[str] = []

        async def ask(
            self, approval: OpenApproval, tool: Any, rules: Any, reason: Any
        ) -> UserAnswer:
            del tool, rules, reason
            self.asked.append(approval.tool_id)
            return UserAnswer("approve", None)

    class _RecordingPolicy:
        def __init__(self) -> None:
            self.called_for: list[str] = []

        async def decide(
            self, call: Any, rules: Any, facts: ConversationFacts
        ) -> PolicyAnswer:
            del rules, facts
            self.called_for.append(call.tool_id)
            return PolicyAnswer(Allow("policy approved"), None)

        async def settled(self, *_args: Any, **_kwargs: Any) -> None:
            return None

        def close_session(self, session_id: str) -> None:
            del session_id

    assert VIBE_SMART_APPROVE_EXCLUDED_MODES == {
        "web_fetch": "ask",
        WEB_SEARCH_TOOL_NAME: "ask",
    }

    config = build_test_vibe_config(tools={"web_search": {"permission": "ask"}})
    orchestrator = FakeConfigOrchestrator(config)
    provided = ProvidedToolNames()
    provided.register(VIBE_TOOL_GROUP, VIBE_PROVIDED_TOOL_NAMES)
    resolver = UnifiedPermissionResolver(
        ToolManager(lambda: config), PermissionStore(), orchestrator, provided
    )
    transport = _FakeTransport()
    prompts = _FakePrompts()
    policy = _RecordingPolicy()

    async def record(_line: Any) -> None:
        return None

    gate = ApprovalGate(
        root_session_id="root-1",
        transport=transport,  # type: ignore[arg-type]
        rules=ResolverApprovalRules(
            lambda: resolver,
            profile_resolver=lambda _: None,
            builtin_modes=lambda: {},
            provided_modes=lambda: {VIBE_TOOL_GROUP: VIBE_SMART_APPROVE_EXCLUDED_MODES},
            provided_default=lambda: "classify",
            roots=lambda: ((), ()),
        ),
        prompts=prompts,
        mode=SessionMode(
            bypass=lambda: False, smart_approve=lambda: True, can_ask_user=lambda: True
        ),
        record=record,
        facts=lambda _: ConversationFacts(None, ()),
        policy=policy,
    )

    gate.opened(
        OpenApproval(
            callback_id="cb-move",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-move",
            tool_id=f"{VIBE_TOOL_GROUP}.move_to_project",
            arguments={"project_id": "proj-1"},
            builtin=False,
        )
    )
    gate.opened(
        OpenApproval(
            callback_id="cb-ws",
            session_id="root-1",
            turn_id="turn-1",
            tool_call_id="tc-ws",
            tool_id=f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}",
            arguments={"query": "mistral"},
            builtin=False,
        )
    )
    await gate.wait_idle()
    await gate.close()

    assert policy.called_for == [f"{VIBE_TOOL_GROUP}.move_to_project"]
    assert prompts.asked == [f"{VIBE_TOOL_GROUP}.{WEB_SEARCH_TOOL_NAME}"]


@pytest.mark.asyncio
async def test_adapter_web_search_executor_caches_non_retryable_access_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process_services: ProcessServices
) -> None:
    """After a non-retryable 403/404 access error, repeated calls in the same
    session fail fast without hitting /v1/conversations again, and changing the
    configured model resets the cached failure.
    """
    pytest.importorskip("mistralai_vibe_local_harness.vibe")
    import json

    import httpx2

    from vibe.app_server import (
        _runtime as runtime_module,
        _unified_harness_backend_adapter as adapter_module,
    )
    from vibe.app_server.web_tools import _web_search as web_search_mod
    from vibe.core.platform_auth import MistralPlatformHTTPClient

    http_calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal http_calls
        http_calls += 1
        body = json.loads(request.content.decode("utf-8"))
        if body["model"] == "mistral-medium-latest":
            return httpx2.Response(
                403, json={"message": "Model not enabled on your plan"}
            )
        return httpx2.Response(
            200,
            json={
                "outputs": [
                    {"type": "tool.execution", "name": "web_search"},
                    {
                        "type": "message.output",
                        "content": [{"type": "text", "text": "Allowed answer."}],
                    },
                ]
            },
        )

    transport = httpx2.MockTransport(handler)
    original_run_web_search = web_search_mod.run_web_search

    async def run_with_mock_transport(*args: Any, **kwargs: Any) -> WebSearchResult:
        return await original_run_web_search(
            *args,
            **kwargs,
            client_factory=lambda **kw: MistralPlatformHTTPClient(
                **kw, transport=transport
            ),
        )

    monkeypatch.setattr(adapter_module, "run_web_search", run_with_mock_transport)
    monkeypatch.setenv("MISTRAL_API_KEY", "test-key")

    process = runtime_module.HarnessProcess(services=process_services, user_config={})
    try:
        context = await process.build_unified_session_context(
            SessionOptions(cwd=str(tmp_path), trust_workspace=True),
            require_api_key=False,
        )
        host = adapt_harness_host(
            None,
            AsyncMock(),
            AsyncMock(),
            session_leases=process_services.session_leases,
            listed_rows=process_services.listed_rows,
            session_hosts=process_services.session_hosts,
        )
        tools = host._app_server_tools(context)  # type: ignore[attr-defined]
        runner = tools.runners[VIBE_TOOL_GROUP]("sess-cache")

        first = await runner(
            ToolCall(
                tool_call_id="tc-1",
                group=VIBE_TOOL_GROUP,
                tool=WEB_SEARCH_TOOL_NAME,
                arguments={"query": "first"},
                invocation_id="inv-1",
                turn_id="turn-1",
            )
        )
        assert isinstance(first, ToolFailed)
        assert "HTTP 403" in first.message
        assert "Model not enabled on your plan" in first.message
        assert http_calls == 1

        # Second call fails fast from cache without hitting HTTP again.
        second = await runner(
            ToolCall(
                tool_call_id="tc-2",
                group=VIBE_TOOL_GROUP,
                tool=WEB_SEARCH_TOOL_NAME,
                arguments={"query": "second"},
                invocation_id="inv-2",
                turn_id="turn-2",
            )
        )
        assert isinstance(second, ToolFailed)
        assert second.message == first.message
        assert http_calls == 1

        # Changing the configured model resets the cached failure and retries.
        updated = context.config_orchestrator.config.model_copy(
            update={
                "tools": {
                    **context.config_orchestrator.config.tools,
                    "web_search": {"model": "mistral-large-latest"},
                }
            }
        )
        context.config_orchestrator._config = updated

        third = await runner(
            ToolCall(
                tool_call_id="tc-3",
                group=VIBE_TOOL_GROUP,
                tool=WEB_SEARCH_TOOL_NAME,
                arguments={"query": "third"},
                invocation_id="inv-3",
                turn_id="turn-3",
            )
        )
        assert isinstance(third, ToolSucceeded)
        assert http_calls == 2

        # When cached_principal() is None (e.g. Desktop provider before resolve
        # or after invalidate()), failures must never be cached.
        class _UnknownPrincipalProvider:
            def has_credential(self) -> bool:
                return True

            def cached_principal(self) -> str | None:
                return None

            async def resolve(
                self, target: PlatformCredentialTarget
            ) -> PlatformCredentialResult:
                del target
                return PlatformCredentialSnapshot(
                    kind="oidc_id_token",
                    headers={"Authorization": "Bearer fresh-token"},
                    cache_namespace="oidc:desktop",
                    revision="rev-1",
                    principal="oidc:v1:user-a",
                )

            async def reject(
                self,
                target: PlatformCredentialTarget,
                *,
                observed: PlatformCredentialIdentity,
                reason: Any,
            ) -> PlatformCredentialResult:
                del target, observed, reason
                return PlatformCredentialRequired(reason="rejected")

        unknown_ctx = replace(
            context, platform_credentials=lambda _env: _UnknownPrincipalProvider()
        )
        unknown_ctx.config_orchestrator._config = build_test_vibe_config(
            enable_connectors=True
        )
        unknown_runner = host._app_server_tools(unknown_ctx).runners[  # type: ignore[attr-defined]
            VIBE_TOOL_GROUP
        ]("sess-unknown")
        for idx in (4, 5):
            outcome = await unknown_runner(
                ToolCall(
                    tool_call_id=f"tc-{idx}",
                    group=VIBE_TOOL_GROUP,
                    tool=WEB_SEARCH_TOOL_NAME,
                    arguments={"query": f"q-{idx}"},
                    invocation_id=f"inv-{idx}",
                    turn_id=f"turn-{idx}",
                )
            )
            assert isinstance(outcome, ToolFailed)
        # Both calls hit HTTP because cached_principal() was None.
        assert http_calls == 4
    finally:
        await process.close()
