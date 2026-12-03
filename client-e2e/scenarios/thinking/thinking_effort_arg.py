from __future__ import annotations

from e2e.app_server.scenario import Timeline

# `/effort <level>` is `/thinking <level>`: the level is saved without opening the picker.
timeline: Timeline = ["/effort HIGH\r"]

screen_contains = ("Applied: thinking high.",)
screen_excludes = ("Select thinking level",)
request_methods = {"config/model/write"}
