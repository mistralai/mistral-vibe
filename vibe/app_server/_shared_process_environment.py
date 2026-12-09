"""What a shared app server removes from its own environment at start.

A shared server is started by one terminal and serves them all, so its
process environment is that terminal's. Keys and ``VIBE_*`` settings belong to
each session, which reads them from the environment its client sent: left in
the process, they would apply to sessions they do not belong to. The server
keeps what the process itself needs, and every variable that is not a key or a
``VIBE_*`` setting: ``PATH``, ``HOME``, proxy and TLS variables.

``$VIBE_HOME/.env`` stays the server's credential store, read as the file is
now (``DotenvFile`` behind ``vibe.utils.api_keys.env_file_value``). A shared
server does not load its keys or ``VIBE_*`` settings into the process
environment: they would reach every client's sessions and children as if their
terminal had exported them. It loads exactly the ``/proxy`` settings
(``SUPPORTED_PROXY_VARS`` in ``vibe.core.proxy_setup``, the one list), after
this strip and with today's ``.env`` override rules, so the server and its
commands still go through the proxy ``/proxy`` set (decision D11).

Not wired yet: this PR's follow-up calls it at shared startup, and loads only
those ``.env`` values there, once the shared startup (P2) is on main; the
shared process (P7) must not ship before.
"""

from __future__ import annotations

from collections.abc import Iterable, MutableMapping
import os

from pydantic import BaseModel

from vibe.utils.session_environment import is_process_wide_setting

# The process's own variables, kept: they configure the server, not a session.
_KEPT_NAMES = frozenset({
    "VIBE_HOME",
    "VIBE_CRASH_REPORT_DSN",
    "VIBE_STRICT_CONFIG",
    "VIBE_CUSTOM_CONSOLE_URL",
})
_KEPT_PREFIXES = ("VIBE_CLI_OIDC_", "VIBE_TEST_", "VIBE_APP_SERVER_", "VIBE_SHARED_")

# Read by the Bedrock route when its provider holds no key of its own.
AWS_CREDENTIAL_VARIABLES = frozenset({
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
})


def settings_variable_fields(schema: type[BaseModel]) -> frozenset[str]:
    """The upper-case config field names the ``VIBE_*`` settings layer reads."""
    return frozenset(name.upper() for name in schema.model_fields)


def is_settings_variable(name: str, fields: frozenset[str]) -> bool:
    """Whether ``name`` sets a config field: ``VIBE_<FIELD>`` or
    ``VIBE_<FIELD>__<NESTED>``, in any case, as the settings layer reads it.
    """
    upper = name.upper()
    if not upper.startswith("VIBE_"):
        return False
    return upper[len("VIBE_") :].split("__", 1)[0] in fields


def _kept(name: str) -> bool:
    upper = name.upper()
    return (
        upper in _KEPT_NAMES
        or upper.startswith(_KEPT_PREFIXES)
        # TLS trust, the client certificate and the log level: the settings
        # every session reads from the process (``PROCESS_WIDE_SETTINGS``).
        or is_process_wide_setting(name)
    )


def strip_shared_process_environment(
    *,
    provider_key_variables: Iterable[str],
    schema: type[BaseModel] | None = None,
    environ: MutableMapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Remove the provider keys and ``VIBE_*`` settings from ``environ``.

    ``provider_key_variables`` names the key variables of the configured
    providers; the AWS credential variables are always removed. Returns the
    removed names, sorted, for the log: never their values.
    """
    if schema is None:
        from vibe.core.config.vibe_schema import VibeConfigSchema

        schema = VibeConfigSchema
    target = os.environ if environ is None else environ
    fields = settings_variable_fields(schema)
    keys = {name.upper() for name in provider_key_variables if name}
    keys |= AWS_CREDENTIAL_VARIABLES
    removed = sorted(
        name
        for name in target
        if not _kept(name)
        and (name.upper() in keys or is_settings_variable(name, fields))
    )
    for name in removed:
        del target[name]
    return tuple(removed)


__all__ = [
    "AWS_CREDENTIAL_VARIABLES",
    "is_settings_variable",
    "settings_variable_fields",
    "strip_shared_process_environment",
]
