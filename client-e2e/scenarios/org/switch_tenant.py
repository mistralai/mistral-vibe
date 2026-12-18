"""Running /org in OIDC mode opens the split-pane picker and switches tenants."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

handshake = {
    "initialize": {"cliAuthMechanism": "oidc"},
    "setup/oidc-list-tenants": {
        "tenants": [
            {
                "organizationId": "org-1",
                "organizationName": "Acme",
                "workspaceId": "ws-1",
                "workspaceName": "Dev",
            },
            {
                "organizationId": "org-1",
                "organizationName": "Acme",
                "workspaceId": "ws-2",
                "workspaceName": "Prod",
            },
            {
                "organizationId": "org-2",
                "organizationName": "Beta Labs",
                "workspaceId": "ws-3",
                "workspaceName": "Research",
            },
        ],
        "current": {"organizationId": "org-1", "workspaceId": "ws-1"},
    },
    "setup/oidc-select-tenant": {
        "organizationId": "org-2",
        "workspaceId": "ws-3",
        "runtime": {
            "config": {
                "activeModel": {"alias": "devstral-2", "thinking": "off"},
                "defaultModelAlias": "devstral-2",
                "models": [{"alias": "devstral-2", "thinking": "off"}],
            }
        },
    },
}
request_methods = {"setup/oidc-list-tenants", "setup/oidc-select-tenant"}

timeline: Timeline = ["/org\r", take_snapshot("picker"), "\x1b[B", "\r"]

screen_contains = ("Switched to Beta Labs / Research.",)
screen_excludes = ("Choose organization & workspace",)
