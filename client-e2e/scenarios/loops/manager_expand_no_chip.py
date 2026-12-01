"""Ctrl+F also grows the loop manager `/loop` opens with no loop scheduled, which has no rail chip."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {"session/start": {"state": {"session": {"harness": "unified"}}}}

request_methods = {"telemetry/record"}

timeline: Timeline = ["/loop\r", "\x06"]

screen_contains = ("No scheduled loops.", "Ctrl+F collapse  Esc close")
