"""A private CA, a server that requires a client certificate, and the files
a client presents to it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import datetime
import ipaddress
from pathlib import Path
import socket
import ssl
import threading

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

KEY_PASSWORD = "correct horse"


@dataclass(frozen=True, slots=True)
class MTLSFiles:
    ca_file: Path
    server_cert_file: Path
    server_key_file: Path
    client_cert_file: Path
    client_key_file: Path
    encrypted_client_key_file: Path
    # A client certificate signed by a CA the server does not trust.
    stranger_cert_file: Path
    stranger_key_file: Path


def write_mtls_files(directory: Path) -> MTLSFiles:
    ca_key, ca_cert = _certificate_authority("Test CA")
    stranger_ca_key, stranger_ca_cert = _certificate_authority("Stranger CA")
    server_key, server_cert = _leaf(
        ca_key, ca_cert, "localhost", ExtendedKeyUsageOID.SERVER_AUTH
    )
    client_key, client_cert = _leaf(
        ca_key, ca_cert, "client", ExtendedKeyUsageOID.CLIENT_AUTH
    )
    stranger_key, stranger_cert = _leaf(
        stranger_ca_key, stranger_ca_cert, "stranger", ExtendedKeyUsageOID.CLIENT_AUTH
    )
    files = MTLSFiles(
        ca_file=directory / "ca.pem",
        server_cert_file=directory / "server.pem",
        server_key_file=directory / "server.key",
        client_cert_file=directory / "client.pem",
        client_key_file=directory / "client.key",
        encrypted_client_key_file=directory / "client-encrypted.key",
        stranger_cert_file=directory / "stranger.pem",
        stranger_key_file=directory / "stranger.key",
    )
    files.ca_file.write_bytes(_pem(ca_cert))
    files.server_cert_file.write_bytes(_pem(server_cert))
    files.server_key_file.write_bytes(_key_pem(server_key))
    files.client_cert_file.write_bytes(_pem(client_cert))
    files.client_key_file.write_bytes(_key_pem(client_key))
    files.encrypted_client_key_file.write_bytes(
        _key_pem(client_key, password=KEY_PASSWORD)
    )
    files.stranger_cert_file.write_bytes(_pem(stranger_cert))
    files.stranger_key_file.write_bytes(_key_pem(stranger_key))
    return files


@dataclass(frozen=True, slots=True)
class IntermediateChainFiles:
    intermediate_file: Path
    server_chain_file: Path
    server_key_file: Path


def write_intermediate_chain_files(directory: Path) -> IntermediateChainFiles:
    """A server certificate issued by an intermediate CA, itself issued by a root."""
    root = _certificate_authority("Test Root CA")
    intermediate_key, intermediate_cert = _certificate_authority(
        "Test Issuing CA", issuer=root
    )
    server_key, server_cert = _leaf(
        intermediate_key,
        intermediate_cert,
        "localhost",
        ExtendedKeyUsageOID.SERVER_AUTH,
    )
    files = IntermediateChainFiles(
        intermediate_file=directory / "intermediate.pem",
        server_chain_file=directory / "server-chain.pem",
        server_key_file=directory / "server-chain.key",
    )
    files.intermediate_file.write_bytes(_pem(intermediate_cert))
    files.server_chain_file.write_bytes(_pem(server_cert) + _pem(intermediate_cert))
    files.server_key_file.write_bytes(_key_pem(server_key))
    return files


@contextmanager
def tls_server(files: IntermediateChainFiles) -> Iterator[int]:
    """Serve one connection on localhost, answering ``ok``; yield the port."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(files.server_chain_file, files.server_key_file)
    with _serve_once(context) as port:
        yield port


@contextmanager
def mtls_server(files: MTLSFiles) -> Iterator[int]:
    """Serve one connection on localhost: answer ``ok`` to a client whose
    certificate the test CA signed, and close the connection on any other;
    yield the port.
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(files.server_cert_file, files.server_key_file)
    context.load_verify_locations(cafile=files.ca_file)
    context.verify_mode = ssl.CERT_REQUIRED
    with _serve_once(context) as port:
        yield port


@contextmanager
def _serve_once(context: ssl.SSLContext) -> Iterator[int]:
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(10)

    def serve() -> None:
        try:
            raw, _ = listener.accept()
            with context.wrap_socket(raw, server_side=True) as connection:
                connection.recv(16)
                connection.sendall(b"ok")
        except (OSError, ssl.SSLError):
            return

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        thread.join(timeout=10)
        listener.close()


def exchange(context: ssl.SSLContext, port: int) -> bytes:
    """Send one request to the server on ``port`` and return its answer."""
    with (
        socket.create_connection(("127.0.0.1", port), timeout=10) as raw,
        context.wrap_socket(raw, server_hostname="localhost") as connection,
    ):
        connection.sendall(b"hello")
        # TLS 1.3 reports a refused client certificate after the handshake,
        # on the first read.
        return connection.recv(16)


def _certificate_authority(
    name: str, issuer: tuple[ec.EllipticCurvePrivateKey, x509.Certificate] | None = None
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    issuer_key, issuer_name = (
        (key, subject) if issuer is None else (issuer[0], issuer[1].subject)
    )
    certificate = (
        _builder(subject, issuer_name, key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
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
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
        .sign(issuer_key, hashes.SHA256())
    )
    return key, certificate


def _leaf(
    ca_key: ec.EllipticCurvePrivateKey,
    ca_cert: x509.Certificate,
    name: str,
    usage: x509.ObjectIdentifier,
) -> tuple[ec.EllipticCurvePrivateKey, x509.Certificate]:
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    certificate = (
        _builder(subject, ca_cert.subject, key.public_key())
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([usage]), critical=False)
        .add_extension(
            x509.SubjectAlternativeName([
                x509.DNSName("localhost"),
                x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
            ]),
            critical=False,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    return key, certificate


def _builder(
    subject: x509.Name, issuer: x509.Name, public_key: ec.EllipticCurvePublicKey
) -> x509.CertificateBuilder:
    now = datetime.datetime.now(datetime.UTC)
    builder = x509.CertificateBuilder().subject_name(subject)
    builder = builder.issuer_name(issuer).public_key(public_key)
    builder = builder.serial_number(x509.random_serial_number())
    builder = builder.not_valid_before(now - datetime.timedelta(minutes=5))
    return builder.not_valid_after(now + datetime.timedelta(days=1))


def _pem(certificate: x509.Certificate) -> bytes:
    return certificate.public_bytes(serialization.Encoding.PEM)


def _key_pem(key: ec.EllipticCurvePrivateKey, *, password: str | None = None) -> bytes:
    encryption: serialization.KeySerializationEncryption = (
        serialization.NoEncryption()
        if password is None
        else serialization.BestAvailableEncryption(password.encode())
    )
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption
    )
