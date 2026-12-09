"""The credential a target subagent's binding gets, by the provider it runs on."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from vibe.core.config.models import ProviderConfig
from vibe.core.types import Backend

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


def _credentials(
    completion: dict[str, Any],
    root: dict[str, Any],
    compaction: dict[str, Any],
    providers: list[ProviderConfig] = _PROVIDERS,
) -> object:
    asked: list[str] = []

    def for_provider(name: str) -> object:
        asked.append(name)
        return SimpleNamespace(provider=name)

    context = SimpleNamespace(
        config_orchestrator=SimpleNamespace(
            config=SimpleNamespace(providers=providers)
        ),
        provider_credentials=for_provider,
    )
    roots = SimpleNamespace(provider="root")
    found = _store.TargetSessionStore._subagent_credentials(
        {**completion, "model": "child-model"},
        {**compaction, "model": "compaction-model"},
        {**root, "model": "root-model"},
        cast(Any, context),
        cast(Any, roots),
    )
    if found is roots:
        return "root"
    if found is None:
        return None
    return cast(Any, found)._owner.provider


_OTHER_MISTRAL = {
    "type": "mistral",
    "base_url": "https://mistral.example.test",
    "api_key_env_var": "MISTRAL_API_KEY",
}


@pytest.mark.parametrize(
    ("child", "root", "expected"),
    [
        pytest.param(_MISTRAL, _GATEWAY, "mistral", id="its own Mistral provider"),
        pytest.param(_GATEWAY, _MISTRAL, "root", id="a provider reading its env key"),
        pytest.param(_MISTRAL, _MISTRAL, "root", id="its root's provider"),
        pytest.param(
            _MISTRAL, _OTHER_MISTRAL, None, id="compactions on another Mistral endpoint"
        ),
    ],
)
def test_a_subagent_on_a_mistral_provider_other_than_its_roots_gets_that_credential(
    child: dict[str, Any], root: dict[str, Any], expected: str | None
) -> None:
    """A subagent compacts on its root's model, so a key never goes to the
    other one of two Mistral endpoints.
    """
    assert _credentials(child, root, compaction=root) == expected


def test_a_subagent_gets_the_credential_of_the_mistral_provider_it_calls() -> None:
    """A Mistral provider with no endpoint or key of its own, listed first, is
    not the one a subagent on another Mistral endpoint calls.
    """
    bare = ProviderConfig(name="bare", api_base="", backend=Backend.MISTRAL)

    assert (
        _credentials(
            _MISTRAL, _GATEWAY, compaction=_GATEWAY, providers=[bare, *_PROVIDERS]
        )
        == "mistral"
    )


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
        _store._Root(compaction_endpoint=_GATEWAY, skills=None),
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


@pytest.mark.parametrize(
    ("root_endpoint", "offered"),
    [
        pytest.param(_MISTRAL, True, id="the endpoint it calls"),
        pytest.param(_OTHER_MISTRAL, False, id="another Mistral endpoint"),
        pytest.param(_GATEWAY, True, id="a provider reading its env key"),
    ],
)
def test_an_agent_type_is_measured_against_the_endpoint_its_root_compacts_on(
    root_endpoint: dict[str, Any], offered: bool
) -> None:
    """Whatever the providers are named now: a reload can change a provider's
    endpoint under the same name, and a move can drop the root's provider,
    while the root keeps compacting where it started.
    """
    # Do
    try:
        _store._refuse_compaction_credential_conflict(
            "reviewer", _PROVIDERS[1], root_endpoint
        )
    except ValueError:
        refused = True
    else:
        refused = False

    # Assert
    assert refused is not offered
