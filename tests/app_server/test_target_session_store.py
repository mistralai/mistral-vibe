"""The credential a target subagent's binding gets, by the provider it runs on."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from vibe.app_server import _target_tail_reads as _tail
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
    compaction: dict[str, Any] | None = None,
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
        {} if compaction is None else {**compaction, "model": "compaction-model"},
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
            _MISTRAL, _OTHER_MISTRAL, "mistral", id="another Mistral endpoint"
        ),
    ],
)
def test_a_subagent_on_a_mistral_provider_other_than_its_roots_gets_that_credential(
    child: dict[str, Any], root: dict[str, Any], expected: str
) -> None:
    """A subagent compacts on its own provider, so the one credential it calls
    its models with is the one of the Mistral provider it runs on.
    """
    assert _credentials(child, root) == expected


def test_a_subagent_compacting_where_its_root_ran_before_a_move_keeps_that_key() -> (
    None
):
    """A subagent on another API style, spawned before its root moved to
    another Mistral endpoint, compacts on the one it was given: it gets that
    provider's credential, not its root's new one.
    """
    assert _credentials(_GATEWAY, _OTHER_MISTRAL, compaction=_MISTRAL) == "mistral"


def test_a_subagent_gets_the_credential_of_the_mistral_provider_it_calls() -> None:
    """A Mistral provider with no endpoint or key of its own, listed first, is
    not the one a subagent on another Mistral endpoint calls.
    """
    bare = ProviderConfig(name="bare", api_base="", backend=Backend.MISTRAL)

    assert _credentials(_MISTRAL, _GATEWAY, providers=[bare, *_PROVIDERS]) == "mistral"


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

    from vibe.app_server import _target_bash_runner
    from vibe.utils import platform as platform_utils

    monkeypatch.setattr(platform_utils, "is_windows", lambda: windows)
    monkeypatch.setattr(platform_utils, "get_windows_bash_path", lambda: bash_path)

    captured: list[tuple[str, dict[str, Any]]] = []

    def fake_execute(operation: str, payload: dict[str, Any]) -> dict[str, Any]:
        captured.append((operation, dict(payload)))
        return {
            "outcome": "succeeded",
            "output": {"stdout": "", "stderr": "", "returncode": 0},
        }

    async def fake_run_target_bash(payload: dict[str, Any]) -> dict[str, Any]:
        return fake_execute("bash", payload)

    monkeypatch.setattr(_target_bash_runner, "run_target_bash", fake_run_target_bash)
    monkeypatch.setattr(_store.sandbox_helpers, "execute", fake_execute)

    # Do
    mode = platform_utils.host_command_environment_mode()
    environment = _store._command_environment(mode)
    tools = _store._HostTools(tmp_path, windows_shell=None if mode == "unix" else mode)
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

    bash_op, bash_payload = captured[0]
    read_op, read_payload = captured[1]
    assert bash_op == "bash"
    assert read_op == "read_file"
    if expected_mode == "unix":
        assert "command_environment" not in bash_payload
    else:
        assert bash_payload["command_environment"] == expected_mode
    assert "command_environment" not in read_payload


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


def test_a_root_is_measured_against_the_endpoint_its_move_wrote() -> None:
    """A provider setting edited after the move does not change the endpoint
    the root calls, so it does not change which key its subagents get; a root
    never moved keeps the completion its workspace was bound with.
    """
    saved = {**_MISTRAL, "model": "root-model"}

    assert _store._running_endpoint(_OTHER_MISTRAL, saved) == _OTHER_MISTRAL
    assert _store._running_endpoint(None, saved) == saved


def test_a_generic_provider_with_env_headers_is_refused_even_when_they_are_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.app_server._session_backend_port import SessionBackendError

    monkeypatch.delenv("MISTRAL_PROJECT_ID", raising=False)
    provider = ProviderConfig(
        name="gateway",
        api_base="https://gateway.example.com/v1",
        api_key_env_var="MISTRAL_API_KEY",
        env_http_headers={"x-project-id": "MISTRAL_PROJECT_ID"},
    )
    with pytest.raises(SessionBackendError, match="Extra headers"):
        _store._endpoint(provider)


@pytest.mark.asyncio
async def test_mistral_target_credentials_carry_env_headers_of_the_owners_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mistralai.vibe.harness.runtime.completion import (
        credentials as target_credentials,
    )

    from mistralai_vibe_local_harness.vibe import ProviderCredentialSnapshot
    from vibe.utils.session_environment import SessionEnvironment

    monkeypatch.setenv("MISTRAL_PROJECT_ID", "ambient-process")
    provider = ProviderConfig(
        name="mistral-gateway",
        api_base="https://gateway.example.com/v1",
        api_key_env_var="MISTRAL_API_KEY",
        backend=Backend.MISTRAL,
        extra_headers={"X-Static": "keep", "X-Project-Id": "fallback"},
        env_http_headers={"x-project-id": "MISTRAL_PROJECT_ID"},
    )
    assert _store._endpoint(provider)["type"] == "mistral"

    class _FakeOwner:
        session_environment = SessionEnvironment.from_client({
            "MISTRAL_PROJECT_ID": "client-project"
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
    snapshot = await _store._target_credentials(context, "mistral-gateway").resolve()
    assert isinstance(snapshot, target_credentials.ProviderCredentialSnapshot)
    assert snapshot.headers == {
        "X-Cred": "1",
        "X-Static": "keep",
        "x-project-id": "client-project",
    }
