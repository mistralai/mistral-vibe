from __future__ import annotations

from vibe.app_server._shared_process_environment import strip_shared_process_environment


def test_a_shared_server_drops_keys_and_settings_and_keeps_what_it_needs() -> None:
    """*Prepare*: A starting terminal's environment with keys, ``VIBE_*``
      settings, the server's own variables and ordinary ones.
    *Do*: Strip it as a shared server does at start.
    *Assert*: Keys and settings are gone; the process's own ``VIBE_*``
      variables and every other variable are kept; only names are reported.
    """
    # Prepare
    environ = {
        "PATH": "/bin",
        "HOME": "/home/me",
        "HTTPS_PROXY": "http://proxy",
        "MISTRAL_API_KEY": "secret",
        "CUSTOM_PROVIDER_KEY": "secret",
        "AWS_SECRET_ACCESS_KEY": "secret",
        "AWS_PROFILE": "prod",
        "VIBE_ACTIVE_MODEL": "devstral",
        "vibe_session_logging__enabled": "false",
        "VIBE_HOME": "/home/me/.vibe",
        "VIBE_CRASH_REPORT_DSN": "dsn",
        "VIBE_CLI_OIDC_ISSUER": "issuer",
        "VIBE_STRICT_CONFIG": "1",
        "VIBE_CUSTOM_CONSOLE_URL": "url",
        "VIBE_TEST_DISABLE_KEYRING": "1",
        "VIBE_ENABLE_SYSTEM_TRUST_STORE": "true",
        "VIBE_CLIENT_CERT": "/certs/client.pem",
        "VIBE_CLIENT_KEY": "/certs/client.key",
        "VIBE_LOG_LEVEL": "DEBUG",
        "VIBE_APP_SERVER_BUILD": "3.1.6+r.abc",
        "VIBE_SHARED_RUN_DIR": "/run",
        "VIBE_NOT_A_SETTING": "kept",
    }

    # Do
    removed = strip_shared_process_environment(
        provider_key_variables=["MISTRAL_API_KEY", "CUSTOM_PROVIDER_KEY", ""],
        environ=environ,
    )

    # Assert
    assert removed == (
        "AWS_SECRET_ACCESS_KEY",
        "CUSTOM_PROVIDER_KEY",
        "MISTRAL_API_KEY",
        "VIBE_ACTIVE_MODEL",
        "vibe_session_logging__enabled",
    )
    assert environ == {
        "PATH": "/bin",
        "HOME": "/home/me",
        "HTTPS_PROXY": "http://proxy",
        "AWS_PROFILE": "prod",
        "VIBE_HOME": "/home/me/.vibe",
        "VIBE_CRASH_REPORT_DSN": "dsn",
        "VIBE_CLI_OIDC_ISSUER": "issuer",
        "VIBE_STRICT_CONFIG": "1",
        "VIBE_CUSTOM_CONSOLE_URL": "url",
        "VIBE_TEST_DISABLE_KEYRING": "1",
        "VIBE_ENABLE_SYSTEM_TRUST_STORE": "true",
        "VIBE_CLIENT_CERT": "/certs/client.pem",
        "VIBE_CLIENT_KEY": "/certs/client.key",
        "VIBE_LOG_LEVEL": "DEBUG",
        "VIBE_APP_SERVER_BUILD": "3.1.6+r.abc",
        "VIBE_SHARED_RUN_DIR": "/run",
        "VIBE_NOT_A_SETTING": "kept",
    }


def test_a_shared_server_keeps_every_process_wide_setting() -> None:
    """*Prepare*: A starting terminal that sets every process-wide setting.
    *Do*: Strip its environment.
    *Assert*: All are kept: every session reads them from the process.
    """
    from vibe.utils.session_environment import PROCESS_WIDE_SETTINGS

    environ = {f"VIBE_{name}": "value" for name in PROCESS_WIDE_SETTINGS}

    removed = strip_shared_process_environment(
        provider_key_variables=[], environ=environ
    )

    assert removed == ()
    assert set(environ) == {f"VIBE_{name}" for name in PROCESS_WIDE_SETTINGS}
    assert "VIBE_CLIENT_KEY_PASSPHRASE" in environ
