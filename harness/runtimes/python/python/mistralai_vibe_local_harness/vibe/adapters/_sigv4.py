"""AWS Signature Version 4 request signing, for header-signed requests.

A request is signed once it is final: its method, URL, headers, body and the
time of sending all enter the signature, and AWS refuses a signature more than
a few minutes old. A caller therefore signs each attempt just before sending
it, and signs a retried attempt again.

Only what this Runtime sends is supported: header authorization (not a
presigned query string), a body hashed into the canonical request, and a
URL path that is already normalized. The path is signed as the HTTP client
sends it, percent-encoded, and is encoded once more for the canonical
request, as every AWS service except S3 expects.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
import hashlib
import hmac
from urllib.parse import quote, unquote, urlsplit

import httpx2

from mistralai_vibe_local_harness.vibe._credentials import AwsCredentials

__all__ = ["sign_request"]

_ALGORITHM = "AWS4-HMAC-SHA256"
_UNRESERVED = "-_.~"
# Never signed: the signer replaces the caller's ``Authorization`` with its
# own, so a signed copy would name a value no server receives.
_UNSIGNED = frozenset({"authorization"})


def sign_request(
    *,
    method: str,
    url: str,
    headers: Iterable[tuple[str, str]],
    body: bytes,
    credentials: AwsCredentials,
    region: str,
    service: str,
    now: datetime,
    signed_headers: Iterable[str] | None = None,
) -> dict[str, str]:
    """The headers that authorize the request: add them to the request as sent.

    The result holds ``Authorization``, ``X-Amz-Date`` and, for temporary
    credentials, ``X-Amz-Security-Token``. ``Host`` is signed from ``url``
    and left for the HTTP client to send.

    ``signed_headers`` names the request headers to sign besides those, by
    any case; ``None`` signs every header given but ``Authorization``, which
    the result replaces. A header that is not signed can change on the way,
    for example through a proxy, without breaking the signature.
    """
    timestamp = now.astimezone(UTC)
    amz_date = timestamp.strftime("%Y%m%dT%H%M%SZ")
    scope = f"{timestamp:%Y%m%d}/{region}/{service}/aws4_request"
    parts = urlsplit(url)

    selected = (
        None if signed_headers is None else {name.lower() for name in signed_headers}
    )
    pairs = list(headers)
    added = {"host": _host(parts.scheme, parts.netloc), "x-amz-date": amz_date}
    if credentials.session_token:
        added["x-amz-security-token"] = credentials.session_token
    canonical_headers = _canonical_headers(
        [
            (name, value)
            for name, value in pairs
            # The signer's own values win: a caller's copy would be joined
            # with them into a value no server receives.
            if name.strip().lower() not in added
            and name.strip().lower() not in _UNSIGNED
            and (selected is None or name.strip().lower() in selected)
        ]
        + list(added.items())
    )
    signed = ";".join(canonical_headers)

    canonical_request = "\n".join((
        method.upper(),
        _canonical_path(url),
        _canonical_query(parts.query),
        "".join(f"{name}:{value}\n" for name, value in canonical_headers.items()),
        signed,
        hashlib.sha256(body).hexdigest(),
    ))
    string_to_sign = "\n".join((
        _ALGORITHM,
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode()).hexdigest(),
    ))
    key = _signing_key(credentials.secret_access_key, timestamp, region, service)
    signature = hmac.new(key, string_to_sign.encode(), hashlib.sha256).hexdigest()

    result = {
        "Authorization": (
            f"{_ALGORITHM} Credential={credentials.access_key_id}/{scope}, "
            f"SignedHeaders={signed}, Signature={signature}"
        ),
        "X-Amz-Date": amz_date,
    }
    if credentials.session_token:
        result["X-Amz-Security-Token"] = credentials.session_token
    return result


def _host(scheme: str, netloc: str) -> str:
    """The ``Host`` header an HTTP client sends: the port only when not default."""
    host = netloc.rpartition("@")[2].lower()
    default_port = {"https": ":443", "http": ":80"}.get(scheme)
    if default_port and host.endswith(default_port):
        return host.removesuffix(default_port)
    return host


def _canonical_path(url: str) -> str:
    # Taken from the HTTP client, which percent-encodes a raw character
    # (``/a b`` is sent as ``/a%20b``) and keeps an existing escape: the
    # server encodes again what it received, not what the caller wrote.
    sent = httpx2.URL(url).raw_path.partition(b"?")[0].decode("ascii")
    return quote(sent or "/", safe="/" + _UNRESERVED)


def _canonical_query(query: str) -> str:
    # Decoded first so a query that is already percent-encoded is encoded
    # once, as the server does, and not twice.
    if not query:
        return ""
    params: list[tuple[str, str]] = []
    for item in query.split("&"):
        name, _, value = item.partition("=")
        params.append((_encode_query_part(name), _encode_query_part(value)))
    return "&".join(f"{name}={value}" for name, value in sorted(params))


def _encode_query_part(part: str) -> str:
    return quote(unquote(part), safe=_UNRESERVED)


def _canonical_headers(pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
    """Lowercased names in order; repeated values joined with commas in the
    order sent; surrounding spaces trimmed and inner runs of spaces collapsed.
    """
    merged: dict[str, list[str]] = {}
    for name, value in pairs:
        merged.setdefault(name.strip().lower(), []).append(" ".join(value.split()))
    return {name: ",".join(merged[name]) for name in sorted(merged)}


def _signing_key(
    secret_access_key: str, timestamp: datetime, region: str, service: str
) -> bytes:
    key = f"AWS4{secret_access_key}".encode()
    for part in (f"{timestamp:%Y%m%d}", region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    return key
