"""A call settling while another still runs hands the loading line to the running one, not to `Generating`."""

from __future__ import annotations

from e2e.app_server.events import (
    bash_started,
    turn_started,
    user_msg,
    web_search_completed,
    web_search_started,
)
from e2e.app_server.scenario import Timeline

timeline: Timeline = [
    "build and look it up\r",
    turn_started(),
    user_msg("build and look it up"),
    bash_started("nh os build .", "running-build"),
    web_search_started("nix flake"),
    web_search_completed("nix flake", "Flakes pin inputs."),
]

screen_contains = ("Running command",)
screen_excludes = ("Searching the web…", "Generating")
