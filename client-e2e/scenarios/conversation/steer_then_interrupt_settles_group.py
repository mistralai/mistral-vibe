"""An interrupted turn settles the group a steer split off while its command still ran."""

from __future__ import annotations

from e2e.app_server.events import (
    bash,
    bash_started,
    turn_interrupted,
    turn_started,
    user_msg,
)
from e2e.app_server.scenario import Timeline

_STEER = user_msg("do we need a PR?", entry_id="steer-1")
_STEER["params"]["entry"]["source"] = "turn_steer"

timeline: Timeline = [
    "update the flake\r",
    turn_started(),
    user_msg("update the flake"),
    bash("rg fast-resume flake.nix", "ok"),
    bash_started("nh os build .", "running-build"),
    _STEER,
    turn_interrupted(),
]

screen_contains = ("⏵ Ran 2 commands",)
screen_excludes = ("■ Running", "□ Running")
