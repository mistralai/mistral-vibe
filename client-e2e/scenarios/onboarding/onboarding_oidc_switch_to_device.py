"""Pressing d on the onboarding browser OIDC waiting screen switches to device code and completes."""

from __future__ import annotations

from e2e.app_server.scenario import Action, Timeline, advance, take_snapshot

client_args = ("--setup",)
exit_after_last_step = True
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
    "setup/submit-choices",
}
_AUTHORIZATION_URL = "https://auth.mistral.ai/authorize?state=browser-1"
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "SWTC-7483"
handshake = {
    "initialize": {"cliAuthMechanism": "oidc"},
    "setup/status": {
        "oidcEnabled": True,
        "oidcFlow": "browser",
        "allowMistralApiKeySetup": False,
    },
    "setup/oidc-start": [
        {"attemptId": "browser-1"},
        {"attemptId": "device-2", "flow": "device"},
    ],
    "setup/oidc-cancel": {},
    "setup/oidc-poll": [
        {"status": "waiting", "authorizationUrl": _AUTHORIZATION_URL},
        {
            "status": "completed",
            "authorizationUrl": None,
            "verificationUri": _VERIFICATION_URI,
            "userCode": _USER_CODE,
            "expiresIn": 600,
            "cliAuthMechanism": "oidc",
        },
    ],
}
expected_actions = [Action("open_url", _AUTHORIZATION_URL)]
screen_contains = ("Sign in on another device", _VERIFICATION_URI, _USER_CODE)
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # Launch browser -> target
    "\r",  # Mistral AI -> browser OIDC waiting screen
    take_snapshot("browser_waiting"),
    "d",  # switch to explicit device flow
    take_snapshot("device_completed"),
    advance(2000),  # success dwell ends -> submit-choices
]
