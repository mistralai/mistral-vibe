"""`/export` never overwrites a file: it names the file and asks for another path."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.export._files import HANDSHAKE, ROOT

_PATH = ROOT / "exists.md"
_PATH.parent.mkdir(parents=True, exist_ok=True)
_PATH.write_text("kept\n", encoding="utf-8")

handshake = HANDSHAKE
timeline: Timeline = [f"/export {_PATH}\r"]
screen_contains = ("exists.md already exists: pass another path to /export",)
screen_excludes = ("Exported to",)
