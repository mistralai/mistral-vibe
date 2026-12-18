"""Running /org with an env override shows the warning notice and cancels cleanly on Esc."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline

handshake = {
    "initialize": {"cliAuthMechanism": "oidc"},
    "setup/oidc-list-tenants": {
        "tenants": [
            {
                "organizationId": "org-1",
                "organizationName": "Acme",
                "workspaceId": "ws-1",
                "workspaceName": "Default",
            },
            {
                "organizationId": "org-2",
                "organizationName": "Beta",
                "workspaceId": "ws-2",
                "workspaceName": "Prod",
            },
        ],
        "current": {"organizationId": "org-1", "workspaceId": "ws-1"},
        "envOverride": {"organizationId": "org-1"},
    },
}
request_methods = {"setup/oidc-list-tenants", "setup/oidc-select-tenant"}

timeline: Timeline = ["/org\r", "\x1b"]

screen_excludes = ("Choose organization & workspace", "Switched to")
