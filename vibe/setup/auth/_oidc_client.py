from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import math
import secrets
import time
from typing import Any, NoReturn
from urllib.parse import urlsplit

from authlib.integrations.httpx_client import AsyncOAuth2Client
from authlib.oidc.core import CodeIDToken
import httpx2
from joserfc import jwt
from joserfc.errors import ExpiredTokenError, InvalidClaimError
from joserfc.jwk import KeySet
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError, field_validator

from vibe.setup.auth._oidc_config import (
    OidcConfig,
    OidcError,
    has_control_chars,
    validate_oidc_url,
)
from vibe.setup.auth._oidc_credentials import OidcTokens
from vibe.utils.http import build_proxy_aware_transport, build_ssl_context

_DEVICE_CODE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"
_DEFAULT_DEVICE_POLL_INTERVAL = 5.0
_MIN_DEVICE_POLL_INTERVAL = 1.0
_MAX_RETRY_AFTER_SECONDS = 60.0
_MAX_USER_CODE_LENGTH = 64
_ID_TOKEN_CLOCK_SKEW_LEEWAY_SECONDS = 300
_CLOCK_SKEW_ERROR_MESSAGE = (
    "OIDC token rejected due to system clock skew; sync your system clock and retry."
)


def _is_numeric_claim(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _validate_id_token_claims(claims: CodeIDToken) -> None:
    try:
        claims.validate(leeway=_ID_TOKEN_CLOCK_SKEW_LEEWAY_SECONDS)
    except ExpiredTokenError:
        raise OidcError(_CLOCK_SKEW_ERROR_MESSAGE) from None
    except InvalidClaimError as exc:
        if exc.claim in {"iat", "nbf"} and _is_numeric_claim(claims.get(exc.claim)):
            raise OidcError(_CLOCK_SKEW_ERROR_MESSAGE) from None
        raise


class DeviceFlowUnsupportedError(OidcError):
    """Issuer or client registration does not support the RFC 8628 device flow."""


class OidcMetadata(BaseModel):
    model_config = ConfigDict(extra="ignore")

    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    userinfo_endpoint: str | None = None
    revocation_endpoint: str | None = None
    device_authorization_endpoint: str | None = None
    id_token_signing_alg_values_supported: list[str] = ["RS256"]


class DeviceAuthorization(BaseModel):
    """RFC 8628 section 3.2 device authorization response."""

    model_config = ConfigDict(extra="ignore")

    device_code: SecretStr
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None = None
    expires_in: float
    interval: float = _DEFAULT_DEVICE_POLL_INTERVAL

    @field_validator("interval", mode="before")
    @classmethod
    def _normalize_interval(cls, value: object) -> float:
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value > 0
        ):
            return max(float(value), _MIN_DEVICE_POLL_INTERVAL)
        return _DEFAULT_DEVICE_POLL_INTERVAL

    @field_validator("verification_uri_complete", mode="before")
    @classmethod
    def _normalize_complete_uri(cls, value: object) -> object:
        return None if value == "" else value


@dataclass(frozen=True, slots=True)
class DevicePollWait:
    """Non-terminal RFC 8628 poll outcome requiring another wait cycle."""

    slow_down: bool = False
    retry_after: float | None = None


def _parse_retry_after(header: str | None) -> float | None:
    if not header:
        return None
    try:
        seconds = float(header.strip())
    except ValueError:
        return None
    if not math.isfinite(seconds) or seconds <= 0:
        return None
    return min(max(seconds, _MIN_DEVICE_POLL_INTERVAL), _MAX_RETRY_AFTER_SECONDS)


class TokenResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    access_token: SecretStr
    token_type: str
    expires_in: float
    refresh_token: SecretStr | None = None
    id_token: SecretStr | None = None


class OidcClient:
    """Authlib public-client code flow; token consumers remain isolated."""

    def __init__(self, config: OidcConfig) -> None:
        self.config = config

    def session(self) -> AsyncOAuth2Client:
        ssl_context = build_ssl_context()
        # ``build_proxy_aware_transport`` returns an ``httpx2.AsyncBaseTransport``
        # subclass; Authlib's ``AsyncOAuth2Client`` inherits from ``httpx2.AsyncClient``
        # via ``authlib.integrations.httpx_client._compat`` (falling back to ``httpx``
        # only if ``httpx2`` is absent). Guarded by the transport-contract canary test
        # in ``tests/setup/auth/test_oidc_proxy.py``.
        transport = build_proxy_aware_transport(verify=ssl_context)
        transport_kwargs: dict[str, Any] = (
            {"transport": transport}
            if transport is not None
            else {"verify": ssl_context}
        )
        return AsyncOAuth2Client(
            client_id=self.config.client_id,
            token_endpoint_auth_method="none",
            revocation_endpoint_auth_method="none",
            redirect_uri=self.config.redirect_uri,
            scope=self.config.scope,
            code_challenge_method="S256",
            follow_redirects=False,
            timeout=20,
            trust_env=False,
            **transport_kwargs,
        )

    async def discover(self, session: AsyncOAuth2Client) -> OidcMetadata:
        response = await session.request(
            "GET",
            f"{self.config.issuer.rstrip('/')}/.well-known/openid-configuration",
            withhold_token=True,
        )
        response.raise_for_status()
        metadata = OidcMetadata.model_validate(response.json())
        if metadata.issuer != self.config.issuer:
            raise OidcError("OIDC discovery issuer mismatch")
        for endpoint in (
            metadata.authorization_endpoint,
            metadata.token_endpoint,
            metadata.jwks_uri,
            metadata.userinfo_endpoint,
        ):
            if endpoint is not None:
                validate_oidc_url(endpoint)
        if metadata.userinfo_endpoint is not None and not self._on_issuer_origin(
            metadata.userinfo_endpoint
        ):
            raise OidcError("OIDC UserInfo must belong to the issuer origin")
        return metadata

    def _on_issuer_origin(self, url: str) -> bool:
        issuer_url = urlsplit(self.config.issuer)
        parsed = urlsplit(url)
        return (parsed.scheme, parsed.netloc) == (issuer_url.scheme, issuer_url.netloc)

    async def revoke_refresh_token(
        self,
        session: AsyncOAuth2Client,
        metadata: OidcMetadata,
        refresh_token: SecretStr,
    ) -> None:
        """RFC 7009 revocation as the public client ``session()`` builds.

        The endpoint is checked here, not in ``discover()``: a bad optional
        endpoint must fail only this best-effort call, never sign-in or refresh.
        """
        endpoint = metadata.revocation_endpoint
        if endpoint is None:
            raise OidcError("OIDC issuer does not advertise a revocation endpoint")
        validate_oidc_url(endpoint)
        # The long-lived refresh token never leaves the issuer origin.
        if not self._on_issuer_origin(endpoint):
            raise OidcError("OIDC revocation endpoint must belong to the issuer origin")
        response = await session.revoke_token(
            endpoint,
            token=refresh_token.get_secret_value(),
            token_type_hint="refresh_token",
        )
        response.raise_for_status()

    async def request_device_authorization(
        self, session: AsyncOAuth2Client, metadata: OidcMetadata
    ) -> DeviceAuthorization:
        """RFC 8628 section 3.1 device authorization request.

        The endpoint is validated here, not in ``discover()``, so a missing or
        invalid optional endpoint never breaks loopback sign-in or refresh.
        """
        endpoint = metadata.device_authorization_endpoint
        if not endpoint:
            raise DeviceFlowUnsupportedError(
                "OIDC issuer does not support the device authorization flow"
            )
        validate_oidc_url(endpoint)
        data = {"client_id": self.config.client_id, "scope": self.config.scope}
        if self.config.audience:
            data["audience"] = self.config.audience
        response = await session.request(
            "POST", endpoint, data=data, withhold_token=True
        )
        if response.status_code in {
            httpx2.codes.BAD_REQUEST,
            httpx2.codes.UNAUTHORIZED,
        }:
            self._handle_device_authorization_error(response)
        response.raise_for_status()
        try:
            device_auth = DeviceAuthorization.model_validate(response.json())
        except (ValueError, ValidationError):
            raise OidcError("OIDC device authorization response is invalid") from None
        invalid_user_code = (
            not device_auth.user_code.strip()
            or len(device_auth.user_code) > _MAX_USER_CODE_LENGTH
            or has_control_chars(device_auth.user_code)
        )
        if (
            not device_auth.device_code.get_secret_value()
            or invalid_user_code
            or not math.isfinite(device_auth.expires_in)
            or device_auth.expires_in <= 0
        ):
            raise OidcError("OIDC device authorization response is invalid")
        self._validate_verification_uris(
            device_auth.verification_uri, device_auth.verification_uri_complete
        )
        return device_auth

    @staticmethod
    def _handle_device_authorization_error(response: httpx2.Response) -> NoReturn:
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, Mapping) else None
        if error == "unauthorized_client":
            raise DeviceFlowUnsupportedError(
                "OIDC client is not allowed to use the device authorization flow",
                reason="provider_error",
            )
        if error == "invalid_client":
            raise OidcError(
                "OIDC client registration was rejected by the issuer",
                reason="provider_error",
            )
        if error == "invalid_scope":
            raise OidcError(
                "OIDC requested scope was rejected by the issuer",
                reason="provider_error",
            )
        raise OidcError(
            "OIDC device authorization request failed; retry sign-in",
            reason="provider_error",
        )

    def _validate_verification_uris(
        self, verification_uri: str, verification_uri_complete: str | None
    ) -> None:
        validate_oidc_url(verification_uri, allow_query=True)
        parsed_uri = urlsplit(verification_uri)
        if urlsplit(self.config.issuer).scheme == "https" and (
            parsed_uri.scheme != "https"
        ):
            raise OidcError("OIDC verification URI must use HTTPS")
        if verification_uri_complete is not None:
            validate_oidc_url(verification_uri_complete, allow_query=True)
            parsed_complete = urlsplit(verification_uri_complete)
            if (parsed_complete.scheme, parsed_complete.netloc) != (
                parsed_uri.scheme,
                parsed_uri.netloc,
            ):
                raise OidcError(
                    "OIDC verification_uri_complete must match verification_uri origin"
                )

    async def poll_device_token(
        self, session: AsyncOAuth2Client, metadata: OidcMetadata, device_code: SecretStr
    ) -> Mapping[str, Any] | DevicePollWait:
        """RFC 8628 section 3.4/3.5 single device access token poll."""
        response = await session.request(
            "POST",
            metadata.token_endpoint,
            data={
                "grant_type": _DEVICE_CODE_GRANT_TYPE,
                "device_code": device_code.get_secret_value(),
                "client_id": self.config.client_id,
            },
            withhold_token=True,
        )
        if response.status_code == httpx2.codes.OK:
            body = response.json()
            if not isinstance(body, Mapping):
                raise OidcError("OIDC token response is invalid")
            return body
        if response.status_code == httpx2.codes.TOO_MANY_REQUESTS:
            return DevicePollWait(
                slow_down=True,
                retry_after=_parse_retry_after(response.headers.get("retry-after")),
            )
        if response.status_code == httpx2.codes.BAD_REQUEST:
            return self._handle_device_token_error(response)
        response.raise_for_status()
        raise OidcError("OIDC device sign-in failed; retry sign-in")

    @staticmethod
    def _handle_device_token_error(response: httpx2.Response) -> DevicePollWait:
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, Mapping) else None
        if error == "authorization_pending":
            return DevicePollWait()
        if error == "slow_down":
            return DevicePollWait(slow_down=True)
        if error == "access_denied":
            raise OidcError("OIDC sign-in was denied.", reason="access_denied")
        if error == "expired_token":
            raise OidcError("OIDC device code expired; retry sign-in")
        raise OidcError("OIDC device sign-in failed; retry sign-in")

    async def validated_tokens(
        self,
        session: AsyncOAuth2Client,
        metadata: OidcMetadata,
        raw: Mapping[str, Any],
        *,
        nonce: str | None = None,
        previous: OidcTokens | None = None,
    ) -> OidcTokens:
        # Authlib 1.9's OAuth2Client.parse_response_token returns an OAuth2Token
        # mapping; the response fields are defined by RFC 6749 section 5.1.
        token = TokenResponse.model_validate(raw)
        if (
            token.token_type.lower() != "bearer"
            or not token.access_token.get_secret_value()
            or not math.isfinite(token.expires_in)
            or token.expires_in <= 0
        ):
            raise OidcError("OIDC token response is invalid")
        if token.id_token is None and previous is None:
            raise OidcError("OIDC response did not include an ID token")
        subject = previous.subject if previous is not None else ""
        id_token = previous.id_token if previous is not None else SecretStr("")
        id_token_expires_at = (
            previous.id_token_expires_at if previous is not None else None
        )
        if token.id_token is not None:
            response = await session.request(
                "GET", metadata.jwks_uri, withhold_token=True
            )
            response.raise_for_status()
            keys = KeySet.import_key_set(response.json())
            allowed = [
                alg
                for alg in metadata.id_token_signing_alg_values_supported
                if alg in {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"}
            ]
            if not allowed:
                raise OidcError(
                    "OIDC issuer has no supported ID-token signing algorithm"
                )
            decoded = jwt.decode(
                token.id_token.get_secret_value(), keys, algorithms=allowed
            )
            expected_nonce = nonce
            if previous is not None and "nonce" in decoded.claims:
                expected_nonce = previous.nonce
                if expected_nonce is None:
                    raise OidcError(
                        "OIDC re-login required: original nonce is unavailable"
                    )
            claims = CodeIDToken(
                decoded.claims,
                decoded.header,
                options={
                    "iss": {"essential": True, "value": self.config.issuer},
                    "aud": {"essential": True, "value": self.config.client_id},
                },
                params={
                    "nonce": expected_nonce,
                    "client_id": self.config.client_id,
                    "access_token": token.access_token.get_secret_value(),
                },
            )
            _validate_id_token_claims(claims)
            id_token_expires_at = float(claims["exp"])
            new_subject = claims["sub"]
            if not isinstance(new_subject, str) or not new_subject:
                raise OidcError("OIDC identity has no subject")
            if previous is not None and new_subject != subject:
                raise OidcError("OIDC refresh changed the authenticated identity")
            subject = new_subject
            id_token = token.id_token
        refresh_token = token.refresh_token
        if refresh_token is None and previous is not None:
            refresh_token = previous.refresh_token
        session_id = (
            previous.session_id if previous is not None else secrets.token_urlsafe(16)
        )
        return OidcTokens(
            issuer=self.config.issuer,
            client_id=self.config.client_id,
            audience=self.config.audience,
            subject=subject,
            access_token=token.access_token,
            refresh_token=refresh_token,
            id_token=id_token,
            expires_at=time.time() + token.expires_in,
            nonce=previous.nonce if previous is not None else nonce,
            id_token_expires_at=id_token_expires_at,
            session_id=session_id,
        )
