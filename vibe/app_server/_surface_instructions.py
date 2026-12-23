"""The part of the Vibe Code prompt that depends on the client.

The harness SDK owns each prompt variant's text and keeps it free of anything
client-specific. The app server knows which client opened the session, so it
appends the block that says where the model's text is displayed and how to
format it there.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Literal

from vibe.utils import AgentEntrypoint

type ClientSurface = Literal["cli", "desktop", "neutral"]


def client_surface(entrypoint: AgentEntrypoint) -> ClientSurface:
    """The surface whose block a session's prompt ends with.

    The terminal UI and Vibe Desktop each get their own. ACP editors, headless
    runs and unidentified clients render the text in ways Vibe does not know,
    so they get the neutral block. Core holds its prompt for the Session's
    life, so a session resumed on another surface keeps the block it started
    with.
    """
    match entrypoint:
        case "cli":
            return "cli"
        case "desktop":
            return "desktop"
        case "acp" | "vscode" | "programmatic" | "unknown":
            return "neutral"


def with_surface_instructions(
    instructions: str,
    *,
    variant: str | None,
    surface: ClientSurface,
    loadable_skills: Collection[str],
    final_message: bool,
) -> str:
    """Append ``surface``'s block to the product prompt of ``variant``.

    ``variant`` is ``None`` for a behavior no variant names, such as one
    GrowthBook sends: it takes the default layout. ``loadable_skills`` are the
    names the session's ``skill`` tool can load: the block points only to
    those, so a session started without a plugin, or without the tool, is
    never told to load a skill it does not have. ``final_message`` adds the
    final-message paragraph, while its experiment rolls out.
    """
    layout = (
        _DEFAULT_LAYOUT
        if variant is None
        else _VARIANT_LAYOUTS.get(variant, _DEFAULT_LAYOUT)
    )
    block = _surface_block(surface, layout, loadable_skills, final_message)
    return f"{instructions}\n\n{block}"


@dataclass(frozen=True, slots=True)
class _VariantLayout:
    """How a prompt variant takes its surface block.

    ``heading_level`` nests the block in the variant's own outline: inside its
    overridable defaults where it has them, so the block keeps their rank.
    ``carries_response_format`` is whether the variant asks for a response
    format and the surface's formatting rules that come
    with it. A variant that never asked for them does not gain them. Desktop's
    rendering rules describe what the chat panel can show, so every variant
    gets them there.
    """

    heading_level: int
    carries_response_format: bool


_DEFAULT_LAYOUT = _VariantLayout(heading_level=3, carries_response_format=True)

# Keyed by the harness SDK's variant names; a test keeps the two sets equal.
# A variant name neither knows takes the default layout, as the SDK falls back
# to its default variant's text.
_VARIANT_LAYOUTS: dict[str, _VariantLayout] = {
    "cli": _DEFAULT_LAYOUT,
    "cli_2026-07_v2": _DEFAULT_LAYOUT,
    "cli_2026-08_v3": _VariantLayout(heading_level=1, carries_response_format=False),
    "cli_ml4_2026-10_v2": _VariantLayout(
        heading_level=3, carries_response_format=False
    ),
}

_HEADINGS: dict[ClientSurface, str] = {
    "cli": "Surface: Vibe CLI",
    "desktop": "Surface: Vibe Desktop",
    "neutral": "Surface: unspecified client",
}

_DISPLAY: dict[ClientSurface, str] = {
    "cli": (
        "Text you output outside of tool use is displayed to the user as"
        " GitHub-flavored markdown in a terminal."
    ),
    "desktop": (
        "Text you output outside of tool use is rendered as GitHub-flavored"
        " markdown in a desktop chat panel with a proportional font, not in a"
        " terminal."
    ),
    "neutral": (
        "Text you output outside of tool use is displayed by a client whose"
        " rendering is unknown: an editor panel, a terminal, or another program."
        " Write portable GitHub-flavored markdown that reads well rendered or as"
        " plain text."
    ),
}

# Any client may hide the text written before the last tool call, such as the
# CLI's "Worked for" group (`collapse_turn_details`) or `vibe -p --output
# text`, which prints only the final message. Every surface and every variant
# gets this paragraph for that reason.
_FINAL_MESSAGE = (
    "**Final message.** The client may fold the text you write before your"
    " last tool call into a collapsed group of work steps, or show only your"
    " final message. Write that final message after your last tool call, as an"
    " answer that stands on its own: the outcome, and anything the user must"
    " know or decide. Carry into it what the user needs from your own earlier"
    " messages in the turn, even if you already wrote it there."
)

_RESPONSE_FORMAT_OPENING = (
    "**Response format.** Default to concise prose. Use structure only when it"
    " makes the answer easier to read, such as a hierarchy, a comparison or a"
    " multi-step flow."
)

_RESPONSE_FORMATS: dict[ClientSurface, str] = {
    "cli": f"""\
{_RESPONSE_FORMAT_OPENING}

- Tree / hierarchy → `├── └──`
- Comparison / options → markdown table
- Flow → `A → B → C`
- Code reference → `path/to/file.py:42` then a fenced block""",
    "desktop": _RESPONSE_FORMAT_OPENING,
    "neutral": f"""\
{_RESPONSE_FORMAT_OPENING}

- Hierarchy → nested list
- Comparison / options → markdown table
- Flow → `A → B → C`
- Code reference → `path/to/file.py:42` then a fenced block""",
}

_DESKTOP_IDENTITY = """\
You are running in Vibe Desktop, Mistral Vibe's desktop app, not in the Vibe CLI. When the user asks about Vibe itself (how to do something, a setting, a command), answer for the desktop app:

- Desktop runs the same agent as the CLI, but has no CLI flags, and its composer takes only the `/compact` and `/goal` slash commands. Do not tell the user to run `vibe`, pass a flag, or type another CLI command unless they ask about the CLI.
{skill_pointers}- If you do not know how the desktop app exposes something, say so and give the config file equivalent. Do not invent menus, settings pages, or shortcuts."""

_DESKTOP_RENDERING = """\
- Comparison / options → markdown table.
- Hierarchy → nested list. Put a file tree in a fenced `text` block; never use box-drawing characters in prose.
- Flow → `A → B → C`. Only when a flow is too complex for one line, use a fenced `mermaid` flowchart; invalid syntax shows an error instead of a diagram.
- Code reference → `path/to/file.py:42`, then a fenced block with a language tag when the code matters.
- Put shell variables and other `$` text in inline code: bare `$…$` renders as math.
- Raw HTML (except `<br>`) shows as literal text. Do not use it.

Diffs, command output, tool calls, and the todo list have their own views. Do not restate them: quote only the lines that matter, and say what changed and why."""


# Each sentence names a skill, and is left out when the session cannot load it.
_DESKTOP_SKILL_POINTERS = (
    (
        "desktop:desktop",
        "The `desktop:desktop` skill says what the desktop app supports and what it does not; load it before answering how to do something in the app.",
    ),
    (
        "vibe:vibe",
        "The `vibe:vibe` skill covers what every Vibe app shares: config files, skills, agents, hooks, MCP servers, and plugins.",
    ),
)


def _desktop_identity(loadable_skills: Collection[str]) -> str:
    pointers = " ".join(
        sentence
        for skill, sentence in _DESKTOP_SKILL_POINTERS
        if skill in loadable_skills
    )
    return _DESKTOP_IDENTITY.format(
        skill_pointers=f"- {pointers}\n" if pointers else ""
    )


def _surface_block(
    surface: ClientSurface,
    layout: _VariantLayout,
    loadable_skills: Collection[str],
    final_message: bool,
) -> str:
    sections = [f"{'#' * layout.heading_level} {_HEADINGS[surface]}"]
    if surface == "desktop":
        sections.append(_desktop_identity(loadable_skills))
    sections.append(_DISPLAY[surface])
    if final_message:
        sections.append(_FINAL_MESSAGE)
    if layout.carries_response_format:
        sections.append(_RESPONSE_FORMATS[surface])
    if surface == "desktop":
        sections.append(_DESKTOP_RENDERING)
    return "\n\n".join(sections)
