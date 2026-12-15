"""A catalog where the plan locks Mistral Large 4, the same catalog once the plan includes it, and the account's plan offers."""

from __future__ import annotations

from typing import Any

from e2e.app_server.events import AppServerEvent, runtime_updated


def _model(alias: str, display_name: str, **fields: Any) -> dict[str, Any]:
    return {
        "name": alias,
        "alias": alias,
        "thinking": "off",
        "supportsImages": False,
        "displayName": display_name,
        "source": "catalog",
        **fields,
    }


_DEFAULT = _model("zai-glm-5-3-flash", "GLM 5.3 Flash")
_LARGE = "Mistral Large 4"


PLANS_URL = "https://admin.mistral.ai/subscriptions/upgrade/plans"


def config(*, locked: bool = True, pinned: bool = False) -> dict[str, Any]:
    requires = {"requires": {"kind": "higher_plan"}} if locked else {}
    large = _model("mistral-large-4", _LARGE, **requires)
    return {
        "activeModel": large if pinned else _DEFAULT,
        "activeModelPinned": pinned,
        "defaultModelAlias": _DEFAULT["alias"],
        "models": [_DEFAULT, large, _model("mistral-medium-3.5", "Mistral Medium 3.5")],
    }


def account(offer_kind: str) -> dict[str, Any]:
    """An `account/read` answer whose plan offer is `offer_kind`."""
    return {
        "account": {
            "status": "ready",
            "plan": {"kind": "chat", "name": "FREE", "title": "Free"},
            "planOffer": {"kind": offer_kind, "url": PLANS_URL},
            "rateLimitAction": None,
        }
    }


def handshake(
    answers: dict[str, Any] | None = None,
    *,
    offer: str | None = None,
    pinned: bool = False,
) -> dict[str, Any]:
    """The locked catalog, the account offering `offer` if set, and the other `answers` by method."""
    shape = config(pinned=pinned)
    return {
        "config/read": {"config": shape},
        "runtime/read": {"runtime": {"config": shape}},
        **({"account/read": account(offer)} if offer else {}),
        **(answers or {}),
    }


def unlocked() -> AppServerEvent:
    """The runtime the session announces once the refetched catalog includes Large 4."""
    event = runtime_updated()
    event["params"]["runtime"]["config"].update(config(locked=False))
    return event


LARGE = _LARGE
# /model, then down past Default, GLM 5.3 Flash and Mistral Medium 3.5 to Mistral Large 4 (the heading takes no highlight).
ON_LARGE = ["/model", "\r", "\x1b[B", "\x1b[B", "\x1b[B"]
