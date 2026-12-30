"""What the classifier is asked, and how its answer is read.

The classifier never sees the transcript or arbitrary tool results: only the
call, the user's latest request, the answers to questions asked since, and the
writable roots. Paths inside a writable root that is a source checkout are shown
relative to it.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum, auto
import json
from pathlib import Path
import re

from pydantic import JsonValue

_MAX_ARGS_CHARS = 3000
_MAX_USER_MESSAGE_CHARS = 2000

# The taxonomies the classifier prompt is contracted to emit.
_RISK_LEVELS = frozenset({"low", "medium", "high", "critical"})
_AUTHORIZATION_LEVELS = frozenset({"unknown", "low", "medium", "high"})
_AUTHORIZED_LEVELS = frozenset({"medium", "high"})


class ClassificationVerdict(StrEnum):
    ALLOW = auto()
    PROMPT = auto()
    ERROR = auto()


class ClassificationTier(StrEnum):
    """What settled a classified call, for telemetry."""

    SESSION = auto()
    FAST = auto()


@dataclass(frozen=True, slots=True)
class ClassificationRequest:
    tool_name: str
    args: Mapping[str, JsonValue]
    user_message: str | None
    recent_answers: Sequence[str]
    writable_roots: Sequence[str]
    project_roots: Sequence[str]
    """The writable roots that are source checkouts, shown by name."""
    delegated: bool = False
    """``user_message`` is a brief a parent or starter session wrote for its user."""
    resolved_path: str | None = None
    """Canonical path opened by a file tool, when the runtime resolved one."""


@dataclass(frozen=True, slots=True)
class Classification:
    verdict: ClassificationVerdict
    tier: ClassificationTier
    reason: str
    model: str | None = None
    latency_ms: float = 0.0
    risk_level: str | None = None
    user_authorization: str | None = None
    error: str | None = None
    error_type: str | None = None

    @property
    def user_authorized(self) -> bool:
        """The user asked for this specific action, so only a human can settle it.

        A missing level reads as unauthorized, keeping the conservative path.
        """
        return self.user_authorization in _AUTHORIZED_LEVELS


def parse_classification(
    text: str, *, model: str | None, latency_ms: float
) -> Classification:
    """Read the classifier's JSON answer; raise when it is not one."""
    content = _strip_code_fences(text)
    parsed = json.loads(content)
    if not isinstance(parsed, dict):
        raise TypeError("classifier response must be a JSON object")
    safe = parsed.get("safe", False)
    if not isinstance(safe, bool):
        raise TypeError("classifier 'safe' field must be a JSON boolean")
    risk_level = _taxonomy_value(parsed.get("risk_level"), _RISK_LEVELS)
    user_authorization = _taxonomy_value(
        parsed.get("user_authorization"), _AUTHORIZATION_LEVELS
    )
    return Classification(
        verdict=_verdict(safe, risk_level, user_authorization),
        tier=ClassificationTier.FAST,
        reason=str(parsed.get("reason", "")),
        model=model,
        latency_ms=latency_ms,
        risk_level=risk_level,
        user_authorization=user_authorization,
    )


def _verdict(
    safe: bool, risk_level: str | None, user_authorization: str | None
) -> ClassificationVerdict:
    """Apply the prompt's own outcome policy, rather than trusting ``safe`` alone.

    The classifier is probabilistic and its fields can contradict each other -- a
    ``safe: true`` alongside ``risk_level: critical`` is a response we have to assume
    we will see. Taking ``safe`` at face value would execute it. So the same policy
    the prompt states is re-applied here, where it fails closed: critical is never
    auto-approved, and high needs at least medium authorization. An absent level
    leaves ``safe`` to decide, which keeps older classifiers working unchanged.
    """
    if not safe:
        return ClassificationVerdict.PROMPT
    if risk_level == "critical":
        return ClassificationVerdict.PROMPT
    if risk_level == "high" and user_authorization not in _AUTHORIZED_LEVELS:
        return ClassificationVerdict.PROMPT
    return ClassificationVerdict.ALLOW


def under_delegation(result: Classification) -> Classification:
    """A delegated request is another session's words, not the user's: it never
    authorizes ``high``, and authorization from it never lets a high-risk call
    run on its own. Such a call goes the way of one the user did not authorize.
    """
    authorization = (
        "medium" if result.user_authorization == "high" else result.user_authorization
    )
    if result.verdict != ClassificationVerdict.ALLOW or result.risk_level != "high":
        return replace(result, user_authorization=authorization)
    prefix = (
        "A high-risk call that only another session's brief asks for needs the user"
    )
    return replace(
        result,
        verdict=ClassificationVerdict.PROMPT,
        user_authorization=authorization,
        reason=f"{prefix}: {result.reason}" if result.reason else f"{prefix}.",
    )


def _strip_code_fences(content: str) -> str:
    # Some models wrap JSON in ```json ... ``` despite instructions to the contrary.
    stripped = content.strip()
    if not stripped.startswith("```"):
        return stripped
    body = stripped[3:]
    if "\n" in body:
        language, rest = body.split("\n", 1)
        if language.strip().isalpha() or not language.strip():
            body = rest
    body = body.strip()
    if body.endswith("```"):
        body = body[:-3]
    return body.strip()


def classifier_user_message(request: ClassificationRequest) -> str:
    """The classifier's view of one call: the call, the user's words, the roots.

    Paths inside a writable root that is a source checkout are shown relative to
    it, as ``<workspace>/...``. Where such a root sits on disk is not evidence, and
    showing it lets the model judge the location instead of the action: a checkout
    whose absolute path passes through a ``.vibe`` directory reads as the agent's
    own config. Other roots keep their location, which may be the evidence that
    matters. Only the rendering changes; ``request.args`` stays exact.

    The agent writes the arguments, so it can type a root's name itself. Nothing
    is renamed for a call whose arguments already contain one: the name would
    vouch for text that is not a path under the root (in a shell,
    ``<workspace>/x`` reads from ``workspace`` and writes to ``/x``).
    """
    named_roots = (
        ()
        if _NAME_PREFIX in json.dumps(dict(request.args), ensure_ascii=False).lower()
        or _NAME_PREFIX in (request.resolved_path or "").lower()
        else _named_roots(request.project_roots)
    )
    args = _relative_to_roots(dict(request.args), named_roots)
    args_text = json.dumps(args, ensure_ascii=False)[:_MAX_ARGS_CHARS]
    parts = [f"Tool: {request.tool_name}", f"Arguments: {args_text}"]
    if request.resolved_path:
        resolved = _relative_to_roots(request.resolved_path, named_roots)
        resolved_text = json.dumps(resolved, ensure_ascii=False)[:_MAX_ARGS_CHARS]
        parts.append(f"Resolved target path: {resolved_text}")
    if request.user_message:
        label = (
            "User request (delegated_by_parent_session)"
            if request.delegated
            else "User request"
        )
        parts.append(f"{label}: {request.user_message[:_MAX_USER_MESSAGE_CHARS]}")
    if request.recent_answers:
        parts.append(
            "User clarifications (override the original request if they conflict):\n"
            + "\n".join(f"- {answer}" for answer in request.recent_answers)
        )
    if request.writable_roots:
        names = {named.root: named.name for named in named_roots}
        parts.append(
            "Writable roots (trusted; the session's configured boundary, not something "
            "the agent can assert): paths under these are the user's own working area. "
            "Arguments refer to each root by the name listed here.\n"
            + "\n".join(f"- {names.get(root, root)}" for root in request.writable_roots)
        )
    return "\n".join(parts)


_WORKSPACE_NAME = "<workspace>"
# Every root name starts with this, whatever the number of roots.
_NAME_PREFIX = "<workspace"


@dataclass(frozen=True, slots=True)
class _NamedRoot:
    root: str
    name: str
    spelling: re.Pattern[str]


def _named_roots(roots: Sequence[str]) -> tuple[_NamedRoot, ...]:
    """The roots shown by name, innermost first so a nested root wins.

    A root that contains the home directory keeps its absolute form. It is a whole
    account rather than a project: startup items and credentials live there under
    ordinary names, and ``<workspace>/Library/...`` would hide that from the model.
    Without a known home directory, no root can be shown to be narrower, so none is
    named.
    """
    home = _home()
    if home is None:
        return ()
    named = [
        root
        for root in roots
        if not any(candidate.is_relative_to(root) for candidate in home)
    ]
    names = (
        [_WORKSPACE_NAME]
        if len(named) == 1
        else [f"<workspace-{index}>" for index in range(1, len(named) + 1)]
    )
    return tuple(
        sorted(
            (
                _NamedRoot(root=root, name=name, spelling=_root_spelling(root, home))
                for root, name in zip(named, names, strict=True)
            ),
            key=lambda named_root: len(named_root.root),
            reverse=True,
        )
    )


def _home() -> tuple[Path, ...] | None:
    """The home directory, as given and as resolved, or ``None`` when unknown."""
    try:
        home = Path.home()
    except RuntimeError:
        return None
    return (home, home.resolve())


def _root_spelling(root: str, homes: Sequence[Path]) -> re.Pattern[str]:
    """Match a root as a whole path, written absolutely or through ``~``.

    Either separator matches. A match must start and end where a path clearly
    does, so ``/srv/repo`` is not matched inside ``/srv/repo2``, ``/srv/repo~``,
    ``/mnt/srv/repo`` or ``host:/srv/repo``. Anything ambiguous keeps its real
    path, which shows the classifier more rather than less. Roots are stored
    resolved, so under a symlinked home only the resolved home is their parent;
    both spellings of home are tried.
    """
    spellings = [root]
    root_path = Path(root)
    for home in homes:
        if root_path.is_relative_to(home):
            tilde = "~/" + root_path.relative_to(home).as_posix()
            if tilde not in spellings:
                spellings.append(tilde)
    alternatives = "|".join(
        r"[/\\]".join(re.escape(part) for part in re.split(r"[/\\]", spelling))
        for spelling in spellings
    )
    return re.compile(_PATH_START + f"(?:{alternatives})" + _PATH_END)


# A root may only follow the start of the text, whitespace, a quote, an
# assignment or a shell operator, and only be followed by the end of the text, a
# separator, whitespace, a quote or a shell operator.
_PATH_START = r"(?<![^\s\"'`=;&|(<>])"
_PATH_END = r"(?![^/\\\s\"'`;&|)<>])"


def _relative_to_roots(
    value: JsonValue, named_roots: Sequence[_NamedRoot]
) -> JsonValue:
    if isinstance(value, str):
        for named in named_roots:
            value = named.spelling.sub(named.name, value)
        return value
    if isinstance(value, list):
        return [_relative_to_roots(item, named_roots) for item in value]
    if isinstance(value, dict):
        return {
            key: _relative_to_roots(item, named_roots) for key, item in value.items()
        }
    return value


def _taxonomy_value(value: object, allowed: frozenset[str]) -> str | None:
    """A documented taxonomy value, or ``None`` for anything off-contract.

    The gate reads these, so an unrecognised string must not pass for a level.
    """
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    return normalized if normalized in allowed else None


__all__ = [
    "Classification",
    "ClassificationRequest",
    "ClassificationTier",
    "ClassificationVerdict",
    "classifier_user_message",
    "parse_classification",
    "under_delegation",
]
