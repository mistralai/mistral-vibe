"""The process's Google credential for Vertex AI, which every Vertex call of
the app server sends: a target Session's, a utility call's, and a local
Session's, whose runtime adapter is pointed at it. Also the project and
region checks both target paths (Sessions and utility calls) run.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
import re
import sys
import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Literal

    from mistralai.vibe.harness.runtime.completion.credentials import (
        ProviderCredentialResult,
        ProviderRejectionReason,
    )


# The project IDs and regions the target runtime's Vertex AI config takes. The
# local runtime also takes a domain-scoped project ID (``example.com:my-project``).
_TARGET_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


def target_vertex_refusal(project_id: str, region: str, provider: str) -> str | None:
    """Why the target runtime cannot call Vertex AI at ``project_id`` and
    ``region`` for ``provider``; None when it can.
    """
    if not project_id or not region:
        return (
            f"A Vertex AI provider without project_id or region (provider '{provider}')"
        )
    if not (_TARGET_NAME.fullmatch(project_id) and _TARGET_NAME.fullmatch(region)):
        return (
            "A Vertex AI project_id or region with characters other than"
            f" lowercase letters, digits and '-' (provider '{provider}')"
        )
    return None


class VertexCredentials:
    """The process's Google Application Default Credential for Vertex AI,
    refreshed once invalid, so a token is minted once per process rather than
    once per call.
    """

    def __init__(self) -> None:
        self._credentials: Any = None
        self._lock = threading.Lock()

    @property
    def access_token(self) -> str:
        with self._lock:
            if self._credentials is None:
                # Imported lazily so ``google.auth`` stays off the CLI startup
                # path for the users who have no Vertex provider configured.
                import google.auth

                self._credentials, _ = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
            if not self._credentials.valid:
                from google.auth.transport.requests import Request

                self._credentials.refresh(Request())
            token = self._credentials.token
            if token is None:
                raise RuntimeError(
                    "Vertex AI credential refresh did not produce a token"
                )
            return token

    def invalidate(self) -> None:
        """Drop the credential so the next read mints a new one: a token is
        refreshed only once invalid, so one a provider refused while still
        unexpired would otherwise be sent again unchanged.
        """
        with self._lock:
            self._credentials = None


VERTEX_CREDENTIALS = VertexCredentials()

_LOCAL_VERTEX_MODULE = "mistralai_vibe_local_harness.vibe.adapters.generic._vertex"
"""The local runtime's Vertex adapter, which sends the token of the module's
``VERTEX_CREDENTIALS`` on a local Session's calls."""
_CREDENTIALS = "VERTEX_CREDENTIALS"


def _shared() -> VertexCredentials:
    """``VERTEX_CREDENTIALS``, which the local runtime's Vertex adapter is
    pointed at once its module is loaded, so a local Session sends the same
    token.

    Read from ``sys.modules``, never imported: a target Session needs none of
    it. The shared server loads the module in the background
    (``_eager_imports``); a private one loads it with a local Session's first
    Vertex call, after this has run, so that one call mints its own token.
    """
    local = sys.modules.get(_LOCAL_VERTEX_MODULE)
    current = getattr(local, _CREDENTIALS, None)
    if current is not None and current is not VERTEX_CREDENTIALS:
        setattr(local, _CREDENTIALS, VERTEX_CREDENTIALS)
    return VERTEX_CREDENTIALS


def vertex_access_token() -> str:
    """The current token; blocking, since minting or refreshing it calls Google."""
    return _shared().access_token


def clear_vertex_credentials() -> None:
    """Drop the credential after a provider refused its token."""
    _shared().invalidate()


def classify_google_auth_error(
    exc: BaseException,
) -> tuple[Literal["unavailable", "missing"], str]:
    from google.auth.exceptions import TransportError

    if isinstance(exc, TransportError) or getattr(exc, "retryable", False):
        return ("unavailable", f"Could not reach Google for a Vertex AI token: {exc}")
    return ("missing", f"No Google credentials for Vertex AI: {exc}")


class GoogleTokenCredential:
    """The target runtime's credential for Vertex AI calls: the process's
    Google token, whatever provider the Session runs on, so no other
    provider's key ever reaches Google. A 401 drops it, so the next call
    mints a new one; a 403 keeps it, as a new token cannot lift a refusal of
    the project or the request.
    """

    def __init__(self, *, extra_headers: Mapping[str, str] | None = None) -> None:
        self._extra_headers = dict(extra_headers) if extra_headers else {}

    async def resolve(self) -> ProviderCredentialResult:
        from mistralai.vibe.harness.runtime.completion.credentials import (
            ProviderAuthRequired,
            ProviderCredentialSnapshot,
        )

        try:
            token = await asyncio.to_thread(vertex_access_token)
        except Exception as exc:
            # As the target runtime's own Google credential: a token Google
            # could not be reached for is waited for and retried, not refused.
            reason, message = classify_google_auth_error(exc)
            return ProviderAuthRequired(
                reason=reason, provider="vertex", message=message
            )
        return ProviderCredentialSnapshot(
            token=token,
            headers=self._extra_headers,
            revision=f"vertex:{sha256(token.encode()).hexdigest()[:16]}",
        )

    async def reject(
        self, *, observed_revision: str, reason: ProviderRejectionReason
    ) -> None:
        del observed_revision
        if reason == "http_unauthorized":
            await asyncio.to_thread(clear_vertex_credentials)


GOOGLE_TOKEN_CREDENTIAL = GoogleTokenCredential()


__all__ = [
    "GOOGLE_TOKEN_CREDENTIAL",
    "VERTEX_CREDENTIALS",
    "GoogleTokenCredential",
    "VertexCredentials",
    "classify_google_auth_error",
    "clear_vertex_credentials",
    "vertex_access_token",
]
