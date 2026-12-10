"""User-mentioned plugins: an ``@plugin`` chip the client sends as a marker.

A client records each plugin the user picked as a ``vibe.plugin_mention`` block
in ``userDisplayContent``; the text carries no syntax for it, so no file or
skill name can be mistaken for one. For that request the adapter appends one
hint per mentioned plugin that is on, naming the plugin's skills and tools. A
plugin with exactly one skill the user may invoke gets that skill loaded too,
as ``/plugin:skill`` would.

The hint is user content Core stores like any other, so public projections
recognize it again and leave only the literal prompt and the marker.
"""

from __future__ import annotations

from collections.abc import Collection, Container, Mapping, Sequence
from dataclasses import dataclass
import html
import re
from typing import TYPE_CHECKING, Literal

from pydantic import JsonValue

from vibe.app_server._skill_invocation import public_session_preview
from vibe.core.skills.models import SkillScope
from vibe.user_content import UserDisplayContent

if TYPE_CHECKING:
    from vibe.app_server._plugins import SessionPlugins
    from vibe.core.plugins import InstalledPlugin
    from vibe.core.skills.models import SkillInfo

PLUGIN_MENTION_DISPLAY_BLOCK = "vibe.plugin_mention"

# How input that mentions a plugin arrived, for ``vibe.plugin_mention.resolved``:
# a turn, a steer, or a queue entry added, edited or replaced.
type PluginMentionInputKind = Literal[
    "turn", "steer", "queued", "queue_edit", "queue_replace"
]

_HINT_OPENING = '<plugin_mention name="'
_HINT_CLOSING = "</plugin_mention>"
# The plugin writes the text inside a hint; its own closing tag would end the
# hint early, and what follows would read as the user's.
_CLOSING_IN_TEXT = re.compile(r"</(plugin_mention)", re.IGNORECASE)
_MAX_LISTED_SKILLS = 30
_MAX_LISTED_TOOLS = 20


@dataclass(frozen=True, slots=True)
class MentionedPlugin:
    """One plugin the user mentioned, as the session runs it.

    ``skills`` holds only the plugin's skills the session serves a body for.
    """

    name: str
    display_name: str
    skills: Mapping[str, SkillInfo]
    tools: Mapping[str, Sequence[str]]
    """Each MCP server or connector of the plugin, with the tools it serves."""
    builtin: bool = False
    """Vibe ships it: telemetry counts these apart from the user's own."""

    @property
    def selected_skill(self) -> str | None:
        """The skill to load directly: the plugin's only user-invocable one."""
        invocable = [
            name for name, skill in self.skills.items() if skill.user_invocable
        ]
        return invocable[0] if len(invocable) == 1 else None


def plugin_mention_names(display: UserDisplayContent | None) -> list[str]:
    """Plugin names the user mentioned, in order, without repeats."""
    if display is None:
        return []
    names: list[str] = []
    for block in display.content:
        if block.get("type") != PLUGIN_MENTION_DISPLAY_BLOCK:
            continue
        name = block.get("name")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


def plugin_mention_aliases(
    display: UserDisplayContent | None, plugins: SessionPlugins
) -> frozenset[str]:
    """The ``@`` words a client may write for the mentioned plugins, casefolded.

    Clients write the plugin's name or display name after ``@`` in the text,
    so a file lookup skips these words: a workspace file named like the plugin
    is not what the user picked.
    """
    names = plugin_mention_names(display)
    if not names:
        return frozenset()
    display_names = {
        plugin.descriptor.name: plugin.descriptor.display_name
        for plugin in plugins.materialized.resolution.installed
    }
    aliases = {name.casefold() for name in names}
    for name in names:
        if shown := _one_line(display_names.get(name) or ""):
            # Whole, as a quoted ``@"Design Studio"`` reads; first word, as an
            # unquoted ``@Design Studio`` reads.
            aliases |= {shown.casefold(), shown.split()[0].casefold()}
    return frozenset(aliases)


def mentionable_plugin_names(plugins: SessionPlugins) -> frozenset[str]:
    """The plugins a mention reaches: on, not colliding, installed."""
    return frozenset(
        plugin.descriptor.name
        for plugin in plugins.materialized.resolution.installed
        if plugin.status == "loaded"
    )


def mentioned_plugins(
    names: Sequence[str], plugins: SessionPlugins, served_skills: Container[str]
) -> list[MentionedPlugin]:
    """Resolve mentioned names against the session's plugins.

    A plugin that is off, collides, or is not installed adds nothing: the chip
    stays in the message, but the agent gets no hint for a plugin it cannot use.
    A skill the session serves no body for (turned off, rejected) is left out.
    """
    mentionable = mentionable_plugin_names(plugins)
    loaded = {
        plugin.descriptor.name: plugin
        for plugin in plugins.materialized.resolution.installed
        if plugin.descriptor.name in mentionable
    }
    # By the source's own names: the model sees a plugin's tools under names
    # the Runtime chooses, never the plugin catalogue's group names.
    tools_by_plugin: dict[str, dict[str, list[str]]] = {}
    for route in plugins.snapshot.tool_routes:
        tools_by_plugin.setdefault(route.plugin_name, {}).setdefault(
            route.source_id, []
        ).append(route.source_tool_name)
    resolved: list[MentionedPlugin] = []
    for name in names:
        plugin = loaded.get(name)
        if plugin is None:
            continue
        descriptor = plugin.descriptor
        resolved.append(
            MentionedPlugin(
                name=descriptor.name,
                display_name=_one_line(descriptor.display_name or "")
                or descriptor.name,
                skills={
                    skill_name: skill
                    for skill_name, skill in plugin.skills.items()
                    if skill_name in served_skills
                },
                tools=_plugin_sources(plugin, tools_by_plugin.get(descriptor.name, {})),
                builtin=descriptor.scope is SkillScope.BUILTIN,
            )
        )
    return resolved


@dataclass(frozen=True, slots=True)
class PluginMentionReport:
    """What one user input's plugin mentions reached, for
    ``vibe.plugin_mention.resolved``. Counts only: plugin and skill names are
    the user's own.
    """

    input_kind: PluginMentionInputKind
    mentioned: int
    dropped: int
    """Off, colliding or not installed: the agent got nothing."""
    hinted: int
    builtin: int
    skills_loaded: int
    """Skills a one-skill plugin loaded with the message."""
    message_id: str | None

    def properties(self) -> dict[str, object]:
        return {
            "input_kind": self.input_kind,
            "nb_plugins_mentioned": self.mentioned,
            "nb_plugins_dropped": self.dropped,
            "nb_plugins_hinted": self.hinted,
            "nb_builtin_plugins": self.builtin,
            "nb_skills_loaded": self.skills_loaded,
            "message_id": self.message_id,
        }


def plugin_mention_report(
    *,
    input_kind: PluginMentionInputKind,
    display: UserDisplayContent | None,
    plugins: Sequence[MentionedPlugin],
    hints: int,
    loaded_skills: Collection[str],
    message_id: str | None,
) -> PluginMentionReport | None:
    """None when the input mentions no plugin."""
    mentioned = len(plugin_mention_names(display))
    if not mentioned:
        return None
    loaded = {name.casefold() for name in loaded_skills}
    return PluginMentionReport(
        input_kind=input_kind,
        mentioned=mentioned,
        dropped=mentioned - len(plugins),
        hinted=hints,
        builtin=sum(plugin.builtin for plugin in plugins),
        skills_loaded=sum(
            skill.casefold() in loaded for skill in selected_plugin_skills(plugins)
        ),
        message_id=message_id,
    )


def selected_plugin_skills(plugins: Sequence[MentionedPlugin]) -> list[str]:
    """The skills to load directly, one per one-skill plugin."""
    return [skill for plugin in plugins if (skill := plugin.selected_skill)]


def plugin_hints(
    plugins: Sequence[MentionedPlugin], invoked: Collection[str]
) -> list[str]:
    """One hint per plugin; ``invoked`` names the skills riding the message.

    A plugin with no skill to list and no tool gets none: a note pointing at
    nothing would only mislead the model.
    """
    loaded = {name.casefold() for name in invoked}
    hints: list[str] = []
    for plugin in plugins:
        selected = plugin.selected_skill
        loaded_skill = (
            selected if selected is not None and selected.casefold() in loaded else None
        )
        if not _listed_skills(plugin, loaded_skill) and not plugin.tools:
            continue
        hints.append(render_plugin_hint(plugin, loaded_skill=loaded_skill))
    return hints


def render_plugin_hint(plugin: MentionedPlugin, *, loaded_skill: str | None) -> str:
    """The note the agent gets for one mentioned plugin, for that request.

    Lists the skills the model may load, and ``loaded_skill`` even when only
    the user may invoke it, since its body rides with the message.
    """
    lines = [
        f"The user selected the {plugin.display_name} plugin (`{plugin.name}`) "
        "for this request. Prefer its skills and tools over unrelated or "
        "built-in ones to complete it."
    ]
    # The loaded skill first, so the cap never hides it.
    skills = sorted(
        _listed_skills(plugin, loaded_skill), key=lambda item: item[0] != loaded_skill
    )
    if skills:
        lines.append("Skills (load the ones the request needs with the skill tool):")
        lines += [
            f"- `{name}`{' (loaded)' if name == loaded_skill else ''}: "
            f"{_one_line(skill.description)}"
            for name, skill in skills[:_MAX_LISTED_SKILLS]
        ]
        if (more := len(skills) - _MAX_LISTED_SKILLS) > 0:
            lines.append(f"- and {more} more; find them with the skill tool")
    if plugin.tools:
        # The Runtime names these tools itself (an ``mcp_``/``connector_``
        # prefix, a digest on a collision), so the note gives the names the
        # plugin declares and the model matches them with its tool search.
        lines.append(
            "Tools, by MCP server or connector (as the plugin names them; "
            "search your tools for these names):"
        )
        lines += [_tool_line(source, tools) for source, tools in plugin.tools.items()]
    body = _CLOSING_IN_TEXT.sub(r"&lt;/\1", "\n".join(lines))
    return f'{_HINT_OPENING}{html.escape(plugin.name)}">\n{body}\n{_HINT_CLOSING}'


def _tool_line(source: str, tools: Sequence[str]) -> str:
    if not tools:
        return f"- `{source}`"
    listed = ", ".join(f"`{tool}`" for tool in tools[:_MAX_LISTED_TOOLS])
    more = len(tools) - _MAX_LISTED_TOOLS
    return f"- `{source}`: {listed}" + (f", and {more} more" if more > 0 else "")


def _listed_skills(
    plugin: MentionedPlugin, loaded_skill: str | None
) -> list[tuple[str, SkillInfo]]:
    return [
        (name, skill)
        for name, skill in plugin.skills.items()
        if skill.model_invocable or name == loaded_skill
    ]


def is_plugin_hint(text: str) -> bool:
    """Whether a content block is a plugin hint the adapter appended."""
    return text.startswith(_HINT_OPENING) and text.rstrip().endswith(_HINT_CLOSING)


PLUGIN_HINT_META_KEY = "vibe.pluginHint"


def plugin_hint_block_meta() -> dict[str, JsonValue]:
    """Block metadata marking a target ``ContextMessage`` as a plugin hint."""
    return {PLUGIN_HINT_META_KEY: True}


def is_plugin_hint_blocks(blocks: Sequence[object]) -> bool:
    """Whether target context blocks carry the plugin-hint marker."""
    return any(
        isinstance(meta := getattr(b, "meta", None), dict)
        and meta.get(PLUGIN_HINT_META_KEY) is True
        for b in blocks
    )


def is_plugin_hint_context_entry(entry: object) -> bool:
    """Whether a queued input entry is a hidden plugin-hint context entry."""
    if getattr(entry, "role", None) != "context" or not (
        content := getattr(entry, "content", ())
    ):
        return False
    return all(
        getattr(b, "type", None) == "text"
        and isinstance(text := getattr(b, "text", None), str)
        and is_plugin_hint(text)
        for b in content
    )


def plugin_hint_indices(
    texts: Sequence[str | None], display: UserDisplayContent | None
) -> set[int]:
    """Indices of the blocks that are hints for plugins the message mentions."""
    if not plugin_mention_names(display):
        return set()
    return {
        index
        for index, text in enumerate(texts)
        if text is not None and is_plugin_hint(text)
    }


def public_user_preview(preview: str) -> str:
    """A Harness session preview without the adapter's plugin hints and
    skill payloads, which follow the typed prompt in that order.
    """
    return public_session_preview(_without_plugin_hints(preview))


def _without_plugin_hints(preview: str) -> str:
    """Cut at the first hint the adapter appended. Only the adapter's own
    shape counts: the opening tag, then its first sentence, or a preview
    truncated before that sentence ends. Hint markup the user typed stays.
    """
    at = preview.find(_HINT_OPENING)
    while at >= 0:
        rest = preview[at:]
        if _APPENDED_HINT.match(rest) or _TRUNCATED_HINT.fullmatch(rest):
            return preview[:at].rstrip()
        at = preview.find(_HINT_OPENING, at + 1)
    return preview


# The adapter's hint as a flattened preview shows it: the opening tag, then
# the sentence ``render_plugin_hint`` always writes first.
_APPENDED_HINT = re.compile(r'<plugin_mention name="[^"<>]*">\s+The user selected the ')
_TRUNCATED_HINT = re.compile(r'<plugin_mention name="[^"<>]*(?:">(?:\s+[^<]*)?)?…')


def _plugin_sources(
    plugin: InstalledPlugin, routed: Mapping[str, Sequence[str]]
) -> dict[str, list[str]]:
    """The plugin's servers and connectors, including one with no tool yet."""
    sources = {
        source: sorted(set(routed.get(source, ())))
        for source in (
            *(server.source_id for server in plugin.mcp_servers),
            *(connector.source_id for connector in plugin.connectors),
        )
    }
    sources.update(
        (source, sorted(set(tools)))
        for source, tools in routed.items()
        if source not in sources
    )
    return sources


def _one_line(text: str) -> str:
    return " ".join(text.split())


__all__ = [
    "PLUGIN_HINT_META_KEY",
    "PLUGIN_MENTION_DISPLAY_BLOCK",
    "MentionedPlugin",
    "PluginMentionInputKind",
    "PluginMentionReport",
    "is_plugin_hint",
    "is_plugin_hint_blocks",
    "is_plugin_hint_context_entry",
    "mentionable_plugin_names",
    "mentioned_plugins",
    "plugin_hint_block_meta",
    "plugin_hint_indices",
    "plugin_hints",
    "plugin_mention_aliases",
    "plugin_mention_names",
    "plugin_mention_report",
    "public_user_preview",
    "render_plugin_hint",
    "selected_plugin_skills",
]
