from __future__ import annotations

import asyncio
from pathlib import Path
import time
import tomllib
from typing import Any

from pydantic import ValidationError
import pytest
import tomli_w

from tests.conftest import build_test_vibe_config
from tests.stubs.fake_config_orchestrator import FakeConfigOrchestrator
from vibe.app_server.models import GrantScope, GrantScopeKind
from vibe.app_server.protocol import (
    RememberedApproval,
    RememberedApprovalLifetime,
    RememberedApprovalsRevokeParams,
    RevokeFailureReason,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.layers.default import DefaultConfigLayer
from vibe.core.config.layers.user import SuppliedUserConfigLayer, UserConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator, FieldMutation
from vibe.core.tools.manager import ToolManager
from vibe.core.tools.models import ToolPermission
from vibe.core.tools.permissions import ApprovedCall, PermissionStore
from vibe.permissions import PermissionScope, RequiredPermission

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from vibe.app_server._remembered_approvals import RememberedApprovals
from vibe.app_server._unified_permissions import (
    GrantRecord,
    PermissionConfig,
    SavedGrant,
    UnifiedPermissionResolver,
)

_NPM = [GrantScope(kind=GrantScopeKind.COMMAND_PREFIX, subject="npm test")]


class _Session:
    """One session's resolver and remembered approvals, as the adapter wires them."""

    def __init__(
        self,
        tmp_path: Path,
        orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
        **tools: dict[str, Any],
    ) -> None:
        self.orchestrator = orchestrator or FakeConfigOrchestrator(
            build_test_vibe_config(tools=tools)
        )
        self.store = PermissionStore()
        manager = ToolManager(
            lambda: self.orchestrator.config,
            defer_mcp=True,
            cwd=tmp_path,
            harness_files=HarnessFilesManager().for_session(tmp_path),
            permission_getter=self.store.get_tool_permission,
        )
        self.resolver = UnifiedPermissionResolver(
            manager, self.store, self.orchestrator
        )
        self.calls: list[ApprovedCall] = []
        self.clock = 1_000
        self.remembered = RememberedApprovals(
            store=lambda: self.store,
            config=lambda: self.orchestrator,
            now=lambda: self.clock,
            tool_defaults=self.resolver.default_tool_config,
        )

    @property
    def forgotten(self) -> list[tuple[str, str]]:
        """The answered calls the store no longer approves, by session and
        callback.
        """
        return [
            (call.session_id, call.args_hash)
            for call in self.calls
            if call.session_id
            not in self.store.sessions_remembering(call.tool_name, call.args_hash)
        ]

    async def remember(
        self,
        record: GrantRecord,
        *,
        tool_name: str,
        scopes: list[GrantScope],
        callback: tuple[str, str] | None,
        remembers_call: bool,
    ) -> RememberedApproval | None:
        """Record an answer as the adapter does: one that smart approve asked
        about also approves its call, named here by its callback.
        """
        if remembers_call:
            session_id, name = callback or ("s1", f"call-{len(self.calls)}")
            call = ApprovedCall(session_id, tool_name, name)
            self.store.remember_call(call)
            self.calls.append(call)
            record = record.merged(GrantRecord(calls=(call,)))
        return await self.remembered.remember(
            record, tool_name=tool_name, scopes=scopes
        )

    async def approve(
        self,
        command: str,
        *,
        permanent: bool,
        callback_id: str = "approval-call-1-00000000",
        scopes: list[GrantScope] = _NPM,
    ) -> RememberedApproval | None:
        outcome = await self.resolver.resolve("file_system.bash", {"command": command})
        granted = tuple(
            RequiredPermission.model_validate(p, by_alias=True, by_name=False)
            for p in outcome.required_permissions
        )
        record = await self.resolver.grant(
            "file_system.bash", granted, permanent=permanent
        )
        reply = await self.remember(
            record,
            tool_name="file_system.bash",
            scopes=scopes,
            callback=("s1", callback_id),
            remembers_call=True,
        )
        self.clock += 1
        return reply

    async def decision(self, command: str) -> str:
        outcome = await self.resolver.resolve("file_system.bash", {"command": command})
        return outcome.decision


def _allowlist(config_dir: Path) -> list[str]:
    saved = tomllib.loads((config_dir / "config.toml").read_text())
    bash = saved.get("tools", {}).get("bash", {})
    return list(
        dict.fromkeys([*bash.get("allowlist_extra", []), *bash.get("allowlist", [])])
    )


def _write_tools(config_dir: Path, tools: dict[str, Any]) -> None:
    config_file = config_dir / "config.toml"
    saved = tomllib.loads(config_file.read_text())
    saved.setdefault("tools", {}).update(tools)
    config_file.write_text(tomli_w.dumps(saved))


@pytest.mark.asyncio
async def test_a_session_answer_is_listed_with_what_the_prompt_said(
    tmp_path: Path,
) -> None:
    session = _Session(tmp_path)

    await session.approve("npm test", permanent=False)

    [entry] = await session.remembered.list()
    assert entry == RememberedApproval(
        id=entry.id,
        lifetime=RememberedApprovalLifetime.SESSION,
        scopes=_NPM,
        tool_name="file_system.bash",
        config_file=None,
        granted_at=1_000,
    )


@pytest.mark.asyncio
async def test_a_revoked_session_answer_stops_matching_at_once(tmp_path: Path) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=False)
    assert await session.decision("npm test --watch") == "allow"
    [entry] = await session.remembered.list()

    response = await session.remembered.revoke(ids=[entry.id])

    assert response.revoked == [entry.id]
    assert response.failed == []
    assert response.approvals == []
    assert await session.decision("npm test --watch") == "ask"
    assert session.forgotten == [("s1", "approval-call-1-00000000")]


@pytest.mark.asyncio
async def test_revoking_one_of_two_identical_answers_keeps_the_other(
    tmp_path: Path,
) -> None:
    session = _Session(tmp_path)
    outcome = await session.resolver.resolve(
        "file_system.bash", {"command": "npm test"}
    )
    granted = tuple(
        RequiredPermission.model_validate(p, by_alias=True, by_name=False)
        for p in outcome.required_permissions
    )
    for callback_id in ("approval-c1-0", "approval-c2-0"):
        record = await session.resolver.grant(
            "file_system.bash", granted, permanent=False
        )
        await session.remember(
            record,
            tool_name="file_system.bash",
            scopes=_NPM,
            callback=("s1", callback_id),
            remembers_call=True,
        )
    first, _ = await session.remembered.list()

    await session.remembered.revoke(ids=[first.id])

    assert await session.decision("npm test") == "allow"


@pytest.mark.asyncio
async def test_revoking_every_session_answer_keeps_the_permanent_ones(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=False)
    await session.approve("make build", permanent=True, callback_id="approval-c2-0")

    response = await session.remembered.revoke(
        lifetime=RememberedApprovalLifetime.SESSION
    )

    assert [entry.lifetime for entry in response.approvals] == [
        RememberedApprovalLifetime.PERMANENT
    ]
    assert len(response.revoked) == 1
    assert await session.decision("npm test") == "ask"
    assert await session.decision("make build") == "allow"


@pytest.mark.asyncio
async def test_a_permanent_answer_is_listed_with_its_config_file(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)

    await session.approve("npm test", permanent=True)

    [entry] = await session.remembered.list()
    assert entry.lifetime is RememberedApprovalLifetime.PERMANENT
    assert entry.config_file == str(config_dir / "config.toml")
    assert entry.scopes == _NPM
    assert entry.tool_name == "file_system.bash"
    assert entry.granted_at == 1_000


@pytest.mark.asyncio
async def test_revoking_a_permanent_answer_removes_only_its_rule(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path, bash={"allowlist": ["ls"]})
    config_file = config_dir / "config.toml"
    saved = tomllib.loads(config_file.read_text())
    saved.setdefault("tools", {})["bash"] = {"allowlist": ["ls"]}
    saved["active_model"] = saved.get("active_model", "devstral")
    config_file.write_text(tomli_w.dumps(saved))
    await session.approve("npm test", permanent=True)
    assert "npm test" in _allowlist(config_dir)
    [entry] = await session.remembered.list()

    response = await session.remembered.revoke(ids=[entry.id])

    assert response.revoked == [entry.id]
    assert _allowlist(config_dir) == ["ls"]
    assert (
        tomllib.loads(config_file.read_text())["active_model"]
        == (saved["active_model"])
    )
    assert await session.decision("npm test") == "ask"
    assert await session.remembered.list() == []
    assert session.forgotten == [("s1", "approval-call-1-00000000")]


@pytest.mark.asyncio
async def test_a_permanent_answer_from_an_earlier_session_is_listed(
    tmp_path: Path, config_dir: Path
) -> None:
    earlier = _Session(tmp_path)
    await earlier.approve("npm test", permanent=True)
    await earlier.remembered.list()

    later = _Session(tmp_path)

    [entry] = await later.remembered.list()
    assert entry == RememberedApproval(
        id=entry.id,
        lifetime=RememberedApprovalLifetime.PERMANENT,
        scopes=[GrantScope(kind=GrantScopeKind.PERMISSION, subject="npm test")],
        tool_name="bash",
        config_file=str(config_dir / "config.toml"),
        granted_at=None,
    )
    assert [e.id for e in await earlier.remembered.list()] == [entry.id]


@pytest.mark.asyncio
async def test_a_rule_removed_by_hand_is_no_longer_listed_as_permanent(
    tmp_path: Path, config_dir: Path
) -> None:
    earlier = _Session(tmp_path)
    await earlier.approve("npm test", permanent=True)
    await earlier.remembered.list()
    config_file = config_dir / "config.toml"
    saved = tomllib.loads(config_file.read_text())
    saved["tools"]["bash"]["allowlist_extra"].remove("npm test")
    config_file.write_text(tomli_w.dumps(saved))

    assert await _Session(tmp_path).remembered.list() == []


@pytest.mark.asyncio
async def test_a_hand_written_rule_is_listed_and_revocable(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"bash": {"allowlist": ["npm test", "ls"]}})
    session = _Session(tmp_path, bash={"allowlist": ["npm test", "ls"]})
    assert await session.decision("npm test") == "allow"

    [entry] = await session.remembered.list()
    response = await session.remembered.revoke(ids=[entry.id])

    assert entry.lifetime is RememberedApprovalLifetime.PERMANENT
    assert entry.granted_at is None
    assert response.revoked == [entry.id]
    assert _allowlist(config_dir) == ["ls"]
    assert await session.decision("npm test") == "ask"


@pytest.mark.asyncio
async def test_the_default_allowlist_is_not_listed(
    tmp_path: Path, config_dir: Path
) -> None:
    # An older build froze the whole default into ``allowlist``.
    frozen = ["git status", "ls", "cargo check"]
    _write_tools(config_dir, {"bash": {"allowlist": frozen}})
    session = _Session(tmp_path, bash={"allowlist": frozen})

    await session.approve("npm test", permanent=True)

    assert _allowlist(config_dir) == ["npm test", *frozen]
    assert {e.scopes[0].subject for e in await session.remembered.list()} == {
        "cargo check",
        "npm test",
    }


@pytest.mark.asyncio
async def test_revoking_an_answer_keeps_the_default_allowlist(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)

    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])

    saved = tomllib.loads((config_dir / "config.toml").read_text())
    assert saved["tools"]["bash"] == {"allowlist_extra": []}
    assert await session.decision("git status") == "allow"


@pytest.mark.asyncio
async def test_an_always_permission_for_a_whole_tool_is_listed_and_revoked(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"linear_get_issue": {"permission": "always"}})
    session = _Session(tmp_path, linear_get_issue={"permission": "always"})

    [entry] = await session.remembered.list()
    response = await session.remembered.revoke(ids=[entry.id])

    assert entry == RememberedApproval(
        id=entry.id,
        lifetime=RememberedApprovalLifetime.PERMANENT,
        scopes=[GrantScope(kind=GrantScopeKind.TOOL, subject="linear_get_issue")],
        tool_name="linear_get_issue",
        config_file=str(config_dir / "config.toml"),
        granted_at=None,
    )
    assert response.revoked == [entry.id]
    assert response.approvals == []
    saved = tomllib.loads((config_dir / "config.toml").read_text())
    assert "permission" not in saved["tools"]["linear_get_issue"]


@pytest.mark.asyncio
async def test_an_always_answer_saved_in_memory_is_permanent_and_revocable(
    tmp_path: Path, config_dir: Path
) -> None:
    supplied = SuppliedUserConfigLayer(data={})
    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[DefaultConfigLayer(schema=VibeConfigSchema), supplied],
        default_layer_resolver=lambda: supplied,
    )
    session = _Session(tmp_path, orchestrator)
    await session.approve("npm test", permanent=True)

    [entry] = await session.remembered.list()
    response = await session.remembered.revoke(ids=[entry.id])

    assert entry.lifetime is RememberedApprovalLifetime.PERMANENT
    assert entry.config_file is None
    assert response.revoked == [entry.id]
    assert response.approvals == []
    saved = (await supplied.load(force=True)).model_dump()
    assert "npm test" not in saved["tools"]["bash"]["allowlist_extra"]
    assert await session.decision("npm test") == "ask"


@pytest.mark.asyncio
async def test_a_permanent_provided_tool_answer_is_revoked_from_the_config(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    session.resolver.provided_names.register(
        "mcp", {"mcp_linear.get_issue": "linear_get_issue"}
    )
    record = await session.resolver.grant("mcp_linear.get_issue", (), permanent=True)
    scopes = [GrantScope(kind=GrantScopeKind.TOOL, subject="Get issue")]
    await session.remember(
        record,
        tool_name="mcp_linear.get_issue",
        scopes=scopes,
        callback=None,
        remembers_call=True,
    )
    [entry] = await session.remembered.list()

    await session.remembered.revoke(ids=[entry.id])

    saved = tomllib.loads((config_dir / "config.toml").read_text())
    assert "permission" not in saved.get("tools", {}).get("linear_get_issue", {})
    assert (
        await session.resolver.resolve("mcp_linear.get_issue", {"id": "1"})
    ).decision == "ask"


@pytest.mark.asyncio
async def test_a_revoke_reads_the_list_to_find_and_to_answer(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)
    await session.approve("make", permanent=False, callback_id="approval-2")
    listed = await session.remembered.list()
    reads = 0
    read = session.remembered._list

    async def counted(view: Any) -> list[RememberedApproval]:
        nonlocal reads
        reads += 1
        return await read(view)

    monkeypatch.setattr(session.remembered, "_list", counted)

    response, targeted, _ = await session.remembered.revoke_reporting(
        ids=[listed[0].id]
    )

    assert reads == 2
    assert targeted == [listed[0]]
    assert response.approvals == listed[1:]


@pytest.mark.asyncio
async def test_an_id_already_gone_counts_as_revoked(tmp_path: Path) -> None:
    session = _Session(tmp_path)

    response = await session.remembered.revoke(ids=["gone"])

    assert response.revoked == ["gone"]
    assert response.failed == []


def test_a_revoke_naming_no_entry_is_refused() -> None:
    with pytest.raises(ValidationError):
        RememberedApprovalsRevokeParams(session_id="s1", ids=[])


@pytest.mark.asyncio
async def test_remembering_answers_with_the_entry_as_listed(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    outcome = await session.resolver.resolve(
        "file_system.bash", {"command": "npm test"}
    )
    granted = tuple(
        RequiredPermission.model_validate(p, by_alias=True, by_name=False)
        for p in outcome.required_permissions
    )
    record = await session.resolver.grant("file_system.bash", granted, permanent=True)

    entry = await session.remember(
        record,
        tool_name="file_system.bash",
        scopes=_NPM,
        callback=None,
        remembers_call=True,
    )

    assert entry is not None
    assert entry.lifetime is RememberedApprovalLifetime.PERMANENT
    assert entry.config_file == str(config_dir / "config.toml")
    [listed] = await session.remembered.list()
    # The reply names the whole answer; the list names its one rule.
    assert entry.model_copy(update={"id": listed.id}) == listed


@pytest.mark.asyncio
async def test_revoking_an_earlier_sessions_rule_asks_again_in_this_one(
    tmp_path: Path, config_dir: Path
) -> None:
    earlier = _Session(tmp_path)
    await earlier.approve("npm test", permanent=True)
    await earlier.remembered.list()
    later = _Session(
        tmp_path,
        bash=tomllib.loads((config_dir / "config.toml").read_text())["tools"]["bash"],
    )
    assert await later.decision("npm test") == "allow"
    [entry] = await later.remembered.list()

    await later.remembered.revoke(ids=[entry.id])

    assert await later.decision("npm test") == "ask"


@pytest.mark.asyncio
async def test_a_failed_config_write_keeps_the_entry(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)
    [entry] = await session.remembered.list()

    async def failing(*_args: Any, **_kwargs: Any) -> FieldMutation:
        return FieldMutation(previous=None, failures=[OSError("read-only")])

    monkeypatch.setattr(session.orchestrator, "mutate_field", failing)
    response = await session.remembered.revoke(ids=[entry.id])

    assert [(f.id, f.reason) for f in response.failed] == [
        (entry.id, RevokeFailureReason.CONFIG_WRITE_FAILED)
    ]
    assert [e.id for e in response.approvals] == [entry.id]
    assert "npm test" in _allowlist(config_dir)


@pytest.mark.asyncio
async def test_an_answer_that_remembers_nothing_is_not_listed(tmp_path: Path) -> None:
    session = _Session(tmp_path)
    record = await session.resolver.grant("file_system.bash", (), permanent=False)

    await session.remember(
        record,
        tool_name="file_system.bash",
        scopes=[],
        callback=("s1", "approval-call-1-0"),
        remembers_call=False,
    )

    assert await session.remembered.list() == []


@pytest.mark.asyncio
async def test_revoking_a_subagent_answer_forgets_it_in_that_subagent(
    tmp_path: Path,
) -> None:
    session = _Session(tmp_path)
    outcome = await session.resolver.resolve(
        "file_system.bash", {"command": "npm test"}
    )
    granted = tuple(
        RequiredPermission.model_validate(p, by_alias=True, by_name=False)
        for p in outcome.required_permissions
    )
    record = await session.resolver.grant("file_system.bash", granted, permanent=False)
    entry = await session.remember(
        record,
        tool_name="file_system.bash",
        scopes=_NPM,
        callback=("child-1", "approval-call-9-0"),
        remembers_call=True,
    )
    assert entry is not None

    await session.remembered.revoke(ids=[entry.id])

    assert session.forgotten == [("child-1", "approval-call-9-0")]
    assert await session.decision("npm test") == "ask"


@pytest.mark.asyncio
async def test_a_relocated_session_lists_only_what_its_new_store_holds(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=False)
    await session.approve("make build", permanent=True, callback_id="approval-2")
    [permanent, gone] = sorted(
        await session.remembered.list(), key=lambda e: e.lifetime.value
    )
    session.store = PermissionStore()

    await session.remembered.store_replaced()
    listed = await session.remembered.list()
    revoked = await session.remembered.revoke(ids=[gone.id])

    assert [entry.id for entry in listed] == [permanent.id]
    assert sorted(session.forgotten) == [
        ("s1", "approval-2"),
        ("s1", "approval-call-1-00000000"),
    ]
    assert revoked.revoked == [gone.id]
    assert revoked.failed == []
    assert session.remembered.revoked(gone.id)
    assert not session.remembered.revoked(permanent.id)
    await session.remembered.revoke(ids=[permanent.id])
    assert "make build" not in _allowlist(config_dir)


@pytest.mark.asyncio
async def test_rules_of_unknown_age_are_listed_last(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"bash": {"allowlist": ["cargo check"]}})
    session = _Session(tmp_path, bash={"allowlist": ["cargo check"]})
    await session.approve("npm test", permanent=False)

    listed = await session.remembered.list()

    assert [entry.granted_at for entry in listed] == [1_000, None]


@pytest.mark.asyncio
async def test_an_always_answer_given_again_after_a_revoke_is_not_revoked(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)
    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])
    assert session.remembered.revoked(entry.id)

    await session.approve("npm test", permanent=True, callback_id="approval-2")

    [again] = await session.remembered.list()
    assert again.id == entry.id
    assert not session.remembered.revoked(again.id)


@pytest.mark.asyncio
async def test_a_rule_removed_from_the_config_stops_allowing_at_once(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test && make build", permanent=True)

    await session.orchestrator.mutate_field(
        "/tools/bash/allowlist_extra",
        lambda saved: [item for item in saved if item != "npm test"],
    )

    assert await session.decision("npm test") == "ask"
    assert await session.decision("make build") == "allow"
    assert [
        (entry.lifetime, entry.scopes[0].subject)
        for entry in await session.remembered.list()
    ] == [(RememberedApprovalLifetime.PERMANENT, "make build")]


@pytest.mark.asyncio
async def test_each_rule_an_always_answer_saved_is_listed_with_its_own_scope(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test && make build", permanent=True)

    listed = await session.remembered.list()
    npm = next(e for e in listed if e.scopes[0].subject == "npm test")
    response = await session.remembered.revoke(ids=[npm.id])

    assert sorted(
        [(e.scopes, e.tool_name, e.granted_at) for e in listed],
        key=lambda row: str(row[0][0].subject),
    ) == [
        (
            [GrantScope(kind=GrantScopeKind.PERMISSION, subject=pattern)],
            "file_system.bash",
            1_000,
        )
        for pattern in ("make build", "npm test")
    ]
    assert [(e.scopes, e.granted_at) for e in response.approvals] == [
        ([GrantScope(kind=GrantScopeKind.PERMISSION, subject="make build")], 1_000)
    ]
    assert await session.decision("npm test") == "ask"
    assert await session.decision("make build") == "allow"


@pytest.mark.asyncio
async def test_a_saved_pattern_is_listed_with_its_control_characters_escaped(
    tmp_path: Path, config_dir: Path
) -> None:
    pattern = "npm \x1b[2Jtest"
    _write_tools(config_dir, {"bash": {"allowlist": [pattern]}})
    session = _Session(tmp_path, bash={"allowlist": [pattern]})

    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])

    assert entry.scopes == [
        GrantScope(kind=GrantScopeKind.PERMISSION, subject="npm \\x1b[2Jtest")
    ]
    assert _allowlist(config_dir) == []


@pytest.mark.asyncio
async def test_a_tool_allowed_always_by_default_is_not_listed(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"grep": {"permission": "always"}})
    session = _Session(tmp_path, grep={"permission": "always"})

    assert await session.remembered.list() == []


@pytest.mark.asyncio
async def test_one_pattern_saved_for_several_tools_lists_each_with_its_own_scope(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(
        config_dir,
        {"bash": {"allowlist": ["npm test"]}, "git_bash": {"allowlist": ["npm test"]}},
    )
    session = _Session(tmp_path)
    await session.remember(
        GrantRecord(
            saved=(SavedGrant("bash", "npm test"), SavedGrant("git_bash", "npm test"))
        ),
        tool_name="file_system.bash",
        scopes=_NPM,
        callback=None,
        remembers_call=False,
    )

    listed = await session.remembered.list()

    assert [(e.scopes, e.tool_name, e.granted_at) for e in listed] == [
        (
            [GrantScope(kind=GrantScopeKind.PERMISSION, subject="npm test")],
            "file_system.bash",
            1_000,
        )
    ] * 2


@pytest.mark.asyncio
async def test_a_multi_rule_always_answer_replies_with_the_whole_answers_scopes(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    outcome = await session.resolver.resolve(
        "file_system.bash", {"command": "npm test && make build"}
    )
    granted = tuple(
        RequiredPermission.model_validate(p, by_alias=True, by_name=False)
        for p in outcome.required_permissions
    )
    record = await session.resolver.grant("file_system.bash", granted, permanent=True)
    scopes = [
        *_NPM,
        GrantScope(kind=GrantScopeKind.COMMAND_PREFIX, subject="make build"),
    ]

    reply = await session.remember(
        record,
        tool_name="file_system.bash",
        scopes=scopes,
        callback=None,
        remembers_call=True,
    )

    assert len(record.saved) == 2
    assert reply is not None
    assert reply.scopes == scopes
    assert reply.lifetime is RememberedApprovalLifetime.PERMANENT
    assert reply.id not in {e.id for e in await session.remembered.list()}


@pytest.mark.asyncio
async def test_a_move_waits_for_a_revoke_in_flight_which_ends_where_it_began(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=False)
    await session.approve("make build", permanent=True, callback_id="approval-2")
    [always] = [
        entry
        for entry in await session.remembered.list()
        if entry.lifetime is RememberedApprovalLifetime.PERMANENT
    ]
    writing, release = asyncio.Event(), asyncio.Event()
    write = session.orchestrator.mutate_field

    async def held(*args: Any, **kwargs: Any) -> FieldMutation:
        writing.set()
        await release.wait()
        return await write(*args, **kwargs)

    monkeypatch.setattr(session.orchestrator, "mutate_field", held)
    revoking = asyncio.ensure_future(session.remembered.revoke(ids=[always.id]))
    await writing.wait()
    moved_to = SuppliedUserConfigLayer(
        data={"tools": {"bash": {"allowlist": ["cargo check"]}}}
    )
    session.orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[DefaultConfigLayer(schema=VibeConfigSchema), moved_to],
        default_layer_resolver=lambda: moved_to,
    )
    session.store = PermissionStore()

    moving = asyncio.ensure_future(session.remembered.store_replaced())
    await asyncio.sleep(0)
    assert not moving.done()
    release.set()
    response = await revoking
    await moving

    assert response.revoked == [always.id]
    assert response.failed == []
    assert response.approvals == []
    assert "make build" not in _allowlist(config_dir)
    assert ("s1", "approval-2") in session.forgotten
    assert [entry.scopes for entry in await session.remembered.list()] == [
        [GrantScope(kind=GrantScopeKind.PERMISSION, subject="cargo check")]
    ]


@pytest.mark.asyncio
async def test_a_rule_that_left_the_config_while_its_answer_is_revoked_is_not_its_own(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    reply = await session.approve("npm test && make build", permanent=True)
    assert reply is not None
    writing, release = asyncio.Event(), asyncio.Event()
    write = session.orchestrator.mutate_field

    async def held(*args: Any, **kwargs: Any) -> FieldMutation:
        if not writing.is_set():
            writing.set()
            await release.wait()
        return await write(*args, **kwargs)

    monkeypatch.setattr(session.orchestrator, "mutate_field", held)
    revoking = asyncio.ensure_future(session.remembered.revoke(ids=[reply.id]))
    await writing.wait()
    _write_tools(config_dir, {"bash": {"allowlist": ["npm test"]}})
    session.remembered.config_read(
        build_test_vibe_config(tools={"bash": {"allowlist": ["npm test"]}}),
        time.monotonic_ns(),
    )
    _write_tools(config_dir, {"bash": {"allowlist": ["npm test", "make build"]}})
    release.set()
    response = await revoking

    assert response.revoked == [reply.id]
    assert _allowlist(config_dir) == ["make build"]


@pytest.mark.asyncio
async def test_a_read_begun_before_an_always_answer_never_lets_go_of_it(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    view = PermissionConfig(session.orchestrator)
    view.on_read(session.remembered.config_read)
    before_the_answer = await session.orchestrator.read_shared_stores()
    reading, release = asyncio.Event(), asyncio.Event()

    async def held() -> VibeConfigSchema:
        reading.set()
        await release.wait()
        return before_the_answer

    monkeypatch.setattr(session.orchestrator, "read_shared_stores", held)
    refreshing = asyncio.ensure_future(view.refresh())
    await reading.wait()
    reply = await session.approve("npm test", permanent=True)
    assert reply is not None
    release.set()
    await refreshing

    [entry] = await session.remembered.list()
    assert session.forgotten == []
    assert entry.granted_at == 1000
    await session.remembered.revoke(ids=[reply.id])
    assert "npm test" not in _allowlist(config_dir)


@pytest.mark.asyncio
async def test_an_always_answer_given_before_a_move_is_revoked_by_its_reply_id(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    reply = await session.approve("npm test", permanent=True)
    assert reply is not None
    session.store = PermissionStore()
    await session.remembered.store_replaced()

    response = await session.remembered.revoke(ids=[reply.id])

    assert response.revoked == [reply.id]
    assert "npm test" not in _allowlist(config_dir)
    assert await session.decision("npm test") == "ask"


@pytest.mark.asyncio
async def test_an_answer_given_while_a_move_waits_stays_listed_and_revocable(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=False)
    await session.approve("make build", permanent=True, callback_id="approval-2")
    [always] = [
        entry
        for entry in await session.remembered.list()
        if entry.lifetime is RememberedApprovalLifetime.PERMANENT
    ]
    writing, release = asyncio.Event(), asyncio.Event()
    write = session.orchestrator.mutate_field

    async def held(*args: Any, **kwargs: Any) -> FieldMutation:
        writing.set()
        await release.wait()
        return await write(*args, **kwargs)

    monkeypatch.setattr(session.orchestrator, "mutate_field", held)
    revoking = asyncio.ensure_future(session.remembered.revoke(ids=[always.id]))
    await writing.wait()
    session.store = PermissionStore()
    moving = asyncio.ensure_future(session.remembered.store_replaced())
    await asyncio.sleep(0)

    session.store.set_tool_permission("linear_get_issue", ToolPermission.ALWAYS)
    answered = await session.remember(
        GrantRecord(tool_permissions=("linear_get_issue",)),
        tool_name="mcp_linear.get_issue",
        scopes=[GrantScope(kind=GrantScopeKind.TOOL, subject="Get issue")],
        callback=("s1", "approval-after-move"),
        remembers_call=True,
    )
    release.set()
    await revoking
    await moving

    assert answered is not None
    assert not session.remembered.revoked(answered.id)
    assert ("s1", "approval-after-move") not in session.forgotten
    assert ("s1", "approval-call-1-00000000") in session.forgotten
    assert [entry.id for entry in await session.remembered.list()] == [answered.id]
    response = await session.remembered.revoke(ids=[answered.id])
    assert response.revoked == [answered.id]
    assert session.store.get_tool_permission("linear_get_issue") is None
    assert ("s1", "approval-after-move") in session.forgotten


def _permission(config_dir: Path, tool: str) -> object:
    saved = tomllib.loads((config_dir / "config.toml").read_text())
    return saved.get("tools", {}).get(tool, {}).get("permission")


@pytest.mark.asyncio
async def test_revoking_an_always_permission_restores_the_value_it_replaced(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"linear_get_issue": {"permission": "ask"}})
    session = _Session(tmp_path, linear_get_issue={"permission": "ask"})
    session.resolver.provided_names.register(
        "mcp", {"mcp_linear.get_issue": "linear_get_issue"}
    )
    record = await session.resolver.grant("mcp_linear.get_issue", (), permanent=True)
    await session.remember(
        record,
        tool_name="mcp_linear.get_issue",
        scopes=[GrantScope(kind=GrantScopeKind.TOOL, subject="Get issue")],
        callback=("s1", "approval-1"),
        remembers_call=False,
    )
    assert _permission(config_dir, "linear_get_issue") == "always"

    [entry] = await session.remembered.list()
    response = await session.remembered.revoke(ids=[entry.id])

    assert response.revoked == [entry.id]
    assert _permission(config_dir, "linear_get_issue") == "ask"
    assert (
        await session.resolver.resolve("mcp_linear.get_issue", {"id": "1"})
    ).decision == "ask"


@pytest.mark.asyncio
async def test_an_always_answer_over_an_explicit_ask_is_listed_for_a_default_tool(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"skill": {"permission": "ask"}})
    session = _Session(tmp_path, skill={"permission": "ask"})
    record = await session.resolver.grant("skill.read", (), permanent=True)
    await session.remember(
        record,
        tool_name="skill.read",
        scopes=[GrantScope(kind=GrantScopeKind.TOOL, subject="Skill")],
        callback=("s1", "approval-1"),
        remembers_call=False,
    )
    assert _permission(config_dir, "skill") == "always"

    [entry] = await session.remembered.list()
    response = await session.remembered.revoke(ids=[entry.id])

    assert entry.lifetime is RememberedApprovalLifetime.PERMANENT
    assert entry.tool_name == "skill.read"
    assert response.revoked == [entry.id]
    assert _permission(config_dir, "skill") == "ask"


@pytest.mark.asyncio
async def test_an_unreadable_config_keeps_always_answers_and_refuses_their_revoke(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)

    async def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("unreadable")

    monkeypatch.setattr(UserConfigLayer, "load", unreadable)

    [entry] = await session.remembered.list()
    response = await session.remembered.revoke(ids=[entry.id])

    assert entry.lifetime is RememberedApprovalLifetime.PERMANENT
    assert entry.config_file == str(config_dir / "config.toml")
    assert entry.scopes == _NPM
    assert [(f.id, f.reason) for f in response.failed] == [
        (entry.id, RevokeFailureReason.CONFIG_WRITE_FAILED)
    ]
    assert [e.id for e in response.approvals] == [entry.id]
    assert "npm test" in _allowlist(config_dir)
    assert session.forgotten == []
    assert await session.decision("npm test") == "allow"


@pytest.mark.asyncio
async def test_an_unreadable_config_refuses_to_revoke_a_rule_listed_before(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_tools(config_dir, {"bash": {"allowlist": ["npm test"]}})
    session = _Session(tmp_path, bash={"allowlist": ["npm test"]})
    [entry] = await session.remembered.list()

    async def unreadable(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("unreadable")

    monkeypatch.setattr(UserConfigLayer, "load", unreadable)
    response = await session.remembered.revoke(ids=[entry.id])

    assert response.revoked == []
    assert [(f.id, f.reason) for f in response.failed] == [
        (entry.id, RevokeFailureReason.CONFIG_WRITE_FAILED)
    ]
    assert "npm test" in _allowlist(config_dir)


async def _answer_always_then_revoke(
    session: _Session, route: str, tool_name: str
) -> None:
    record = await session.resolver.grant(route, (), permanent=True)
    await session.remember(
        record,
        tool_name=route,
        scopes=[GrantScope(kind=GrantScopeKind.TOOL, subject=tool_name)],
        callback=("s1", "approval-1"),
        remembers_call=False,
    )
    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])


@pytest.mark.asyncio
async def test_a_default_always_set_by_hand_after_a_restore_is_not_listed(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"skill": {"permission": "ask"}})
    session = _Session(tmp_path, skill={"permission": "ask"})
    await _answer_always_then_revoke(session, "skill.read", "skill")
    assert _permission(config_dir, "skill") == "ask"

    _write_tools(config_dir, {"skill": {"permission": "always"}})

    assert await session.remembered.list() == []


@pytest.mark.asyncio
async def test_an_always_set_by_hand_after_a_restore_is_revoked_by_removing_it(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"linear_get_issue": {"permission": "ask"}})
    session = _Session(tmp_path, linear_get_issue={"permission": "ask"})
    session.resolver.provided_names.register(
        "mcp", {"mcp_linear.get_issue": "linear_get_issue"}
    )
    await _answer_always_then_revoke(
        session, "mcp_linear.get_issue", "linear_get_issue"
    )
    assert _permission(config_dir, "linear_get_issue") == "ask"
    _write_tools(config_dir, {"linear_get_issue": {"permission": "always"}})

    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])

    assert _permission(config_dir, "linear_get_issue") is None


@pytest.mark.asyncio
async def test_a_revoked_rule_written_again_by_hand_has_no_answer_date(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)
    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])

    _write_tools(config_dir, {"bash": {"allowlist": ["npm test"]}})

    [again] = await session.remembered.list()
    assert again.id == entry.id
    assert again.granted_at is None
    assert again.scopes == [
        GrantScope(kind=GrantScopeKind.PERMISSION, subject="npm test")
    ]


@pytest.mark.asyncio
async def test_an_always_answer_the_config_took_whole_is_listed_once(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)

    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])

    assert entry.lifetime is RememberedApprovalLifetime.PERMANENT
    assert session.forgotten == [("s1", "approval-call-1-00000000")]


@pytest.mark.asyncio
async def test_what_an_always_answer_keeps_for_the_session_is_listed_and_revocable(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("sed -n p .env", permanent=True)
    assert "sed -n p .env" in _allowlist(config_dir)
    assert await session.decision("sed -n p .env") == "allow"

    listed = await session.remembered.list()
    [held] = [e for e in listed if e.lifetime is RememberedApprovalLifetime.SESSION]
    response = await session.remembered.revoke(ids=[held.id])

    assert held.scopes == [
        GrantScope(
            kind=GrantScopeKind.PERMISSION, subject=str((tmp_path / ".env").resolve())
        )
    ]
    assert [e.lifetime for e in listed] == [
        RememberedApprovalLifetime.PERMANENT,
        RememberedApprovalLifetime.SESSION,
    ]
    assert response.revoked == [held.id]
    assert [e.lifetime for e in response.approvals] == [
        RememberedApprovalLifetime.PERMANENT
    ]
    assert session.forgotten == [("s1", "approval-call-1-00000000")]
    assert "sed -n p .env" in _allowlist(config_dir)
    assert await session.decision("sed -n p .env") == "ask"


@pytest.mark.asyncio
async def test_an_always_answer_whose_rules_left_the_config_lets_go_of_the_rest(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("sed -n p .env", permanent=True)

    _write_tools(config_dir, {"bash": {"allowlist": []}})

    assert await session.remembered.list() == []
    assert session.forgotten == [("s1", "approval-call-1-00000000")]
    assert (
        session.store.covers(
            "bash",
            RequiredPermission(
                scope=PermissionScope.FILE_PATTERN,
                invocation_pattern=str(tmp_path / ".env"),
                session_pattern=str(tmp_path / ".env"),
                label="",
            ),
        )
        is False
    )


@pytest.mark.asyncio
async def test_a_rule_removed_by_hand_then_written_again_has_no_answer_date(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=True)
    _write_tools(config_dir, {"bash": {"allowlist": []}})
    assert await session.remembered.list() == []

    _write_tools(config_dir, {"bash": {"allowlist": ["npm test"]}})

    [again] = await session.remembered.list()
    assert again.granted_at is None
    assert again.scopes == [
        GrantScope(kind=GrantScopeKind.PERMISSION, subject="npm test")
    ]


@pytest.mark.asyncio
async def test_a_permission_removed_by_hand_is_not_restored_by_a_later_revoke(
    tmp_path: Path, config_dir: Path
) -> None:
    _write_tools(config_dir, {"linear_get_issue": {"permission": "ask"}})
    session = _Session(tmp_path, linear_get_issue={"permission": "ask"})
    session.resolver.provided_names.register(
        "mcp", {"mcp_linear.get_issue": "linear_get_issue"}
    )
    record = await session.resolver.grant("mcp_linear.get_issue", (), permanent=True)
    await session.remember(
        record,
        tool_name="mcp_linear.get_issue",
        scopes=[GrantScope(kind=GrantScopeKind.TOOL, subject="Get issue")],
        callback=("s1", "approval-1"),
        remembers_call=True,
    )
    _write_tools(config_dir, {"linear_get_issue": {"permission": "never"}})
    assert await session.remembered.list() == []
    _write_tools(config_dir, {"linear_get_issue": {"permission": "always"}})

    [entry] = await session.remembered.list()
    await session.remembered.revoke(ids=[entry.id])

    assert entry.granted_at is None
    assert _permission(config_dir, "linear_get_issue") is None


@pytest.mark.asyncio
async def test_revoking_the_reply_of_a_multi_rule_answer_revokes_the_whole_answer(
    tmp_path: Path, config_dir: Path
) -> None:
    session = _Session(tmp_path)
    outcome = await session.resolver.resolve(
        "file_system.bash", {"command": "npm test && make build"}
    )
    granted = tuple(
        RequiredPermission.model_validate(p, by_alias=True, by_name=False)
        for p in outcome.required_permissions
    )
    record = await session.resolver.grant("file_system.bash", granted, permanent=True)
    reply = await session.remember(
        record,
        tool_name="file_system.bash",
        scopes=_NPM,
        callback=("s1", "approval-1"),
        remembers_call=True,
    )
    assert reply is not None

    response = await session.remembered.revoke(ids=[reply.id])

    assert response.revoked == [reply.id]
    assert response.failed == []
    assert response.approvals == []
    assert {"npm test", "make build"}.isdisjoint(_allowlist(config_dir))
    assert await session.decision("npm test") == "ask"
    assert await session.decision("make build") == "ask"
    assert session.forgotten == [("s1", "approval-1")]
    assert session.remembered.revoked(reply.id)


@pytest.mark.asyncio
async def test_a_move_forgets_the_old_answers_without_waiting_for_a_revoke(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _Session(tmp_path)
    await session.approve("npm test", permanent=False)
    await session.approve("make build", permanent=True, callback_id="approval-2")
    [always] = [
        entry
        for entry in await session.remembered.list()
        if entry.lifetime is RememberedApprovalLifetime.PERMANENT
    ]
    writing, release = asyncio.Event(), asyncio.Event()
    write = session.orchestrator.mutate_field

    async def held(*args: Any, **kwargs: Any) -> FieldMutation:
        writing.set()
        await release.wait()
        return await write(*args, **kwargs)

    monkeypatch.setattr(session.orchestrator, "mutate_field", held)
    revoking = asyncio.ensure_future(session.remembered.revoke(ids=[always.id]))
    await writing.wait()
    session.store = PermissionStore()

    moving = asyncio.ensure_future(session.remembered.store_replaced())
    await asyncio.sleep(0)
    forgotten_while_held = sorted(session.forgotten)
    release.set()
    await revoking
    await moving

    assert forgotten_while_held == [
        ("s1", "approval-2"),
        ("s1", "approval-call-1-00000000"),
    ]


@pytest.mark.asyncio
async def test_a_broken_section_for_a_tool_gone_never_breaks_the_list(
    tmp_path: Path, config_dir: Path
) -> None:
    gone: dict[str, Any] = {"allowlist": "x"}
    bash: dict[str, Any] = {"allowlist": ["npm test"]}
    _write_tools(config_dir, {"mcp_gone_tool": gone, "bash": bash})
    session = _Session(tmp_path, mcp_gone_tool=gone, bash=bash)

    [entry] = await session.remembered.list()
    response = await session.remembered.revoke(ids=[entry.id])

    assert entry.scopes == [
        GrantScope(kind=GrantScopeKind.PERMISSION, subject="npm test")
    ]
    assert response.revoked == [entry.id]
    assert _allowlist(config_dir) == []


@pytest.mark.asyncio
async def test_removing_a_permanent_rule_and_reloading_forgets_its_remembered_call_without_re_reading(
    tmp_path: Path, config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session with a file-backed ``PermissionConfig`` wired to
        ``RememberedApprovals.config_read``, where ``npm test`` was approved
        permanently (saving the rule to ``config.toml`` and recording an
        ``ApprovedCall`` in ``PermissionStore``).
    *Do*: Remove the rule from ``config.toml``, run ``orchestrator.reload()``
        (updating ``base`` and ``layer.fingerprint`` together), then resolve
        ``npm test`` again.
    *Assert*: ``PermissionConfig.refresh()`` notifies ``config_read`` without
        calling ``read_shared_stores()``, dropping the stale ``ApprovedCall``
        so ``call_remembered_by`` is empty and the call asks again.
    """
    from dataclasses import replace

    from mistralai_vibe_local_harness.vibe._permissions import exact_call_key

    config_file = config_dir / "config.toml"
    user_layer = UserConfigLayer(path=config_file)
    orchestrator = await ConfigOrchestrator.create(
        schema=VibeConfigSchema,
        layers=[DefaultConfigLayer(schema=VibeConfigSchema), user_layer],
        default_layer_resolver=lambda: user_layer,
    )
    reads = 0
    original_read = orchestrator.read_shared_stores

    async def counted_read() -> VibeConfigSchema:
        nonlocal reads
        reads += 1
        return await original_read()

    monkeypatch.setattr(orchestrator, "read_shared_stores", counted_read)

    store = PermissionStore()
    view = PermissionConfig(orchestrator)
    manager = ToolManager(
        lambda: view.config,
        defer_mcp=True,
        cwd=tmp_path,
        harness_files=HarnessFilesManager().for_session(tmp_path),
        permission_getter=store.get_tool_permission,
    )
    resolver = UnifiedPermissionResolver(
        manager, store, orchestrator, permission_config=view
    )
    remembered = RememberedApprovals(
        store=lambda: store,
        config=lambda: orchestrator,
        now=lambda: 1_000,
        tool_defaults=resolver.default_tool_config,
    )
    view.on_read(remembered.config_read)

    asked = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert asked.decision == "ask"
    assert reads == 0

    record = await resolver.grant(
        "file_system.bash",
        [RequiredPermission.model_validate(p) for p in asked.required_permissions],
        permanent=True,
    )
    call = ApprovedCall(
        "s1", *exact_call_key("file_system.bash", {"command": "npm test"})
    )
    store.remember_call(call)
    await remembered.remember(
        replace(record, calls=(call,)), tool_name="file_system.bash", scopes=_NPM
    )

    covered = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert covered.decision == "allow"
    assert covered.call_remembered_by == {"s1"}
    assert reads == 0

    # Settings removes the rule and reloads the orchestrator.
    _write_tools(config_dir, {"bash": {"allowlist": []}})
    await orchestrator.reload()

    after = await resolver.resolve("file_system.bash", {"command": "npm test"})
    assert reads == 0
    assert after.decision == "ask"
    assert after.call_remembered_by == frozenset()
