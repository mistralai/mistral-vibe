from __future__ import annotations

import os
import ssl
import subprocess
import sys
import textwrap
from unittest.mock import MagicMock, patch

import pytest

from tests.stubs.mtls import (
    KEY_PASSWORD,
    exchange,
    mtls_server,
    tls_server,
    write_intermediate_chain_files,
    write_mtls_files,
)
from vibe.utils.http import (
    ClientCertificate,
    build_ssl_context,
    client_certificate,
    configure_ssl_context,
    harness_client_certificate,
    pin_ssl_context,
)


def test_build_ssl_context_returns_ssl_context():
    ctx = build_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)


def test_build_ssl_context_uses_certifi_by_default(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with (
        patch("vibe.utils.http.certifi.where", return_value="/certifi.pem"),
        patch(
            "vibe.utils.http.ssl.create_default_context", return_value=mock_ctx
        ) as create_default_context,
    ):
        build_ssl_context()

    create_default_context.assert_called_once_with(cafile="/certifi.pem")


def test_build_ssl_context_validates_certifi_chains_strictly(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    ctx = build_ssl_context()

    assert ctx.verify_flags & ssl.VERIFY_X509_STRICT
    assert ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN


@pytest.mark.parametrize("enable_system_trust_store", [False, True])
def test_a_trusted_intermediate_anchors_the_server_chain(
    monkeypatch, tmp_path, host_platform, enable_system_trust_store
):
    if enable_system_trust_store and host_platform == "win32":
        pytest.skip("Windows trust anchoring through truststore is not covered")
    files = write_intermediate_chain_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.intermediate_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    configure_ssl_context(enable_system_trust_store=enable_system_trust_store)
    ctx = build_ssl_context()

    with tls_server(files) as port:
        assert exchange(ctx, port) == b"ok"
    # Without this flag, Linux truststore rejects the chain.
    assert ctx.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN


def test_build_ssl_context_uses_system_trust_store_when_configured(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    configure_ssl_context(enable_system_trust_store=True)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with (
        patch("vibe.utils.http.certifi.where", return_value="/certifi.pem"),
        patch(
            "vibe.utils.http.truststore.SSLContext", return_value=mock_ctx
        ) as truststore_context,
        patch("vibe.utils.http.ssl.create_default_context") as create_default_context,
    ):
        build_ssl_context()

    truststore_context.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
    create_default_context.assert_not_called()
    mock_ctx.load_verify_locations.assert_called_once_with(cafile="/certifi.pem")


def test_build_ssl_context_survives_a_missing_certifi_bundle(caplog):
    configure_ssl_context(enable_system_trust_store=True)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    mock_ctx.load_verify_locations.side_effect = FileNotFoundError
    with patch("vibe.utils.http.truststore.SSLContext", return_value=mock_ctx):
        assert build_ssl_context() is mock_ctx

    assert "Failed to load the certifi CA bundle" in caplog.text


def test_build_ssl_context_does_not_parse_vibe_config_from_the_environment(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv("VIBE_ENABLE_SYSTEM_TRUST_STORE", "true")

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with (
        patch("vibe.utils.http.certifi.where", return_value="/certifi.pem"),
        patch(
            "vibe.utils.http.ssl.create_default_context", return_value=mock_ctx
        ) as create_default_context,
        patch("vibe.utils.http.truststore.SSLContext") as truststore_context,
    ):
        assert build_ssl_context() is mock_ctx

    create_default_context.assert_called_once_with(cafile="/certifi.pem")
    truststore_context.assert_not_called()


def test_build_ssl_context_loads_custom_cert_file(monkeypatch, tmp_path):
    cert_file = tmp_path / "custom.pem"
    cert_file.write_text("dummy")
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with patch("vibe.utils.http.ssl.create_default_context", return_value=mock_ctx):
        build_ssl_context()

    mock_ctx.load_verify_locations.assert_called_once_with(
        cafile=str(cert_file), capath=None
    )


def test_build_ssl_context_loads_custom_cert_file_with_system_trust_store(
    monkeypatch, tmp_path
):
    cert_file = tmp_path / "custom.pem"
    cert_file.write_text("dummy")
    monkeypatch.setenv("SSL_CERT_FILE", str(cert_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    configure_ssl_context(enable_system_trust_store=True)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with patch("vibe.utils.http.truststore.SSLContext", return_value=mock_ctx):
        build_ssl_context()

    mock_ctx.load_verify_locations.assert_called_with(
        cafile=str(cert_file), capath=None
    )


def test_build_ssl_context_loads_custom_cert_dir(monkeypatch, tmp_path):
    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("SSL_CERT_DIR", str(cert_dir))

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with patch("vibe.utils.http.ssl.create_default_context", return_value=mock_ctx):
        build_ssl_context()

    mock_ctx.load_verify_locations.assert_called_once_with(
        cafile=None, capath=str(cert_dir)
    )


def test_build_ssl_context_warns_on_invalid_cert(monkeypatch, caplog):
    monkeypatch.setenv("SSL_CERT_FILE", "/nonexistent/path/cert.pem")
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    ctx = build_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
    assert any(
        "Failed to load custom SSL certificates" in r.message for r in caplog.records
    )


def test_build_ssl_context_no_custom_certs(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with patch("vibe.utils.http.ssl.create_default_context", return_value=mock_ctx):
        build_ssl_context()

    mock_ctx.load_verify_locations.assert_not_called()


def test_a_pinned_trust_store_ignores_later_configs(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    pin_ssl_context(enable_system_trust_store=True)

    configure_ssl_context(enable_system_trust_store=False)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with (
        patch(
            "vibe.utils.http.truststore.SSLContext", return_value=mock_ctx
        ) as truststore_context,
        patch("vibe.utils.http.ssl.create_default_context") as create_default_context,
    ):
        assert build_ssl_context() is mock_ctx
    truststore_context.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
    create_default_context.assert_not_called()


def test_pinning_again_changes_the_trust_store(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    pin_ssl_context(enable_system_trust_store=True)
    build_ssl_context()

    pin_ssl_context(enable_system_trust_store=False)

    mock_ctx = MagicMock(spec=ssl.SSLContext)
    with patch("vibe.utils.http.ssl.create_default_context", return_value=mock_ctx):
        assert build_ssl_context() is mock_ctx


@pytest.mark.parametrize("enable_system_trust_store", [False, True])
@pytest.mark.parametrize("encrypted_key", [False, True])
def test_the_configured_client_certificate_passes_a_server_that_requires_one(
    monkeypatch, tmp_path, enable_system_trust_store, encrypted_key
):
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    configure_ssl_context(
        enable_system_trust_store=enable_system_trust_store,
        client_certificate=ClientCertificate(
            cert_file=str(files.client_cert_file),
            key_file=str(
                files.encrypted_client_key_file
                if encrypted_key
                else files.client_key_file
            ),
            key_password=KEY_PASSWORD if encrypted_key else None,
        ),
    )

    with mtls_server(files) as port:
        assert exchange(build_ssl_context(), port) == b"ok"


def test_without_a_client_certificate_a_server_that_requires_one_refuses(
    monkeypatch, tmp_path
):
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    with mtls_server(files) as port, pytest.raises((ssl.SSLError, OSError)):
        if not exchange(build_ssl_context(), port):
            raise ConnectionResetError


def test_a_client_certificate_that_fails_to_load_keeps_the_context(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    configure_ssl_context(
        enable_system_trust_store=False,
        client_certificate=ClientCertificate(
            cert_file=str(tmp_path / "missing.pem"), key_password="hunter2"
        ),
    )

    assert isinstance(build_ssl_context(), ssl.SSLContext)
    assert "Failed to load the client certificate" in caplog.text
    assert "hunter2" not in caplog.text


def test_changing_the_client_certificate_rebuilds_the_context(monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    first = build_ssl_context()
    certificate = ClientCertificate(cert_file="/client.pem")

    with patch.object(ssl.SSLContext, "load_cert_chain") as load_cert_chain:
        configure_ssl_context(
            enable_system_trust_store=False, client_certificate=certificate
        )
        second = build_ssl_context()

    assert second is not first
    assert client_certificate() == certificate
    load_cert_chain.assert_called_once_with(
        certfile="/client.pem", keyfile=None, password=""
    )


def test_a_pinned_client_certificate_ignores_later_configs():
    certificate = ClientCertificate(cert_file="/client.pem")
    pin_ssl_context(enable_system_trust_store=False, client_certificate=certificate)

    configure_ssl_context(enable_system_trust_store=False, client_certificate=None)

    assert client_certificate() == certificate


def test_the_key_password_stays_out_of_the_certificates_repr():
    certificate = ClientCertificate(cert_file="/client.pem", key_password="hunter2")

    assert "hunter2" not in repr(certificate)
    assert "hunter2" not in repr(harness_client_certificate(certificate))


def test_the_harness_gets_the_same_client_certificate():
    certificate = ClientCertificate(
        cert_file="/client.pem", key_file="/client.key", key_password="secret"
    )

    converted = harness_client_certificate(certificate)

    assert converted is not None
    assert (converted.cert_file, converted.key_file, converted.key_password) == (
        "/client.pem",
        "/client.key",
        "secret",
    )
    assert harness_client_certificate(None) is None


def test_an_encrypted_key_without_a_passphrase_fails_without_prompting(tmp_path):
    # OpenSSL prompts for a missing passphrase on the controlling terminal. A
    # child in a new session has none, so a prompt goes to its stderr, which
    # the test reads.
    files = write_mtls_files(tmp_path)
    script = (
        "import logging, sys\n"
        "logging.basicConfig(stream=sys.stdout)\n"
        "from vibe.utils.http import ClientCertificate, build_ssl_context,"
        " configure_ssl_context\n"
        "configure_ssl_context(enable_system_trust_store=False,"
        " client_certificate=ClientCertificate("
        f"cert_file={str(files.client_cert_file)!r},"
        f" key_file={str(files.encrypted_client_key_file)!r}))\n"
        "build_ssl_context()\n"
        "print('built')\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        input="typed-by-the-test\n",
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
    )

    assert result.returncode == 0, result.stderr
    assert "built" in result.stdout
    assert "Enter PEM pass phrase" not in result.stdout + result.stderr


def test_a_client_certificate_renewed_in_place_is_read_again(monkeypatch, tmp_path):
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    cert_file = tmp_path / "renewed.pem"
    key_file = tmp_path / "renewed.key"
    cert_file.write_bytes(files.stranger_cert_file.read_bytes())
    key_file.write_bytes(files.stranger_key_file.read_bytes())
    configure_ssl_context(
        enable_system_trust_store=False,
        client_certificate=ClientCertificate(
            cert_file=str(cert_file), key_file=str(key_file)
        ),
    )
    refused = build_ssl_context()

    cert_file.write_bytes(files.client_cert_file.read_bytes())
    key_file.write_bytes(files.client_key_file.read_bytes())
    os.utime(cert_file, ns=(0, cert_file.stat().st_mtime_ns + 1_000_000_000))
    renewed = build_ssl_context()

    assert renewed is not refused
    assert build_ssl_context() is renewed
    with mtls_server(files) as port:
        assert exchange(renewed, port) == b"ok"


@pytest.mark.skipif(
    sys.platform == "win32" or os.geteuid() == 0,
    reason="needs POSIX permissions that bind the current user",
)
def test_a_client_certificate_fixed_by_a_permission_change_is_read_again(
    monkeypatch, tmp_path
):
    files = write_mtls_files(tmp_path)
    monkeypatch.setenv("SSL_CERT_FILE", str(files.ca_file))
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    files.client_key_file.chmod(0)
    configure_ssl_context(
        enable_system_trust_store=False,
        client_certificate=ClientCertificate(
            cert_file=str(files.client_cert_file), key_file=str(files.client_key_file)
        ),
    )
    unreadable = build_ssl_context()

    files.client_key_file.chmod(0o600)
    fixed = build_ssl_context()

    assert fixed is not unreadable
    with mtls_server(files) as port:
        assert exchange(fixed, port) == b"ok"


# What pip-system-certs does at interpreter startup: inject pip's vendored
# truststore copy into ssl before anything imports the standalone truststore.
_INJECT_ANOTHER_TRUSTSTORE = """
import importlib.util
import ssl
import sys

spec = importlib.util.find_spec("truststore")
vendored = importlib.util.spec_from_file_location(
    "vendored_truststore",
    spec.origin,
    submodule_search_locations=spec.submodule_search_locations,
)
module = importlib.util.module_from_spec(vendored)
sys.modules["vendored_truststore"] = module
vendored.loader.exec_module(module)
module.inject_into_ssl()
"""


def test_system_trust_store_survives_another_truststore_injected_at_startup():
    code = _INJECT_ANOTHER_TRUSTSTORE + textwrap.dedent(
        """
        from vibe.utils.http import build_ssl_context, configure_ssl_context

        configure_ssl_context(enable_system_trust_store=True)
        context = build_ssl_context()
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        context.verify_mode = ssl.CERT_REQUIRED
        assert type(context).__module__ == "vendored_truststore._api"
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=60
    )

    assert result.returncode == 0, result.stderr
