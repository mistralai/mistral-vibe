"""OIDC device flow shows URI, complete link and code, copies without opening a browser, and cancels on Esc."""

from __future__ import annotations

from e2e.app_server.scenario import Timeline, take_snapshot

client_args = ("--setup",)
request_methods = {
    "setup/status",
    "setup/oidc-start",
    "setup/oidc-poll",
    "setup/oidc-cancel",
}
_VERIFICATION_URI = "https://auth.mistral.ai/device"
_USER_CODE = "WDJB-MJHT"
_VERIFICATION_URI_COMPLETE = f"{_VERIFICATION_URI}?user_code={_USER_CODE}"
handshake = {
    "setup/status": {"oidcEnabled": True},
    "setup/oidc-start": {"attemptId": "oidc-device-replay", "flow": "device"},
    "setup/oidc-cancel": {},
    "setup/oidc-poll": {
        "status": "waiting",
        "authorizationUrl": None,
        "verificationUri": _VERIFICATION_URI,
        "verificationUriComplete": _VERIFICATION_URI_COMPLETE,
        "userCode": _USER_CODE,
        "expiresIn": 600,
    },
}
expected_actions: list = []
expected_clipboard = _VERIFICATION_URI_COMPLETE
screen_contains = ("Where do you sign in?",)
timeline: Timeline = [
    "\r",  # welcome -> theme
    "\r",  # theme -> auth method
    "\r",  # browser -> target
    "\r",  # Mistral AI -> device code waiting
    take_snapshot("waiting"),
    "c",  # copy complete link to clipboard
    take_snapshot("copied"),
    "\x1b",  # Esc -> cancel device flow and return to target
]
