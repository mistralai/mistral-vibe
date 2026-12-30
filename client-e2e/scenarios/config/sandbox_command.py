"""Complete /sandbox and land on the Sandbox setting in Permissions."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline
from scenarios.slash_command._config_fixtures import field, fields_read

handshake = {
    "runtime/read": {"runtime": {"config": {"experimentalEnableSandbox": True}}},
    "config/fields/read": fields_read(
        {**field("theme", "str", "dark"), "group": "Interface"},
        {
            **field("bypass_tool_permissions", "bool", False),
            "label": "Skip all tool approvals",
            "group": "Permissions",
        },
        {
            **field("sandbox", "complex", {"enabled": False}),
            "label": "Sandbox",
            "group": "Permissions",
            "popular": False,
            "description": "Experimental: OS sandbox for shell commands",
        },
    ),
}
request_methods = {"config/fields/read", "config/write"}
timeline: Timeline = ["/sand", "\t", "\r"]
screen_contains = ("Permissions", "Skip all tool approvals", "Experimental: OS sandbox")
