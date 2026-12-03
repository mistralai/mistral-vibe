"""What a session remembers from approval answers, and taking it back.

A session answer lives in the session's permission store, with the exact call
smart approve asked about, which the runtime reads through the permission
resolver and never keeps itself. An "always" answer
lives in the writable config layer alone, as a rule there: every allowlist
pattern beyond the tool's defaults, and every tool allowed "always", is listed
and revocable there, whoever wrote it. An edit there is the whole truth.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import hashlib
import json
import time
from typing import Any
import uuid

from vibe.app_server._approval_permissions import escaped_subject
from vibe.app_server._unified_permissions import GrantRecord, SavedGrant
from vibe.app_server.models import GrantScope, GrantScopeKind
from vibe.app_server.protocol import (
    RememberedApproval,
    RememberedApprovalLifetime,
    RememberedApprovalRevokeFailure,
    RememberedApprovalsRevokeResponse,
    RevokeFailureReason,
)
from vibe.core.config import VibeConfigSchema
from vibe.core.config.layers._base import BaseTomlConfigLayer
from vibe.core.config.layers.user import UserConfigLayer
from vibe.core.config.orchestrator import ConfigOrchestrator
from vibe.core.config.patch import RemoveOperationPatch
from vibe.core.tools.base import BaseToolConfig
from vibe.core.tools.models import ToolPermission
from vibe.core.tools.permissions import PermissionStore
from vibe.observability.logging import logger

_REVOKE_REASON = "Revoke a remembered approval"


@dataclass(slots=True)
class _SessionEntry:
    id: str
    tool_name: str
    scopes: list[GrantScope]
    granted_at: int
    record: GrantRecord


@dataclass(slots=True)
class _AlwaysAnswer:
    """An "always" answer, for the config rules it saved that it still speaks for.

    ``id`` names the whole answer, as its reply does: revoking it revokes every
    rule it saved. The part the config could not take, kept in the session, is
    listed under ``kept_id``. The call it approved goes with its rules.
    """

    id: str
    kept_id: str
    tool_name: str
    scopes: list[GrantScope]
    granted_at: int
    rules: list[SavedGrant]
    # Listed with the prompt's scopes only when they describe its one rule.
    one_rule: bool
    # What the config could not take, kept in the store instead.
    held: GrantRecord
    # ``time.monotonic_ns()`` when recorded: a read begun earlier cannot see
    # its rules, so it never lets go of them.
    recorded_at: int
    # The ``permission`` each tool had before this answer set it to "always".
    replaced: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _View:
    """The config and store one list or revoke reads and writes throughout."""

    config: ConfigOrchestrator[VibeConfigSchema]
    store: PermissionStore
    # The writable layer could not be read, so which rules it holds is unknown.
    unreadable: bool = False
    removed: list[SavedGrant] = field(default_factory=list)


class RememberedApprovals:
    """This session's remembered approvals, as the list and revoke show them.

    ``config_read`` runs from a permission check, outside ``_lock``, while a
    list or revoke may hold it across awaits. So every change to ``_always``
    is synchronous and idempotent, and code that awaits checks again after.
    """

    def __init__(
        self,
        *,
        store: Callable[[], PermissionStore],
        config: Callable[[], ConfigOrchestrator[VibeConfigSchema]],
        now: Callable[[], int],
        tool_defaults: Callable[[str], BaseToolConfig],
    ) -> None:
        self._store = store
        self._config = config
        self._now = now
        self._tool_defaults = tool_defaults
        self._entries: list[_SessionEntry] = []
        self._always: list[_AlwaysAnswer] = []
        self._revoked: set[str] = set()
        # The config rule behind each permanent id listed so far.
        self._rules: dict[str, SavedGrant] = {}
        self._lock = asyncio.Lock()

    async def remember(
        self, record: GrantRecord, *, tool_name: str, scopes: Sequence[GrantScope]
    ) -> RememberedApproval | None:
        """Record one remembering answer, and return the entry it added.

        An answer that saved config rules returns the first of them, with the
        answer's own scopes.
        """
        if record.empty:
            return None
        if not record.saved:
            entry = _SessionEntry(
                id=uuid.uuid4().hex,
                tool_name=tool_name,
                scopes=list(scopes),
                granted_at=self._now(),
                record=record,
            )
            self._entries.append(entry)
            return _session_approval(entry)
        answer = _AlwaysAnswer(
            id=uuid.uuid4().hex,
            kept_id=uuid.uuid4().hex,
            tool_name=tool_name,
            scopes=list(scopes),
            granted_at=self._now(),
            rules=list(record.saved),
            one_rule=len(record.saved) == 1,
            held=GrantRecord(
                rules=record.rules,
                tool_permissions=record.tool_permissions,
                calls=record.calls,
            ),
            replaced=dict(record.replaced_permissions),
            recorded_at=time.monotonic_ns(),
        )
        self._always.append(answer)
        config = self._config()
        layer = self._layer(record.layer or config.writable_layer_name, config)
        approval = self._permanent(answer.rules[0], answer, _file_of(layer))
        # The same rule saved again is a new grant, whatever became of the last.
        self._revoked.difference_update(_rule_id(rule) for rule in answer.rules)
        # The reply describes the whole answer, and revoking it revokes it all.
        return approval.model_copy(update={"id": answer.id, "scopes": answer.scopes})

    async def store_replaced(self) -> None:
        """Unlist every session answer: the new store holds none of the old
        one's rules or calls.

        Config rules stay listed for as long as the writable layer holds them,
        and an "always" answer stays, so its reply id still revokes them; only
        what it held in the old store is gone. A list or revoke already running
        ends first, on the config and store it began with.
        """
        # Taken at the move: an answer given while the lock is awaited went to
        # the new store and stays.
        dropped, self._entries = self._entries, []
        self._revoked.update(entry.id for entry in dropped)
        for answer in list(self._always):
            answer.held = GrantRecord()
            self._revoked.add(answer.kept_id)
        async with self._lock:
            pass

    async def saved_rules_revoked(self, rules: Sequence[SavedGrant]) -> None:
        """Let go of ``rules``, revoked from the config by another session:
        this session's answers that saved one no longer speak for it, nor for
        the calls they approved.
        """
        async with self._lock:
            store = self._store()
            for rule in rules:
                self._rule_revoked(rule, store)

    def config_read(self, config: VibeConfigSchema, read_at: int) -> None:
        """Let go of this session's answers' rules ``config`` no longer holds.

        Called with the config files as a permission check read them, begun at
        ``read_at`` (``time.monotonic_ns()``), so an answer whose rule was
        removed outside the session stops allowing its calls before the next
        one is decided.
        """
        present = _rules_in(
            config.tools, self._tool_defaults, kept=self._replaced_permission
        )
        self._rules_left(set(present), self._store(), read_at)

    def revoked(self, approval_id: str) -> bool:
        return approval_id in self._revoked

    async def list(self) -> list[RememberedApproval]:
        async with self._lock:
            return await self._list(self._view())

    async def revoke(
        self,
        *,
        ids: Sequence[str] | None = None,
        lifetime: RememberedApprovalLifetime | None = None,
    ) -> RememberedApprovalsRevokeResponse:
        response, _, _ = await self.revoke_reporting(ids=ids, lifetime=lifetime)
        return response

    async def revoke_reporting(
        self,
        *,
        ids: Sequence[str] | None = None,
        lifetime: RememberedApprovalLifetime | None = None,
    ) -> tuple[
        RememberedApprovalsRevokeResponse, list[RememberedApproval], list[SavedGrant]
    ]:
        """Revoke, and also return the listed entries the request reached and
        the config rules it removed.
        """
        async with self._lock:
            view = self._view()
            listed = await self._list(view)
            if lifetime is not None:
                ids = [entry.id for entry in listed if entry.lifetime is lifetime]
            by_id = {entry.id: entry for entry in listed}
            revoked: list[str] = []
            failed: list[RememberedApprovalRevokeFailure] = []
            # The listed rules an answer's own id reached.
            touched: list[RememberedApproval] = []
            answers = {answer.id: answer for answer in self._always}
            for approval_id in dict.fromkeys(ids or ()):
                entry = by_id.get(approval_id)
                answer = answers.get(approval_id)
                if answer is not None:
                    reached = {_rule_id(rule) for rule in answer.rules}
                    touched.extend(e for e in listed if e.id in reached)
                    done = await self._revoke_answer(answer, view)
                elif entry is None:
                    # An entry already gone is as revoked as the caller asked,
                    # unless it is a config rule the unread config may still hold.
                    done = not (
                        view.unreadable and approval_id.startswith(_RULE_ID_PREFIX)
                    )
                else:
                    done = await self._revoke(entry, view)
                if done:
                    revoked.append(approval_id)
                    self._revoked.add(approval_id)
                    continue
                failed.append(
                    RememberedApprovalRevokeFailure(
                        id=approval_id, reason=RevokeFailureReason.CONFIG_WRITE_FAILED
                    )
                )
            response = RememberedApprovalsRevokeResponse(
                revoked=revoked, failed=failed, approvals=await self._list(view)
            )
            reached = {*revoked, *(failure.id for failure in failed)}
            reached_entries = [entry for entry in listed if entry.id in reached]
            reached_entries.extend(e for e in touched if e not in reached_entries)
            return response, reached_entries, view.removed

    def _view(self) -> _View:
        return _View(config=self._config(), store=self._store())

    async def _list(self, view: _View) -> list[RememberedApproval]:
        listed = await self._saved_rules(view)
        listed.extend(_session_approval(entry) for entry in self._entries)
        listed.extend(
            _kept_approval(answer)
            for answer in self._always
            # The call it approved goes with its rules, never listed apart.
            if answer.held.rules or answer.held.tool_permissions
        )
        listed.sort(
            key=lambda entry: (entry.granted_at is None, -(entry.granted_at or 0))
        )
        return listed

    async def _saved_rules(self, view: _View) -> list[RememberedApproval]:
        layer = self._layer(view.config.writable_layer_name, view.config)
        if layer is None:
            return []
        file = _file_of(layer)
        answers = {rule: answer for answer in self._always for rule in answer.rules}
        read_at = time.monotonic_ns()
        try:
            data = (await layer.load(force=True)).model_dump()
        except Exception:
            logger.warning("Failed to read %s", layer.name, exc_info=True)
            view.unreadable = True
            # Unknown is not gone: the rules this session saved are still in the
            # config it last read, which still decides its calls.
            return [
                self._permanent(rule, answer, file) for rule, answer in answers.items()
            ]
        tools = data.get("tools")
        rules = _rules_in(
            tools if isinstance(tools, dict) else {},
            self._tool_defaults,
            kept=self._replaced_permission,
        )
        self._rules_left(set(rules), view.store, read_at)
        answers = {rule: answer for answer in self._always for rule in answer.rules}
        return [self._permanent(rule, answers.get(rule), file) for rule in rules]

    def _permanent(
        self, rule: SavedGrant, answer: _AlwaysAnswer | None, file: str | None
    ) -> RememberedApproval:
        approval_id = _rule_id(rule)
        self._rules[approval_id] = rule
        own_scopes = [saved_rule_scope(rule)]
        if answer is None:
            return RememberedApproval(
                id=approval_id,
                lifetime=RememberedApprovalLifetime.PERMANENT,
                scopes=own_scopes,
                tool_name=rule.tool_name,
                config_file=file,
            )
        return RememberedApproval(
            id=approval_id,
            lifetime=RememberedApprovalLifetime.PERMANENT,
            scopes=answer.scopes if answer.one_rule else own_scopes,
            tool_name=answer.tool_name,
            config_file=file,
            granted_at=answer.granted_at,
        )

    async def _revoke(self, approval: RememberedApproval, view: _View) -> bool:
        if approval.lifetime is RememberedApprovalLifetime.SESSION:
            entry = next((e for e in self._entries if e.id == approval.id), None)
            if entry is not None:
                self._entries.remove(entry)
                self._let_go(entry.record, view.store)
            answer = next((a for a in self._always if a.kept_id == approval.id), None)
            if answer is not None:
                self._let_go_of_session(answer, view.store)
            return True
        rule = self._rules[approval.id]
        if view.unreadable or not await self._remove_from_config(rule, view.config):
            return False
        view.removed.append(rule)
        self._rule_revoked(rule, view.store)
        return True

    async def _revoke_answer(self, answer: _AlwaysAnswer, view: _View) -> bool:
        """Revoke every rule ``answer`` saved, as its reply's id asks."""
        if view.unreadable:
            return False
        for rule in list(answer.rules):
            # Left the config while an earlier rule was written: not the
            # answer's any more, even if written back by hand.
            if rule not in answer.rules:
                continue
            if not await self._remove_from_config(rule, view.config):
                return False
            view.removed.append(rule)
            self._rule_revoked(rule, view.store)
        # An answer whose rules all left on their own is revoked already.
        self._let_go_of_session(answer, view.store)
        return True

    def _rule_revoked(self, rule: SavedGrant, store: PermissionStore) -> None:
        """The answers that saved ``rule`` no longer speak for it, and let go of
        what else they hold: the call they approved, and what the config could
        not take.
        """
        for answer in [answer for answer in self._always if rule in answer.rules]:
            answer.rules.remove(rule)
            self._let_go_of_session(answer, store)
            if not answer.rules:
                self._always.remove(answer)
                self._revoked.update((answer.id, answer.kept_id))

    def _rules_left(
        self, present: set[SavedGrant], store: PermissionStore, read_at: int
    ) -> None:
        """A rule gone from the config, however it went, is revoked here too."""
        gone = {
            rule
            for answer in self._always
            if answer.recorded_at < read_at
            for rule in answer.rules
            if rule not in present
        }
        for rule in gone:
            self._rule_revoked(rule, store)

    def _let_go_of_session(self, answer: _AlwaysAnswer, store: PermissionStore) -> None:
        held, answer.held = answer.held, GrantRecord()
        self._let_go(held, store)

    def _let_go(self, record: GrantRecord, store: PermissionStore) -> None:
        for rule in record.rules:
            store.remove_rule(rule)
        held = [
            *(entry.record for entry in self._entries),
            *(answer.held for answer in self._always),
        ]
        still_held = {name for other in held for name in other.tool_permissions}
        for name in record.tool_permissions:
            if name not in still_held:
                store.clear_tool_permission(name)
        calls_held = {call for other in held for call in other.calls}
        for call in record.calls:
            if call not in calls_held:
                store.forget_call(call)

    async def _remove_from_config(
        self, rule: SavedGrant, config: ConfigOrchestrator[VibeConfigSchema]
    ) -> bool:
        replaced = self._replaced_permission(rule)
        if replaced is not None:
            failures = (
                await config.mutate_field(
                    f"/tools/{rule.tool_name}/permission",
                    lambda _: replaced,
                    _REVOKE_REASON,
                )
            ).failures
        elif rule.pattern is None:
            failures = await config.apply_patch(
                [
                    RemoveOperationPatch(
                        path=f"/tools/{rule.tool_name}/permission",
                        target_layer_name=config.writable_layer_name,
                    )
                ],
                reason=_REVOKE_REASON,
            )
        else:
            pattern = rule.pattern
            failures = []
            # "Always allow" adds to ``allowlist_extra``; a hand-written rule may
            # sit in ``allowlist``. A key without the pattern is not written.
            for key in ("allowlist_extra", "allowlist"):
                failures = (
                    await config.mutate_field(
                        f"/tools/{rule.tool_name}/{key}",
                        lambda saved: [item for item in saved or () if item != pattern],
                        _REVOKE_REASON,
                        default=[],
                    )
                ).failures
                if failures:
                    break
        if failures:
            logger.warning(
                "Failed to revoke a remembered approval for %s: %s",
                rule.tool_name,
                failures[0],
            )
            return False
        return True

    def _replaced_permission(self, rule: SavedGrant) -> str | None:
        """What this session's latest answer still saving ``rule`` overwrote."""
        if rule.pattern is not None:
            return None
        for answer in reversed(self._always):
            if rule in answer.rules:
                return answer.replaced.get(rule.tool_name)
        return None

    def _layer(self, name: str, config: ConfigOrchestrator[VibeConfigSchema]) -> Any:
        try:
            return config.get_layer(name)
        except KeyError:
            # A config without a layer stack writes to the user file.
            return UserConfigLayer() if name == UserConfigLayer.NAME else None


def _session_approval(entry: _SessionEntry) -> RememberedApproval:
    return RememberedApproval(
        id=entry.id,
        lifetime=RememberedApprovalLifetime.SESSION,
        scopes=entry.scopes,
        tool_name=entry.tool_name,
        granted_at=entry.granted_at,
    )


def _kept_approval(answer: _AlwaysAnswer) -> RememberedApproval:
    return RememberedApproval(
        id=answer.kept_id,
        lifetime=RememberedApprovalLifetime.SESSION,
        scopes=[
            *(
                GrantScope(
                    kind=GrantScopeKind.PERMISSION,
                    subject=escaped_subject(rule.session_pattern),
                )
                for rule in answer.held.rules
            ),
            *(
                GrantScope(kind=GrantScopeKind.TOOL, subject=escaped_subject(name))
                for name in answer.held.tool_permissions
            ),
        ],
        tool_name=answer.tool_name,
        granted_at=answer.granted_at,
    )


def _rules_in(
    tools: Mapping[str, Any],
    tool_defaults: Callable[[str], BaseToolConfig],
    *,
    kept: Callable[[SavedGrant], str | None] = lambda _rule: None,
) -> list[SavedGrant]:
    """The "always" rules of a config's ``tools`` section, defaults left out.

    ``kept`` names a tool whose default is "always" but whose permission an
    answer replaced: that one is listed all the same.
    """
    rules: list[SavedGrant] = []
    for tool_name, tool in tools.items():
        if not isinstance(tool, Mapping):
            continue
        defaults = tool_defaults(tool_name)
        patterns = [
            pattern
            for key in ("allowlist_extra", "allowlist")
            if isinstance(listed := tool.get(key), list)
            for pattern in listed
        ]
        rules.extend(
            SavedGrant(tool_name, pattern)
            for pattern in dict.fromkeys(patterns)
            if isinstance(pattern, str) and pattern not in defaults.allowlist
        )
        whole_tool = SavedGrant(tool_name, None)
        if tool.get("permission") == ToolPermission.ALWAYS.value and (
            defaults.permission is not ToolPermission.ALWAYS
            or kept(whole_tool) is not None
        ):
            rules.append(whole_tool)
    return rules


def _file_of(layer: object) -> str | None:
    return str(layer.file_path) if isinstance(layer, BaseTomlConfigLayer) else None


def saved_rule_scope(rule: SavedGrant) -> GrantScope:
    if rule.pattern is None:
        return GrantScope(
            kind=GrantScopeKind.TOOL, subject=escaped_subject(rule.tool_name)
        )
    return GrantScope(
        kind=GrantScopeKind.PERMISSION, subject=escaped_subject(rule.pattern)
    )


_RULE_ID_PREFIX = "config-"


def _rule_id(rule: SavedGrant) -> str:
    key = json.dumps([rule.tool_name, rule.pattern])
    digest = hashlib.sha1(key.encode(), usedforsecurity=False).hexdigest()[:16]
    return f"{_RULE_ID_PREFIX}{digest}"


__all__ = ["RememberedApprovals", "saved_rule_scope"]
