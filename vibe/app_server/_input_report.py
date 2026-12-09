"""What one user input reached, sent once Core took the input: the plugins it
mentions and the skills it runs by ``/name``. Counts, sources and registry ids
only, never a skill's or a plugin's name.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Literal

from vibe.app_server._skill_invocation import invoked_skill_names, leading_skill_name
from vibe.app_server._skills import skill_identity

if TYPE_CHECKING:
    from vibe.app_server._plugin_mention import PluginMentionReport
    from vibe.app_server.models import SkillSummary
    from vibe.core.skills.models import SkillSource

type SkillTrigger = Literal["command", "mention"]


@dataclass(frozen=True, slots=True)
class SkillCall:
    """A skill a user message runs, for ``vibe.skill.called``: by its leading
    ``/name`` command or by a ``/name`` mention in the text.
    """

    name: str
    """The skill's name, to follow a queued message's rewrites; never sent."""
    trigger: SkillTrigger
    source: SkillSource
    skill_id: str | None
    """The shared skill's registry id; shared skills only."""

    def properties(self) -> dict[str, object]:
        properties: dict[str, object] = {
            "trigger": self.trigger,
            "skill_source": self.source.value,
        }
        if self.skill_id is not None:
            properties["skill_id"] = self.skill_id
        return properties


def skill_calls(
    text: str, invoked: Sequence[tuple[str, object]], skills: Sequence[SkillSummary]
) -> tuple[SkillCall, ...]:
    """The calls among the ``invoked`` skills, each named with what loads it,
    that ``text`` names. A skill a mentioned plugin chose is not typed:
    ``vibe.plugin_mention.resolved`` counts it.
    """
    typed = invoked_skill_names(text)
    leading = leading_skill_name(text)
    calls: list[SkillCall] = []
    for name, _loads in invoked:
        source, skill_id = skill_identity(skills, name)
        folded = name.casefold()
        if source is None or folded not in typed:
            continue
        trigger: SkillTrigger = "command" if folded == leading else "mention"
        calls.append(
            SkillCall(name=name, trigger=trigger, source=source, skill_id=skill_id)
        )
    return tuple(calls)


@dataclass(frozen=True, slots=True)
class InputReport:
    """The events one user input sends once Core took it."""

    plugin_mention: PluginMentionReport | None = None
    skill_calls: tuple[SkillCall, ...] = ()

    def events(self) -> list[tuple[str, dict[str, object]]]:
        mention = (
            [("vibe.plugin_mention.resolved", self.plugin_mention.properties())]
            if self.plugin_mention is not None
            else []
        )
        calls = [("vibe.skill.called", call.properties()) for call in self.skill_calls]
        return mention + calls


class QueuedSkillCalls:
    """The skills each queued message reported, by queue item id, so a rewrite
    of the message, a replacement or a saved edit, reports only the skills it
    adds. Held in memory: a rewrite after a restart reports its skills again.
    """

    def __init__(self) -> None:
        self._reported: dict[str, frozenset[str]] = {}

    def added(
        self, report: InputReport, *, item: str | None, rewrites: str | None = None
    ) -> InputReport:
        """``report`` of the queued message ``item``, which rewrites the message
        ``rewrites``, keeping only the skills neither reported, however the text
        runs them now. A message without an item id cannot be followed: its
        report stays whole.
        """
        if item is None:
            return report
        reported = self._reported.get(item, frozenset())
        if rewrites is not None:
            reported |= self._reported.pop(rewrites, frozenset())
        calls = tuple(call for call in report.skill_calls if call.name not in reported)
        if seen := reported | {call.name for call in calls}:
            self._reported[item] = seen
        return replace(report, skill_calls=calls)
