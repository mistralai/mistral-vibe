"""Dragging the /model picker's scrollbar scrolls the model list."""

from __future__ import annotations

from typing import Any

from e2e.app_server.scenario import Timeline


def _model(index: int) -> dict[str, Any]:
    alias = f"model-{index:02d}"
    return {
        "name": alias,
        "alias": alias,
        "thinking": "off",
        "supportsImages": False,
        "displayName": f"Listed Model {index:02d}",
        "source": "local",
    }


_MODELS = [_model(index) for index in range(1, 41)]


def _config() -> dict[str, Any]:
    return {
        "activeModel": _MODELS[0],
        "activeModelPinned": False,
        "defaultModelAlias": _MODELS[0]["alias"],
        "models": _MODELS,
    }


handshake = {
    "config/read": {"config": _config()},
    "runtime/read": {"runtime": {"config": _config()}},
}

_PRESS = "\x1b[<0;117;20M"
_DRAG = "\x1b[<32;117;39M"
_RELEASE = "\x1b[<0;117;39m"

timeline: Timeline = ["/model\r", _PRESS, _DRAG, _RELEASE]
screen_contains = ("Listed Model 40",)
screen_excludes = ("Listed Model 05",)
