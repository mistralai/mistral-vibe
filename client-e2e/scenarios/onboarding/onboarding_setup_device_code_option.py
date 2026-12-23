"""`--setup` lets users pick device-code sign-in directly on a local display."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, advance, take_snapshot

client_args = ("--setup",)
exit_after_last_step = True
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/submit-choices",
}
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "STEP-7482"
handshake = {
    "initialize": {"cliAuthMechanism": "oidc"},
    "setup/status": {
        "oidcEnabled": True,
        "oidcFlow": "browser",
        "allowMistralApiKeySetup": False,
    },
    "setup/oidc-start": {"attemptId": "oidc-setup-device", "flow": "device"},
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
screen_contains = ("Sign in on another device", _VERIFICATION_URI, _USER_CODE)
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method (Launch browser highlighted by default)
    take_snapshot("auth_method"),
    "\x1b[B\r",  # Down to Sign in with a device code -> Enter starts explicit device flow
    take_snapshot("device_completed"),
    advance(2000),  # success dwell ends -> submit-choices
]
