from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import threading

import httpx2
from opentelemetry.exporter.http.transport._base import (
    BaseHTTPResult,
    BaseHTTPTransport,
)

from vibe.core.platform_auth import (
    PlatformCredentialProvider,
    PlatformCredentialRequired,
)
from vibe.core.platform_auth._mistral import resolve_snapshot
from vibe.core.utils.concurrency import run_sync
from vibe.setup.auth._cli_oidc_platform_credentials import (
    CliOidcPlatformCredentialProvider,
    default_cli_tenant_resolver,
)
from vibe.utils.http import VibeAsyncHTTPClient, build_ssl_context


@dataclass(frozen=True, slots=True)
class _HTTPResult(BaseHTTPResult):
    response: httpx2.Response | None = field(default=None, repr=False)

    def content(self) -> bytes:
        return self.response.content if self.response is not None else b""

    def headers(self) -> Mapping[str, str]:
        return self.response.headers if self.response is not None else {}


class OidcOTelTransport(BaseHTTPTransport):
    """Keep the exporter on the same TLS/auth path as other Vibe requests."""

    def __init__(self, credentials: PlatformCredentialProvider | None = None) -> None:
        self._credentials = credentials
        self._lock = threading.Lock()

    def _get_credentials(self) -> PlatformCredentialProvider:
        credentials = self._credentials
        if credentials is not None:
            return credentials
        with self._lock:
            if self._credentials is None:
                self._credentials = CliOidcPlatformCredentialProvider(
                    default_cli_tenant_resolver()
                )
            return self._credentials

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
        data: bytes | None = None,
    ) -> BaseHTTPResult:
        try:
            response = run_sync(self._request(method, url, headers, timeout, data))
        except Exception:
            # Export errors can reach OTel logs: never retain HTTP/token payloads.
            return _HTTPResult(error=RuntimeError("OIDC trace export failed"))
        return _HTTPResult(
            status_code=response.status_code,
            reason=response.reason_phrase,
            response=response,
        )

    async def _request(
        self,
        method: str,
        url: str,
        headers: dict[str, str] | None,
        timeout: float | None,
        data: bytes | None,
    ) -> httpx2.Response:
        snapshot = await resolve_snapshot(self._get_credentials(), url)
        if isinstance(snapshot, PlatformCredentialRequired):
            raise RuntimeError("OIDC trace export credential unavailable")
        auth_keys = {k.lower() for k in snapshot.headers}
        merged_headers = {
            **{k: v for k, v in (headers or {}).items() if k.lower() not in auth_keys},
            **snapshot.headers,
        }
        async with VibeAsyncHTTPClient(
            verify=build_ssl_context(), follow_redirects=False
        ) as client:
            return await client.request(
                method, url, headers=merged_headers, timeout=timeout, content=data
            )

    def close(self) -> None:
        pass

    def is_connection_error(self, exception: Exception | None) -> bool:
        return False
