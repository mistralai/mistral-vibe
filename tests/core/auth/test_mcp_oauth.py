from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, suppress
import errno
import json
import logging
import os
from pathlib import Path
import socket
import stat
import sys
import time
from types import ModuleType, TracebackType
from typing import Any
from unittest.mock import AsyncMock, patch
import urllib.parse

import httpx
import httpx2
import keyring
from keyring.backend import KeyringBackend
import keyring.backends.fail
import keyring.errors
from mcp.client.auth import OAuthFlowError
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthMetadata,
    OAuthToken,
)
from mcp.types.version import HANDSHAKE_PROTOCOL_VERSIONS
from pydantic import AnyUrl
import pytest
import respx

from tests.stubs.fake_keyring import FakeWindowsKeyring
from vibe import __version__
from vibe.core.auth._mcp_oauth_provider import (
    RefreshAwareOAuthClientProvider,
    _ServerIssuedSecretContext,
)
from vibe.core.auth.mcp_oauth import (
    Fingerprint,
    KeyringTokenStorage,
    LoopbackCallbackHandler,
    MCPOAuthCallbackTimeout,
    MCPOAuthCredentialCleanupFailed,
    MCPOAuthError,
    MCPOAuthHeadlessError,
    MCPOAuthInvalidGrant,
    MCPOAuthLoginFailed,
    MCPOAuthPortInUse,
    MCPOAuthTransientRefreshError,
    StoredOAuthTokens,
    build_oauth_provider,
    delete_oauth_credentials,
    perform_oauth_login,
    restore_oauth_credentials,
    snapshot_oauth_credentials,
    unwrap_oauth_refresh_error,
)
from vibe.core.config import MCPOAuth, MCPStreamableHttp
from vibe.core.paths import MCP_OAUTH_TOKENS_FILE
from vibe.utils.token_store import TOKEN_STORE_ENV_VAR, FileTokenStore, TokenStoreError

_KEYRING_SERVICE = "ai.mistral.vibe"


class _MemoryKeyring(KeyringBackend):
    priority = 100  # type: ignore[assignment]

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        if (service, username) not in self.store:
            raise keyring.errors.PasswordDeleteError()
        del self.store[(service, username)]


@pytest.fixture
def memory_keyring() -> Iterator[_MemoryKeyring]:
    original = keyring.get_keyring()
    fake = _MemoryKeyring()
    keyring.set_keyring(fake)
    try:
        yield fake
    finally:
        keyring.set_keyring(original)


@pytest.fixture
def headless_keyring() -> Iterator[None]:
    original = keyring.get_keyring()
    keyring.set_keyring(keyring.backends.fail.Keyring())
    try:
        yield
    finally:
        keyring.set_keyring(original)


def _oauth_server(
    *,
    name: str = "demo",
    url: str = "https://mcp.example.com/mcp",
    scopes: list[str] | None = None,
    client_id: str | None = None,
    client_metadata_url: str | None = None,
    redirect_port: int = 47823,
) -> MCPStreamableHttp:
    auth = MCPOAuth(
        type="oauth",
        scopes=scopes if scopes is not None else ["read", "write"],
        client_id=client_id,
        client_metadata_url=client_metadata_url,  # type: ignore[arg-type]
        redirect_port=redirect_port,
    )
    return MCPStreamableHttp(transport="streamable-http", name=name, url=url, auth=auth)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


_PORT_CONTENDED_ERRNOS = frozenset({errno.EADDRINUSE, errno.EACCES})
_MAX_PLANT_ATTEMPTS = 32


def _plant_a_listener_on_a_freed_port(occupant: socket.socket) -> int:
    last_exc: OSError | None = None
    for _ in range(_MAX_PLANT_ATTEMPTS):
        port = _free_port()
        try:
            occupant.bind(("127.0.0.1", port))
            occupant.listen(1)
        except OSError as exc:
            if exc.errno not in _PORT_CONTENDED_ERRNOS:
                raise
            last_exc = exc
            continue
        return port
    raise RuntimeError(
        f"could not plant a listener on a freed port after {_MAX_PLANT_ATTEMPTS} attempts"
    ) from last_exc


class _AsyncioWithReservedStartServer:
    def __init__(
        self, real: ModuleType, start_server: Callable[..., Awaitable[asyncio.Server]]
    ) -> None:
        self._real = real
        self.start_server = start_server

    def __getattr__(self, name: str) -> object:
        return getattr(self._real, name)


@asynccontextmanager
async def _reserved_port() -> AsyncIterator[int]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    reserved_port = int(sock.getsockname()[1])
    consumed = False
    real_start_server = asyncio.start_server

    async def _start_server_on_reservation(
        client_connected_cb: Callable[
            [asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]
        ],
        host: str | None = None,
        port: int | None = None,
        **kwargs: Any,
    ) -> asyncio.Server:
        nonlocal consumed
        if not consumed and port == reserved_port and host in ("127.0.0.1", None):
            consumed = True
            return await real_start_server(client_connected_cb, sock=sock, **kwargs)
        return await real_start_server(
            client_connected_cb, host=host, port=port, **kwargs
        )

    proxy = _AsyncioWithReservedStartServer(asyncio, _start_server_on_reservation)
    with patch("vibe.core.auth.mcp_oauth.asyncio", proxy):
        try:
            yield reserved_port
        finally:
            with suppress(OSError):
                sock.close()


async def _send_callback(port: int, query: str, *, timeout: float = 5.0) -> bytes:
    deadline = asyncio.get_event_loop().time() + timeout
    last_err: BaseException | None = None
    while asyncio.get_event_loop().time() < deadline:
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except (ConnectionRefusedError, OSError) as exc:
            last_err = exc
            await asyncio.sleep(0.02)
            continue
        try:
            request = (
                f"GET /callback?{query} HTTP/1.0\r\n"
                "Host: 127.0.0.1\r\n"
                "Connection: close\r\n"
                "\r\n"
            )
            writer.write(request.encode("ascii"))
            await writer.drain()
            return await reader.read()
        finally:
            writer.close()
            with suppress(Exception):
                await writer.wait_closed()
    raise RuntimeError(f"loopback never bound on port {port}: {last_err}")


class TestPortReservation:
    @pytest.mark.asyncio
    async def test_free_port_alone_loses_a_race_to_port_theft(self) -> None:
        thief = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            port = _plant_a_listener_on_a_freed_port(thief)
            handler = LoopbackCallbackHandler(port=port, server_alias="demo")
            with pytest.raises(MCPOAuthPortInUse):
                await handler.serve_once()
        finally:
            thief.close()

    @pytest.mark.asyncio
    async def test_reserved_port_survives_the_same_theft_attempt(self) -> None:
        async with _reserved_port() as port:
            thief = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                with pytest.raises(OSError):
                    thief.bind(("127.0.0.1", port))
            finally:
                thief.close()

            handler = LoopbackCallbackHandler(port=port, server_alias="demo")

            async def driver() -> bytes:
                return await _send_callback(port, "code=AUTH_CODE_123&state=STATE_XYZ")

            serve_task = asyncio.create_task(handler.serve_once())
            driver_task = asyncio.create_task(driver())
            result = await serve_task
            await driver_task

        assert result.code == "AUTH_CODE_123"
        assert result.state == "STATE_XYZ"

    @pytest.mark.asyncio
    async def test_free_port_then_bind_loses_a_race_to_port_theft(self) -> None:
        thief = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            port = _plant_a_listener_on_a_freed_port(thief)
            occupier = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                with pytest.raises(OSError):
                    occupier.bind(("127.0.0.1", port))
            finally:
                occupier.close()
        finally:
            thief.close()


class TestKeyringTokenStorage:
    @pytest.mark.asyncio
    async def test_round_trip_tokens(self, memory_keyring: _MemoryKeyring) -> None:
        storage = KeyringTokenStorage(alias="linear")
        assert await storage.get_tokens() is None

        tokens = OAuthToken(
            access_token="at",
            token_type="Bearer",
            expires_in=3600,
            refresh_token="rt",
            scope="read write",
        )
        await storage.set_tokens(tokens)

        loaded = await storage.get_tokens()
        assert loaded is not None
        assert loaded.access_token == "at"
        assert loaded.refresh_token == "rt"
        assert loaded.scope == "read write"
        raw = memory_keyring.store[(_KEYRING_SERVICE, "mcp-oauth:linear:tokens")]
        saved_at = json.loads(raw)["expires_at"]
        assert saved_at == pytest.approx(time.time() + 3600, abs=1)

    @pytest.mark.asyncio
    async def test_loading_tokens_restores_absolute_expiry(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        storage = KeyringTokenStorage(alias="linear")
        tokens = OAuthToken(access_token="at", expires_in=3600, refresh_token="rt")

        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1000):
            await storage.set_tokens(tokens)
        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1600):
            loaded = await storage.get_tokens()

        assert loaded is not None
        assert storage.token_expiry_time == 4600

    @pytest.mark.asyncio
    async def test_legacy_expiring_tokens_are_considered_expired(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        storage = KeyringTokenStorage(alias="linear")
        memory_keyring.store[(_KEYRING_SERVICE, "mcp-oauth:linear:tokens")] = (
            OAuthToken(
                access_token="at", expires_in=3600, refresh_token="rt"
            ).model_dump_json()
        )

        loaded = await storage.get_tokens()

        assert loaded is not None
        assert storage.token_expiry_time == -1

    @pytest.mark.asyncio
    async def test_missing_tokens_do_not_probe_legacy_services(
        self, memory_keyring: _MemoryKeyring, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        reads: list[tuple[str, str]] = []
        original = memory_keyring.get_password

        def _record(service: str, username: str) -> str | None:
            reads.append((service, username))
            return original(service, username)

        monkeypatch.setattr(memory_keyring, "get_password", _record)

        assert await KeyringTokenStorage(alias="linear").get_tokens() is None
        assert reads == [(_KEYRING_SERVICE, "mcp-oauth:linear:tokens")]

    @pytest.mark.asyncio
    async def test_corrupted_entries_read_as_logged_out(
        self, memory_keyring: _MemoryKeyring, caplog: pytest.LogCaptureFixture
    ) -> None:
        for kind in ("tokens", "client_info", "fingerprint"):
            memory_keyring.store[(_KEYRING_SERVICE, f"mcp-oauth:linear:{kind}")] = (
                '{"access_token": "truncate'
            )
        storage = KeyringTokenStorage(alias="linear")

        with caplog.at_level("WARNING"):
            assert await storage.get_tokens() is None
            assert await storage.get_client_info() is None
            assert await Fingerprint.load("linear") is None

        for kind in ("tokens", "client_info", "fingerprint"):
            assert f"mcp-oauth:linear:{kind}" in caplog.text
        assert "truncate" not in caplog.text

    @pytest.mark.asyncio
    async def test_round_trip_client_info(self, memory_keyring: _MemoryKeyring) -> None:
        storage = KeyringTokenStorage(alias="linear")
        assert await storage.get_client_info() is None

        info = OAuthClientInformationFull(
            client_id="abc123",
            redirect_uris=["http://127.0.0.1:47823/callback"],  # type: ignore[list-item]
            token_endpoint_auth_method="none",
        )
        await storage.set_client_info(info)

        loaded = await storage.get_client_info()
        assert loaded is not None
        assert loaded.client_id == "abc123"
        assert (
            _KEYRING_SERVICE,
            "mcp-oauth:linear:client_info",
        ) in memory_keyring.store

    @pytest.mark.asyncio
    async def test_server_issued_secret_is_stored_verbatim(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # Supabase-style DCR response: registration asked for "none", the server
        # issued a confidential client with a client_secret and omitted the
        # token_endpoint_auth_method. The storage keeps the server's literal
        # response; the provider derives the auth method per token request.
        storage = KeyringTokenStorage(alias="linear")
        info = OAuthClientInformationFull(
            client_id="confidential",
            client_secret="issued-secret",
            redirect_uris=["http://127.0.0.1:47823/callback"],  # type: ignore[list-item]
            token_endpoint_auth_method=None,
        )
        await storage.set_client_info(info)

        loaded = await storage.get_client_info()

        assert loaded is not None
        assert loaded.token_endpoint_auth_method is None
        assert loaded.client_secret == "issued-secret"

    @pytest.mark.asyncio
    async def test_per_alias_isolation(self, memory_keyring: _MemoryKeyring) -> None:
        a = KeyringTokenStorage(alias="linear")
        b = KeyringTokenStorage(alias="notion")
        await a.set_tokens(
            OAuthToken(access_token="A", token_type="Bearer", expires_in=60)
        )
        await b.set_tokens(
            OAuthToken(access_token="B", token_type="Bearer", expires_in=60)
        )
        loaded_a = await a.get_tokens()
        loaded_b = await b.get_tokens()
        assert loaded_a is not None and loaded_a.access_token == "A"
        assert loaded_b is not None and loaded_b.access_token == "B"

    def test_forced_keyring_headless_init_raises(
        self, headless_keyring: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        with pytest.raises(MCPOAuthHeadlessError) as exc_info:
            KeyringTokenStorage(alias="linear")
        msg = str(exc_info.value)
        assert "linear" in msg
        assert "api_key_env" in msg
        assert exc_info.value.server_alias == "linear"

    def test_forced_keyring_unloadable_backend_raises_headless(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # PYTHON_KEYRING_BACKEND can point at a backend module that is absent from
        # Vibe's isolated venv (e.g. flyte._keyring.file in Flyte/Slurm envs), so
        # get_keyring() raises ModuleNotFoundError instead of returning a backend.
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        with patch(
            "vibe.utils.token_store.keyring.get_keyring",
            side_effect=ModuleNotFoundError("No module named 'flyte'"),
        ):
            with pytest.raises(MCPOAuthHeadlessError) as exc_info:
                KeyringTokenStorage(alias="notion")
        assert exc_info.value.server_alias == "notion"

    @pytest.mark.asyncio
    async def test_headless_falls_back_to_file_store_and_warns_once(
        self,
        headless_keyring: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        vibe_home = tmp_path / "mcp-headless-home"
        vibe_home.mkdir(mode=0o755)
        if sys.platform != "win32":
            os.chmod(vibe_home, 0o755)
        monkeypatch.setenv("VIBE_HOME", str(vibe_home))

        storage_a = KeyringTokenStorage(alias="linear")
        storage_b = KeyringTokenStorage(alias="notion")
        with caplog.at_level(logging.WARNING, logger="vibe"):
            await storage_a.set_tokens(
                OAuthToken(
                    access_token="at-linear",
                    token_type="Bearer",
                    expires_in=3600,
                    refresh_token="rt-linear",
                )
            )
            await storage_b.set_tokens(
                OAuthToken(access_token="at-notion", token_type="Bearer", expires_in=60)
            )
            await Fingerprint.compute(_oauth_server(name="linear")).save("linear")
            loaded_a = await KeyringTokenStorage(alias="linear").get_tokens()

        assert loaded_a is not None
        assert loaded_a.access_token == "at-linear"
        assert loaded_a.refresh_token == "rt-linear"

        token_file = MCP_OAUTH_TOKENS_FILE.path
        assert token_file == vibe_home / "mcp_oauth_tokens.json"
        assert token_file.is_file()
        if sys.platform != "win32":
            assert stat.S_IMODE(os.stat(vibe_home).st_mode) == 0o700
            assert stat.S_IMODE(os.stat(token_file).st_mode) == 0o600
        warnings = [
            r for r in caplog.records if "No OS keyring backend" in r.getMessage()
        ]
        assert len(warnings) == 1

        # Snapshot/restore and per-alias delete work on the file store.
        backup = await snapshot_oauth_credentials("linear")
        await delete_oauth_credentials("linear")
        assert await storage_a.get_tokens() is None
        assert await Fingerprint.load("linear") is None
        loaded_b = await storage_b.get_tokens()
        assert loaded_b is not None and loaded_b.access_token == "at-notion"
        assert token_file.is_file()

        await restore_oauth_credentials("linear", backup)
        restored_a = await storage_a.get_tokens()
        assert restored_a is not None and restored_a.access_token == "at-linear"

        # Removing the last alias deletes the file.
        await delete_oauth_credentials("linear")
        await delete_oauth_credentials("notion")
        assert not token_file.exists()

    @pytest.mark.asyncio
    async def test_unloadable_backend_falls_back_to_file_store(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        with patch(
            "vibe.utils.token_store.keyring.get_keyring",
            side_effect=ModuleNotFoundError("No module named 'flyte'"),
        ):
            storage = KeyringTokenStorage(alias="notion")
            await storage.set_tokens(
                OAuthToken(access_token="at-notion", token_type="Bearer", expires_in=60)
            )
            loaded = await KeyringTokenStorage(alias="notion").get_tokens()
        assert loaded is not None
        assert loaded.access_token == "at-notion"
        assert MCP_OAUTH_TOKENS_FILE.path.is_file()

    @pytest.mark.asyncio
    async def test_corrupt_mcp_file_store_recovers_on_read_write_and_delete(
        self,
        headless_keyring: None,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        token_file = MCP_OAUTH_TOKENS_FILE.path
        token_file.write_text("{corrupt-mcp-secret", encoding="utf-8")

        storage = KeyringTokenStorage(alias="linear")
        with caplog.at_level(logging.WARNING, logger="vibe"):
            assert await storage.get_tokens() is None
            assert await Fingerprint.load("linear") is None
        assert "corrupt-mcp-secret" not in caplog.text

        await storage.set_tokens(
            OAuthToken(access_token="recovered-at", token_type="Bearer", expires_in=60)
        )
        loaded = await storage.get_tokens()
        assert loaded is not None and loaded.access_token == "recovered-at"

        token_file.write_text("{corrupt-again", encoding="utf-8")
        await delete_oauth_credentials("linear")
        assert not token_file.exists()

    @pytest.mark.asyncio
    async def test_invalid_token_store_env_var_wraps_errors_as_mcp_oauth_errors(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "bogus")
        with pytest.raises(MCPOAuthError, match=TOKEN_STORE_ENV_VAR):
            KeyringTokenStorage(alias="linear")
        with pytest.raises(MCPOAuthError, match=TOKEN_STORE_ENV_VAR):
            await Fingerprint.load("linear")
        with pytest.raises(MCPOAuthCredentialCleanupFailed, match=TOKEN_STORE_ENV_VAR):
            await delete_oauth_credentials("linear")

    @pytest.mark.asyncio
    async def test_memory_token_store_keeps_mcp_oauth_tokens_in_memory_only(
        self,
        memory_keyring: _MemoryKeyring,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "memory")

        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(
            OAuthToken(access_token="mem-token", token_type="Bearer", expires_in=60)
        )
        loaded = await KeyringTokenStorage(alias="linear").get_tokens()
        assert loaded is not None
        assert loaded.access_token == "mem-token"
        assert memory_keyring.store == {}
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

        await delete_oauth_credentials("linear")
        assert await storage.get_tokens() is None

    @pytest.mark.asyncio
    async def test_file_store_override_uses_file_instead_of_keyring_without_warning(
        self,
        memory_keyring: _MemoryKeyring,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")

        storage = KeyringTokenStorage(alias="linear")
        with caplog.at_level(logging.WARNING, logger="vibe"):
            await storage.set_tokens(
                OAuthToken(
                    access_token="file-token", token_type="Bearer", expires_in=60
                )
            )
            loaded = await KeyringTokenStorage(alias="linear").get_tokens()

        assert loaded is not None
        assert loaded.access_token == "file-token"
        assert memory_keyring.store == {}
        assert MCP_OAUTH_TOKENS_FILE.path.is_file()
        assert not [
            r for r in caplog.records if "No OS keyring backend" in r.getMessage()
        ]

    @pytest.mark.asyncio
    async def test_tokens_too_large_for_windows_keyring_fall_back_to_file_store(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        backend = FakeWindowsKeyring()
        keyring.set_keyring(backend)
        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(OAuthToken(access_token="small", token_type="Bearer"))
        large = OAuthToken(
            access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH,
            token_type="Bearer",
            refresh_token="r" * 500,
        )

        await storage.set_tokens(large)

        loaded = await KeyringTokenStorage(alias="linear").get_tokens()
        assert loaded is not None
        assert loaded.access_token == large.access_token
        assert loaded.refresh_token == large.refresh_token
        assert MCP_OAUTH_TOKENS_FILE.path.is_file()
        assert (_KEYRING_SERVICE, "mcp-oauth:linear:tokens") not in backend.store

        await storage.set_tokens(
            OAuthToken(access_token="refreshed", token_type="Bearer")
        )

        loaded = await KeyringTokenStorage(alias="linear").get_tokens()
        assert loaded is not None and loaded.access_token == "refreshed"
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

        await storage.set_tokens(large)
        await delete_oauth_credentials("linear")
        assert await KeyringTokenStorage(alias="linear").get_tokens() is None
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

    @pytest.mark.asyncio
    async def test_keyring_session_neither_reads_nor_clears_headless_file_entries(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        keyring.set_keyring(FakeWindowsKeyring())
        storage = KeyringTokenStorage(alias="linear")
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
        await storage.set_tokens(
            OAuthToken(access_token="headless", token_type="Bearer")
        )
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR)

        assert await storage.get_tokens() is None
        await storage.set_tokens(
            OAuthToken(access_token="desktop", token_type="Bearer")
        )

        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
        loaded = await storage.get_tokens()
        assert loaded is not None and loaded.access_token == "headless"

    @pytest.mark.asyncio
    async def test_oversized_tokens_fail_when_the_old_keyring_entry_stays(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        backend = FakeWindowsKeyring()
        keyring.set_keyring(backend)
        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(OAuthToken(access_token="small", token_type="Bearer"))

        def _fail_delete(service: str, username: str) -> None:
            raise keyring.errors.KeyringError("delete failed")

        monkeypatch.setattr(backend, "delete_password", _fail_delete)

        with pytest.raises(keyring.errors.KeyringError, match="delete failed"):
            await storage.set_tokens(
                OAuthToken(
                    access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH,
                    token_type="Bearer",
                )
            )
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()
        loaded = await storage.get_tokens()
        assert loaded is not None and loaded.access_token == "small"

    @pytest.mark.asyncio
    async def test_oversized_tokens_keep_the_old_overflow_entry_when_the_keyring_delete_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        backend = FakeWindowsKeyring()
        keyring.set_keyring(backend)
        storage = KeyringTokenStorage(alias="linear")
        old = "a" * FakeWindowsKeyring.MAX_SECRET_LENGTH
        await storage.set_tokens(OAuthToken(access_token=old, token_type="Bearer"))

        def _fail_delete(service: str, username: str) -> None:
            raise keyring.errors.KeyringError("delete failed")

        monkeypatch.setattr(backend, "delete_password", _fail_delete)

        with pytest.raises(keyring.errors.KeyringError, match="delete failed"):
            await storage.set_tokens(
                OAuthToken(
                    access_token="b" * FakeWindowsKeyring.MAX_SECRET_LENGTH,
                    token_type="Bearer",
                )
            )
        loaded = await storage.get_tokens()
        assert loaded is not None and loaded.access_token == old

    @pytest.mark.asyncio
    async def test_oversized_tokens_keep_the_old_keyring_entry_when_the_file_write_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        keyring.set_keyring(FakeWindowsKeyring())
        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(OAuthToken(access_token="small", token_type="Bearer"))
        MCP_OAUTH_TOKENS_FILE.path.mkdir(parents=True)

        with pytest.raises(MCPOAuthError):
            await storage.set_tokens(
                OAuthToken(
                    access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH,
                    token_type="Bearer",
                )
            )
        loaded = await storage.get_tokens()
        assert loaded is not None and loaded.access_token == "small"

    @pytest.mark.asyncio
    async def test_oversized_tokens_raise_the_keyring_error_when_the_rollback_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        backend = FakeWindowsKeyring()
        keyring.set_keyring(backend)
        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(
            OAuthToken(
                access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH,
                token_type="Bearer",
            )
        )

        def _fail_delete(service: str, username: str) -> None:
            raise keyring.errors.KeyringError("delete failed")

        real_set = FileTokenStore.set
        file_writes = 0

        def _fail_rollback(
            store: FileTokenStore, key: str, value: str, **kwargs: bool
        ) -> None:
            nonlocal file_writes
            file_writes += 1
            if file_writes > 1:
                raise TokenStoreError("rollback failed")
            real_set(store, key, value, **kwargs)

        monkeypatch.setattr(backend, "delete_password", _fail_delete)
        monkeypatch.setattr(FileTokenStore, "set", _fail_rollback)

        with pytest.raises(keyring.errors.KeyringError, match="delete failed"):
            await storage.set_tokens(
                OAuthToken(
                    access_token="b" * FakeWindowsKeyring.MAX_SECRET_LENGTH,
                    token_type="Bearer",
                )
            )
        assert file_writes == 2

    @pytest.mark.asyncio
    async def test_delete_fails_when_the_overflow_entry_stays(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        keyring.set_keyring(FakeWindowsKeyring())
        await KeyringTokenStorage(alias="linear").set_tokens(
            OAuthToken(
                access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH,
                token_type="Bearer",
            )
        )
        await KeyringTokenStorage(alias="github").set_tokens(
            OAuthToken(access_token="small", token_type="Bearer")
        )

        def _fail_delete(store: FileTokenStore, key: str) -> None:
            raise TokenStoreError("Could not remove token store file")

        monkeypatch.setattr(FileTokenStore, "delete", _fail_delete)

        with pytest.raises(MCPOAuthCredentialCleanupFailed, match="Could not remove"):
            await delete_oauth_credentials("linear")
        assert await KeyringTokenStorage(alias="linear").get_tokens() is not None
        await delete_oauth_credentials("github")
        assert await KeyringTokenStorage(alias="github").get_tokens() is None

        def _fail_get(store: FileTokenStore, key: str, **kwargs: bool) -> None:
            raise TokenStoreError("Could not read token store file")

        monkeypatch.setattr(FileTokenStore, "get", _fail_get)
        with pytest.raises(MCPOAuthCredentialCleanupFailed, match="Could not remove"):
            await delete_oauth_credentials("linear")

    @pytest.mark.asyncio
    async def test_oversized_tokens_ignore_legacy_keyring_services(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        backend = FakeWindowsKeyring()
        keyring.set_keyring(backend)
        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(OAuthToken(access_token="small", token_type="Bearer"))
        delete_current = backend.delete_password

        def _fail_legacy_delete(service: str, username: str) -> None:
            if service != _KEYRING_SERVICE:
                raise keyring.errors.KeyringError("legacy delete failed")
            delete_current(service, username)

        monkeypatch.setattr(backend, "delete_password", _fail_legacy_delete)
        large = OAuthToken(
            access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH, token_type="Bearer"
        )

        await storage.set_tokens(large)

        loaded = await storage.get_tokens()
        assert loaded is not None and loaded.access_token == large.access_token

    @pytest.mark.asyncio
    async def test_locked_keyring_write_does_not_fall_back_to_file_store(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))

        def _locked(service: str, username: str, password: str) -> None:
            raise keyring.errors.KeyringLocked("locked")

        monkeypatch.setattr(keyring, "set_password", _locked)

        with pytest.raises(keyring.errors.KeyringLocked):
            await KeyringTokenStorage(alias="linear").set_tokens(
                OAuthToken(access_token="at", token_type="Bearer")
            )
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

    @pytest.mark.asyncio
    async def test_forced_keyring_store_does_not_fall_back_to_file_store(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        keyring.set_keyring(FakeWindowsKeyring())
        large = OAuthToken(
            access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH, token_type="Bearer"
        )
        await KeyringTokenStorage(alias="linear").set_tokens(large)
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")

        assert await KeyringTokenStorage(alias="linear").get_tokens() is None
        MCP_OAUTH_TOKENS_FILE.path.unlink()
        with pytest.raises(keyring.errors.KeyringError):
            await KeyringTokenStorage(alias="linear").set_tokens(large)
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("forced_mode", "headless"), [(None, False), ("keyring", False), ("file", True)]
    )
    async def test_aborted_removal_restores_oversized_tokens(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        forced_mode: str | None,
        headless: bool,
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path))
        backend = FakeWindowsKeyring()
        keyring.set_keyring(backend)
        large = OAuthToken(
            access_token="a" * FakeWindowsKeyring.MAX_SECRET_LENGTH, token_type="Bearer"
        )
        await KeyringTokenStorage(alias="linear").set_tokens(large)
        if forced_mode is not None:
            monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
        if headless:
            keyring.set_keyring(keyring.backends.fail.Keyring())

        backup = await snapshot_oauth_credentials("linear")
        await delete_oauth_credentials("linear")
        await restore_oauth_credentials("linear", backup)

        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        keyring.set_keyring(backend)
        loaded = await KeyringTokenStorage(alias="linear").get_tokens()
        assert loaded is not None and loaded.access_token == large.access_token

    @pytest.mark.asyncio
    async def test_delete_oauth_credentials_wraps_keyring_failure(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        delete = AsyncMock(side_effect=keyring.errors.KeyringError("keyring locked"))

        with patch("vibe.core.auth.mcp_oauth._kr_delete", delete):
            with pytest.raises(MCPOAuthCredentialCleanupFailed, match="keyring locked"):
                await delete_oauth_credentials("linear")

    @pytest.mark.asyncio
    async def test_delete_oauth_credentials_is_noop_when_headless(
        self, headless_keyring: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Both auto fallback (nothing stored) and forced keyring on headless must be no-ops.
        await delete_oauth_credentials("linear")
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        await delete_oauth_credentials("linear")

    @pytest.mark.asyncio
    async def test_delete_oauth_credentials_in_auto_keyring_mode_clears_leftover_file(
        self,
        memory_keyring: _MemoryKeyring,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """Deleting MCP OAuth credentials in auto mode with an active keyring
        also clears entries previously persisted to ``mcp_oauth_tokens.json``
        in a headless/SSH session.
        """
        monkeypatch.setenv("VIBE_HOME", str(tmp_path / "mixed-mcp-home"))
        previous_backend = keyring.get_keyring()
        keyring.set_keyring(keyring.backends.fail.Keyring())
        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(
            OAuthToken(
                access_token="headless-access",
                token_type="Bearer",
                refresh_token="headless-refresh",
            )
        )
        assert MCP_OAUTH_TOKENS_FILE.path.is_file()

        keyring.set_keyring(previous_backend)
        backup = await snapshot_oauth_credentials("linear")
        await delete_oauth_credentials("linear")
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

        # Rolling back restores the leftover headless file entry intact.
        await restore_oauth_credentials("linear", backup)
        keyring.set_keyring(keyring.backends.fail.Keyring())
        restored = await storage.get_tokens()
        assert restored is not None
        assert restored.access_token == "headless-access"

        # Final cleanup without rollback removes it cleanly.
        keyring.set_keyring(previous_backend)
        await delete_oauth_credentials("linear")
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

        keyring.set_keyring(keyring.backends.fail.Keyring())
        assert await storage.get_tokens() is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("forced_mode", ["file", "memory"])
    async def test_delete_oauth_credentials_in_forced_non_keyring_mode_clears_keyring(
        self,
        memory_keyring: _MemoryKeyring,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        forced_mode: str,
    ) -> None:
        """Deleting MCP OAuth credentials under forced ``VIBE_TOKEN_STORE=file``
        or ``memory`` on a host with a keyring also clears any leftover keyring
        entry from an earlier auto-mode session, and rollback restores it.
        """
        monkeypatch.setenv("VIBE_HOME", str(tmp_path / f"forced-{forced_mode}-mcp"))
        storage = KeyringTokenStorage(alias="linear")

        # Auto-mode login stored credentials in the OS keyring.
        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        await storage.set_tokens(
            OAuthToken(
                access_token="keyring-access",
                token_type="Bearer",
                refresh_token="keyring-refresh",
            )
        )

        # Under forced file/memory, snapshot + delete clears the keyring entry
        # and restore brings it back.
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
        backup = await snapshot_oauth_credentials("linear")
        await delete_oauth_credentials("linear")

        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        assert await storage.get_tokens() is None

        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
        await restore_oauth_credentials("linear", backup)

        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        restored = await storage.get_tokens()
        assert restored is not None
        assert restored.access_token == "keyring-access"

        # Final delete under forced mode removes the keyring entry for good.
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, forced_mode)
        await delete_oauth_credentials("linear")

        monkeypatch.delenv(TOKEN_STORE_ENV_VAR, raising=False)
        assert await storage.get_tokens() is None

    @pytest.mark.asyncio
    async def test_delete_oauth_credentials_in_forced_keyring_mode_clears_leftover_file(
        self,
        memory_keyring: _MemoryKeyring,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.setenv("VIBE_HOME", str(tmp_path / "forced-keyring-mcp"))
        storage = KeyringTokenStorage(alias="linear")

        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "file")
        await storage.set_tokens(
            OAuthToken(
                access_token="file-access",
                token_type="Bearer",
                refresh_token="file-refresh",
            )
        )
        assert MCP_OAUTH_TOKENS_FILE.path.is_file()

        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        await delete_oauth_credentials("linear")
        assert not MCP_OAUTH_TOKENS_FILE.path.exists()

        # A symlink leftover file must not abort keyring-mode snapshot or cleanup.
        if sys.platform != "win32":
            await storage.set_tokens(
                OAuthToken(access_token="kr-access", token_type="Bearer")
            )
            target = tmp_path / "external-mcp.json"
            target.write_text("{}", encoding="utf-8")
            MCP_OAUTH_TOKENS_FILE.path.symlink_to(target)
            backup = await snapshot_oauth_credentials("linear")
            assert backup.fallback_tokens is None
            await delete_oauth_credentials("linear")
            assert await storage.get_tokens() is None

    @pytest.mark.asyncio
    async def test_mcp_oauth_storage_respects_session_variables_token_store_override(
        self,
        memory_keyring: _MemoryKeyring,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        """A client's ``session_variables()`` selecting ``VIBE_TOKEN_STORE=file``
        overrides the server process's ``os.environ`` for MCP OAuth token storage.
        """
        from vibe.utils.session_environment import (
            SessionEnvironment,
            using_session_environment,
        )

        monkeypatch.setenv("VIBE_HOME", str(tmp_path / "session-var-mcp"))
        monkeypatch.setenv(TOKEN_STORE_ENV_VAR, "keyring")
        storage = KeyringTokenStorage(alias="linear")
        file_client = SessionEnvironment.from_client({TOKEN_STORE_ENV_VAR: "file"})

        with using_session_environment(file_client):
            await storage.set_tokens(
                OAuthToken(
                    access_token="session-file-access",
                    token_type="Bearer",
                    refresh_token="session-file-refresh",
                )
            )
            assert MCP_OAUTH_TOKENS_FILE.path.is_file()
            assert memory_keyring.store == {}
            loaded = await storage.get_tokens()
            assert loaded is not None
            assert loaded.access_token == "session-file-access"

        # Outside the client session, the server process's keyring override still applies.
        assert await storage.get_tokens() is None

    @pytest.mark.asyncio
    async def test_oauth_credential_snapshot_restores_exact_keyring_state(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        """*Prepare*: One OAuth source has tokens, client registration, and fingerprint.
        *Do*: Snapshot its keyring entries, delete them, and restore the snapshot.
        *Assert*: Every opaque credential entry returns byte-for-byte unchanged.
        """
        # Prepare
        storage = KeyringTokenStorage(alias="linear")
        await storage.set_tokens(
            OAuthToken(
                access_token="access",
                token_type="Bearer",
                expires_in=3600,
                refresh_token="refresh",
            )
        )
        await storage.set_client_info(
            OAuthClientInformationFull(
                client_id="client",
                redirect_uris=["http://127.0.0.1:47823/callback"],  # type: ignore[list-item]
                token_endpoint_auth_method="none",
            )
        )
        await Fingerprint.compute(_oauth_server(name="linear")).save("linear")
        expected = dict(memory_keyring.store)

        # Do
        backup = await snapshot_oauth_credentials("linear")
        await delete_oauth_credentials("linear")
        await restore_oauth_credentials("linear", backup)

        # Assert
        assert memory_keyring.store == expected


class TestFingerprint:
    def test_compute_stable_across_scope_order(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        a = _oauth_server(scopes=["read", "write", "admin"])
        b = _oauth_server(scopes=["admin", "write", "read"])
        assert Fingerprint.compute(a) == Fingerprint.compute(b)

    def test_compute_strips_whitespace_and_dedupes(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        a = _oauth_server(scopes=["read", "write"])
        b = _oauth_server(scopes=[" read ", "write", "write", ""])
        assert Fingerprint.compute(a) == Fingerprint.compute(b)

    def test_compute_marker_for_client_id(self, memory_keyring: _MemoryKeyring) -> None:
        srv = _oauth_server(client_id="pre-registered-id")
        assert Fingerprint.compute(srv).client_marker == "pre-registered-id"

    def test_compute_marker_for_client_metadata_url(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        srv = _oauth_server(client_metadata_url="https://vibe.example/cm.json")
        fp = Fingerprint.compute(srv)
        assert fp.client_marker.startswith("https://vibe.example/cm.json")

    def test_compute_marker_for_dcr(self, memory_keyring: _MemoryKeyring) -> None:
        assert Fingerprint.compute(_oauth_server()).client_marker == "<dcr>"

    def test_compute_rejects_static_auth(self, memory_keyring: _MemoryKeyring) -> None:
        from vibe.core.config import MCPStaticAuth

        srv = MCPStreamableHttp(
            transport="streamable-http",
            name="x",
            url="https://x/mcp",
            auth=MCPStaticAuth(),
        )
        with pytest.raises(TypeError, match="OAuth"):
            Fingerprint.compute(srv)

    def test_matches_detects_url_change(self, memory_keyring: _MemoryKeyring) -> None:
        a = Fingerprint.compute(_oauth_server(url="https://a/mcp"))
        b = Fingerprint.compute(_oauth_server(url="https://b/mcp"))
        assert a != b

    def test_matches_detects_scope_change(self, memory_keyring: _MemoryKeyring) -> None:
        a = Fingerprint.compute(_oauth_server(scopes=["read"]))
        b = Fingerprint.compute(_oauth_server(scopes=["read", "write"]))
        assert a != b

    def test_matches_detects_marker_change(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        a = Fingerprint.compute(_oauth_server(client_id="x"))
        b = Fingerprint.compute(_oauth_server(client_id="y"))
        assert a != b

    @pytest.mark.asyncio
    async def test_load_returns_none_when_missing(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        assert await Fingerprint.load("nope") is None

    @pytest.mark.asyncio
    async def test_save_and_load_round_trip(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        fp = Fingerprint.compute(_oauth_server(name="linear"))
        await fp.save("linear")
        loaded = await Fingerprint.load("linear")
        assert loaded == fp


class TestLoopbackCallbackHandler:
    @pytest.mark.asyncio
    async def test_happy_path(self) -> None:
        async with _reserved_port() as port:
            handler = LoopbackCallbackHandler(port=port, server_alias="demo")

            async def driver() -> bytes:
                return await _send_callback(port, "code=AUTH_CODE_123&state=STATE_XYZ")

            serve_task = asyncio.create_task(handler.serve_once())
            driver_task = asyncio.create_task(driver())
            result = await serve_task
            response = await driver_task

        assert result.code == "AUTH_CODE_123"
        assert result.state == "STATE_XYZ"
        assert b"200 OK" in response
        assert b"Login complete" in response

    @pytest.mark.asyncio
    async def test_port_in_use_raises(self) -> None:
        occupied = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occupied.bind(("127.0.0.1", 0))
        occupied.listen(1)
        try:
            port = int(occupied.getsockname()[1])
            handler = LoopbackCallbackHandler(port=port, server_alias="demo")
            with pytest.raises(MCPOAuthPortInUse) as exc_info:
                await handler.serve_once()
            assert exc_info.value.port == port
            assert exc_info.value.server_alias == "demo"
            assert "redirect_port" in str(exc_info.value)
        finally:
            occupied.close()

    @pytest.mark.asyncio
    async def test_missing_code_raises(self) -> None:
        async with _reserved_port() as port:
            handler = LoopbackCallbackHandler(port=port, server_alias="demo")

            async def driver() -> bytes:
                return await _send_callback(port, "error=access_denied&state=S")

            serve_task = asyncio.create_task(handler.serve_once())
            driver_task = asyncio.create_task(driver())
            with pytest.raises(MCPOAuthError, match="missing 'code'"):
                await serve_task
            response = await driver_task
        assert b"400 Bad Request" in response

    @pytest.mark.asyncio
    async def test_callback_wait_times_out_and_releases_port(self) -> None:
        async with _reserved_port() as port:
            handler = LoopbackCallbackHandler(port=port, server_alias="demo")

            with patch("vibe.core.auth.mcp_oauth._CALLBACK_TIMEOUT_SECONDS", 0.2):
                with pytest.raises(MCPOAuthCallbackTimeout, match="has been released"):
                    await handler.serve_once()

            # The port must be immediately reusable by the next login attempt.
            retry = LoopbackCallbackHandler(port=port, server_alias="demo")
            serve_task = asyncio.create_task(retry.serve_once())
            driver_task = asyncio.create_task(
                _send_callback(port, "code=AUTH_CODE_123&state=STATE_XYZ")
            )
            result = await serve_task
            await driver_task
        assert result.code == "AUTH_CODE_123"
        assert result.state == "STATE_XYZ"

    @pytest.mark.asyncio
    async def test_cancelling_the_callback_wait_releases_port(self) -> None:
        async with _reserved_port() as port:
            handler = LoopbackCallbackHandler(port=port, server_alias="demo")
            serve_task = asyncio.create_task(handler.serve_once())

            # Give the loopback server a moment to bind before cancelling the
            # wait, exactly like a user interrupting a login in progress.
            await asyncio.sleep(0.05)
            serve_task.cancel()
            with suppress(asyncio.CancelledError):
                await serve_task

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", port))


class TestServerIssuedSecretContext:
    def _context(self, memory_keyring: _MemoryKeyring) -> _ServerIssuedSecretContext:
        context = _ServerIssuedSecretContext(
            server_url="https://mcp.example.com/mcp",
            client_metadata=OAuthClientMetadata(
                redirect_uris=["http://127.0.0.1:47823/callback"],  # type: ignore[list-item]
                token_endpoint_auth_method="none",
            ),
            storage=KeyringTokenStorage(alias="demo"),
            redirect_handler=None,
            callback_handler=None,
        )
        context.client_info = OAuthClientInformationFull(
            client_id="confidential",
            client_secret="issued-secret",
            redirect_uris=["http://127.0.0.1:47823/callback"],  # type: ignore[list-item]
            token_endpoint_auth_method=None,
        )
        return context

    def _metadata(self, methods: list[str] | None) -> OAuthMetadata | None:
        if methods is None:
            return None
        return OAuthMetadata(
            issuer="https://as.example.com",  # type: ignore[arg-type]
            authorization_endpoint="https://as.example.com/authorize",  # type: ignore[arg-type]
            token_endpoint="https://as.example.com/token",  # type: ignore[arg-type]
            token_endpoint_auth_methods_supported=methods,
        )

    @pytest.mark.parametrize(
        ("advertised", "expected_method"),
        [
            (None, "client_secret_basic"),  # no metadata: RFC 7591 §2 default
            ([], "client_secret_basic"),
            (["client_secret_basic"], "client_secret_basic"),
            (["client_secret_basic", "client_secret_post"], "client_secret_basic"),
            (["client_secret_post"], "client_secret_post"),
            (["private_key_jwt"], "client_secret_basic"),  # best effort
        ],
    )
    def test_derives_method_from_advertised_support(
        self,
        memory_keyring: _MemoryKeyring,
        advertised: list[str] | None,
        expected_method: str,
    ) -> None:
        context = self._context(memory_keyring)
        context.oauth_metadata = self._metadata(advertised)

        data, headers = context.prepare_token_auth({"grant_type": "refresh_token"})

        assert context.client_info is not None
        assert context.client_info.token_endpoint_auth_method == expected_method
        expected_credentials = base64.b64encode(b"confidential:issued-secret").decode()
        if expected_method == "client_secret_basic":
            assert headers["Authorization"] == f"Basic {expected_credentials}"
            assert "client_secret" not in data
        else:
            assert "Authorization" not in headers
            assert data["client_secret"] == "issued-secret"

    def test_public_client_stays_unauthenticated(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        context = self._context(memory_keyring)
        assert context.client_info is not None
        context.client_info.client_secret = None
        context.client_info.token_endpoint_auth_method = "none"
        context.oauth_metadata = self._metadata(["client_secret_basic"])

        data, headers = context.prepare_token_auth({"grant_type": "refresh_token"})

        assert "Authorization" not in headers
        assert "client_secret" not in data
        assert context.client_info.token_endpoint_auth_method == "none"

    def test_explicit_method_is_not_overridden(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # A registration that already declares how it authenticates is used as is.
        context = self._context(memory_keyring)
        assert context.client_info is not None
        context.client_info.token_endpoint_auth_method = "client_secret_post"
        context.oauth_metadata = self._metadata(["client_secret_basic"])

        data, _headers = context.prepare_token_auth({"grant_type": "refresh_token"})

        assert context.client_info.token_endpoint_auth_method == "client_secret_post"
        assert data["client_secret"] == "issued-secret"

    @pytest.mark.asyncio
    async def test_registration_saved_before_the_fix_self_heals(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # Byte-for-byte the shape a Supabase login produced before the fix:
        # client_secret present, token_endpoint_auth_method key absent.
        raw = json.dumps({
            "client_id": "legacy-client",
            "client_secret": "legacy-secret",
            "redirect_uris": ["http://127.0.0.1:47823/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        })
        memory_keyring.store[(_KEYRING_SERVICE, "mcp-oauth:demo:client_info")] = raw

        context = self._context(memory_keyring)
        context.client_info = await KeyringTokenStorage(alias="demo").get_client_info()
        context.oauth_metadata = self._metadata(["client_secret_basic"])

        data, headers = context.prepare_token_auth({"grant_type": "refresh_token"})

        assert "client_secret" not in data
        expected = base64.b64encode(b"legacy-client:legacy-secret").decode()
        assert headers["Authorization"] == f"Basic {expected}"
        # The stored entry keeps the server's literal response; the derived
        # method lives only in the in-memory copy.
        stored_raw = memory_keyring.store[
            (_KEYRING_SERVICE, "mcp-oauth:demo:client_info")
        ]
        assert "token_endpoint_auth_method" not in json.loads(stored_raw)


class TestBuildOAuthProvider:
    @pytest.mark.asyncio
    async def test_metadata_matches_config(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        srv = _oauth_server(scopes=["read", "write"], redirect_port=51234)

        async def on_url(_url: str) -> None:
            return None

        async def cb() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code="code")

        provider = build_oauth_provider(
            srv, redirect_handler=on_url, callback_handler=cb
        )
        md = provider.context.client_metadata
        assert md.scope == "read write"
        assert md.client_name == "Mistral Vibe"
        assert md.token_endpoint_auth_method == "none"
        assert md.grant_types == ["authorization_code", "refresh_token"]
        assert md.redirect_uris is not None
        assert str(md.redirect_uris[0]) == "http://127.0.0.1:51234/callback"

    @pytest.mark.asyncio
    async def test_empty_scopes_becomes_none(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        srv = _oauth_server(scopes=[])

        async def on_url(_url: str) -> None:
            return None

        async def cb() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code="code")

        provider = build_oauth_provider(
            srv, redirect_handler=on_url, callback_handler=cb
        )
        assert provider.context.client_metadata.scope is None

    @pytest.mark.asyncio
    async def test_client_metadata_url_forwarded(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        srv = _oauth_server(client_metadata_url="https://vibe.example/cm.json")

        async def on_url(_url: str) -> None:
            return None

        async def cb() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code="code")

        provider = build_oauth_provider(
            srv, redirect_handler=on_url, callback_handler=cb
        )
        assert provider.context.client_metadata_url == "https://vibe.example/cm.json"

    @pytest.mark.asyncio
    async def test_client_id_is_exposed_as_fallback_client_info(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        srv = _oauth_server(client_id="pre-registered-client")

        async def on_url(_url: str) -> None:
            return None

        async def cb() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code="code")

        provider = build_oauth_provider(
            srv, redirect_handler=on_url, callback_handler=cb
        )
        client_info = await provider.context.storage.get_client_info()

        assert client_info is not None
        assert client_info.client_id == "pre-registered-client"

    @pytest.mark.asyncio
    async def test_rejects_static_auth(self, memory_keyring: _MemoryKeyring) -> None:
        from vibe.core.config import MCPStaticAuth

        srv = MCPStreamableHttp(
            transport="streamable-http",
            name="x",
            url="https://x/mcp",
            auth=MCPStaticAuth(),
        )

        async def on_url(_url: str) -> None:
            return None

        async def cb() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code="code")

        with pytest.raises(TypeError, match="OAuth"):
            build_oauth_provider(srv, redirect_handler=on_url, callback_handler=cb)


class TestRefreshAwareProvider:
    def _provider(
        self, memory_keyring: _MemoryKeyring
    ) -> RefreshAwareOAuthClientProvider:
        srv = _oauth_server(name="demo")

        async def on_url(_url: str) -> None:
            return None

        async def cb() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code="code")

        provider = build_oauth_provider(
            srv, redirect_handler=on_url, callback_handler=cb
        )
        assert isinstance(provider, RefreshAwareOAuthClientProvider)
        provider.context.current_tokens = OAuthToken(
            access_token="ACCESS", token_type="Bearer", refresh_token="REFRESH"
        )
        return provider

    @pytest.mark.asyncio
    async def test_refresh_without_rotated_token_keeps_previous_refresh_token(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._provider(memory_keyring)
        response = httpx2.Response(
            200,
            json={
                "access_token": "NEW_ACCESS",
                "token_type": "Bearer",
                "expires_in": 3600,
            },
        )

        assert await provider._handle_refresh_response(response)

        tokens = provider.context.current_tokens
        assert tokens is not None
        assert tokens.access_token == "NEW_ACCESS"
        assert tokens.refresh_token == "REFRESH"
        stored = await provider.context.storage.get_tokens()
        assert stored is not None
        assert stored.refresh_token == "REFRESH"

    @pytest.mark.asyncio
    async def test_refresh_with_rotated_token_keeps_new_refresh_token(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._provider(memory_keyring)
        response = httpx2.Response(
            200,
            json={
                "access_token": "NEW_ACCESS",
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": "ROTATED_REFRESH",
            },
        )

        assert await provider._handle_refresh_response(response)

        tokens = provider.context.current_tokens
        assert tokens is not None
        assert tokens.refresh_token == "ROTATED_REFRESH"
        stored = await provider.context.storage.get_tokens()
        assert stored is not None
        assert stored.refresh_token == "ROTATED_REFRESH"

    @pytest.mark.asyncio
    async def test_invalid_grant_raises_and_clears_in_memory_tokens(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._provider(memory_keyring)
        response = httpx2.Response(
            400, json={"error": "invalid_grant", "error_description": "expired"}
        )

        with pytest.raises(MCPOAuthInvalidGrant):
            await provider._handle_refresh_response(response)

        assert provider.context.current_tokens is None

    @pytest.mark.asyncio
    async def test_invalid_grant_on_unread_stream_response_still_clears_tokens(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._provider(memory_keyring)
        response = httpx2.Response(
            400, stream=httpx2.ByteStream(b'{"error": "invalid_grant"}')
        )

        with pytest.raises(MCPOAuthInvalidGrant):
            await provider._handle_refresh_response(response)

        assert provider.context.current_tokens is None

    @pytest.mark.asyncio
    async def test_server_error_is_transient_and_keeps_tokens(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._provider(memory_keyring)
        response = httpx2.Response(503, text="upstream unavailable")

        with pytest.raises(MCPOAuthTransientRefreshError):
            await provider._handle_refresh_response(response)

        assert provider.context.current_tokens is not None
        assert provider.context.current_tokens.refresh_token == "REFRESH"

    @pytest.mark.asyncio
    async def test_non_invalid_grant_oauth_error_is_transient(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._provider(memory_keyring)
        response = httpx2.Response(400, json={"error": "temporarily_unavailable"})

        with pytest.raises(MCPOAuthTransientRefreshError):
            await provider._handle_refresh_response(response)

        assert provider.context.current_tokens is not None

    @pytest.mark.asyncio
    async def test_initialize_restores_persisted_token_expiry(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._provider(memory_keyring)
        storage = KeyringTokenStorage(alias="demo")
        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1000):
            await storage.set_tokens(
                OAuthToken(
                    access_token="ACCESS", expires_in=3600, refresh_token="REFRESH"
                )
            )

        provider.context.current_tokens = None
        provider.context.token_expiry_time = None
        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=2000):
            await provider._initialize()

        assert provider.context.token_expiry_time == 4600


class TestRefreshAwareProviderThroughHttpxFlow:
    """Drive the real httpx2 auth flow so the token-endpoint response reaches our
    override unread, exactly as it does against a live server (e.g. Sentry).

    A direct call to ``_handle_refresh_response`` cannot catch the unread-body
    class of bug because httpx2 only reads the body *after* resuming the auth-flow
    generator; these tests exercise that seam via ``httpx2.AsyncClient``.
    """

    def _armed_provider(
        self, memory_keyring: _MemoryKeyring
    ) -> RefreshAwareOAuthClientProvider:
        srv = _oauth_server(name="sentry", url="https://mcp.sentry.dev/mcp")

        async def on_url(_url: str) -> None:
            return None

        async def cb() -> AuthorizationCodeResult:
            return AuthorizationCodeResult(code="code")

        provider = build_oauth_provider(
            srv, redirect_handler=on_url, callback_handler=cb
        )
        assert isinstance(provider, RefreshAwareOAuthClientProvider)
        provider.context.client_info = OAuthClientInformationFull(
            client_id="cid",
            redirect_uris=[AnyUrl("http://localhost:47823/callback")],
            token_endpoint_auth_method="none",
        )
        provider.context.current_tokens = OAuthToken(
            access_token="EXPIRED", token_type="Bearer", refresh_token="REFRESH"
        )
        provider.context.token_expiry_time = time.time() - 60
        provider._initialized = True
        return provider

    async def _drive_refresh(self, provider: RefreshAwareOAuthClientProvider) -> None:
        async with httpx2.AsyncClient() as client:
            await client.get("https://mcp.sentry.dev/mcp", auth=provider)

    @respx.mock
    @pytest.mark.asyncio
    async def test_expired_stored_token_is_refreshed_before_mcp_request(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        provider = self._armed_provider(memory_keyring)
        storage = KeyringTokenStorage(alias="sentry")
        client_info = provider.context.client_info
        assert client_info is not None
        await storage.set_client_info(client_info)
        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1000):
            await storage.set_tokens(
                OAuthToken(
                    access_token="EXPIRED", expires_in=3600, refresh_token="REFRESH"
                )
            )
        provider.context.current_tokens = None
        provider.context.client_info = None
        provider.context.token_expiry_time = None
        provider._initialized = False
        refresh = respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "FRESH",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": "NEXT_REFRESH",
                },
            )
        )
        mcp_request = respx.get("https://mcp.sentry.dev/mcp").mock(
            return_value=httpx.Response(200)
        )

        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=5000):
            await self._drive_refresh(provider)

        assert refresh.called
        assert mcp_request.calls.last.request.headers["Authorization"] == "Bearer FRESH"

    @respx.mock
    @pytest.mark.asyncio
    async def test_live_invalid_grant_clears_tokens(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(
                400, json={"error": "invalid_grant", "error_description": "revoked"}
            )
        )
        provider = self._armed_provider(memory_keyring)

        with pytest.raises(MCPOAuthInvalidGrant):
            await self._drive_refresh(provider)

        assert provider.context.current_tokens is None

    async def _store_expired_and_rotate_elsewhere(
        self, memory_keyring: _MemoryKeyring, provider: RefreshAwareOAuthClientProvider
    ) -> KeyringTokenStorage:
        storage = KeyringTokenStorage(alias="sentry")
        client_info = provider.context.client_info
        assert client_info is not None
        await storage.set_client_info(client_info)
        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1000):
            await storage.set_tokens(
                OAuthToken(
                    access_token="EXPIRED", expires_in=3600, refresh_token="REFRESH"
                )
            )
        # Written straight to the backend, as another process would, bypassing this process's keyring cache.
        rotated = OAuthToken(
            access_token="ROTATED", expires_in=3600, refresh_token="NEXT_REFRESH"
        )
        memory_keyring.store[(_KEYRING_SERVICE, "mcp-oauth:sentry:tokens")] = (
            StoredOAuthTokens.from_token(rotated).model_dump_json()
        )
        return storage

    @respx.mock
    @pytest.mark.asyncio
    async def test_refresh_reads_tokens_another_process_rotated(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        refresh = respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        mcp_request = respx.get("https://mcp.sentry.dev/mcp").mock(
            return_value=httpx.Response(200)
        )
        provider = self._armed_provider(memory_keyring)
        await self._store_expired_and_rotate_elsewhere(memory_keyring, provider)
        provider._initialized = False

        await self._drive_refresh(provider)

        assert not refresh.called
        assert (
            mcp_request.calls.last.request.headers["Authorization"] == "Bearer ROTATED"
        )

    @respx.mock
    @pytest.mark.asyncio
    async def test_invalid_grant_uses_tokens_another_process_rotated(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        mcp_request = respx.get("https://mcp.sentry.dev/mcp").mock(
            return_value=httpx.Response(200)
        )
        provider = self._armed_provider(memory_keyring)
        storage = await self._store_expired_and_rotate_elsewhere(
            memory_keyring, provider
        )

        await self._drive_refresh(provider)

        assert (
            mcp_request.calls.last.request.headers["Authorization"] == "Bearer ROTATED"
        )
        assert (_KEYRING_SERVICE, "mcp-oauth:sentry:tokens") in memory_keyring.store
        assert await storage.get_client_info() is not None

    @respx.mock
    @pytest.mark.asyncio
    async def test_live_invalid_grant_deletes_stored_tokens_but_keeps_client_info(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        provider = self._armed_provider(memory_keyring)
        storage = KeyringTokenStorage(alias="sentry")
        client_info = provider.context.client_info
        assert client_info is not None
        await storage.set_client_info(client_info)
        await storage.set_tokens(
            OAuthToken(access_token="EXPIRED", expires_in=1, refresh_token="REFRESH")
        )

        with pytest.raises(MCPOAuthInvalidGrant):
            await self._drive_refresh(provider)

        assert await storage.get_tokens() is None
        assert await storage.get_client_info() is not None

    @respx.mock
    @pytest.mark.asyncio
    async def test_invalid_grant_keeps_tokens_another_process_writes_after_the_reread(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        provider = self._armed_provider(memory_keyring)
        key = (_KEYRING_SERVICE, "mcp-oauth:sentry:tokens")
        rotated = StoredOAuthTokens.from_token(
            OAuthToken(access_token="ROTATED", refresh_token="NEXT_REFRESH")
        ).model_dump_json()
        read_password = memory_keyring.get_password

        # The re-read lands mid-write (a macOS write is delete then add); the add completes right after.
        def read_then_other_process_writes(service: str, username: str) -> str | None:
            value = read_password(service, username)
            if (service, username) == key:
                memory_keyring.store[key] = rotated
            return value

        with patch.object(
            memory_keyring, "get_password", side_effect=read_then_other_process_writes
        ):
            with pytest.raises(MCPOAuthInvalidGrant):
                await self._drive_refresh(provider)

        assert memory_keyring.store.get(key) == rotated
        stored = await KeyringTokenStorage(alias="sentry").get_tokens()
        assert stored is not None
        assert stored.refresh_token == "NEXT_REFRESH"

    @respx.mock
    @pytest.mark.asyncio
    async def test_refresh_uses_client_registration_another_process_wrote(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        refresh = respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(
                200,
                json={
                    "access_token": "FRESH",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": "NEXT_REFRESH",
                },
            )
        )
        respx.get("https://mcp.sentry.dev/mcp").mock(return_value=httpx.Response(200))
        provider = self._armed_provider(memory_keyring)
        storage = KeyringTokenStorage(alias="sentry")
        old_client_info = provider.context.client_info
        assert old_client_info is not None
        await storage.set_client_info(old_client_info)
        with patch("vibe.core.auth.mcp_oauth.time.time", return_value=1000):
            await storage.set_tokens(
                OAuthToken(
                    access_token="EXPIRED", expires_in=3600, refresh_token="REFRESH"
                )
            )
        # Another process logged in again: a new client registration, bypassing this process's keyring cache.
        new_client_info = old_client_info.model_copy(update={"client_id": "new-cid"})
        memory_keyring.store[(_KEYRING_SERVICE, "mcp-oauth:sentry:client_info")] = (
            new_client_info.model_dump_json()
        )
        provider._initialized = False

        await self._drive_refresh(provider)

        form = urllib.parse.parse_qs(refresh.calls.last.request.content.decode())
        assert form["client_id"] == ["new-cid"]

    @respx.mock
    @pytest.mark.asyncio
    async def test_live_server_5xx_is_transient_and_keeps_tokens(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(503, text="upstream unavailable")
        )
        provider = self._armed_provider(memory_keyring)

        with pytest.raises(MCPOAuthTransientRefreshError):
            await self._drive_refresh(provider)

        assert provider.context.current_tokens is not None
        assert provider.context.current_tokens.refresh_token == "REFRESH"

    @respx.mock
    @pytest.mark.asyncio
    async def test_live_malformed_body_is_transient_and_keeps_tokens(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(400, text="<html>not json</html>")
        )
        provider = self._armed_provider(memory_keyring)

        with pytest.raises(MCPOAuthTransientRefreshError):
            await self._drive_refresh(provider)

        assert provider.context.current_tokens is not None
        assert provider.context.current_tokens.refresh_token == "REFRESH"

    @respx.mock
    @pytest.mark.asyncio
    async def test_live_non_invalid_grant_oauth_error_is_transient(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        respx.post("https://mcp.sentry.dev/token").mock(
            return_value=httpx.Response(400, json={"error": "temporarily_unavailable"})
        )
        provider = self._armed_provider(memory_keyring)

        with pytest.raises(MCPOAuthTransientRefreshError):
            await self._drive_refresh(provider)

        assert provider.context.current_tokens is not None


class TestUnwrapOAuthRefreshError:
    def test_returns_bare_error(self) -> None:
        err = MCPOAuthInvalidGrant(server_alias="linear", reason="invalid_grant")
        assert unwrap_oauth_refresh_error(err) is err

    def test_finds_error_inside_exception_group(self) -> None:
        err = MCPOAuthTransientRefreshError(server_alias="linear", reason="HTTP 503")
        group = ExceptionGroup("unhandled errors in a TaskGroup", [err])
        assert unwrap_oauth_refresh_error(group) is err

    def test_finds_error_inside_nested_group(self) -> None:
        err = OAuthFlowError("needs interactive login")
        nested = ExceptionGroup("inner", [err])
        outer = ExceptionGroup("outer", [nested])
        assert unwrap_oauth_refresh_error(outer) is err

    def test_prefers_invalid_grant_over_transient(self) -> None:
        invalid = MCPOAuthInvalidGrant(server_alias="linear", reason="invalid_grant")
        transient = MCPOAuthTransientRefreshError(server_alias="linear", reason="503")
        group = ExceptionGroup("g", [transient, invalid])
        assert unwrap_oauth_refresh_error(group) is invalid

    def test_returns_none_for_unrelated_error(self) -> None:
        group = ExceptionGroup("g", [ValueError("boom")])
        assert unwrap_oauth_refresh_error(group) is None

    @pytest.mark.asyncio
    async def test_streamable_http_stack_wraps_auth_flow_error(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        from vibe.core.tools.mcp.tools import list_tools_http

        raised = MCPOAuthInvalidGrant(server_alias="linear", reason="invalid_grant")

        class _RaisingAuth(httpx2.Auth):
            requires_response_body = True

            async def async_auth_flow(
                self, request: httpx2.Request
            ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
                raise raised
                yield request  # pragma: no cover

        with pytest.raises(BaseException) as excinfo:
            await list_tools_http(
                "https://mcp.example.com/mcp",
                auth=_RaisingAuth(),
                startup_timeout_sec=5,
            )

        assert isinstance(excinfo.value, BaseExceptionGroup)
        assert unwrap_oauth_refresh_error(excinfo.value) is raised


class _RaisingStream:
    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aenter__(self) -> None:
        raise self._error

    async def __aexit__(self, *_exc: object) -> None:
        return None


class TestPerformOAuthLogin:
    @pytest.mark.asyncio
    async def test_oauth_flow_error_becomes_login_failed(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        srv = _oauth_server(name="demo")

        class OAuthFlowFailingClient:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def __aenter__(self) -> OAuthFlowFailingClient:
                return self

            async def __aexit__(
                self,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                traceback: TracebackType | None,
            ) -> None:
                pass

            def stream(self, *_args: object, **_kwargs: object) -> _RaisingStream:
                return _RaisingStream(OAuthFlowError("cancelled"))

        async def on_url(_url: str) -> None:
            pass

        with patch(
            "vibe.core.auth.mcp_oauth.VibeAsyncHTTPClient", new=OAuthFlowFailingClient
        ):
            with pytest.raises(MCPOAuthLoginFailed, match="cancelled"):
                await perform_oauth_login(srv, on_url=on_url)

    @pytest.mark.parametrize("retry_after_invalid_grant", [False, True])
    @pytest.mark.asyncio
    async def test_network_error_becomes_login_failed(
        self, retry_after_invalid_grant: bool, memory_keyring: _MemoryKeyring
    ) -> None:
        srv = _oauth_server(name="demo")
        errors: list[Exception] = []
        if retry_after_invalid_grant:
            errors.append(
                MCPOAuthInvalidGrant(server_alias="demo", reason="expired token")
            )
        errors.append(
            httpx2.ConnectError(
                "connection refused", request=httpx2.Request("POST", srv.url)
            )
        )

        class NetworkFailingClient:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def __aenter__(self) -> NetworkFailingClient:
                return self

            async def __aexit__(
                self,
                exc_type: type[BaseException] | None,
                exc: BaseException | None,
                traceback: TracebackType | None,
            ) -> None:
                pass

            def stream(self, *_args: object, **_kwargs: object) -> _RaisingStream:
                return _RaisingStream(errors.pop(0))

        async def on_url(_url: str) -> None:
            pass

        with patch(
            "vibe.core.auth.mcp_oauth.VibeAsyncHTTPClient", new=NetworkFailingClient
        ):
            with pytest.raises(MCPOAuthLoginFailed, match="connection refused"):
                await perform_oauth_login(srv, on_url=on_url)

        assert errors == []

    @pytest.mark.asyncio
    async def test_transient_refresh_discards_stuck_creds_and_retries_fresh(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # Seed creds, fail the first refresh transiently (5xx), and assert the
        # retry runs against an emptied keyring instead of re-refreshing.
        srv = _oauth_server(name="demo")
        storage = KeyringTokenStorage(alias="demo")
        await storage.set_tokens(
            OAuthToken(access_token="stale", refresh_token="stale-rt", expires_in=1)
        )
        await storage.set_client_info(
            OAuthClientInformationFull(
                client_id="pruned-dcr-client",
                redirect_uris=["http://127.0.0.1:47823/callback"],  # type: ignore[list-item]
                token_endpoint_auth_method="none",
            )
        )
        await Fingerprint.compute(srv).save("demo")

        errors: list[Exception] = [
            MCPOAuthTransientRefreshError(server_alias="demo", reason="HTTP 500"),
            OAuthFlowError("fresh authorization reached"),
        ]
        creds_at_each_attempt: list[bool] = []

        class TransientThenFreshClient:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            async def __aenter__(self) -> TransientThenFreshClient:
                return self

            async def __aexit__(self, *_exc: object) -> None:
                pass

            def stream(self, *_args: object, **_kwargs: object) -> _RaisingStream:
                creds_at_each_attempt.append(
                    (_KEYRING_SERVICE, "mcp-oauth:demo:tokens") in memory_keyring.store
                )
                return _RaisingStream(errors.pop(0))

        async def on_url(_url: str) -> None:
            pass

        with patch(
            "vibe.core.auth.mcp_oauth.VibeAsyncHTTPClient", new=TransientThenFreshClient
        ):
            with pytest.raises(
                MCPOAuthLoginFailed, match="fresh authorization reached"
            ):
                await perform_oauth_login(srv, on_url=on_url)

        assert errors == []  # both attempts ran: a retry happened
        # First attempt saw the stored tokens; the retry saw an emptied keyring.
        assert creds_at_each_attempt == [True, False]
        assert await storage.get_tokens() is None
        assert await storage.get_client_info() is None
        assert await Fingerprint.load("demo") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored_access_token", [None, "REVOKED"])
    async def test_full_flow_persists_tokens_and_fingerprint(
        self, memory_keyring: _MemoryKeyring, stored_access_token: str | None
    ) -> None:
        async with _reserved_port() as port:
            server_url = "https://mcp.example.com/mcp"
            as_url = "https://as.example.com"
            srv = _oauth_server(
                name="demo", url=server_url, scopes=["read"], redirect_port=port
            )
            if stored_access_token:
                await KeyringTokenStorage(alias="demo").set_tokens(
                    OAuthToken(access_token=stored_access_token, expires_in=3600)
                )

            async def on_url(url: str) -> None:
                qs = urllib.parse.urlparse(url).query
                state = urllib.parse.parse_qs(qs)["state"][0]

                async def fire() -> None:
                    await _send_callback(port, f"code=THE_CODE&state={state}")

                asyncio.get_event_loop().create_task(fire())

            async with respx.mock(assert_all_called=False) as router:
                mcp_route = router.post(server_url).mock(side_effect=_mcp_responses())
                router.get(
                    "https://mcp.example.com/.well-known/oauth-protected-resource"
                ).mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "resource": server_url,
                            "authorization_servers": [as_url],
                        },
                    )
                )
                router.get(
                    "https://as.example.com/.well-known/oauth-authorization-server"
                ).mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "issuer": as_url,
                            "authorization_endpoint": f"{as_url}/authorize",
                            "token_endpoint": f"{as_url}/token",
                            "registration_endpoint": f"{as_url}/register",
                            "response_types_supported": ["code"],
                            "code_challenge_methods_supported": ["S256"],
                            "grant_types_supported": [
                                "authorization_code",
                                "refresh_token",
                            ],
                        },
                    )
                )
                router.post(f"{as_url}/register").mock(
                    return_value=httpx.Response(
                        201,
                        json={
                            "client_id": "dcr-client-id",
                            "redirect_uris": [f"http://127.0.0.1:{port}/callback"],
                            "token_endpoint_auth_method": "none",
                            "grant_types": ["authorization_code", "refresh_token"],
                            "response_types": ["code"],
                        },
                    )
                )
                router.post(f"{as_url}/token").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "access_token": "ACCESS_TOKEN",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "refresh_token": "REFRESH_TOKEN",
                            "scope": "read",
                        },
                    )
                )
                router.route(host="127.0.0.1").pass_through()

                await perform_oauth_login(srv, on_url=on_url)

        # The challenged initialize got the token: no second consent risked on tools/list.
        assert [json.loads(c.request.content)["method"] for c in mcp_route.calls] == [
            "initialize",
            "initialize",
        ]
        storage = KeyringTokenStorage(alias="demo")
        tokens = await storage.get_tokens()
        assert tokens is not None
        assert tokens.access_token == "ACCESS_TOKEN"
        assert tokens.refresh_token == "REFRESH_TOKEN"

        fp = await Fingerprint.load("demo")
        assert fp is not None
        assert fp == Fingerprint.compute(srv)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("source", "configured", "requested"),
        [
            ("as", ["openid", "profile"], "openid profile"),
            ("as", [], "openid profile email read write admin offline_access"),
            ("prm", ["read"], "read"),
            ("prm", [], "read write admin"),
            ("www-authenticate", ["read"], "read"),
            ("www-authenticate", [], "read write admin"),
        ],
    )
    async def test_login_requests_the_configured_scopes(
        self,
        memory_keyring: _MemoryKeyring,
        source: str,
        configured: list[str],
        requested: str,
    ) -> None:
        # VIBE-6550: no SDK scope source may widen configured scopes; an empty list keeps the SDK's choice.
        advertised = ["read", "write", "admin"]
        as_scopes = [
            "openid",
            "profile",
            "email",
            "read",
            "write",
            "admin",
            "offline_access",
        ]
        async with _reserved_port() as port:
            server_url = "https://mcp.example.com/mcp"
            as_url = "https://as.example.com"
            srv = _oauth_server(
                name="demo", url=server_url, scopes=configured, redirect_port=port
            )
            authorize_urls: list[str] = []

            async def on_url(url: str) -> None:
                authorize_urls.append(url)
                qs = urllib.parse.urlparse(url).query
                state = urllib.parse.parse_qs(qs)["state"][0]

                async def fire() -> None:
                    await _send_callback(port, f"code=THE_CODE&state={state}")

                asyncio.get_event_loop().create_task(fire())

            challenge_scope = (
                f' scope="{" ".join(advertised)}",'
                if source == "www-authenticate"
                else ""
            )
            mcp_calls = {"n": 0}

            def mcp_response(_request: httpx.Request) -> httpx.Response:
                mcp_calls["n"] += 1
                if mcp_calls["n"] > 1:
                    return httpx.Response(200, json={"ok": True})
                return httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            f"Bearer{challenge_scope} resource_metadata="
                            '"https://mcp.example.com/.well-known/oauth-protected-resource"'
                        )
                    },
                )

            prm: dict[str, object] = {
                "resource": server_url,
                "authorization_servers": [as_url],
            }
            if source == "prm":
                prm["scopes_supported"] = advertised
            asm: dict[str, object] = {
                "issuer": as_url,
                "authorization_endpoint": f"{as_url}/authorize",
                "token_endpoint": f"{as_url}/token",
                "registration_endpoint": f"{as_url}/register",
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
            }
            if source == "as":
                asm["scopes_supported"] = as_scopes

            async with respx.mock(assert_all_called=False) as router:
                router.post(server_url).mock(side_effect=mcp_response)
                router.get(
                    "https://mcp.example.com/.well-known/oauth-protected-resource"
                ).mock(return_value=httpx.Response(200, json=prm))
                router.get(
                    "https://as.example.com/.well-known/oauth-authorization-server"
                ).mock(return_value=httpx.Response(200, json=asm))
                register_route = router.post(f"{as_url}/register").mock(
                    return_value=httpx.Response(
                        201,
                        json={
                            "client_id": "dcr-client-id",
                            "redirect_uris": [f"http://127.0.0.1:{port}/callback"],
                            "token_endpoint_auth_method": "none",
                        },
                    )
                )
                router.post(f"{as_url}/token").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "access_token": "ACCESS_TOKEN",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                        },
                    )
                )
                router.route(host="127.0.0.1").pass_through()

                await perform_oauth_login(srv, on_url=on_url)

        registration = json.loads(register_route.calls.last.request.content)
        assert registration["scope"] == requested
        authorize_query = urllib.parse.parse_qs(
            urllib.parse.urlparse(authorize_urls[-1]).query
        )
        assert authorize_query["scope"] == [requested]

    @pytest.mark.asyncio
    async def test_a_scope_step_up_adds_the_challenged_scope_to_the_configured_ones(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        async with _reserved_port() as port:
            server_url = "https://mcp.example.com/mcp"
            as_url = "https://as.example.com"
            srv = _oauth_server(
                name="demo", url=server_url, scopes=["read"], redirect_port=port
            )
            storage = KeyringTokenStorage(alias="demo")
            await storage.set_tokens(
                OAuthToken(access_token="READ_ONLY", expires_in=3600, scope="read")
            )
            await storage.set_client_info(
                OAuthClientInformationFull(
                    client_id="dcr-client-id",
                    redirect_uris=[f"http://127.0.0.1:{port}/callback"],  # type: ignore[list-item]
                    token_endpoint_auth_method="none",
                )
            )
            authorize_urls: list[str] = []

            async def on_url(url: str) -> None:
                authorize_urls.append(url)
                qs = urllib.parse.urlparse(url).query
                state = urllib.parse.parse_qs(qs)["state"][0]

                async def fire() -> None:
                    await _send_callback(port, f"code=THE_CODE&state={state}")

                asyncio.get_event_loop().create_task(fire())

            def _step_up(request: httpx.Request) -> httpx.Response:
                if request.headers["authorization"] == "Bearer READ_ONLY":
                    return httpx.Response(
                        403,
                        headers={
                            "WWW-Authenticate": (
                                'Bearer error="insufficient_scope", scope="read admin", '
                                'resource_metadata="https://mcp.example.com'
                                '/.well-known/oauth-protected-resource"'
                            )
                        },
                    )
                return httpx.Response(200, json={"ok": True})

            async with respx.mock(assert_all_called=False) as router:
                router.post(server_url).mock(side_effect=_step_up)
                router.get(
                    "https://mcp.example.com/.well-known/oauth-protected-resource"
                ).mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "resource": server_url,
                            "authorization_servers": [as_url],
                        },
                    )
                )
                router.get(
                    "https://as.example.com/.well-known/oauth-authorization-server"
                ).mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "issuer": as_url,
                            "authorization_endpoint": f"{as_url}/authorize",
                            "token_endpoint": f"{as_url}/token",
                            "response_types_supported": ["code"],
                            "code_challenge_methods_supported": ["S256"],
                        },
                    )
                )
                router.post(f"{as_url}/token").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "access_token": "READ_ADMIN",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                        },
                    )
                )
                router.route(host="127.0.0.1").pass_through()

                await perform_oauth_login(srv, on_url=on_url)

        authorize_query = urllib.parse.parse_qs(
            urllib.parse.urlparse(authorize_urls[-1]).query
        )
        assert authorize_query["scope"] == ["read admin"]
        tokens = await storage.get_tokens()
        assert tokens is not None
        assert tokens.access_token == "READ_ADMIN"

    @pytest.mark.asyncio
    async def test_confidential_dcr_registration_authenticates_with_basic(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # Supabase-style server: DCR accepts the public-client request but the
        # response issues a client_secret and omits token_endpoint_auth_method.
        # The exchange must authenticate with that secret, using HTTP Basic
        # because the server advertises it (RFC 7591 §2 default; RFC 6749
        # §2.3.1 makes Basic the method every AS must support).
        exchange_request = await self._run_login_with_secret_issuing_server(
            memory_keyring,
            token_endpoint_auth_methods_supported=[
                "client_secret_basic",
                "client_secret_post",
            ],
        )
        storage = KeyringTokenStorage(alias="demo")
        stored = await storage.get_client_info()
        assert stored is not None
        # The stored registration stays verbatim; the method is derived per request.
        assert stored.token_endpoint_auth_method is None
        exchange = urllib.parse.parse_qs(exchange_request.content.decode())
        assert "client_secret" not in exchange
        expected = base64.b64encode(b"confidential-client-id:issued-secret").decode()
        assert exchange_request.headers["authorization"] == f"Basic {expected}"

    @pytest.mark.asyncio
    async def test_confidential_dcr_registration_falls_back_to_secret_post(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # A server that only advertises client_secret_post still gets its
        # server-issued secret honored, just in the POST body.
        exchange_request = await self._run_login_with_secret_issuing_server(
            memory_keyring, token_endpoint_auth_methods_supported=["client_secret_post"]
        )
        exchange = urllib.parse.parse_qs(exchange_request.content.decode())
        assert exchange["client_id"] == ["confidential-client-id"]
        assert exchange["client_secret"] == ["issued-secret"]
        assert "authorization" not in exchange_request.headers

    async def _run_login_with_secret_issuing_server(
        self,
        memory_keyring: _MemoryKeyring,
        *,
        token_endpoint_auth_methods_supported: list[str],
    ) -> httpx.Request:
        async with _reserved_port() as port:
            server_url = "https://mcp.example.com/mcp"
            as_url = "https://as.example.com"
            srv = _oauth_server(
                name="demo", url=server_url, scopes=["read"], redirect_port=port
            )

            async def on_url(url: str) -> None:
                qs = urllib.parse.urlparse(url).query
                state = urllib.parse.parse_qs(qs)["state"][0]

                async def fire() -> None:
                    await _send_callback(port, f"code=THE_CODE&state={state}")

                asyncio.get_event_loop().create_task(fire())

            async with respx.mock(assert_all_called=False) as router:
                router.post(server_url).mock(side_effect=_mcp_responses())
                router.get(
                    "https://mcp.example.com/.well-known/oauth-protected-resource"
                ).mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "resource": server_url,
                            "authorization_servers": [as_url],
                        },
                    )
                )
                router.get(
                    "https://as.example.com/.well-known/oauth-authorization-server"
                ).mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "issuer": as_url,
                            "authorization_endpoint": f"{as_url}/authorize",
                            "token_endpoint": f"{as_url}/token",
                            "registration_endpoint": f"{as_url}/register",
                            "response_types_supported": ["code"],
                            "code_challenge_methods_supported": ["S256"],
                            "grant_types_supported": [
                                "authorization_code",
                                "refresh_token",
                            ],
                            "token_endpoint_auth_methods_supported": (
                                token_endpoint_auth_methods_supported
                            ),
                        },
                    )
                )
                router.post(f"{as_url}/register").mock(
                    return_value=httpx.Response(
                        201,
                        json={
                            "client_id": "confidential-client-id",
                            "client_secret": "issued-secret",
                            "redirect_uris": [f"http://127.0.0.1:{port}/callback"],
                            "grant_types": ["authorization_code", "refresh_token"],
                            "response_types": ["code"],
                        },
                    )
                )
                token_route = router.post(f"{as_url}/token").mock(
                    return_value=httpx.Response(
                        200,
                        json={
                            "access_token": "ACCESS_TOKEN",
                            "token_type": "Bearer",
                            "expires_in": 3600,
                            "refresh_token": "REFRESH_TOKEN",
                            "scope": "read",
                        },
                    )
                )
                router.route(host="127.0.0.1").pass_through()

                await perform_oauth_login(srv, on_url=on_url)

            return token_route.calls.last.request

    @pytest.mark.asyncio
    async def test_a_server_that_refuses_get_is_still_challenged_into_oauth(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # Prepare
        server_url = "https://mcp.example.com/mcp"
        srv = _oauth_server(name="demo", url=server_url, scopes=["read"])
        discovered = False

        async def on_url(_url: str) -> None:
            pass

        def _resource_metadata(_request: httpx.Request) -> httpx.Response:
            nonlocal discovered
            discovered = True
            raise httpx.ConnectError("stop here")

        # Do
        async with respx.mock(assert_all_called=False) as router:
            get_route = router.get(server_url).mock(
                return_value=httpx.Response(405, text="Method Not Allowed")
            )
            post_route = router.post(server_url).mock(
                return_value=httpx.Response(
                    401,
                    headers={
                        "WWW-Authenticate": (
                            "Bearer resource_metadata="
                            '"https://mcp.example.com'
                            '/.well-known/oauth-protected-resource"'
                        )
                    },
                )
            )
            router.get(
                "https://mcp.example.com/.well-known/oauth-protected-resource"
            ).mock(side_effect=_resource_metadata)

            with pytest.raises(MCPOAuthLoginFailed):
                await perform_oauth_login(srv, on_url=on_url)

        # Assert
        assert not get_route.called
        assert post_route.called
        request = post_route.calls.last.request
        assert json.loads(request.content)["method"] == "initialize"
        assert request.headers["accept"] == "application/json, text/event-stream"
        assert discovered
        assert await Fingerprint.load("demo") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored_access_token", [None, "REVOKED"])
    async def test_an_open_initialize_falls_back_to_tools_list_for_the_challenge(
        self, memory_keyring: _MemoryKeyring, stored_access_token: str | None
    ) -> None:
        server_url = "https://mcp.example.com/mcp"
        srv = _oauth_server(name="demo", url=server_url, scopes=["read"])
        if stored_access_token:
            await KeyringTokenStorage(alias="demo").set_tokens(
                OAuthToken(access_token=stored_access_token, expires_in=3600)
            )
        discovered = False

        async def on_url(_url: str) -> None:
            pass

        def _open_initialize(request: httpx.Request) -> httpx.Response:
            if json.loads(request.content)["method"] == "initialize":
                return httpx.Response(200, headers={"Mcp-Session-Id": "session-1"})
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        "Bearer resource_metadata="
                        '"https://mcp.example.com'
                        '/.well-known/oauth-protected-resource"'
                    )
                },
            )

        def _resource_metadata(_request: httpx.Request) -> httpx.Response:
            nonlocal discovered
            discovered = True
            raise httpx.ConnectError("stop here")

        async with respx.mock(assert_all_called=False) as router:
            post_route = router.post(server_url).mock(side_effect=_open_initialize)
            router.get(
                "https://mcp.example.com/.well-known/oauth-protected-resource"
            ).mock(side_effect=_resource_metadata)

            with pytest.raises(MCPOAuthLoginFailed):
                await perform_oauth_login(srv, on_url=on_url)

        requests = [call.request for call in post_route.calls]
        assert [json.loads(r.content)["method"] for r in requests] == [
            "initialize",
            "tools/list",
        ]
        assert requests[1].headers["mcp-session-id"] == "session-1"
        assert discovered

    @pytest.mark.asyncio
    async def test_a_server_that_only_speaks_the_handshake_versions_is_challenged(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # Prepare
        server_url = "https://mcp.example.com/mcp"
        srv = _oauth_server(name="demo", url=server_url, scopes=["read"])
        discovered = False

        async def on_url(_url: str) -> None:
            pass

        def _handshake_only(request: httpx.Request) -> httpx.Response:
            version = json.loads(request.content)["params"].get("protocolVersion")
            if version not in HANDSHAKE_PROTOCOL_VERSIONS:
                return httpx.Response(
                    400,
                    json={
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {"code": -32602, "message": "Unsupported version"},
                    },
                )
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        "Bearer resource_metadata="
                        '"https://mcp.example.com'
                        '/.well-known/oauth-protected-resource"'
                    )
                },
            )

        def _resource_metadata(_request: httpx.Request) -> httpx.Response:
            nonlocal discovered
            discovered = True
            raise httpx.ConnectError("stop here")

        # Do
        async with respx.mock(assert_all_called=False) as router:
            router.post(server_url).mock(side_effect=_handshake_only)
            router.get(
                "https://mcp.example.com/.well-known/oauth-protected-resource"
            ).mock(side_effect=_resource_metadata)

            with pytest.raises(MCPOAuthLoginFailed):
                await perform_oauth_login(srv, on_url=on_url)

        # Assert
        assert discovered

    @pytest.mark.asyncio
    async def test_probe_without_challenge_fails_instead_of_saving_fingerprint(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # A probe the server never challenges leaves no token: login must fail, not save a fingerprint (VIBE-4667).
        server_url = "https://mcp.example.com/mcp"
        srv = _oauth_server(name="demo", url=server_url, scopes=["read"])

        async def on_url(_url: str) -> None:
            pass

        async with respx.mock(assert_all_called=False) as router:
            post_route = router.post(server_url).mock(
                return_value=httpx.Response(200, json={"ok": True})
            )
            with pytest.raises(MCPOAuthLoginFailed):
                await perform_oauth_login(srv, on_url=on_url)

        assert post_route.called
        assert await KeyringTokenStorage(alias="demo").get_tokens() is None
        assert await Fingerprint.load("demo") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("desktop", [False, True])
    async def test_the_challenge_names_the_calling_product(
        self, memory_keyring: _MemoryKeyring, desktop: bool
    ) -> None:
        """*Prepare*: A server that cannot be reached past the first request.
        *Do*: Log in to it.
        *Assert*: The `initialize` that draws the challenge matches the calling
            product, so a server sees the same client as on later tool requests.
        """
        from mistralai_vibe_local_harness.vibe import MCPClientInfo

        # Prepare
        identity = (
            MCPClientInfo(name="vibe_desktop", version="1.8.0") if desktop else None
        )
        server_url = "https://mcp.example.com/mcp"
        srv = _oauth_server(name="demo", url=server_url, scopes=["read"])

        async def on_url(_url: str) -> None:
            pass

        # Do
        async with respx.mock(assert_all_called=False) as router:
            post_route = router.post(server_url).mock(
                side_effect=httpx.ConnectError(
                    "stop here", request=httpx.Request("POST", server_url)
                )
            )
            with pytest.raises(MCPOAuthLoginFailed):
                await perform_oauth_login(
                    srv, on_url=on_url, desktop_client_info=identity
                )

        # Assert
        request = post_route.calls.last.request
        assert json.loads(request.content)["params"]["clientInfo"] == {
            "name": "vibe_desktop" if desktop else "mistral-vibe",
            "version": "1.8.0" if desktop else __version__,
        }
        if desktop:
            assert request.headers["User-Agent"] == "MistralAI-VibeDesktop/1.8.0"

    @pytest.mark.asyncio
    async def test_the_challenge_carries_the_headers_the_server_was_declared_with(
        self, memory_keyring: _MemoryKeyring
    ) -> None:
        # Prepare
        server_url = "https://mcp.example.com/mcp"
        srv = _oauth_server(name="demo", url=server_url, scopes=["read"])

        async def on_url(_url: str) -> None:
            pass

        # Do
        async with respx.mock(assert_all_called=False) as router:
            post_route = router.post(server_url).mock(
                side_effect=httpx.ConnectError(
                    "stop here", request=httpx.Request("POST", server_url)
                )
            )
            with pytest.raises(MCPOAuthLoginFailed):
                await perform_oauth_login(
                    srv,
                    on_url=on_url,
                    headers={"X-Figma-Plugin-Bundle": "figma_prod@2_2_96"},
                )

        # Assert
        request = post_route.calls.last.request
        assert request.headers["x-figma-plugin-bundle"] == "figma_prod@2_2_96"
        # Never surrendered to a declaration: the transport routes on it.
        assert request.headers["accept"] == "application/json, text/event-stream"


def _mcp_responses() -> Callable[[httpx.Request], httpx.Response]:
    state = {"calls": 0}

    def _factory(_request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["calls"] == 1:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": (
                        "Bearer resource_metadata="
                        '"https://mcp.example.com/.well-known/oauth-protected-resource"'
                    )
                },
            )
        return httpx.Response(200, json={"ok": True})

    return _factory
