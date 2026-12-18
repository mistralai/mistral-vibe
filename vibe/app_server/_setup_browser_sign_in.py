"""Session-less ``setup/browser-sign-in-*`` methods: the console PKCE flow.

This is the delegated browser sign-in the ACP agent used to serve, moved onto
the app-server so the VS Code extension signs into a custom console domain
without routing through the agent. The semantics — provider resolution for a
requested target, the console PKCE exchange, and credential persistence —
live in the shared ``DelegatedBrowserSignInController``; this handler only
shapes the app-server wire.
"""

from __future__ import annotations

from datetime import UTC
from typing import Any

from vibe.app_server._dispatch import RequestFailure, method_not_found, validate_params
from vibe.app_server._model import ProtocolModel
from vibe.app_server.protocol import ProtocolErrorCode
from vibe.setup.auth import BrowserSignInError
from vibe.setup.auth.delegated_browser_sign_in import (
    BrowserSignInConfigurationError,
    DelegatedBrowserSignInController,
    InvalidSignInRequestError,
)


class BrowserSignInStartParams(ProtocolModel):
    # ``mistral``, ``custom`` or None for the configured provider. An
    # admin-pinned console URL wins server-side, whatever is requested.
    sign_in_target: str | None = None
    domain: str | None = None
    api_base_url: str | None = None


class BrowserSignInStartResponse(ProtocolModel):
    attempt_id: str
    sign_in_url: str
    expires_at: str | None = None


class BrowserSignInCompleteParams(ProtocolModel):
    attempt_id: str


class SetupBrowserSignInHandler:
    """Connection-owned console sign-in attempts over the shared core."""

    def __init__(
        self, controller: DelegatedBrowserSignInController | None = None
    ) -> None:
        self._controller = controller or DelegatedBrowserSignInController()

    async def dispatch(self, method: str, raw_params: dict[str, Any]) -> ProtocolModel:
        try:
            if method == "setup/browser-sign-in-start":
                params = validate_params(BrowserSignInStartParams, raw_params)
                provider = await self._controller.resolve_sign_in_provider(
                    sign_in_target=params.sign_in_target,
                    domain=params.domain,
                    api_base_url=params.api_base_url,
                )
                pending = await self._controller.start(provider)
                expires_at = pending.attempt.expires_at.astimezone(UTC)
                return BrowserSignInStartResponse(
                    attempt_id=pending.attempt.process_id,
                    sign_in_url=pending.attempt.sign_in_url,
                    expires_at=expires_at.isoformat().replace("+00:00", "Z"),
                )
            if method == "setup/browser-sign-in-complete":
                params = validate_params(BrowserSignInCompleteParams, raw_params)
                await self._controller.complete(params.attempt_id)
                return ProtocolModel()
            raise method_not_found(method)
        except RequestFailure:
            raise
        except (InvalidSignInRequestError, BrowserSignInConfigurationError) as exc:
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from None
        except BrowserSignInError as exc:
            # Poll and exchange failures keep the attempt retryable; the
            # controller already decided whether to drop it.
            raise RequestFailure(ProtocolErrorCode.INVALID_PARAMS, str(exc)) from None
        except Exception:
            # Raw HTTP and persistence errors may contain credentials.
            raise RequestFailure(
                ProtocolErrorCode.INVALID_PARAMS,
                "Browser sign-in failed; check the configured console domain "
                "and API key storage, then retry",
            ) from None
