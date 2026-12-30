from __future__ import annotations

from collections.abc import Iterable, Mapping
from enum import StrEnum, auto
import logging
import os
from pathlib import Path
import re
import shlex
from string import Formatter
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    HttpUrl,
    field_validator,
    model_validator,
)

from vibe.config_values import (
    DEFAULT_THINKING_LEVELS,
    THINKING_LEVELS as THINKING_LEVELS,
    SpeechOutputFormat,
    ThinkingLevel,
    TranscriptionEncoding,
)
from vibe.core.config._defaults import (
    DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL,
    DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL,
    DEFAULT_MISTRAL_SERVER_URL,
)
from vibe.core.paths import SESSION_LOG_DIR
from vibe.core.types import Backend
from vibe.utils.platform import is_windows

logger = logging.getLogger(__name__)


_CLI_OIDC_SIGN_IN_EXPIRED_TEMPLATE = (
    "Your Mistral sign-in has expired. "
    "Run `vibe --setup` to sign in again, then retry "
    "(or export {env_key} in the environment for unattended runs)."
)
_CLI_OIDC_SIGN_IN_EXPIRED_SHELL_IGNORED_TEMPLATE = (
    "Your Mistral sign-in has expired. "
    "Run `vibe --setup` to sign in again, then retry "
    "(or use your shell {env_key} with `VIBE_AUTH_MECHANISM=api_key` for one run "
    "or `/logout`)."
)
CLI_OIDC_SIGN_IN_EXPIRED_MESSAGE = _CLI_OIDC_SIGN_IN_EXPIRED_TEMPLATE.format(
    env_key="MISTRAL_API_KEY"
)
CLI_OIDC_SIGN_IN_EXPIRED_SHELL_IGNORED_MESSAGE = (
    _CLI_OIDC_SIGN_IN_EXPIRED_SHELL_IGNORED_TEMPLATE.format(env_key="MISTRAL_API_KEY")
)


class MissingAPIKeyError(RuntimeError):
    def __init__(
        self,
        env_key: str,
        provider_name: str,
        *,
        keyring_error: str | None = None,
        oidc_expired: bool = False,
        oidc_unreadable: str | None = None,
        oidc_config_error: str | None = None,
        shell_api_key_ignored: bool = False,
    ) -> None:
        if keyring_error:
            message = (
                f"Can't read {env_key} from the system keyring for {provider_name} "
                f"provider ({keyring_error}). Unlock the system keyring or approve "
                f"its prompt, or set the {env_key} environment variable"
            )
        elif oidc_unreadable:
            fallback = (
                f"use your shell {env_key} with `VIBE_AUTH_MECHANISM=api_key` for one "
                "run or `/logout`"
                if shell_api_key_ignored
                else f"export {env_key} in the environment for unattended runs"
            )
            message = (
                "Can't read your Mistral sign-in from the credential store "
                f"({oidc_unreadable}). Unlock the system keyring or approve "
                f"its prompt, or {fallback}."
            )
        elif oidc_config_error:
            fallback = (
                f"use your shell {env_key} with `VIBE_AUTH_MECHANISM=api_key` for one "
                "run or `/logout`"
                if shell_api_key_ignored
                else f"export {env_key} in the environment for unattended runs"
            )
            message = (
                f"Invalid Mistral OIDC configuration ({oidc_config_error}). "
                f"Fix your VIBE_CLI_OIDC_* environment variables, or {fallback}."
            )
        elif oidc_expired:
            if shell_api_key_ignored:
                message = (
                    CLI_OIDC_SIGN_IN_EXPIRED_SHELL_IGNORED_MESSAGE
                    if env_key == "MISTRAL_API_KEY"
                    else _CLI_OIDC_SIGN_IN_EXPIRED_SHELL_IGNORED_TEMPLATE.format(
                        env_key=env_key
                    )
                )
            else:
                message = (
                    CLI_OIDC_SIGN_IN_EXPIRED_MESSAGE
                    if env_key == "MISTRAL_API_KEY"
                    else _CLI_OIDC_SIGN_IN_EXPIRED_TEMPLATE.format(env_key=env_key)
                )
        else:
            message = (
                f"Missing {env_key} environment variable for {provider_name} provider"
            )
        super().__init__(message)
        self.env_key = env_key
        self.provider_name = provider_name
        self.keyring_error = keyring_error
        self.oidc_expired = oidc_expired
        self.oidc_unreadable = oidc_unreadable
        self.oidc_config_error = oidc_config_error


# The settings of the config groups below, which were ``BaseSettings``: their
# defaults stay validated and unknown keys stay ignored. Being plain models,
# they no longer read ``os.environ``, which GitPython changes on other threads.
_GROUP_CONFIG = ConfigDict(extra="ignore", validate_default=True)


MAX_TIMEOUT_SECONDS = 1_000_000_000


def refuse_bool_seconds(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("must be a number of seconds, not a boolean")
    return value


class ProjectContextConfig(BaseModel):
    model_config = _GROUP_CONFIG

    default_commit_count: int = 5
    timeout_seconds: Annotated[float, BeforeValidator(refuse_bool_seconds)] = Field(
        default=2.0, gt=0, le=MAX_TIMEOUT_SECONDS, allow_inf_nan=False
    )


class ExperimentsConfig(BaseModel):
    model_config = _GROUP_CONFIG

    enable: bool = True
    api_host: str = "https://experiments.mistral.services/"
    client_key: str = "sdk-OE8yJgTXZY6tj"


class UtilityFeature(StrEnum):
    """A background feature with its own model; values are ``[utility_models]`` keys."""

    TITLE = "title"
    SMART_APPROVE = "smart_approve"
    PROMPT_SUGGESTION = "prompt_suggestion"


# The ``[utility_models]`` value that selects the session's active model.
ACTIVE_MODEL_SELECTOR = "active"


class UtilityModelsConfig(BaseModel):
    """Per-feature model aliases; empty means automatic selection."""

    model_config = _GROUP_CONFIG

    title: str = ""
    smart_approve: str = ""
    prompt_suggestion: str = ""

    def alias_for(self, feature: UtilityFeature) -> str:
        match feature:
            case UtilityFeature.TITLE:
                return self.title.strip()
            case UtilityFeature.SMART_APPROVE:
                return self.smart_approve.strip()
            case UtilityFeature.PROMPT_SUGGESTION:
                return self.prompt_suggestion.strip()

    def configured(self) -> list[tuple[UtilityFeature, str]]:
        """Features with a non-empty override."""
        return [
            (feature, alias)
            for feature in UtilityFeature
            if (alias := self.alias_for(feature))
        ]


class SessionLoggingConfig(BaseModel):
    # Matches its sibling groups. Under per-field merging the union of keys
    # from every layer reaches the validator, so forbidding extras would turn
    # one unrecognised key in any layer -- a project file naming a setting from
    # a newer Vibe, say -- into a hard config-load failure.
    model_config = _GROUP_CONFIG

    save_dir: str = ""
    session_prefix: str = "session"
    enabled: bool = True
    # Background LLM-generated session titles (shown in --resume and the
    # terminal tab) for CLI, Desktop, and ACP (VS Code extension) clients.
    # False falls back to the first-message preview.
    generate_titles: bool = True

    @field_validator("save_dir", mode="before")
    @classmethod
    def set_default_save_dir(cls, v: str) -> str:
        if not v:
            return str(SESSION_LOG_DIR.path)
        return v

    @field_validator("save_dir", mode="after")
    @classmethod
    def expand_save_dir(cls, v: str) -> str:
        return str(Path(v).expanduser().resolve())


class SandboxFilesystemAccess(StrEnum):
    READ = "read"
    READ_WRITE = "read-write"
    BLOCKED = "blocked"


class SandboxNetworkAccess(StrEnum):
    ALLOWED = "allowed"
    BLOCKED = "blocked"


_WILDCARD_CHARS = frozenset("*?[")
_PATH_SEPARATORS = re.compile(r"[/\\]")


def is_sandbox_pattern(rule: str) -> bool:
    return not _WILDCARD_CHARS.isdisjoint(rule)


class SandboxFilesystemConfig(BaseModel):
    model_config = _GROUP_CONFIG

    default: SandboxFilesystemAccess = SandboxFilesystemAccess.READ
    rules: dict[str, SandboxFilesystemAccess] = Field(default_factory=dict)

    @field_validator("rules", mode="after")
    @classmethod
    def wildcards_only_block(
        cls, rules: dict[str, SandboxFilesystemAccess]
    ) -> dict[str, SandboxFilesystemAccess]:
        for pattern, access in rules.items():
            if access is SandboxFilesystemAccess.BLOCKED:
                continue
            if not is_sandbox_pattern(pattern):
                continue
            raise ValueError(
                f'[sandbox.filesystem] rule "{pattern}" = "{access}": a wildcard'
                ' pattern can only be "blocked". Use a plain path to allow access.'
            )
        return rules

    @field_validator("rules", mode="after")
    @classmethod
    def no_parent_segments(
        cls, rules: dict[str, SandboxFilesystemAccess]
    ) -> dict[str, SandboxFilesystemAccess]:
        for rule in rules:
            if ".." not in _PATH_SEPARATORS.split(rule):
                continue
            raise ValueError(
                f'[sandbox.filesystem] rule "{rule}": ".." is not allowed in a path'
                " or pattern. Write the path without it."
            )
        return rules


class SandboxNetworkConfig(BaseModel):
    model_config = _GROUP_CONFIG

    default: SandboxNetworkAccess = SandboxNetworkAccess.BLOCKED
    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    allow_localhost: bool = True


class SandboxConfig(BaseModel):
    model_config = _GROUP_CONFIG

    enabled: bool = False
    auto_allow: bool = True
    allow_unsandboxed: bool = True
    filesystem: SandboxFilesystemConfig = Field(default_factory=SandboxFilesystemConfig)
    network: SandboxNetworkConfig = Field(default_factory=SandboxNetworkConfig)


class ProviderConfig(BaseModel):
    name: str
    api_base: str
    api_key_env_var: str = ""
    browser_auth_base_url: str | None = None
    browser_auth_api_base_url: str | None = None
    # Split-horizon deployments (e.g. behind an SAP Cloud Connector) expose the
    # console under a virtual host the CLI reaches but the server does not know
    # about, so it returns sign-in/poll URLs on its own public host. When True,
    # returned URLs are re-homed onto the configured browser auth base URLs
    # instead of being rejected for an origin mismatch.
    browser_auth_allow_origin_rewrite: bool = False
    # When True, tenant-domain resolution and reconciliation never overwrite the
    # configured api_base with the /whoami-advertised one. For split-horizon
    # deployments (e.g. an SAP Cloud Connector proxying the real API host) the
    # CLI-reachable api_base differs from the tenant's public API host on purpose.
    preserve_api_base: bool = False
    api_style: str = "openai"
    backend: Backend = Backend.GENERIC
    reasoning_field_name: str = "reasoning_content"
    # Whether this provider reliably terminates streams with a finish reason.
    # When True, a stream that ends without one is treated as an incomplete
    # stream (and retried). Set to False for OpenAI-compatible endpoints that
    # do not emit a finish reason, to avoid spurious incomplete-stream errors.
    emits_finish_reason: bool = True
    # Whether this provider takes images in a tool message, which the OpenAI
    # Chat Completions spec does not allow (text only). Unset (None), it is on;
    # a model without image input still gets `[Image]` from the harness. On, set
    # or unset, an endpoint that refuses any image in a tool message gets the
    # request again with `[Image]`, and `[Image]` from then on. Off, a tool result
    # reaches the model with `[Image]` in place of each image. The `mistral`
    # backend sends tool images whatever this says.
    tool_result_images: bool | None = None
    project_id: str = ""
    region: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)
    # HTTP headers filled from the environment of the client that opened the
    # session (model-list fetches: the current connection's, else the app
    # server's): maps HTTP header name -> environment variable name (e.g.
    # ``{"x-project-id": "MISTRAL_PROJECT_ID"}``). Values are trimmed of spaces
    # and tabs; unset or empty values, and values that are not printable ASCII
    # on one line, are omitted. When present, an entry overrides any
    # case-insensitive match in ``extra_headers``.
    env_http_headers: dict[str, str] = Field(default_factory=dict)
    # A command, as an argument list run without a shell, that prints the
    # provider's credential on stdout: a bearer token on its own line, or AWS
    # ``credential_process`` JSON for ``bedrock-anthropic``, which signs. When
    # set, it replaces ``api_key_env_var``. Vibe runs it again when the
    # provider refuses the credential it printed, so a short-lived token is
    # refreshed without a restart. Vibe never obtains the credential itself.
    credential_command: list[str] = Field(default_factory=list)

    @field_validator("env_http_headers")
    @classmethod
    def _validate_env_http_headers(cls, env_headers: dict[str, str]) -> dict[str, str]:
        _validate_header_names(env_headers)
        for name, env_var in env_headers.items():
            if not _ENV_VAR_PATTERN.fullmatch(env_var):
                raise ValueError(
                    f"env_http_headers[{name!r}] must be a valid environment variable name"
                )
        return env_headers

    def resolved_headers(self, env: Mapping[str, str]) -> dict[str, str]:
        """Static ``extra_headers`` merged with ``env_http_headers`` read from ``env``."""
        merged = dict(self.extra_headers)
        for header_name, env_var in self.env_http_headers.items():
            value = env.get(env_var, "").strip(" \t")
            if not value:
                continue
            if not _HEADER_VALUE_PATTERN.fullmatch(value):
                logger.warning(
                    "Ignored env_http_headers[%r]: its value is not a valid "
                    "HTTP header value (printable ASCII on one line)",
                    header_name,
                )
                continue
            target_lower = header_name.lower()
            for existing in [k for k in merged if k.lower() == target_lower]:
                del merged[existing]
            merged[header_name] = value
        return merged

    def _is_legacy_mistral_provider_without_backend(self) -> bool:
        return (
            self.name == "mistral"
            and self.backend == Backend.GENERIC
            and "backend" not in self.model_fields_set
        )

    def _uses_mistral_browser_sign_in_defaults(self) -> bool:
        return self.name == "mistral" and (
            self.backend == Backend.MISTRAL
            or self._is_legacy_mistral_provider_without_backend()
        )

    @model_validator(mode="after")
    def _apply_legacy_mistral_browser_auth_defaults(self) -> ProviderConfig:
        if not self._uses_mistral_browser_sign_in_defaults():
            return self

        if self.browser_auth_base_url is None:
            self.browser_auth_base_url = DEFAULT_MISTRAL_BROWSER_AUTH_BASE_URL
        if self.browser_auth_api_base_url is None:
            self.browser_auth_api_base_url = DEFAULT_MISTRAL_BROWSER_AUTH_API_BASE_URL
        return self

    @property
    def supports_browser_sign_in(self) -> bool:
        return (
            (self.backend == Backend.MISTRAL or self.name == "mistral")
            and bool(self.browser_auth_base_url)
            and bool(self.browser_auth_api_base_url)
        )

    @property
    def sends_tool_result_images(self) -> bool:
        """Whether tool-result images go in the tool message.

        The provider's ``tool_result_images`` when set, False included;
        otherwise on.
        """
        return self.tool_result_images is not False

    @property
    def uses_vertex(self) -> bool:
        """Whether this provider authenticates through Google ADC.

        The Mistral backend ignores ``api_style``, so the backend decides first.
        """
        return self.backend != Backend.MISTRAL and self.api_style == "vertex-anthropic"

    @property
    def uses_mistral_connection(self) -> bool:
        """Whether model calls carry the Mistral connection's credential: a
        sign-in, or the API key. A credential command replaces both.
        """
        return (
            self.backend == Backend.MISTRAL
            and not self.uses_vertex
            and not self.uses_credential_command
        )

    @property
    def uses_bedrock(self) -> bool:
        """Whether this provider is Claude on Amazon Bedrock, whose requests
        are signed with AWS credentials or carry a Bedrock API key.
        """
        return self.backend != Backend.MISTRAL and self.api_style == "bedrock-anthropic"

    @property
    def uses_credential_command(self) -> bool:
        """Whether this provider's credential comes from ``credential_command``.

        Vertex mints its own Google token and ignores the command.
        """
        return bool(self.credential_command) and not self.uses_vertex


class TranscribeClient(StrEnum):
    MISTRAL = auto()


class TranscribeProviderConfig(BaseModel):
    name: str
    api_base: str = "wss://api.mistral.ai"
    api_key_env_var: str = ""
    client: TranscribeClient = TranscribeClient.MISTRAL


def normalize_mcp_server_name(value: str | None) -> str:
    if not value:
        return ""
    normalized = re.sub(r"[^a-zA-Z0-9_-]", "_", value)
    return normalized.strip("_-")[:256]


class _MCPBase(BaseModel):
    name: str = Field(description="Short alias used to prefix tool names")
    prompt: str | None = Field(
        default=None,
        description="Optional description of what the server is for. Tool search "
        "matches it and shows it once one of the server's tools is found.",
    )
    startup_timeout_sec: Annotated[float, BeforeValidator(refuse_bool_seconds)] = Field(
        default=10.0,
        gt=0,
        le=MAX_TIMEOUT_SECONDS,
        allow_inf_nan=False,
        description="Timeout in seconds for the server to start and initialize.",
    )
    tool_timeout_sec: Annotated[float, BeforeValidator(refuse_bool_seconds)] = Field(
        default=60.0,
        gt=0,
        le=MAX_TIMEOUT_SECONDS,
        allow_inf_nan=False,
        description="Timeout in seconds for tool execution.",
    )
    sampling_enabled: bool = Field(
        default=False,
        description="Opt this MCP server into sampling/createMessage when the host provides a sampling completion.",
    )
    disabled: bool = Field(
        default=False,
        description="Disable all tools from this MCP server. Tools are still discovered but hidden.",
    )
    disabled_tools: list[str] = Field(
        default_factory=list,
        description=(
            "Tool names (without the server prefix) to disable from this server. "
            "E.g. ['search', 'read'] to hide '{alias}_search' and '{alias}_read'."
        ),
    )

    @field_validator("name", mode="after")
    @classmethod
    def normalize_name(cls, v: str) -> str:
        normalized = normalize_mcp_server_name(v)
        if not normalized:
            raise ValueError("MCP server name must contain letters or numbers")
        return normalized


_LEGACY_STATIC_AUTH_KEYS = (
    "headers",
    "api_key_env",
    "api_key_header",
    "api_key_format",
)
_ENV_VAR_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_HEADER_NAME_PATTERN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
# httpx encodes header values as ASCII and h11 refuses control characters.
_HEADER_VALUE_PATTERN = re.compile(r"[\x21-\x7e]+(?:[ \t]+[\x21-\x7e]+)*")


def _validate_header_names(names: Iterable[str]) -> None:
    normalized_names: set[str] = set()
    for name in names:
        if not _HEADER_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"Invalid HTTP header name {name!r}")
        normalized_name = name.lower()
        if normalized_name in normalized_names:
            raise ValueError(f"Duplicate HTTP header {name!r}")
        normalized_names.add(normalized_name)


class MCPStaticAuth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["static"] = "static"
    headers: dict[str, str] = Field(
        default_factory=dict,
        description="Additional HTTP headers (e.g., Authorization or X-API-Key).",
    )
    api_key_env: str = Field(
        default="",
        description=(
            "Environment variable name containing an API token to send for HTTP transport."
        ),
    )
    api_key_header: str = Field(
        default="Authorization",
        description=(
            "HTTP header name to carry the token when 'api_key_env' is set (e.g., 'Authorization' or 'X-API-Key')."
        ),
    )
    api_key_format: str = Field(
        default="Bearer {token}",
        description=(
            "Format string for the header value when 'api_key_env' is set. Use '{token}' placeholder."
        ),
    )

    @field_validator("headers")
    @classmethod
    def _validate_headers(cls, headers: dict[str, str]) -> dict[str, str]:
        _validate_header_names(headers)
        return headers

    @field_validator("api_key_env")
    @classmethod
    def _validate_api_key_env(cls, value: str) -> str:
        if value and not _ENV_VAR_PATTERN.fullmatch(value):
            raise ValueError("api_key_env must be a valid environment variable name")
        return value

    @field_validator("api_key_header")
    @classmethod
    def _validate_api_key_header(cls, value: str) -> str:
        if not _HEADER_NAME_PATTERN.fullmatch(value):
            raise ValueError("api_key_header must be a valid HTTP header name")
        return value

    @field_validator("api_key_format")
    @classmethod
    def _validate_api_key_format(cls, value: str) -> str:
        # Enumerate the real replacement fields rather than substring-matching
        # `{token}`: escaped braces (`{{token}}`) contain that substring but
        # yield no field, and a format spec (`{token:>5}`) is valid but omits it.
        try:
            fields = [
                name for _, name, _, _ in Formatter().parse(value) if name is not None
            ]
        except ValueError as exc:
            raise ValueError("api_key_format must be a valid format string") from exc
        if any(name != "token" for name in fields):
            raise ValueError("api_key_format may only reference the token placeholder")
        if "token" not in fields:
            raise ValueError("api_key_format must contain the `{token}` placeholder")
        return value

    @model_validator(mode="after")
    def _warn_inert_api_key_fields(self) -> MCPStaticAuth:
        if not self.api_key_env and (
            self.api_key_header != "Authorization"
            or self.api_key_format != "Bearer {token}"
        ):
            logger.warning(
                "MCP static auth sets api_key_header/api_key_format without "
                "api_key_env; these fields are ignored.",
                extra={
                    "api_key_header": self.api_key_header,
                    "api_key_format": self.api_key_format,
                },
            )
        return self

    def http_headers(self, *, url: str | None = None) -> dict[str, str]:
        from vibe.utils.api_keys import mcp_api_key

        hdrs = dict(self.headers)
        has_explicit_api_key_header = any(
            name.lower() == self.api_key_header.lower() for name in hdrs
        )
        if has_explicit_api_key_header or not self.api_key_env:
            return hdrs
        token = mcp_api_key(
            self.api_key_env,
            mistral_endpoint=(url or "").removesuffix("/")
            == f"{DEFAULT_MISTRAL_SERVER_URL}/mcp",
        )
        if not token:
            return hdrs
        try:
            value = self.api_key_format.format(token=token).strip(" \t")
        except (ValueError, LookupError, AttributeError, TypeError, OverflowError):
            logger.warning(
                "Ignored api_key_env %r: invalid api_key_format", self.api_key_env
            )
            return hdrs
        if not _HEADER_VALUE_PATTERN.fullmatch(value):
            logger.warning(
                "Ignored api_key_env %r: api_key_format with its value is "
                "not a valid HTTP header value (printable ASCII on one line)",
                self.api_key_env,
            )
            return hdrs
        hdrs[self.api_key_header] = value
        return hdrs


class MCPOAuth(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["oauth"]
    scopes: list[str] = Field(
        default_factory=list,
        description="OAuth scopes to request. Empty or omitted accepts the AS default.",
    )
    client_id: str | None = Field(
        default=None,
        min_length=1,
        description="Pre-registered OAuth public client_id (PKCE). Mutually exclusive with client_metadata_url.",
    )
    client_metadata_url: HttpUrl | None = Field(
        default=None,
        description="RFC 9728 client-metadata-document URL. Mutually exclusive with client_id.",
    )
    redirect_port: int = Field(
        default=47823,
        ge=1024,
        le=65535,
        description="Loopback port for the OAuth callback handler.",
    )

    @model_validator(mode="after")
    def _check_client_identity(self) -> MCPOAuth:
        if self.client_id and self.client_metadata_url:
            raise ValueError("client_id and client_metadata_url are mutually exclusive")
        return self


MCPAuth = Annotated[MCPStaticAuth | MCPOAuth, Field(discriminator="type")]


def _promote_legacy_auth(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    legacy_present = [k for k in _LEGACY_STATIC_AUTH_KEYS if k in data]
    if not legacy_present:
        return data
    if "auth" in data:
        raise ValueError(
            "cannot mix top-level "
            f"{', '.join(_LEGACY_STATIC_AUTH_KEYS)} with an explicit [auth] block; "
            'move legacy keys into [auth] (type = "static")'
        )
    data["auth"] = {"type": "static", **{k: data.pop(k) for k in legacy_present}}
    return data


class _MCPHttpFields(BaseModel):
    url: str = Field(description="Base URL of the MCP HTTP server")
    auth: MCPAuth = Field(default_factory=MCPStaticAuth)

    def http_headers(self) -> dict[str, str]:
        if isinstance(self.auth, MCPStaticAuth):
            return self.auth.http_headers(url=self.url)
        return {}


class MCPHttp(_MCPBase, _MCPHttpFields):
    transport: Literal["http"]

    _promote_legacy_auth = model_validator(mode="before")(_promote_legacy_auth)


class MCPStreamableHttp(_MCPBase, _MCPHttpFields):
    transport: Literal["streamable-http"]

    _promote_legacy_auth = model_validator(mode="before")(_promote_legacy_auth)


class MCPStdio(_MCPBase):
    transport: Literal["stdio"]
    command: str | list[str]
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Environment variables to set for the MCP server process.",
    )
    cwd: str | None = Field(
        default=None, description="Working directory for the MCP server process."
    )

    def argv(self) -> list[str]:
        base = (
            _split_command(self.command)
            if isinstance(self.command, str)
            else list(self.command or [])
        )
        return [*base, *self.args] if self.args else base


def _split_command(command: str) -> list[str]:
    try:
        argv = _lex_command(command)
    except ValueError:
        if path_argv := _split_at_existing_path(command):
            return path_argv
        raise
    if argv and Path(argv[0]).is_absolute() and not os.path.isfile(argv[0]):
        return _split_at_existing_path(command) or argv
    return argv


def _split_at_existing_path(command: str) -> list[str] | None:
    # Keep an unquoted absolute path with spaces whole when it names an existing file.
    command = command.strip()
    ends = [m.start() for m in re.finditer(r"\s+", command)] + [len(command)]
    for end in reversed(ends):
        path = command[:end]
        if Path(path).is_absolute() and os.path.isfile(path):
            return [path, *_lex_command(command[end:])]
    return None


def _lex_command(command: str) -> list[str]:
    if not is_windows():
        return shlex.split(command)
    # Backslash is the Windows path separator, not an escape: keep it literal and
    # let quotes alone group a path that contains spaces.
    lexer = shlex.shlex(command, posix=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    lexer.escape = ""
    return list(lexer)


MCPServer = Annotated[
    MCPHttp | MCPStreamableHttp | MCPStdio, Field(discriminator="transport")
]


class VibeBotLocalToolsEntry(BaseModel):
    server: str = Field(
        min_length=1, description="The name of an MCP server in your own config."
    )
    tools: list[str] = Field(
        default_factory=lambda: ["*"],
        description="Tool names or globs the bot may call. Default: every tool.",
    )
    approval: Literal["allow", "ask"] = Field(
        default="ask",
        description=(
            "allow runs a call without asking when the approval ceiling allows "
            "it (under smart-approve: only tools read-only as the server declares "
            "it); ask always waits for you."
        ),
    )

    @field_validator("server", mode="after")
    @classmethod
    def normalize_server(cls, v: str) -> str:
        normalized = normalize_mcp_server_name(v)
        if not normalized:
            raise ValueError("MCP server name must contain letters or numbers")
        return normalized


class ConnectorConfig(BaseModel):
    name: str = Field(description="Normalized connector alias to match against.")
    disabled: bool = Field(
        default=False,
        description="Disable all tools from this connector. Tools are still discovered but hidden.",
    )
    disabled_tools: list[str] = Field(
        default_factory=list,
        description=(
            "Tool names (without the connector prefix) to disable. "
            "E.g. ['search'] to hide 'connector_{name}_search'."
        ),
    )


def _default_alias_to_name(data: Any) -> Any:
    if isinstance(data, dict):
        if "alias" not in data or data["alias"] is None:
            data["alias"] = data.get("name")
    return data


def refuse_zero_auto_compact_threshold(value: Any) -> Any:
    """Refuse ``auto_compact_threshold = 0`` with an error that says why.

    Older versions read 0 as "compaction off". Compaction is now always on, so
    0 is a config error rather than a silent switch to the default threshold.
    Other values go on to the field's own checks.
    """
    if value == 0 and not isinstance(value, bool):
        raise ValueError(
            'auto_compact_threshold: 0 is not allowed. There is no "off" value: '
            "set a positive threshold, or remove the setting to use the model's "
            "default."
        )
    return value


class ModelRequirement(BaseModel):
    """What the user needs before a turn can run on a model, in the model
    catalog's ``requires`` shape. Any other kind fails validation, so a model
    locked in a way this client cannot upsell is never listed.
    """

    kind: Literal["higher_plan"]


class ModelConfig(BaseModel):
    name: str
    provider: str
    alias: str
    display_name: str | None = None
    temperature: float = 1.0
    # Request settings read by the Unified Harness runtime only; the legacy
    # agent loop does not send them.
    # Nucleus sampling; None leaves it to the provider's default.
    top_p: float | None = Field(default=None, gt=0, le=1)
    # The model's max output, sent as Anthropic's required max_tokens; other
    # providers get no cap. None takes the known max output, else 32,768.
    # A session's own ``max_tokens`` limit, ``agent_max_output_tokens`` and
    # ``compaction_max_output_tokens`` take precedence and reach every provider.
    max_output_tokens: int | None = Field(default=None, ge=1)
    input_price: float = Field(
        default=0.0, ge=0, allow_inf_nan=False
    )  # Price per million input tokens
    output_price: float = Field(
        default=0.0, ge=0, allow_inf_nan=False
    )  # Price per million output tokens
    cached_input_price: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        description=(
            "Price per million cached input tokens; unset bills them at input_price"
        ),
    )
    thinking: ThinkingLevel = "off"
    # The levels this model offers, in display order. Defaults to the CLI's
    # five, which say nothing about the model; a narrowed set is the model's
    # levels. A `thinking` outside it is still sent, and offered beside them.
    thinking_levels: list[ThinkingLevel] = Field(
        default_factory=lambda: list(DEFAULT_THINKING_LEVELS)
    )
    # None when unset: Vibe offers the model no images, while its completion
    # facts take their input modalities from the catalogue or the known-model
    # table. True states text and image input, false text only.
    supports_images: bool | None = None
    # None when the window is unknown: the session then uses the window it
    # knows for the model, or a default one with a warning.
    max_context_length: int | None = Field(default=None, ge=1)
    # The most images one request may hold. None leaves it to the model card, the
    # known-model table or the provider's default; a value wins over all of them.
    # At most the largest count the Harness's Core reads (a u32).
    max_images: int | None = Field(default=None, ge=1, le=2**32 - 1)
    # Token count before automatic compaction. None takes the global setting,
    # or else the default for the model's window.
    auto_compact_threshold: int | None = Field(default=None, gt=0)
    # Set when the user's plan cannot run the model: it is listed so the picker
    # can upsell it, but no turn starts on it and it is never the default. Only
    # the model catalog and GrowthBook set it (``VibeConfigSchema.prepare_layers``).
    requires: ModelRequirement | None = None
    _default_alias_to_name = model_validator(mode="before")(_default_alias_to_name)
    _refuse_zero_threshold = field_validator("auto_compact_threshold", mode="before")(
        refuse_zero_auto_compact_threshold
    )

    @field_validator("thinking_levels", mode="after")
    @classmethod
    def _empty_set_offers_off(cls, value: list[ThinkingLevel]) -> list[ThinkingLevel]:
        # An empty set means "no thinking control", not "nothing offered":
        # distinct from unset, which keeps the five. The catalog mapping relies
        # on the distinction (unspecified vs explicitly none). Duplicates are
        # dropped in first-seen order: the picker renders one row per level.
        return list(dict.fromkeys(map(standard_thinking_level, value))) or ["off"]

    @field_validator("thinking", mode="after")
    @classmethod
    def _thinking_in_standard_case(cls, value: ThinkingLevel) -> ThinkingLevel:
        return standard_thinking_level(value)

    @property
    def default_thinking(self) -> ThinkingLevel:
        """The level a catalog model starts on: its set's default.

        ``high`` when the set offers it, else the set's last entry: rank comes
        from list order, the same order the pickers render, so a level the CLI
        does not know yet still ranks.
        """
        if "high" in self.thinking_levels:
            return "high"
        return self.thinking_levels[-1]

    @property
    def levels_default(self) -> ThinkingLevel | None:
        """The level a narrowed set starts on, wherever the model is defined.

        None for the default five: they say nothing about the model, so there
        is no default to start on.
        """
        return self.default_thinking if self.thinking_levels_curated else None

    @property
    def route_thinking(self) -> ThinkingLevel | None:
        """The level a session asks for: the configured one, else the narrowed
        set's default. None leaves it to the model's lowest setting.
        """
        return self.thinking if self.thinking_is_set else self.levels_default

    @property
    def thinking_is_set(self) -> bool:
        """Whether the config chose a thinking level.

        An unset level is not a request for off: the session starts on a
        narrowed set's default (``route_thinking``), else on the model's lowest
        setting, which is off only where the model can stop.
        """
        return "thinking" in self.model_fields_set

    @property
    def thinking_levels_curated(self) -> bool:
        """Whether the offered set was narrowed from the CLI's default five.

        The uncurated default makes no claim about the model, so consumers
        (e.g. the Mistral backend's reasoning-effort mapping) treat it
        differently from a set someone deliberately wrote.
        """
        return set(self.thinking_levels) != set(DEFAULT_THINKING_LEVELS)


def standard_thinking_level(level: ThinkingLevel) -> ThinkingLevel:
    """A standard word in any case is the standard level, as the harness reads it;
    a model's own level keeps its case.
    """
    written = level.strip()
    standard = written.lower()
    return standard if standard in THINKING_LEVELS else written


def normalize_model_configs(value: Any) -> Any:
    """Read [[models]] lists or alias maps into the deep-mergeable internal map."""
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for alias, payload in value.items():
            normalized[alias] = _model_payload_with_alias(alias, payload)
        return normalized

    if isinstance(value, list):
        normalized: dict[str, Any] = {}
        for payload in value:
            alias = _model_alias_from_payload(payload)
            normalized[alias] = _model_payload_with_alias(alias, payload)
        return normalized

    return value


def serialize_model_configs(value: Any) -> Any:
    """Write the internal model map back as legacy [[models]] TOML entries.

    None-valued fields are dropped: TOML has no null and the writer rejects it.
    """
    normalized = normalize_model_configs(value)
    if not isinstance(normalized, Mapping):
        return normalized
    return [_serialize_model_entry(model) for model in normalized.values()]


def _serialize_model_entry(model: Any) -> Any:
    if isinstance(model, ModelConfig):
        return model.model_dump(exclude_none=True)
    if isinstance(model, Mapping):
        return {key: value for key, value in model.items() if value is not None}
    return model


def _model_alias_from_payload(payload: Any) -> str:
    if isinstance(payload, ModelConfig):
        return payload.alias

    if not isinstance(payload, Mapping):
        raise ValueError("Model entries must be tables with an alias or name.")

    alias = payload.get("alias", payload.get("name"))
    if not isinstance(alias, str) or not alias:
        raise ValueError("Model entries must define a non-empty alias or name.")
    return alias


def _model_payload_with_alias(alias: Any, payload: Any) -> Any:
    if not isinstance(alias, str) or not alias:
        raise ValueError("Model aliases must be non-empty strings.")

    if isinstance(payload, ModelConfig):
        if payload.alias != alias:
            raise ValueError(
                f"Model key '{alias}' does not match model alias '{payload.alias}'."
            )
        return payload

    if not isinstance(payload, Mapping):
        return payload

    model_payload = dict(payload)
    existing_alias = model_payload.get("alias")
    if existing_alias is None:
        model_payload["alias"] = alias
        return model_payload

    if existing_alias != alias:
        raise ValueError(
            f"Model key '{alias}' does not match model alias '{existing_alias}'."
        )
    return model_payload


def merge_model_payloads(
    mapping: Mapping[str, Any], updating_mapping: Mapping[str, Any]
) -> dict[str, Any]:
    """Recursively merge model payload mappings without mutating either input."""
    merged = dict(mapping)
    for key, value in updating_mapping.items():
        existing = merged.get(key)
        if isinstance(value, Mapping) and isinstance(existing, Mapping):
            merged[key] = merge_model_payloads(existing, value)
            continue
        merged[key] = value
    return merged


class TranscribeModelConfig(BaseModel):
    name: str
    provider: str
    alias: str
    sample_rate: int = 16000
    encoding: TranscriptionEncoding = "pcm_s16le"
    language: str = "en"
    target_streaming_delay_ms: int = 500

    _default_alias_to_name = model_validator(mode="before")(_default_alias_to_name)


class TTSClient(StrEnum):
    MISTRAL = auto()


class TTSProviderConfig(BaseModel):
    name: str
    api_base: str = "https://api.mistral.ai"
    api_key_env_var: str = ""
    client: TTSClient = TTSClient.MISTRAL


class TTSModelConfig(BaseModel):
    name: str
    provider: str
    alias: str
    voice: str = "gb_jane_neutral"
    response_format: SpeechOutputFormat = "wav"

    _default_alias_to_name = model_validator(mode="before")(_default_alias_to_name)


class OtelRedactionMode(StrEnum):
    DEFAULT = auto()
    NONE = auto()
    STRICT = auto()
