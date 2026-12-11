"""Redacted public view of the active provider's authentication state.

A read-only snapshot for ``/status``: it carries no credential material and no
validation state — only which sources exist, which one is in use, and which
could not be inspected.
"""

from __future__ import annotations

from enum import StrEnum

from pydantic import Field

from vibe.app_server._model import ProtocolModel

__all__ = [
    "ProviderAuthKind",
    "ProviderAuthView",
    "ProviderCredentialSourceKind",
    "ProviderCredentialSourceState",
    "ProviderCredentialSourceView",
]


class ProviderAuthKind(StrEnum):
    """How the active provider authenticates model requests."""

    API_KEY = "api_key"
    NONE = "none"
    GOOGLE_ADC = "google_adc"
    CREDENTIAL_COMMAND = "credential_command"
    AWS_ENVIRONMENT = "aws_environment"


class ProviderCredentialSourceKind(StrEnum):
    """The API-key sources Vibe resolves credentials from.

    Precedence is decided at use, not by member order.
    """

    PROCESS_ENV = "process_env"
    VIBE_HOME_ENV_FILE = "vibe_home_env_file"
    OS_KEYRING = "os_keyring"
    # The CLI's own OIDC sign-in, which replaces every API-key source for
    # ``MISTRAL_API_KEY`` while ``VIBE_CLI_OIDC_ENABLED`` is on.
    CLI_OIDC = "cli_oidc"


class ProviderCredentialSourceState(StrEnum):
    """What one source's inspection says about it.

    One field instead of two flags, so the nonsense combinations — a source
    that is both in use and uninspectable — cannot be expressed.
    """

    IN_USE = "in_use"
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


class ProviderCredentialSourceView(ProtocolModel):
    kind: ProviderCredentialSourceKind
    # The source whose credential the next model call would send; a source
    # that holds a credential nothing uses; a source that could not be
    # inspected, so whether it holds one is unknown. An in-use source never
    # reports UNAVAILABLE: its credential was loaded at startup and serves
    # regardless of whether its file can be re-read.
    state: ProviderCredentialSourceState = ProviderCredentialSourceState.AVAILABLE
    # A ``process_env`` source that is not the parent environment's export but
    # the key setup holds in this process's memory: one it could not store, a
    # key another process stored (``setup/load-credential``), or a stored key
    # a stale ``$VIBE_HOME/.env`` copy would shadow. Omitted when false, so a
    # client that predates it still reads ``process_env``.
    held_by_setup: bool = Field(default=False, exclude_if=lambda value: not value)
    # A shadowed source holding the same key as the in-use one, so unsetting
    # the in-use source changes nothing. Omitted when false.
    same_as_in_use: bool = Field(default=False, exclude_if=lambda value: not value)


class ProviderAuthView(ProtocolModel):
    model_display_name: str
    provider_name: str
    # The sanitized API base (scheme, host, optional port, path), or ``None``
    # when it is invalid or cannot be displayed safely.
    api_base: str | None = None
    auth_kind: ProviderAuthKind
    # The configured environment-variable name for API-key providers.
    api_key_env_var: str | None = None
    # The resolved path of the ``$VIBE_HOME/.env`` file this snapshot
    # inspected; ``None`` for kinds that inspect no sources. The client
    # renders it as the source label, so the label can never diverge from
    # the file actually probed.
    env_file_path: str | None = None
    # The active source first, the remaining available or unavailable sources in
    # current precedence order. Empty when every applicable source was checked
    # and none contains a credential.
    sources: list[ProviderCredentialSourceView] = Field(default_factory=list)
    # True when CLI OIDC is active and an explicit shell ``api_key_env_var``
    # is set in the environment but ignored (``ignore_shell_api_key=True``).
    # Omitted when false so older clients stay unaffected.
    shell_api_key_ignored: bool = Field(
        default=False, exclude_if=lambda value: not value
    )
