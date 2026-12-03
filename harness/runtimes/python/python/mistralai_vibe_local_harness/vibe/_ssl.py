"""Trust anchors and client identity for every TLS connection the Runtime opens.

Model APIs, MCP servers and connector gateways resolve trust through this one
function, so a root that works for one of them works for all of them, and a
client certificate one of them requires is presented to all of them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
import hashlib
import logging
import os
import ssl

import certifi
import truststore

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ClientCertificate:
    """A PEM client certificate presented to servers that ask for one (mTLS).

    ``key_file`` may be omitted when ``cert_file`` also holds the private key.
    ``key_password`` decrypts an encrypted private key.
    """

    cert_file: str
    key_file: str | None = None
    key_password: str | None = field(default=None, repr=False)


def build_ssl_context(
    *,
    use_system_trust_store: bool = False,
    client_certificate: ClientCertificate | None = None,
) -> ssl.SSLContext:
    """The shared context for these settings.

    A client certificate renewed in place, or whose files were fixed (content
    or permissions) after it failed to load, is read again: the context is
    cached per version of its files.
    """
    return _cached_ssl_context(
        use_system_trust_store,
        client_certificate,
        _file_versions(client_certificate),
        _ssl_env_vars(),
    )


type SSLCacheKey = tuple[
    bool,
    tuple[str, str | None, str | None] | None,
    tuple[_FileVersion, ...],
    tuple[str | None, str | None],
]


def ssl_cache_key(
    *,
    use_system_trust_store: bool = False,
    client_certificate: ClientCertificate | None = None,
) -> SSLCacheKey:
    """Stable, secret-free cache key for a TLS context and its backing files."""
    cert_id: tuple[str, str | None, str | None] | None = None
    if client_certificate is not None:
        password_digest = (
            hashlib.sha256(client_certificate.key_password.encode("utf-8")).hexdigest()
            if client_certificate.key_password is not None
            else None
        )
        cert_id = (
            client_certificate.cert_file,
            client_certificate.key_file,
            password_digest,
        )
    return (
        use_system_trust_store,
        cert_id,
        _file_versions(client_certificate),
        _ssl_env_vars(),
    )


def clear_ssl_context_cache() -> None:
    """Forget every cached context, so the next call builds it again."""
    _cached_ssl_context.cache_clear()


# Bounded: each renewal of the certificate files adds an entry.
@lru_cache(maxsize=8)
def _cached_ssl_context(
    use_system_trust_store: bool,
    client_certificate: ClientCertificate | None,
    file_versions: tuple[_FileVersion, ...],
    ssl_env_vars: tuple[str | None, str | None],
) -> ssl.SSLContext:
    del file_versions, ssl_env_vars  # Only part of the cache key.
    context = _trusting_context(use_system_trust_store=use_system_trust_store)
    if client_certificate is not None:
        _load_client_certificate(context, client_certificate)
    return context


def _ssl_env_vars() -> tuple[str | None, str | None]:
    return (os.getenv("SSL_CERT_FILE"), os.getenv("SSL_CERT_DIR"))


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
    context: ssl.SSLContext, certificate: ClientCertificate
) -> None:
    # A server that does not ask for a client certificate never sees it, so
    # one identity can serve every connection.
    try:
        context.load_cert_chain(
            certfile=certificate.cert_file,
            keyfile=certificate.key_file,
            # Never None: OpenSSL would then prompt on the terminal for the
            # passphrase of an encrypted key instead of failing.
            password=certificate.key_password or "",
        )
    except (OSError, ssl.SSLError) as error:
        logger.warning(
            "Failed to load the client certificate: cert_file=%s key_file=%s: %s",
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
        logger.warning(
            "Using the truststore another package injected into ssl: %s",
            injected.__module__,
        )
        return injected(ssl.PROTOCOL_TLS_CLIENT)
    return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)


def _trusting_context(*, use_system_trust_store: bool) -> ssl.SSLContext:
    context = (
        _system_trust_store_context()
        if use_system_trust_store
        else ssl.create_default_context()
    )
    # A trusted intermediate anchors a chain, as in 3.13+ default contexts.
    context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    # certifi is layered on top of the platform roots rather than passed as
    # `create_default_context(cafile=...)`: that argument suppresses
    # `load_default_certs()`, which would drop the OS trust store holding
    # corporate CAs. certifi covers the other direction, where an interpreter
    # shipped by uv or PyInstaller has no usable OpenSSL default store.
    try:
        context.load_verify_locations(cafile=certifi.where())
    except (OSError, ssl.SSLError):
        logger.warning("Failed to load the certifi CA bundle", exc_info=True)
    return _add_custom_roots(context)


def _add_custom_roots(context: ssl.SSLContext) -> ssl.SSLContext:
    cert_file = os.getenv("SSL_CERT_FILE")
    cert_dir = os.getenv("SSL_CERT_DIR")
    if not cert_file and not cert_dir:
        return context
    try:
        context.load_verify_locations(cafile=cert_file, capath=cert_dir)
    except (OSError, ssl.SSLError):
        logger.warning(
            "Failed to load custom SSL certificates: SSL_CERT_FILE=%s SSL_CERT_DIR=%s",
            cert_file,
            cert_dir,
            exc_info=True,
        )
    return context
