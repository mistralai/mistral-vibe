"""A catalog where GLM 5.3 lacks CUSTOM_API_KEY, and the setup/store-credential answers."""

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


CUSTOM = "GLM 5.3"
_MISSING = {"provider": "custom-provider", "envVar": "CUSTOM_API_KEY"}
_DEFAULT = _model("mistral-medium-3.5", "Mistral Medium 3.5")
CUSTOM_MODEL = _model("glm-5.3", CUSTOM, missingApiKey=_MISSING)


def config(*, active_custom: bool = False) -> dict[str, Any]:
    return {
        "activeModel": CUSTOM_MODEL if active_custom else _DEFAULT,
        "activeModelPinned": active_custom,
        "defaultModelAlias": _DEFAULT["alias"],
        "models": [_DEFAULT, CUSTOM_MODEL],
    }


def handshake(
    outcome: str = "completed", detail: str | None = None, **kw: Any
) -> dict[str, Any]:
    return {
        "config/read": {"config": config(**kw)},
        "runtime/read": {"runtime": {"config": config(**kw)}},
        "setup/store-credential": {"outcome": outcome, "detail": detail},
    }


# /model, then down past Default and Mistral Medium 3.5 to GLM 5.3 (the heading takes no highlight), then Enter.
PICK_CUSTOM = ["/model", "\r", "\x1b[B", "\x1b[B", "\r"]
ESCAPE = "\x1b[27u"
