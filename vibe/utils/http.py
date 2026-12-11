from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
import ipaddress
import os
import re
import ssl
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from urllib.request import getproxies

import certifi
import httpx2
import truststore

from vibe import __version__
from vibe.utils import AgentEntrypoint

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import (
        ClientCertificate as HarnessClientCertificate,
    )


@dataclass(frozen=True, slots=True)
class ClientCertificate:
    """The PEM client certificate Vibe presents to servers that ask for one."""

    cert_file: str
    key_file: str | None = None
    key_password: str | None = field(default=None, repr=False)


_use_system_trust_store = False
_client_certificate: ClientCertificate | None = None
# Set by `pin_ssl_context`: the TLS settings no longer follow each config load.
_pinned = False


def configure_ssl_context(
    *,
    enable_system_trust_store: bool,
    client_certificate: ClientCertificate | None = None,
) -> None:
    """Use the system trust store, or certifi's, and the client certificate,
    for the process's TLS.

    Does nothing once :func:`pin_ssl_context` has fixed them.
    """
    global _use_system_trust_store, _client_certificate
    if _pinned or (
        _use_system_trust_store == enable_system_trust_store
        and _client_certificate == client_certificate
    ):
        return
    _use_system_trust_store = enable_system_trust_store
    _client_certificate = client_certificate
    build_ssl_context.cache_clear()


def pin_ssl_context(
    *,
    enable_system_trust_store: bool,
    client_certificate: ClientCertificate | None = None,
) -> None:
    """Fix the process's TLS settings, whatever configs it loads later.

    For a process serving many configs at once, where the settings, being the
    process's, cannot follow each.
    """
    global _pinned
    _pinned = False
    configure_ssl_context(
        enable_system_trust_store=enable_system_trust_store,
        client_certificate=client_certificate,
    )
    _pinned = True


def system_trust_store_enabled() -> bool:
    """Whether the process's TLS uses the system trust store."""
    return _use_system_trust_store


def client_certificate() -> ClientCertificate | None:
    """The client certificate the process's TLS presents, if any."""
    return _client_certificate


def harness_client_certificate(
    certificate: ClientCertificate | None,
) -> HarnessClientCertificate | None:
    """``certificate`` as the Harness Runtime takes it."""
    if certificate is None:
        return None
    # Imported here: the Harness stays off the CLI startup path.
    from mistralai_vibe_local_harness.vibe import (
        ClientCertificate as HarnessClientCertificate,
    )

    return HarnessClientCertificate(
        cert_file=certificate.cert_file,
        key_file=certificate.key_file,
        key_password=certificate.key_password,
    )


class _SSLContextCache:
    """The process's SSL context, rebuilt when its client certificate files
    change: a certificate renewed in place, or whose files were fixed (content
    or permissions) after it failed to load, is read again without a restart.

    Pass ``include_client_cert=False`` for untrusted outbound fetches (such as
    local ``web_fetch``) that must inherit corporate/system CA roots without
    ever presenting a configured mTLS client certificate.
    """

    def __init__(self) -> None:
        self._context: ssl.SSLContext | None = None
        self._trust_only_context: ssl.SSLContext | None = None
        self._file_versions: tuple[_FileVersion, ...] = ()

    def __call__(self, *, include_client_cert: bool = True) -> ssl.SSLContext:
        if not include_client_cert:
            if self._trust_only_context is None:
                self._trust_only_context = _trusting_ssl_context()
            return self._trust_only_context
        versions = _file_versions(_client_certificate)
        if self._context is None or versions != self._file_versions:
            self._context = _new_ssl_context()
            self._file_versions = versions
        return self._context

    def cache_clear(self) -> None:
        self._context = None
        self._trust_only_context = None


build_ssl_context = _SSLContextCache()


def _new_ssl_context() -> ssl.SSLContext:
    ctx = _trusting_ssl_context()
    if _client_certificate is not None:
        _load_client_certificate(ctx, _client_certificate)
    return ctx


# A file's identity: an atomic rename changes the inode, a rewrite usually the
# size, which a coarse modification time can miss, and a permission fix only
# the change time.
type _FileVersion = tuple[int, int, int, int] | None


def _file_versions(certificate: ClientCertificate | None) -> tuple[_FileVersion, ...]:
    if certificate is None:
        return ()
    return tuple(
        _file_version(path) for path in (certificate.cert_file, certificate.key_file)
    )


def _file_version(path: str | None) -> _FileVersion:
    if path is None:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino)


def _load_client_certificate(
    ctx: ssl.SSLContext, certificate: ClientCertificate
) -> None:
    # A server that does not ask for a client certificate never sees it, so
    # one identity serves every connection.
    try:
        ctx.load_cert_chain(
            certfile=certificate.cert_file,
            keyfile=certificate.key_file,
            # Never None: OpenSSL would then prompt on the terminal for the
            # passphrase of an encrypted key instead of failing.
            password=certificate.key_password or "",
        )
    except (OSError, ssl.SSLError) as error:
        from vibe.observability.logging import logger

        logger.warning(
            "Failed to load the client certificate: client_cert=%s client_key=%s: %s",
            certificate.cert_file,
            certificate.key_file,
            error,
        )


def _system_trust_store_context() -> ssl.SSLContext:
    # pip-system-certs injects pip's own truststore copy into ssl at startup;
    # ours then captured it as the stdlib class and recurses on verify_mode.
    injected: type[ssl.SSLContext] = ssl.SSLContext
    if injected is not truststore.SSLContext and injected.__module__.endswith(
        "truststore._api"
    ):
        from vibe.observability.logging import logger

        logger.warning(
            "Using the truststore another package injected into ssl: %s",
            injected.__module__,
        )
        return injected(ssl.PROTOCOL_TLS_CLIENT)
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def _trusting_ssl_context() -> ssl.SSLContext:
    if _use_system_trust_store:
        from vibe.utils._truststore_anchors import install

        install()
        ctx = _system_trust_store_context()
        try:
            ctx.load_verify_locations(cafile=certifi.where())
        except (OSError, ssl.SSLError):
            from vibe.observability.logging import logger

            logger.warning("Failed to load the certifi CA bundle")
    else:
        ctx = ssl.create_default_context(cafile=certifi.where())
        # Match the Python 3.13+ default on 3.12: strict RFC 5280 checks.
        ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    # A trusted intermediate anchors a chain, as in 3.13+ default contexts.
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN

    # Custom certs are additive so private-CA users don't lose public roots.
    ssl_cert_file = os.getenv("SSL_CERT_FILE")
    ssl_cert_dir = os.getenv("SSL_CERT_DIR")
    if ssl_cert_file or ssl_cert_dir:
        try:
            ctx.load_verify_locations(cafile=ssl_cert_file, capath=ssl_cert_dir)
        except (OSError, ssl.SSLError):
            from vibe.observability.logging import logger

            logger.warning(
                "Failed to load custom SSL certificates: SSL_CERT_FILE=%s SSL_CERT_DIR=%s",
                ssl_cert_file,
                ssl_cert_dir,
            )
        else:
            if not _use_system_trust_store:
                # The Certifi context validates chains with strict RFC 5280
                # checks (VERIFY_X509_STRICT); the truststore context does
                # not, so only warn on this path.
                from vibe.observability.logging import logger

                logger.warning(
                    "Loaded custom SSL certificates (SSL_CERT_FILE=%s SSL_CERT_DIR=%s); "
                    "certificate chains are validated with strict RFC 5280 checks, "
                    "so a private CA missing SKID/AKID or KeyUsage extensions will "
                    "be rejected",
                    ssl_cert_file,
                    ssl_cert_dir,
                )
    return ctx


_SUPPORTED_PROXY_SCHEMES = "http, https, socks5, socks5h"


def _invalid_proxy_message(scheme: str) -> str:
    return (
        f"Invalid or unsupported proxy URL configured for scheme {scheme!r} "
        f"(supported schemes: {_SUPPORTED_PROXY_SCHEMES})"
    )


class _EnvProxyTransport(httpx2.AsyncBaseTransport):
    def __init__(
        self, proxies: dict[str, str], no_proxy: tuple[str, ...], **kwargs: Any
    ) -> None:
        self._no_proxy = no_proxy
        resolved_kwargs = dict(kwargs)
        verify = resolved_kwargs.pop("verify", True)
        cert = resolved_kwargs.pop("cert", None)
        ssl_context = httpx2.create_ssl_context(
            verify=verify, cert=cert, trust_env=False
        )
        resolved_kwargs["verify"] = ssl_context
        self._direct = httpx2.AsyncHTTPTransport(**resolved_kwargs)
        self._proxies: dict[str, httpx2.AsyncHTTPTransport] = {}
        self._invalid_proxies: set[str] = set()
        for scheme, proxy_url in proxies.items():
            try:
                proxy = _build_proxy(proxy_url, ssl_context)
                self._proxies[scheme] = httpx2.AsyncHTTPTransport(
                    proxy=proxy, **resolved_kwargs
                )
            except (ValueError, httpx2.InvalidURL):
                from vibe.observability.logging import logger

                logger.warning("%s", _invalid_proxy_message(scheme))
                self._invalid_proxies.add(scheme)

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        if _should_bypass_proxy(request.url, self._no_proxy):
            return await self._direct.handle_async_request(request)

        scheme = request.url.scheme
        if scheme in self._invalid_proxies:
            raise httpx2.ProxyError(_invalid_proxy_message(scheme), request=request)
        transport = self._proxies.get(scheme)
        if transport is None:
            if "all" in self._invalid_proxies:
                raise httpx2.ProxyError(_invalid_proxy_message("all"), request=request)
            transport = self._proxies.get("all") or self._direct
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        transports = [self._direct, *self._proxies.values()]
        first_error: BaseException | None = None
        for transport in dict.fromkeys(transports):
            try:
                await transport.aclose()
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error


def _build_proxy(url: str, ssl_context: ssl.SSLContext) -> httpx2.Proxy:
    proxy = httpx2.Proxy(url)
    if proxy.url.scheme == "https":
        proxy.ssl_context = ssl_context
    return proxy


def build_proxy_aware_transport(
    **transport_kwargs: Any,
) -> httpx2.AsyncBaseTransport | None:
    """Build Vibe's CIDR-aware env/OS proxy transport, or ``None`` if no proxy is set.

    Callers that cannot subclass ``VibeAsyncHTTPClient`` (such as Authlib's
    ``AsyncOAuth2Client``) can pass the returned transport when non-``None`` to
    share the exact proxy, CIDR ``NO_PROXY``, and TLS trust policy.
    """
    proxy_info = getproxies()
    proxies = {
        scheme: proxy_url
        for scheme in ("http", "https", "all")
        if (proxy_url := _normalize_proxy_url(proxy_info.get(scheme)))
    }
    if not proxies:
        return None
    transport_kwargs = {**transport_kwargs, "trust_env": False}
    return _EnvProxyTransport(
        proxies,
        tuple(
            part.strip() for part in proxy_info.get("no", "").split(",") if part.strip()
        ),
        **transport_kwargs,
    )


class VibeAsyncHTTPClient(httpx2.AsyncClient):
    """HTTPX2 client that works around HTTPX2's CIDR NO_PROXY limitation."""

    def __init__(self, **kwargs: Any) -> None:
        kwargs["trust_env"] = False
        if (
            kwargs.get("transport") is None
            and kwargs.get("proxy") is None
            and kwargs.get("mounts") is None
        ):
            transport_kwargs = {
                key: kwargs[key]
                for key in ("verify", "cert", "http1", "http2", "limits")
                if key in kwargs
            }
            if (
                proxy_transport := build_proxy_aware_transport(**transport_kwargs)
            ) is not None:
                for key in transport_kwargs:
                    kwargs.pop(key, None)
                kwargs["transport"] = proxy_transport
        super().__init__(**kwargs)


def _normalize_proxy_url(value: str | None) -> str | None:
    if value is None or not (value := value.strip()):
        return None
    if "://" in value:
        return value
    return f"http://{value}"


_IPV4_MAX_PARTS = 4
_HEX_PREFIX_LEN = 2
_IPV4_OCTET_MAX = 0xFF


def _normalize_no_proxy_host(raw_host: str) -> str:
    host = raw_host.strip("[]").rstrip(".").lower()
    if not host:
        return ""
    zone_stripped = host.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(zone_stripped)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ip)
    except ValueError:
        pass
    # Normalize non-canonical IPv4 literals (e.g. decimal/octal/hex/shortened).
    parts = host.split(".")
    if 1 <= len(parts) <= _IPV4_MAX_PARTS and all(parts):
        values: list[int] = []
        valid = True
        for part in parts:
            if part.startswith(("0x", "0X")) and len(part) > _HEX_PREFIX_LEN:
                try:
                    values.append(int(part, 16))
                except ValueError:
                    valid = False
                    break
            elif len(part) > 1 and part.startswith("0"):
                if not all(c in "01234567" for c in part):
                    valid = False
                    break
                values.append(int(part, 8))
            elif part.isdigit():
                values.append(int(part, 10))
            else:
                valid = False
                break
        if valid and values:
            last_max = (1 << (8 * (5 - len(values)))) - 1
            if values[-1] <= last_max and all(
                0 <= v <= _IPV4_OCTET_MAX for v in values[:-1]
            ):
                addr_int = values[-1]
                for idx, val in enumerate(values[:-1]):
                    addr_int |= val << (24 - 8 * idx)
                return str(ipaddress.IPv4Address(addr_int))
    return host


def _should_bypass_proxy(url: httpx2.URL, no_proxy: tuple[str, ...]) -> bool:
    host = url.host
    if host is None:
        return False

    host = _normalize_no_proxy_host(host)
    if not host:
        return False
    port = url.port or {"http": 80, "https": 443}.get(url.scheme)
    for rule in no_proxy:
        if _no_proxy_rule_matches(rule.lower(), host, url.scheme, port):
            return True
    return False


def _no_proxy_rule_matches(rule: str, host: str, scheme: str, port: int | None) -> bool:
    if rule == "*":
        return True

    if (matches := _ip_network_rule_matches(rule, host)) is not None:
        return matches

    parsed_rule = _parse_no_proxy_host_rule(rule, scheme)
    if parsed_rule is None:
        return False
    rule, rule_port = parsed_rule

    if rule_port is not None and rule_port != port:
        return False

    if (matches := _ip_literal_rule_matches(rule, host)) is not None:
        return matches

    return _host_rule_matches(rule, host)


def _ip_network_rule_matches(rule: str, host: str) -> bool | None:
    try:
        network = ipaddress.ip_network(rule.strip("[]"), strict=False)
    except ValueError:
        return None

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip in network


def _ip_literal_rule_matches(rule: str, host: str) -> bool | None:
    try:
        rule_ip = ipaddress.ip_address(rule)
    except ValueError:
        return None

    try:
        host_ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return host_ip == rule_ip


def _host_rule_matches(rule: str, host: str) -> bool:
    rule = rule.rstrip(".")
    if not rule:
        return False
    if rule.startswith("."):
        return host.endswith(rule)
    return host == rule or host.endswith(f".{rule}")


def _parse_no_proxy_host_rule(rule: str, scheme: str) -> tuple[str, int | None] | None:
    port: int | None = None
    if "://" in rule:
        parsed = urlparse(rule)
        if parsed.scheme and parsed.scheme != scheme:
            return None
        try:
            port = parsed.port
        except ValueError:
            return None
        rule = parsed.hostname or ""
    elif rule.startswith("["):
        parsed = urlparse(f"//{rule}")
        try:
            port = parsed.port
        except ValueError:
            return None
        rule = parsed.hostname or rule
    elif rule.count(":") == 1:
        rule_host, _, raw_rule_port = rule.partition(":")
        if raw_rule_port.isdigit():
            rule = rule_host
            port = int(raw_rule_port)

    if not rule:
        return None
    return rule, port


def get_user_agent(backend: str | None) -> str:
    user_agent = f"Mistral-Vibe/{__version__}"
    if backend == "mistral":
        mistral_sdk_prefix = "mistral-client-python/"
        user_agent = f"{mistral_sdk_prefix}{user_agent}"
    return user_agent


# The `clientInfo.name` of the MCP `initialize` requests vibe builds itself (legacy
# tool listing, OAuth login probe); the version is `__version__`. It must stay the
# `mistral-vibe` distribution name, which the Harness sends for every session it
# opens, so a server sees one client.
MCP_CLIENT_NAME = "mistral-vibe"


def mcp_user_agent(entrypoint: AgentEntrypoint) -> str:
    """connectors-gateway attributes MCP calls by this prefix; non-Desktop stays CLI."""
    if entrypoint == "desktop":
        return f"MistralAI-VibeDesktop/{__version__}"
    return f"MistralAI-VibeCLI/{__version__}"


def with_user_agent(headers: Mapping[str, str], backend: str | None) -> dict[str, str]:
    """``headers`` plus Vibe's User-Agent, unless they already set one."""
    merged = dict(headers)
    if not any(name.lower() == "user-agent" for name in merged):
        merged["user-agent"] = get_user_agent(backend)
    return merged


def get_server_url_from_api_base(api_base: str) -> str | None:
    match = re.match(r"(https?://.+)(/v\d+.*)", api_base)
    return match.group(1) if match else None


__all__ = [
    "MCP_CLIENT_NAME",
    "ClientCertificate",
    "VibeAsyncHTTPClient",
    "build_proxy_aware_transport",
    "build_ssl_context",
    "client_certificate",
    "configure_ssl_context",
    "get_server_url_from_api_base",
    "get_user_agent",
    "harness_client_certificate",
    "mcp_user_agent",
    "pin_ssl_context",
    "system_trust_store_enabled",
    "with_user_agent",
]
