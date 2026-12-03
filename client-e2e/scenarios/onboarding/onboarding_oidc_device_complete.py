"""OIDC device flow completes without opening a browser and submits wizard choices."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot

client_args = ("--setup",)
exit_after_last_step = True
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
    "setup/store-credential",
    "setup/submit-choices",
}
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "WDJB-MJHT"
handshake = {
    "initialize": {"cliAuthMechanism": "oidc"},
    "setup/status": {"oidcEnabled": True, "allowMistralApiKeySetup": False},
    "setup/oidc-start": {"attemptId": "oidc-device-replay", "flow": "device"},
    "setup/oidc-poll": {
        "status": "completed",
        "authorizationUrl": None,
        "verificationUri": _VERIFICATION_URI,
        "userCode": _USER_CODE,
        "expiresIn": 600,
        "cliAuthMechanism": "oidc",
    },
}
expected_actions: list = []
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # browser -> target
    "\r",  # Mistral AI -> device code completed
    take_snapshot("completed"),
    advance(2000),  # success dwell ends -> submit-choices
]
