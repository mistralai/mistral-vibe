from __future__ import annotations

from unittest.mock import AsyncMock, patch

from pydantic import ValidationError
import pytest

from vibe.core.config import MCPHttp, MCPOAuth, MCPStaticAuth, MCPStreamableHttp
from vibe.core.tools.mcp import AuthStatus
from vibe.core.tools.mcp.registry import MCPRegistry

HTTP_TRANSPORTS = [
    pytest.param(MCPHttp, "http", id="http"),
    pytest.param(MCPStreamableHttp, "streamable-http", id="streamable-http"),
]


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_legacy_top_level_keys_promote_to_static_auth(
    cls: type[MCPHttp | MCPStreamableHttp],
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "secret-token")

    srv = cls.model_validate({
        "name": "remote",
        "transport": transport,
        "url": "https://mcp.example.com",
        "api_key_env": "MCP_TOKEN",
    })

    assert isinstance(srv.auth, MCPStaticAuth)
    assert srv.auth.api_key_env == "MCP_TOKEN"
    assert srv.http_headers() == {"Authorization": "Bearer secret-token"}


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_legacy_custom_header_and_format(
    cls: type[MCPHttp | MCPStreamableHttp],
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "k")

    srv = cls.model_validate({
        "name": "remote",
        "transport": transport,
        "url": "https://mcp.example.com",
        "api_key_env": "MCP_TOKEN",
        "api_key_header": "X-API-Key",
        "api_key_format": "{token}",
    })

    assert srv.http_headers() == {"X-API-Key": "k"}


def test_api_key_format_accepts_format_spec(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_TOKEN", "secret")
    auth = MCPStaticAuth.model_validate({
        "api_key_env": "MCP_TOKEN",
        "api_key_header": "X-API-Key",
        "api_key_format": "{token:.4}",
    })

    assert auth.http_headers() == {"X-API-Key": "secr"}


@pytest.mark.parametrize("api_key_format", ["Bärer {token}", "Bearer\r\n{token}"])
def test_api_key_format_sends_nothing_when_the_formatted_value_is_invalid(
    monkeypatch: pytest.MonkeyPatch, api_key_format: str
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "k")
    auth = MCPStaticAuth.model_validate({
        "api_key_env": "MCP_TOKEN",
        "api_key_format": api_key_format,
    })

    assert auth.http_headers() == {}


def test_api_key_env_reads_the_session_environment_else_the_process_never_the_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A token in the process, another in a session environment,
      and a keyring that holds one too.
    *Do*: Build the headers outside, inside the session, and inside a session
      without the token while ``$VIBE_HOME/.env`` is empty.
    *Assert*: The process's, then the session's, then none: never the keyring.
    """
    from vibe.utils import keyring_reads
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    monkeypatch.setenv("MCP_TOKEN", "process")
    keyring_asks: list[str] = []
    monkeypatch.setattr(
        keyring_reads,
        "get_api_key_from_keyring",
        lambda name: keyring_asks.append(name) or "keyring",
    )
    auth = MCPStaticAuth.model_validate({"api_key_env": "MCP_TOKEN"})

    # Do
    outside = auth.http_headers()
    with using_session_environment(
        SessionEnvironment.from_client({"MCP_TOKEN": "session"})
    ):
        in_session = auth.http_headers()
    with using_session_environment(SessionEnvironment.from_client({"PATH": "/bin"})):
        without = auth.http_headers()

    # Assert
    assert outside == {"Authorization": "Bearer process"}
    assert in_session == {"Authorization": "Bearer session"}
    assert without == {}
    assert keyring_asks == []


def test_api_key_env_falls_back_to_the_env_file_in_a_shared_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A token only in ``$VIBE_HOME/.env``, as on a shared server.
    *Do*: Build the headers in a session without it, then in one that exports it.
    *Assert*: The ``.env`` token, then the session's.
    """
    from dotenv import set_key

    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MCP_TOKEN", "dotenv")
    auth = MCPStaticAuth.model_validate({"api_key_env": "MCP_TOKEN"})

    # Do
    with using_session_environment(SessionEnvironment.from_client({"PATH": "/bin"})):
        from_env_file = auth.http_headers()
    with using_session_environment(
        SessionEnvironment.from_client({"MCP_TOKEN": "session"})
    ):
        from_session = auth.http_headers()

    # Assert
    assert from_env_file == {"Authorization": "Bearer dotenv"}
    assert from_session == {"Authorization": "Bearer session"}


@pytest.mark.parametrize("source", ["shell", "loaded_file", "session"])
@pytest.mark.parametrize("windows", [False, True])
def test_desktop_refuses_ambient_mistral_keys(
    monkeypatch: pytest.MonkeyPatch, source: str, windows: bool
) -> None:
    from vibe.core.config import load_dotenv_values
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils import env_names
    from vibe.utils.api_keys import connection_api_key_policy
    from vibe.utils.session_environment import SessionEnvironment

    name = "mistral_api_key" if windows else "MISTRAL_API_KEY"
    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.setenv(name, "shell-key")
    environment = None
    if source == "loaded_file":
        monkeypatch.delenv(name)
        GLOBAL_ENV_FILE.path.write_text(f"{name}=file-key\n", encoding="utf-8")
        load_dotenv_values(GLOBAL_ENV_FILE.path)
    elif source == "session":
        environment = SessionEnvironment.from_client({name: "session-key"})
    monkeypatch.setattr(env_names.sys, "platform", "win32" if windows else "linux")
    server = MCPHttp(
        name="mistral",
        transport="http",
        url="https://api.mistral.ai/mcp",
        auth=MCPStaticAuth(api_key_env=name),
    )

    with connection_api_key_policy(
        allow_cli_oidc=False,
        allow_ambient_mistral_api_key=False,
        environment=environment,
    ):
        assert server.http_headers() == {}


@pytest.mark.parametrize(
    "name", ["OPENAI_API_KEY", "MISTRAL_API_KEY", "HTTPS_PROXY", "SERVICE_TOKEN"]
)
def test_shared_mcp_refuses_unrelated_file_values_but_accepts_session_exports(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.api_keys import connection_api_key_policy
    from vibe.utils.session_environment import SessionEnvironment

    monkeypatch.delenv(name, raising=False)
    GLOBAL_ENV_FILE.path.write_text(f"{name}=unrelated\n", encoding="utf-8")
    server = MCPHttp(
        name="remote",
        transport="http",
        url="https://example.test/mcp",
        auth=MCPStaticAuth(api_key_env=name),
    )

    with connection_api_key_policy(
        allow_cli_oidc=False, environment=SessionEnvironment.from_client({})
    ):
        assert server.http_headers() == {}
    token = "exported"
    with connection_api_key_policy(
        allow_cli_oidc=False, environment=SessionEnvironment.from_client({name: token})
    ):
        assert server.http_headers() == {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("mode", "allowed"),
    [
        ("bound_key", True),
        ("persisted_key", True),
        ("oidc", False),
        ("unconfigured", False),
        ("disabled", True),
    ],
)
def test_mistral_mcp_uses_file_key_only_in_api_key_mode_without_probing_keyring(
    monkeypatch: pytest.MonkeyPatch, mode: str, allowed: bool
) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.setup.auth import _auth_mechanism
    from vibe.setup.auth._auth_mechanism import (
        AuthMechanism,
        write_persisted_auth_mechanism,
    )
    from vibe.utils.api_keys import connection_api_key_policy
    from vibe.utils.session_environment import SessionEnvironment

    monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
    monkeypatch.delenv("VIBE_EXTENSION_KEY_FALLBACK", raising=False)
    monkeypatch.setattr(_auth_mechanism, "oidc_enabled", lambda: mode != "disabled")
    if mode == "persisted_key":
        write_persisted_auth_mechanism(AuthMechanism.API_KEY)
    elif mode == "oidc":
        write_persisted_auth_mechanism(AuthMechanism.OIDC)
    token = "file-key"
    GLOBAL_ENV_FILE.path.write_text(f"MISTRAL_API_KEY={token}\n", encoding="utf-8")
    server = MCPHttp(
        name="mistral",
        transport="http",
        url="https://api.mistral.ai/mcp",
        auth=MCPStaticAuth(api_key_env="MISTRAL_API_KEY"),
    )

    with (
        patch.object(
            _auth_mechanism, "_probe_stored_oidc_session", return_value=False
        ) as probe,
        connection_api_key_policy(
            allow_cli_oidc=mode != "bound_key",
            environment=SessionEnvironment.from_client({}),
        ),
    ):
        headers = server.http_headers()

    probe.assert_not_called()
    assert headers == ({"Authorization": f"Bearer {token}"} if allowed else {})


@pytest.mark.parametrize(
    ("suffix", "allowed"), [("/", True), ("/other", False), ("?q=1", False)]
)
def test_shared_mistral_mcp_endpoint(suffix: str, allowed: bool) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.api_keys import connection_api_key_policy
    from vibe.utils.session_environment import SessionEnvironment

    token = "file-key"
    GLOBAL_ENV_FILE.path.write_text(f"MISTRAL_API_KEY={token}\n", encoding="utf-8")
    server = MCPStreamableHttp(
        name="mistral",
        transport="streamable-http",
        url="https://api.mistral.ai/mcp" + suffix,
        auth=MCPStaticAuth(api_key_env="MISTRAL_API_KEY"),
    )
    with connection_api_key_policy(
        allow_cli_oidc=False, environment=SessionEnvironment.from_client({})
    ):
        assert server.http_headers() == (
            {"Authorization": f"Bearer {token}"} if allowed else {}
        )


@pytest.mark.parametrize("format_spec", ["{token:d}", "{token:{width}}", "{token!x}"])
def test_invalid_mcp_format_preserves_other_headers(format_spec: str) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    GLOBAL_ENV_FILE.path.write_text("MCP_TOKEN=synthetic\n", encoding="utf-8")
    auth = MCPStaticAuth(
        api_key_env="MCP_TOKEN",
        api_key_format=format_spec,
        headers={"X-Tenant": "test"},
    )
    with using_session_environment(SessionEnvironment.from_client({})):
        assert auth.http_headers() == {"X-Tenant": "test"}


@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.parametrize("alias", [False, True])
def test_private_desktop_keeps_safe_file_tokens(
    monkeypatch: pytest.MonkeyPatch, unreadable: bool, alias: bool
) -> None:
    from vibe.core.config import load_dotenv_values
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.api_keys import connection_api_key_policy

    for name in ("MCP_PART", "MCP_TOKEN"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    token = "original"
    content = (
        "MCP_PART=original\nMCP_TOKEN=${MCP_PART}\n"
        if alias
        else "MCP_TOKEN=original\n"
    )
    GLOBAL_ENV_FILE.path.write_text(content, encoding="utf-8")
    load_dotenv_values(GLOBAL_ENV_FILE.path)
    if unreadable:
        GLOBAL_ENV_FILE.path.write_bytes(b"\xff")
    else:
        token = "updated"
        GLOBAL_ENV_FILE.path.write_text(
            content.replace("original", token), encoding="utf-8"
        )
    with connection_api_key_policy(
        allow_cli_oidc=False, allow_ambient_mistral_api_key=False
    ):
        assert MCPStaticAuth(api_key_env="MCP_TOKEN").http_headers() == {
            "Authorization": f"Bearer {token}"
        }


@pytest.mark.parametrize("part", ["", "file"])
def test_desktop_unreadable_file_keeps_startup_alias_over_shell(
    monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    from vibe.core.config import load_dotenv_values
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.api_keys import connection_api_key_policy

    monkeypatch.setenv("MCP_TOKEN", "")
    monkeypatch.setenv("MCP_PART", "shell")
    GLOBAL_ENV_FILE.path.write_text(
        f"MCP_PART={part}\nMCP_TOKEN=prefix${{MCP_PART}}\n", encoding="utf-8"
    )
    load_dotenv_values(GLOBAL_ENV_FILE.path)
    GLOBAL_ENV_FILE.path.write_bytes(b"\xff")
    expected = "prefix" + part
    with connection_api_key_policy(allow_ambient_mistral_api_key=False):
        assert MCPStaticAuth(api_key_env="MCP_TOKEN").http_headers() == {
            "Authorization": f"Bearer {expected}"
        }


@pytest.mark.parametrize("assignment", ["MCP_PART=", "MCP_PART"])
def test_desktop_empty_file_alias_shadows_shell(
    monkeypatch: pytest.MonkeyPatch, assignment: str
) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.api_keys import connection_api_key_policy

    monkeypatch.delenv("MCP_TOKEN", raising=False)
    monkeypatch.setenv("MCP_PART", "shell")
    GLOBAL_ENV_FILE.path.write_text(
        assignment + "\nMCP_TOKEN=${MCP_PART}\n", encoding="utf-8"
    )
    with connection_api_key_policy(allow_ambient_mistral_api_key=False):
        assert MCPStaticAuth(api_key_env="MCP_TOKEN").http_headers() == {}


@pytest.mark.parametrize("shared", [False, True])
def test_empty_mcp_export_suppresses_file_fallback(
    monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    monkeypatch.setenv("MCP_TOKEN", "")
    GLOBAL_ENV_FILE.path.write_text("MCP_TOKEN=file-token\n", encoding="utf-8")
    environment = SessionEnvironment.from_client({"MCP_TOKEN": ""}) if shared else None
    with using_session_environment(environment):
        assert MCPStaticAuth(api_key_env="MCP_TOKEN").http_headers() == {}


@pytest.mark.parametrize("unreadable", [False, True])
@pytest.mark.parametrize("reference", ["MISTRAL_API_KEY", "ALIAS"])
def test_private_desktop_mcp_does_not_expand_a_refused_key(
    monkeypatch: pytest.MonkeyPatch, reference: str, unreadable: bool
) -> None:
    from vibe.core.config import load_dotenv_values
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.api_keys import connection_api_key_policy

    monkeypatch.setenv("MISTRAL_API_KEY", "refused")
    for name in ("ALIAS", "MCP_TOKEN"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    GLOBAL_ENV_FILE.path.write_text(
        "ALIAS=${MISTRAL_API_KEY}\n" + f"MCP_TOKEN=${{{reference}}}\n", encoding="utf-8"
    )
    load_dotenv_values(GLOBAL_ENV_FILE.path)
    if unreadable:
        GLOBAL_ENV_FILE.path.write_bytes(b"\xff")
    with connection_api_key_policy(
        allow_cli_oidc=False, allow_ambient_mistral_api_key=False
    ):
        assert MCPStaticAuth(api_key_env="MCP_TOKEN").http_headers() == {}


def test_desktop_mcp_interpolation_keeps_windows_case_matching_without_mistral_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils import env_names
    from vibe.utils.api_keys import connection_api_key_policy
    from vibe.utils.session_environment import SessionEnvironment

    monkeypatch.setattr(env_names.sys, "platform", "win32")
    GLOBAL_ENV_FILE.path.write_text(
        "MCP_TOKEN='${source}${mistral_api_key}'\n", encoding="utf-8"
    )
    token = "session"
    environment = SessionEnvironment.from_client({
        "SOURCE": token,
        "MISTRAL_API_KEY": "refused",
    })
    with connection_api_key_policy(
        allow_ambient_mistral_api_key=False, environment=environment
    ):
        headers = MCPStaticAuth(api_key_env="MCP_TOKEN").http_headers()
    assert headers == {"Authorization": f"Bearer {token}"}


def test_shared_mcp_file_interpolation_uses_each_sessions_exports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    monkeypatch.setenv("MCP_SOURCE", "process")
    GLOBAL_ENV_FILE.path.write_text("MCP_TOKEN=${MCP_SOURCE}\n", encoding="utf-8")
    auth = MCPStaticAuth(api_key_env="MCP_TOKEN")

    for token in ("one", "two"):
        with using_session_environment(
            SessionEnvironment.from_client({"MCP_SOURCE": token})
        ):
            assert auth.http_headers() == {"Authorization": f"Bearer {token}"}
    with using_session_environment(SessionEnvironment.from_client({})):
        assert auth.http_headers() == {}


def test_api_key_env_reads_the_env_file_as_it_is_now_on_a_private_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: ``MCP_TOKEN`` loaded from ``$VIBE_HOME/.env`` at start, then edited.
    *Do*: Build the headers without a session environment.
    *Assert*: The edited value.
    """
    from dotenv import set_key

    from vibe.core.config.vibe_schema import load_dotenv_values
    from vibe.core.paths import GLOBAL_ENV_FILE

    # Prepare
    monkeypatch.setenv("MCP_TOKEN", "")
    monkeypatch.delenv("MCP_TOKEN")
    GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
    set_key(GLOBAL_ENV_FILE.path, "MCP_TOKEN", "at-start")
    load_dotenv_values(GLOBAL_ENV_FILE.path)
    edited = "edited"
    set_key(GLOBAL_ENV_FILE.path, "MCP_TOKEN", edited)
    auth = MCPStaticAuth.model_validate({"api_key_env": "MCP_TOKEN"})

    # Do
    headers = auth.http_headers()

    # Assert
    assert headers == {"Authorization": f"Bearer {edited}"}


@pytest.mark.parametrize("content", [None, 'MCP_TOKEN="line1\nline2"\n'])
def test_api_key_env_sends_nothing_without_a_valid_env_file_value(
    monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    """*Prepare*: No ``$VIBE_HOME/.env``, or one whose value spans two lines.
    *Do*: Build the headers in a shared session.
    *Assert*: None.
    """
    from vibe.core.paths import GLOBAL_ENV_FILE
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    monkeypatch.delenv("MCP_TOKEN", raising=False)
    GLOBAL_ENV_FILE.path.unlink(missing_ok=True)
    if content is not None:
        GLOBAL_ENV_FILE.path.parent.mkdir(parents=True, exist_ok=True)
        GLOBAL_ENV_FILE.path.write_text(content, encoding="utf-8")
    auth = MCPStaticAuth.model_validate({"api_key_env": "MCP_TOKEN"})

    # Do
    with using_session_environment(SessionEnvironment.from_client({"PATH": "/bin"})):
        headers = auth.http_headers()

    # Assert
    assert headers == {}


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_legacy_explicit_api_key_header_takes_precedence(
    cls: type[MCPHttp | MCPStreamableHttp],
    transport: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "environment-token")

    srv = cls.model_validate({
        "name": "remote",
        "transport": transport,
        "url": "https://mcp.example.com",
        "headers": {"authorization": "Bearer fixed-token"},
        "api_key_env": "MCP_TOKEN",
        "api_key_header": "Authorization",
    })

    assert srv.http_headers() == {"authorization": "Bearer fixed-token"}


def test_explicit_static_auth_header_takes_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MCP_TOKEN", "environment-token")
    auth = MCPStaticAuth.model_validate({
        "headers": {"Authorization": "Bearer fixed-token"},
        "api_key_env": "MCP_TOKEN",
    })

    assert auth.http_headers() == {"Authorization": "Bearer fixed-token"}


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_explicit_static_auth_round_trips(
    cls: type[MCPHttp | MCPStreamableHttp], transport: str
) -> None:
    srv = cls.model_validate({
        "name": "remote",
        "transport": transport,
        "url": "https://mcp.example.com",
        "auth": {"type": "static", "api_key_env": "X", "api_key_header": "X-API-Key"},
    })

    dumped = srv.model_dump()
    rebuilt = cls.model_validate(dumped)

    assert isinstance(rebuilt.auth, MCPStaticAuth)
    assert rebuilt.auth.api_key_env == "X"
    assert rebuilt.auth.api_key_header == "X-API-Key"


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_oauth_auth_parses(
    cls: type[MCPHttp | MCPStreamableHttp], transport: str
) -> None:
    srv = cls.model_validate({
        "name": "linear",
        "transport": transport,
        "url": "https://mcp.linear.app/mcp",
        "auth": {"type": "oauth", "scopes": ["read", "write"]},
    })

    assert isinstance(srv.auth, MCPOAuth)
    assert srv.auth.scopes == ["read", "write"]
    assert srv.auth.redirect_port == 47823
    assert srv.http_headers() == {}


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_mixing_legacy_keys_with_auth_block_is_rejected(
    cls: type[MCPHttp | MCPStreamableHttp], transport: str
) -> None:
    with pytest.raises(ValidationError, match="cannot mix top-level"):
        cls.model_validate({
            "name": "remote",
            "transport": transport,
            "url": "https://mcp.example.com",
            "api_key_env": "LEGACY",
            "auth": {"type": "static", "api_key_env": "NEW"},
        })


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_default_auth_is_static(
    cls: type[MCPHttp | MCPStreamableHttp], transport: str
) -> None:
    srv = cls.model_validate({
        "name": "remote",
        "transport": transport,
        "url": "https://mcp.example.com",
    })

    assert isinstance(srv.auth, MCPStaticAuth)
    assert srv.http_headers() == {}


def test_oauth_client_id_and_metadata_url_mutually_exclusive() -> None:
    with pytest.raises(ValidationError, match="mutually exclusive"):
        MCPOAuth.model_validate({
            "type": "oauth",
            "scopes": ["read"],
            "client_id": "abc",
            "client_metadata_url": "https://example.com/cm.json",
        })


def test_oauth_client_metadata_url_must_be_http_url() -> None:
    with pytest.raises(ValidationError):
        MCPOAuth.model_validate({
            "type": "oauth",
            "scopes": ["read"],
            "client_metadata_url": "not-a-url",
        })


def test_oauth_client_id_rejects_empty_string() -> None:
    with pytest.raises(ValidationError):
        MCPOAuth.model_validate({"type": "oauth", "scopes": ["read"], "client_id": ""})


@pytest.mark.parametrize("port", [80, 1023, 0, 65536, 70000])
def test_oauth_redirect_port_out_of_range(port: int) -> None:
    with pytest.raises(ValidationError):
        MCPOAuth.model_validate({
            "type": "oauth",
            "scopes": ["read"],
            "redirect_port": port,
        })


def test_oauth_redirect_port_inside_range() -> None:
    auth = MCPOAuth.model_validate({
        "type": "oauth",
        "scopes": ["read"],
        "redirect_port": 1024,
    })
    assert auth.redirect_port == 1024


def test_static_auth_forbids_extra_keys() -> None:
    with pytest.raises(ValidationError):
        MCPStaticAuth.model_validate({"type": "static", "headerz": {}})


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"api_key_env": "NOT VALID"}, "valid environment variable name"),
        (
            {"api_key_env": "TOKEN", "api_key_header": "Bad Header"},
            "valid HTTP header name",
        ),
        (
            {"api_key_env": "TOKEN", "api_key_format": "Bearer token"},
            "must contain the `{token}` placeholder",
        ),
        (
            {"api_key_env": "TOKEN", "api_key_format": "Bearer {token} {other}"},
            "may only reference the token placeholder",
        ),
        (
            {"api_key_env": "TOKEN", "api_key_format": "Bearer {{token}}"},
            "must contain the `{token}` placeholder",
        ),
        ({"headers": {"X-Tenant": "a", "x-tenant": "b"}}, "Duplicate HTTP header"),
    ],
)
def test_static_auth_rejects_invalid_configuration(
    values: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        MCPStaticAuth.model_validate(values)


def test_api_key_header_without_env_loads_and_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        auth = MCPStaticAuth.model_validate({
            "api_key_header": "X-API-Key",
            "api_key_format": "{token}",
        })

    assert auth.api_key_header == "X-API-Key"
    assert auth.http_headers() == {}
    assert any("api_key_env" in record.message for record in caplog.records)


def test_default_static_auth_does_not_warn(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level("WARNING"):
        MCPStaticAuth.model_validate({})

    assert caplog.records == []


def test_oauth_forbids_extra_keys() -> None:
    with pytest.raises(ValidationError):
        MCPOAuth.model_validate({"type": "oauth", "scopes": ["read"], "scope": "x"})


def test_oauth_scopes_default_to_empty() -> None:
    auth = MCPOAuth.model_validate({"type": "oauth"})
    assert auth.scopes == []


def test_oauth_scopes_empty_list_allowed() -> None:
    auth = MCPOAuth.model_validate({"type": "oauth", "scopes": []})
    assert auth.scopes == []


@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
def test_registry_sync_preserves_resolved_oauth_state_without_guessing(
    cls: type[MCPHttp | MCPStreamableHttp], transport: str
) -> None:
    oauth = cls.model_validate({
        "name": "linear",
        "transport": transport,
        "url": "https://mcp.linear.app/mcp",
        "auth": {"type": "oauth", "scopes": ["read"]},
    })
    registry = MCPRegistry()

    registry.sync_active_servers([oauth])

    assert registry.needs_auth == set()

    registry.mark_needs_auth("linear")
    registry.sync_active_servers([oauth])

    assert registry.needs_auth == {"linear"}

    static = oauth.model_copy(update={"auth": MCPStaticAuth()})
    registry.sync_active_servers([static])

    assert registry.needs_auth == set()
    assert registry.status()["linear"] == AuthStatus.STATIC


@pytest.mark.asyncio
@pytest.mark.parametrize(("cls", "transport"), HTTP_TRANSPORTS)
async def test_unconfigured_registry_marks_oauth_servers_as_needing_auth(
    cls: type[MCPHttp | MCPStreamableHttp], transport: str
) -> None:
    srv = cls.model_validate({
        "name": "linear",
        "transport": transport,
        "url": "https://mcp.linear.app/mcp",
        "auth": {"type": "oauth", "scopes": ["read"]},
    })
    registry = MCPRegistry()

    with patch(
        "vibe.core.tools.mcp.registry.list_tools_http", new=AsyncMock()
    ) as discover:
        first = await registry.get_tools_async([srv])
        second = await registry.get_tools_async([srv])

    assert first == {}
    assert second == {}
    discover.assert_not_awaited()
    assert registry.needs_auth == {"linear"}
    assert registry.status()["linear"] == AuthStatus.NEEDS_AUTH
