from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import datetime
import ipaddress
from pathlib import Path
import ssl
import sys

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
import httpx2
import pytest
import truststore

from vibe.utils import _truststore_anchors
from vibe.utils.http import VibeAsyncHTTPClient


class _FakeCoreFoundation:
    def __init__(self) -> None:
        self.converted = 0
        self.references: Counter[int] = Counter()

    def convert(self, certs: list[bytes]) -> int:
        self.converted += 1
        array = self.converted
        self.references[array] = 1
        return array

    def retain(self, array: int) -> int:
        self.references[array] += 1
        return array

    def release(self, array: int) -> None:
        self.references[array] -= 1


@pytest.fixture(autouse=True)
def _empty_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_truststore_anchors, "_arrays", {})


def test_the_same_anchors_are_converted_once_and_lent_out() -> None:
    core = _FakeCoreFoundation()
    cached = _truststore_anchors._cached(core.convert, core.retain, core.release)

    first = cached([b"root-a", b"root-b"])
    core.release(first)
    second = cached([b"root-a", b"root-b"])
    core.release(second)

    assert first == second
    assert core.converted == 1
    assert core.references[first] == 1


def test_an_evicted_array_is_released_by_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_truststore_anchors, "_MAX_CACHED", 1)
    core = _FakeCoreFoundation()
    cached = _truststore_anchors._cached(core.convert, core.retain, core.release)

    first = cached([b"root-a"])
    core.release(first)
    core.release(cached([b"root-b"]))

    assert core.references[first] == 0


def test_anchors_read_at_every_handshake_outlive_many_server_chains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_truststore_anchors, "_MAX_CACHED", 2)
    core = _FakeCoreFoundation()
    cached = _truststore_anchors._cached(core.convert, core.retain, core.release)

    for chain in range(5):
        core.release(cached([f"server-{chain}".encode()]))
        core.release(cached([b"root-a", b"root-b"]))

    assert core.converted == 6


def _issue(
    name: str, key: ec.EllipticCurvePrivateKey, issuer: x509.Certificate | None
) -> tuple[x509.Certificate, ec.EllipticCurvePrivateKey]:
    own_key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    builder = (
        x509
        .CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject if issuer is None else issuer.subject)
        .public_key(own_key.public_key() if issuer is not None else key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=30))
    )
    if issuer is None:
        builder = builder.add_extension(
            x509.BasicConstraints(ca=True, path_length=None), critical=True
        ).add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        return builder.sign(key, hashes.SHA256()), key
    builder = builder.add_extension(
        x509.SubjectAlternativeName([
            x509.IPAddress(ipaddress.ip_address("127.0.0.1"))
        ]),
        critical=False,
    ).add_extension(
        x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]),
        critical=False,
    )
    return builder.sign(key, hashes.SHA256()), own_key


def _authority(tmp_path: Path, name: str) -> tuple[Path, ssl.SSLContext]:
    """A CA file, and a server context with a certificate it issued for 127.0.0.1."""
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca, _ = _issue(name, ca_key, None)
    server, server_key = _issue("127.0.0.1", ca_key, ca)
    ca_file = tmp_path / f"{name}.pem"
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    chain = tmp_path / f"{name}-server.pem"
    chain.write_bytes(
        server.public_bytes(serialization.Encoding.PEM)
        + server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(chain)
    return ca_file, server_context


@asynccontextmanager
async def _https_server(context: ssl.SSLContext) -> AsyncIterator[str]:
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0, ssl=context)
    try:
        yield f"https://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.skipif(sys.platform != "darwin", reason="truststore's macOS backend")
@pytest.mark.asyncio
async def test_handshakes_verify_with_cached_anchors(tmp_path: Path) -> None:
    _truststore_anchors.install()
    trusted_ca, trusted_server = _authority(tmp_path, "trusted")
    _, untrusted_server = _authority(tmp_path, "untrusted")
    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=trusted_ca)

    async with _https_server(trusted_server) as url:
        for _ in range(2):
            async with VibeAsyncHTTPClient(verify=context) as client:
                assert (await client.get(url)).text == "ok"
    async with _https_server(untrusted_server) as url:
        async with VibeAsyncHTTPClient(verify=context) as client:
            with pytest.raises(httpx2.ConnectError):
                await client.get(url)


def test_a_cached_lookup_does_not_wait_for_another_conversion() -> None:
    core = _FakeCoreFoundation()
    hits: list[int] = []

    def convert(certs: list[bytes]) -> int:
        # A handshake reading the cached CA list while this conversion runs.
        if certs == [b"server-chain"]:
            hits.append(cached([b"root-a"]))
        return core.convert(certs)

    cached = _truststore_anchors._cached(convert, core.retain, core.release)
    root = cached([b"root-a"])
    chain = cached([b"server-chain"])

    assert hits == [root]
    assert chain != root
    assert core.converted == 2
