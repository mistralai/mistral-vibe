"""Highlighting another hook shows its details from the top, whatever the previous hook's details were scrolled to."""

from __future__ import annotations

from e2e.app_server.hooks import METHODS, PROJECT, hook, hook_file, listing
from e2e.app_server.scenario import Timeline, take_snapshot


def _command(name: str) -> str:
    return " ".join(f"./{name}{index:03d}.sh" for index in range(1, 151))


handshake = {
    "hooks/list": listing(
        hook_file(
            "project",
            PROJECT,
            [
                hook("long", "post_agent", _command("step")),
                hook("next", "post_agent", _command("next")),
            ],
        )
    )
}
request_methods = METHODS

_PRESS = "\x1b[<0;117;25M"
_DRAG = "\x1b[<32;117;32M"
_RELEASE = "\x1b[<0;117;32m"

timeline: Timeline = [
    "/hooks\r",
    _PRESS,
    _DRAG,
    _RELEASE,
    take_snapshot("scrolled"),
    "j",
]
screen_contains = ("./next001.sh",)
screen_excludes = ("./step",)
