"""A steer below a folded group whose command still runs keeps the group live and the loader on `Running command`."""

from __future__ import annotations

from e2e.app_server.events import bash, bash_started, turn_started, user_msg
from e2e.app_server.scenario import Timeline

_STEER = user_msg("do we need a PR?", entry_id="steer-1")
_STEER["params"]["entry"]["source"] = "turn_steer"

timeline: Timeline = [
    "update the flake\r",
    turn_started(),
    user_msg("update the flake"),
    bash("rg fast-resume flake.nix", "ok"),
    bash("sed -n 10,20p packages.nix", "ok"),
    bash_started("nh os build .", "running-build"),
    _STEER,
]

screen_contains = ("■ Running 1 command, ran 2 commands", "Running command")
screen_excludes = ("Ran 3 commands", "Generating")
