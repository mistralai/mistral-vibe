"""A catalog where Claude Opus 5.5 (AI Gateway) lacks LITELLM_API_KEY, and the setup/store-credential answers."""

from __future__ import annotations

from typing import Any


def _model(alias: str, display_name: str, **fields: Any) -> dict[str, Any]:
    return {
        "name": alias,
        "alias": alias,
        "thinking": "off",
        "thinkingLevels": ["off", "high"],
        "supportsImages": False,
        "displayName": display_name,
        **fields,
    }


OPUS = "Claude Opus 5.5 (AI Gateway)"
_MISSING = {"provider": "mistral-ai-gateway", "envVar": "LITELLM_API_KEY"}
_DEFAULT = _model("mistral-medium-3.5", "Mistral Medium 3.5")
_OPUS = _model("claude-opus-5-5", OPUS, missingApiKey=_MISSING)


def config(*, active_opus: bool = False) -> dict[str, Any]:
    return {
        "activeModel": _OPUS if active_opus else _DEFAULT,
        "activeModelPinned": active_opus,
        "defaultModelAlias": _DEFAULT["alias"],
        "models": [_DEFAULT, _OPUS],
    }


def handshake(
    outcome: str = "completed", detail: str | None = None, **kw: Any
) -> dict[str, Any]:
    return {
        "config/read": {"config": config(**kw)},
        "runtime/read": {"runtime": {"config": config(**kw)}},
        "setup/store-credential": {"outcome": outcome, "detail": detail},
    }


# /model, then down past Default and Mistral Medium 3.5 to Opus (the heading takes no highlight), then Enter.
PICK_OPUS = ["/model", "\r", "\x1b[B", "\x1b[B", "\r"]
ESCAPE = "\x1b[27u"
