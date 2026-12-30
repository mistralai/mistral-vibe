"""Hardened local ``web_fetch`` tool implementation for Vibe app server."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import ssl
from typing import TYPE_CHECKING, Any
from urllib.parse import urljoin
import zlib

from vibe import __version__
from vibe.core.tools.builtins.web_fetch import (
    ValidatedUrl,
    WebFetchArgs,
    WebFetchConfig,
    WebFetchResult,
    is_internal_host,
    is_loopback_hostname,
    parse_and_validate_url,
    parse_web_fetch_config,
)

if TYPE_CHECKING:
    import httpx2

    from vibe.app_server.web_tools._ssrf import DnsResolver, PinnedWebFetchTransport
    from vibe.utils.http import VibeAsyncHTTPClient

WEB_FETCH_TOOL_NAME = "web_fetch"

WEB_FETCH_TOOL_DESCRIPTION = (
    "Fetch content from an HTTP or HTTPS URL locally and convert HTML pages to "
    "Markdown. Requires a full http:// or https:// URL. Reads text content "
    "(HTML, Markdown, plain text, JSON, XML, CSV) and refuses binary files "
    "(PDFs, images, archives, executables). Follows same-origin redirects up to "
    "5 hops; cross-origin redirects are returned as a redirect notice so you can "
    "issue a separate web_fetch call if needed."
)

_MAX_REDIRECTS = 5
_HTTP_PORT = 80
_HTTPS_PORT = 443
_HTTP_ERROR_MIN = 400
_HTTP_TOO_MANY_REQUESTS = 429
_HTTP_SERVER_ERROR_MIN = 500
_CONNECT_TIMEOUT_S = 10.0
_READ_TIMEOUT_S = 15.0
_HTML_PARSE_TIMEOUT_S = 10.0
_ZLIB_ANY_HEADER = 32 + zlib.MAX_WBITS
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_SNIFF_LIMIT = 1_024
_DECOMPRESS_CHUNK_BYTES = 65_536
_RAW_WIRE_MULTIPLIER = 2


class WebFetchError(ValueError):
    """Raised when a local web_fetch request fails or is refused."""


def _request_headers() -> dict[str, str]:
    return {
        "User-Agent": f"Mistral-Vibe/{__version__} (user-initiated fetch)",
        "Accept": (
            "text/markdown, text/html;q=0.9, text/plain;q=0.8, "
            "application/json;q=0.7, */*;q=0.1"
        ),
        "Accept-Encoding": "gzip, br",
    }


def _should_attempt_https_upgrade(
    validated: ValidatedUrl, config: WebFetchConfig
) -> bool:
    """Public ``http://`` URLs on port 80 try ``https://`` first when port 443 is allowed."""
    if validated.scheme != "http" or validated.port != _HTTP_PORT:
        return False
    if _HTTPS_PORT not in config.allowed_ports:
        return False
    if is_loopback_hostname(validated.host):
        return False
    return not is_internal_host(
        validated.host,
        private_hosts=config.private_hosts,
        allow_loopback=config.allow_loopback,
    )


def _upgrade_url_to_https(url: str) -> str:
    import httpx2

    return str(httpx2.URL(url).copy_with(scheme="https", port=None))


def _is_auto_follow_redirect(current: ValidatedUrl, target: ValidatedUrl) -> bool:
    """Allow automatic follow ONLY for same-origin or same-host ``http -> https`` upgrade."""
    if target.origin == current.origin:
        return True
    return (
        current.scheme == "http"
        and target.scheme == "https"
        and current.host == target.host
        and current.port == _HTTP_PORT
        and target.port == _HTTPS_PORT
    )


def _format_size(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "unknown size"
    return f"{num_bytes:,} bytes"


def _parse_content_length(headers: httpx2.Headers) -> int | None:
    raw = headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if value >= 0 else None


class _BoundedBodyBuffer:
    """Accumulates decompressed response bytes while enforcing size and binary checks."""

    def __init__(self, *, limit: int, declared_charset: str | None) -> None:
        self._limit = limit
        self._declared_charset = declared_charset
        self._body = bytearray()
        self._sniffed = False

    @property
    def remaining(self) -> int:
        left = self._limit + 1 - len(self._body)
        if left <= 0:
            raise WebFetchError(
                f"Response exceeded the maximum decompressed download size of {self._limit:,} bytes."
            )
        return left

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        self._body.extend(chunk)
        if len(self._body) > self._limit:
            raise WebFetchError(
                f"Response exceeded the maximum decompressed download size of {self._limit:,} bytes."
            )
        if not self._sniffed and len(self._body) >= _SNIFF_LIMIT:
            self._sniffed = True
            self._check_binary(partial=True)

    def finish(self) -> bytes:
        return bytes(self._body)

    def _check_binary(self, *, partial: bool) -> None:
        from vibe.app_server.web_tools._html import sniff_binary_type

        binary_mime = sniff_binary_type(
            bytes(self._body), charset=self._declared_charset
        )
        if binary_mime is not None:
            suffix = "+" if partial else ""
            raise WebFetchError(
                f"Refused binary response ({binary_mime}, {_format_size(len(self._body))}{suffix}): "
                "web_fetch supports text content only."
            )


def _create_decompressor(encoding: str) -> tuple[str, Any]:
    if encoding in {"", "identity"}:
        return "identity", None
    if encoding in {"gzip", "x-gzip", "deflate"}:
        return "zlib", zlib.decompressobj(_ZLIB_ANY_HEADER)
    if encoding == "br":
        import brotli

        return "brotli", brotli.Decompressor()
    raise WebFetchError(
        f"Unsupported Content-Encoding {encoding!r}; expected identity, gzip, or br."
    )


def _feed_decompressor(
    mode: str, decoder: Any, raw: bytes, buf: _BoundedBodyBuffer
) -> None:
    if mode == "identity":
        buf.append(raw)
        return
    if mode == "zlib":
        pending = raw
        while pending:
            chunk_limit = min(buf.remaining, _DECOMPRESS_CHUNK_BYTES)
            buf.append(decoder.decompress(pending, chunk_limit))
            pending = decoder.unconsumed_tail
        return
    chunk_limit = min(buf.remaining, _DECOMPRESS_CHUNK_BYTES)
    buf.append(decoder.process(raw, output_buffer_limit=chunk_limit))
    while not decoder.is_finished():
        next_limit = min(buf.remaining, _DECOMPRESS_CHUNK_BYTES)
        extra = decoder.process(b"", output_buffer_limit=next_limit)
        if not extra:
            break
        buf.append(extra)


async def _read_bounded_body(
    response: httpx2.Response, *, max_download_bytes: int, declared_charset: str | None
) -> bytes:
    """Stream response bytes with bounded decompression, wire cap, and early binary sniffing."""
    import brotli

    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    mode, decoder = _create_decompressor(encoding)
    buf = _BoundedBodyBuffer(
        limit=max_download_bytes, declared_charset=declared_charset
    )
    max_wire_bytes = max_download_bytes * _RAW_WIRE_MULTIPLIER
    raw_wire_bytes = 0
    try:
        async for raw in response.aiter_raw():
            if not raw:
                continue
            raw_wire_bytes += len(raw)
            if raw_wire_bytes > max_wire_bytes:
                raise WebFetchError(
                    f"Compressed stream exceeded the maximum raw transfer limit of {max_wire_bytes:,} bytes."
                )
            _feed_decompressor(mode, decoder, raw, buf)
        if mode == "zlib" and decoder is not None:
            # Default buffer size (16 KiB) avoids pre-allocating a huge flush buffer.
            buf.append(decoder.flush())
            if raw_wire_bytes > 0 and not decoder.eof:
                raise WebFetchError(
                    "Failed to decompress response body: truncated compressed stream."
                )
        elif mode == "brotli" and decoder is not None:
            if raw_wire_bytes > 0 and not decoder.is_finished():
                raise WebFetchError(
                    "Failed to decompress response body: truncated compressed stream."
                )
    except (zlib.error, brotli.error) as error:
        raise WebFetchError(
            "Failed to decompress response body: malformed compressed stream."
        ) from error
    return buf.finish()


def _format_http_error(status_code: int) -> str:
    if status_code in {404, 410}:
        return f"The requested page was not found (HTTP {status_code})."
    if status_code == _HTTP_TOO_MANY_REQUESTS or status_code >= _HTTP_SERVER_ERROR_MIN:
        return f"The remote server is temporarily unavailable (HTTP {status_code})."
    return f"The request failed with HTTP {status_code}."


class _InitialConnectError(Exception):
    """Connection/TLS error on hop 0 before any HTTP response was received."""


def _parse_redirect(
    current: ValidatedUrl,
    status: int,
    headers: httpx2.Headers,
    *,
    config: WebFetchConfig,
    hop: int,
) -> ValidatedUrl | WebFetchResult:
    location = headers.get("location")
    if not location:
        raise WebFetchError(
            f"Received redirect (HTTP {status}) without a Location header."
        )
    next_url = urljoin(current.url, location.strip())
    try:
        target = parse_and_validate_url(next_url, allowed_ports=config.allowed_ports)
    except ValueError as error:
        raise WebFetchError(f"Redirect target rejected: {error}") from error

    if not _is_auto_follow_redirect(current, target):
        from vibe.app_server.web_tools._html import wrap_untrusted_web_content

        notice = (
            f"Redirected to a different origin ({target.url}). "
            "Cross-origin redirects are not followed automatically; "
            "call web_fetch again with the target URL to fetch it."
        )
        return WebFetchResult(
            url=current.url,
            content=wrap_untrusted_web_content(
                notice, url=current.url, content_type="text/plain"
            ),
            content_type="text/plain",
            was_truncated=False,
        )
    if hop >= _MAX_REDIRECTS:
        raise WebFetchError(f"Exceeded maximum of {_MAX_REDIRECTS} redirects.")
    return target


def _decode_and_render_sync(
    raw_bytes: bytes, *, url: str, media_type: str, declared_charset: str | None
) -> tuple[str, str]:
    from vibe.app_server.web_tools._html import (
        decode_bytes,
        format_text_body,
        html_to_markdown,
        is_html_media_type,
        sniff_full_body_binary,
    )

    if raw_bytes:
        binary_mime = sniff_full_body_binary(raw_bytes, charset=declared_charset)
        if binary_mime is not None:
            raise WebFetchError(
                f"Refused binary response ({binary_mime}, {_format_size(len(raw_bytes))}): "
                "web_fetch supports text content only."
            )
    text = decode_bytes(raw_bytes, declared_charset=declared_charset)
    if is_html_media_type(media_type):
        return html_to_markdown(text, base_url=url), "text/markdown"
    return (
        format_text_body(text, media_type=media_type, raw_byte_length=len(raw_bytes)),
        media_type,
    )


async def _render_fetched_body(
    raw_bytes: bytes, *, url: str, media_type: str, declared_charset: str | None
) -> WebFetchResult:
    from vibe.app_server.web_tools._html import wrap_untrusted_web_content

    try:
        async with asyncio.timeout(_HTML_PARSE_TIMEOUT_S):
            body, output_type = await asyncio.to_thread(
                _decode_and_render_sync,
                raw_bytes,
                url=url,
                media_type=media_type,
                declared_charset=declared_charset,
            )
    except TimeoutError as error:
        raise WebFetchError(
            f"Content processing exceeded the {_HTML_PARSE_TIMEOUT_S:.0f}s budget."
        ) from error

    wrapped = wrap_untrusted_web_content(body, url=url, content_type=output_type)
    return WebFetchResult(
        url=url, content=wrapped, content_type=output_type, was_truncated=False
    )


def _validate_response_headers(
    response: httpx2.Response, *, config: WebFetchConfig
) -> str:
    from vibe.app_server.web_tools._html import is_binary_media_type, parse_media_type

    if response.status_code >= _HTTP_ERROR_MIN:
        raise WebFetchError(_format_http_error(response.status_code))
    content_length = _parse_content_length(response.headers)
    if content_length is not None and content_length > config.max_download_bytes:
        raise WebFetchError(
            f"Response size ({content_length:,} bytes) exceeds the maximum "
            f"download limit of {config.max_download_bytes:,} bytes."
        )
    media_type = parse_media_type(response.headers.get("content-type", "text/plain"))
    if is_binary_media_type(media_type):
        raise WebFetchError(
            f"Refused binary content type {media_type!r} "
            f"({_format_size(content_length)}): web_fetch supports text content only."
        )
    return media_type


async def _fetch_with_redirects(
    initial_validated: ValidatedUrl,
    *,
    client: VibeAsyncHTTPClient,
    pinned_transport: PinnedWebFetchTransport | None,
    config: WebFetchConfig,
    dns_resolver: DnsResolver | None,
    allow_initial_fallback: bool = False,
) -> WebFetchResult:
    import httpx2

    from vibe.app_server.web_tools._ssrf import resolve_and_validate_host

    current = initial_validated
    headers = _request_headers()

    for hop in range(_MAX_REDIRECTS + 1):
        via_proxy = (
            pinned_transport.uses_proxy_for(httpx2.URL(current.url))
            if pinned_transport is not None
            else False
        )
        resolved_ips = await resolve_and_validate_host(
            current.host,
            current.port,
            config,
            resolver=dns_resolver,
            via_proxy=via_proxy,
        )
        if pinned_transport is not None and not via_proxy:
            pinned_transport.network_backend.pin(
                current.host, current.port, resolved_ips
            )

        client.cookies.clear()
        try:
            stream_cm = client.stream("GET", current.url, headers=headers)
            response = await stream_cm.__aenter__()
        except (httpx2.ConnectError, httpx2.ConnectTimeout, ssl.SSLError) as error:
            if hop == 0 and allow_initial_fallback:
                raise _InitialConnectError() from error
            raise
        try:
            if response.status_code in _REDIRECT_STATUSES:
                next_step = _parse_redirect(
                    current,
                    response.status_code,
                    response.headers,
                    config=config,
                    hop=hop,
                )
                if isinstance(next_step, WebFetchResult):
                    return next_step
                current = next_step
                continue

            media_type = _validate_response_headers(response, config=config)
            declared_charset = response.charset_encoding
            raw_bytes = await _read_bounded_body(
                response,
                max_download_bytes=config.max_download_bytes,
                declared_charset=declared_charset,
            )
        finally:
            await stream_cm.__aexit__(None, None, None)

        return await _render_fetched_body(
            raw_bytes,
            url=current.url,
            media_type=media_type,
            declared_charset=declared_charset,
        )

    raise WebFetchError(f"Exceeded maximum of {_MAX_REDIRECTS} redirects.")


def resolved_web_fetch_config(overrides: Mapping[str, Any] | None) -> WebFetchConfig:
    """Parse ``[tools.web_fetch]`` config safely without dropping security policy."""
    return parse_web_fetch_config(overrides)


async def run_web_fetch(
    args: WebFetchArgs,
    *,
    config: WebFetchConfig,
    dns_resolver: DnsResolver | None = None,
    ssl_context: ssl.SSLContext | None = None,
    http_transport: httpx2.AsyncBaseTransport | None = None,
) -> WebFetchResult:
    """Execute a hardened local HTTP(S) fetch with SSRF protection and DNS pinning."""
    import httpx2

    from vibe.app_server.web_tools._ssrf import PinnedWebFetchTransport, SSRFError
    from vibe.utils.http import VibeAsyncHTTPClient

    try:
        validated = parse_and_validate_url(args.url, allowed_ports=config.allowed_ports)
    except ValueError as error:
        raise WebFetchError(str(error)) from error

    total_timeout = min(
        args.timeout if args.timeout is not None else config.timeout_seconds,
        config.timeout_seconds,
    )
    request_timeout = httpx2.Timeout(
        connect=min(_CONNECT_TIMEOUT_S, float(total_timeout)),
        read=min(_READ_TIMEOUT_S, float(total_timeout)),
        write=min(_CONNECT_TIMEOUT_S, float(total_timeout)),
        pool=min(_CONNECT_TIMEOUT_S, float(total_timeout)),
    )

    pinned_transport = (
        PinnedWebFetchTransport(ssl_context=ssl_context)
        if http_transport is None
        else (
            http_transport
            if isinstance(http_transport, PinnedWebFetchTransport)
            else None
        )
    )
    active_transport = http_transport or pinned_transport

    try:
        async with asyncio.timeout(float(total_timeout)):
            async with VibeAsyncHTTPClient(
                transport=active_transport,
                follow_redirects=False,
                timeout=request_timeout,
                max_redirects=0,
                auth=None,
            ) as client:
                if _should_attempt_https_upgrade(validated, config):
                    upgraded = parse_and_validate_url(
                        _upgrade_url_to_https(validated.url),
                        allowed_ports=config.allowed_ports,
                    )
                    try:
                        return await _fetch_with_redirects(
                            upgraded,
                            client=client,
                            pinned_transport=pinned_transport,
                            config=config,
                            dns_resolver=dns_resolver,
                            allow_initial_fallback=True,
                        )
                    except _InitialConnectError:
                        # Single fallback to original http:// on same host only for
                        # hop-0 connection/TLS errors (never for SSRF/policy/redirect/HTTP errors).
                        return await _fetch_with_redirects(
                            validated,
                            client=client,
                            pinned_transport=pinned_transport,
                            config=config,
                            dns_resolver=dns_resolver,
                        )

                return await _fetch_with_redirects(
                    validated,
                    client=client,
                    pinned_transport=pinned_transport,
                    config=config,
                    dns_resolver=dns_resolver,
                )
    except TimeoutError as error:
        raise WebFetchError(
            f"Request timed out after {total_timeout} seconds."
        ) from error
    except SSRFError as error:
        raise WebFetchError(str(error)) from error
    except httpx2.TimeoutException as error:
        raise WebFetchError(
            f"Request timed out after {total_timeout} seconds."
        ) from error
    except httpx2.ProxyError as error:
        raise WebFetchError(f"Proxy error while fetching URL: {error}") from error
    except httpx2.RequestError as error:
        raise WebFetchError(
            f"Network error while fetching URL: {type(error).__name__}"
        ) from error


__all__ = [
    "WEB_FETCH_TOOL_DESCRIPTION",
    "WEB_FETCH_TOOL_NAME",
    "WebFetchError",
    "resolved_web_fetch_config",
    "run_web_fetch",
]
