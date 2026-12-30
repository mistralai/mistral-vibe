from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
import hashlib
import json
import logging
from pathlib import Path, PurePosixPath
import re
import tomllib
from types import MappingProxyType
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
    model_validator,
)

from vibe.agents import AgentSafety, AgentType
from vibe.core.agents.models import (
    AGENT_THINKING_KEY,
    AgentProfile,
    agent_thinking_invalid,
    agent_thinking_requires_model,
    agent_thinking_unavailable,
    thinking_unavailable_message,
)
from vibe.core.agents.registry import apply_profile_overrides
from vibe.core.config import (
    MCPServer,
    MCPStaticAuth,
    MCPStdio,
    MCPStreamableHttp,
    VibeConfigSchema,
)
from vibe.core.config.builder import InvalidConfigError
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.config.mcp_servers import MCPServerAddError, normalize_mcp_server_url
from vibe.core.hooks.config import load_hooks_file
from vibe.core.hooks.models import HookSource, HookVisibility, RuntimeHookDefinition
from vibe.core.paths import VIBE_HOME
from vibe.core.plugins._canonical import canonical_json_digest
from vibe.core.plugins._claude import ClaudePluginAdapter
from vibe.core.plugins._codex import CodexPluginAdapter
from vibe.core.plugins._compatibility import (
    AdaptedHook,
    AdaptedMCPServer,
    AdaptedPluginPackage,
    AdaptedSkill,
    AdaptedUnsupportedComponent,
    DetectedPluginFormat,
    PluginAdapterDiagnostic,
    PluginFormatAdapter,
    PluginFormatDetection,
    PluginToolOverride,
    author_display_name,
    detect_plugin_source_format,
    plugin_runtime_state_names,
    typescript_identifier,
)
from vibe.core.plugins._content import digest_plugin_tree
from vibe.core.plugins._diagnostics import PluginDiagnosticCode
from vibe.core.plugins._enablement import is_plugin_enabled
from vibe.core.plugins._foreign import OpenCodePluginAdapter
from vibe.core.plugins._kimi import KimiPluginAdapter
from vibe.core.plugins.remote import remote_plugin_dirs, remote_plugin_names
from vibe.core.skills.models import (
    DISABLE_MODEL_INVOCATION_FIELD,
    SkillInfo,
    SkillMetadata,
    SkillScope,
    SkillSource,
)
from vibe.core.skills.parser import (
    SkillParseError,
    load_openai_skill_metadata,
    openai_skill_metadata_path,
    parse_skill_markdown,
)
from vibe.core.utils.matching import non_blank_patterns
from vibe.utils.io import read_safe
from vibe.utils.platform import is_windows

if TYPE_CHECKING:
    from vibe.core.config.orchestrator import ConfigOrchestrator
    from vibe.core.platform_auth import PlatformCredentialFactory

logger = logging.getLogger(__name__)

# Tool namespaces a plugin cannot claim: Harness built-ins, the live `agents`
# namespace, the retired `agent`, `subagent` and `collaboration` namespaces (which
# hold replay-only functions), and `vibe`.
_RESERVED_NAMESPACES = frozenset({
    "agent",
    "agents",
    "collaboration",
    "file_system",
    "process",
    "self",
    "skill",
    "subagent",
    "vibe",
})
_VIBE_EXTENSION = "ai.mistral.vibe"
_TYPESCRIPT_IDENTIFIER_PATTERN = r"^[A-Za-z_$][A-Za-z0-9_$]*$"
_PLUGIN_PLACEHOLDER_PATTERN = re.compile(r"\$\{PLUGIN_(?:ROOT|DATA)\}")
_HTTP_HEADER_NAME_PATTERN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_HTTP_HEADER_MIN_VISIBLE = 0x20
_HTTP_HEADER_DELETE = 0x7F
_HTTP_HEADER_MAX_BYTE = 0xFF
_RUNTIME_SKILL_PATH_METADATA = "unified-harness.runtime-skill-path"
_SKILL_TRANSLATION_METADATA = "unified-harness.translation"
_VIBE_EXTENSION_DIRECTORY = "ai.mistral.vibe"
_MAX_PLUGIN_HOOKS_BYTES = 64 * 1024
_MAX_PLUGIN_HOOKS = 128
_MAX_PLUGIN_KNOWLEDGE_FOLDERS = 100
_MAX_PLUGIN_KNOWLEDGE_ENTRYPOINT_BYTES = 256 * 1024
_MAX_PLUGIN_AGENTS = 128
_MAX_PLUGIN_AGENT_BYTES = 64 * 1024
_MAX_PLUGIN_VOLUMES = 8
_MAX_PLUGIN_VOLUME_NAME_LENGTH = 63
_MAX_PLUGIN_COMPONENT_PATH_LENGTH = 1024
_MAX_NODE_LIBRARY_ALIAS_LENGTH = 214
_MAX_PYTHON_LIBRARY_ALIAS_LENGTH = 128
_MAX_CONNECTOR_TOOL_NAME_LENGTH = 256
# A managed connector's MCP server URL, as connectors.schema.json allows it:
# http(s), without credentials, a query or a fragment.
_CONNECTOR_SERVER_PATTERN = r"^https?://[^/?#@\s]+(/[^?#\s]*)?$"
_PLUGIN_COMPONENT_NAME_PATTERN = r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?$"
# What Core accepts before the `:` of a qualified skill name.
_SKILL_QUALIFIER_PATTERN = re.compile(r"[A-Za-z0-9._$-]+")
_LOCALE_PATTERN = r"^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$"
_NODE_LIBRARY_ALIAS_PATTERN = re.compile(
    r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$"
)
_PYTHON_LIBRARY_ALIAS_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class _ManifestAuthor(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str | None = None
    email: str | None = None
    url: str | None = None


class _PluginManifest(BaseModel):
    """The fields Agent Plugins 1.0 defines.

    The loader reports any other top-level field and ignores it, as Agent Plugins
    requires: see `_validate_defined_fields`.
    """

    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    schema_id: Literal["https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"] = (
        Field(alias="$schema")
    )
    name: str = Field(
        min_length=1, max_length=64, pattern=r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$"
    )
    version: str | None = None
    description: str | None = None
    author: _ManifestAuthor | None = None
    homepage: str | None = None
    repository: str | None = None
    license: str | None = None
    keywords: list[str] | None = None
    extensions: dict[str, object] | None = None

    @field_validator("name")
    @classmethod
    def reject_repeated_separators(cls, value: str) -> str:
        if "--" in value or ".." in value:
            raise ValueError("plugin names cannot contain '--' or '..'")
        return value


class _ToolOverride(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str | None = Field(default=None, pattern=_TYPESCRIPT_IDENTIFIER_PATTERN)
    exposure: Literal["programmatic", "direct", "direct_and_programmatic"] | None = None


class _StarterPrompt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    prompt: (
        dict[
            Annotated[str, Field(pattern=_LOCALE_PATTERN)],
            Annotated[str, Field(min_length=1, max_length=500)],
        ]
        | None
    ) = None
    submit: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _rejects_null(cls, data: object) -> object:
        # `None` above means absent: the schema refuses an explicit null.
        if isinstance(data, dict) and any(
            key in data and data[key] is None for key in ("prompt", "submit")
        ):
            raise ValueError("starterPrompt prompt and submit cannot be null")
        return data

    @model_validator(mode="after")
    def _has_a_prompt_or_is_submitted(self) -> _StarterPrompt:
        if self.prompt is not None and "en" not in self.prompt:
            raise ValueError("starterPrompt.prompt must include en")
        if self.prompt is None and self.submit is not True:
            raise ValueError("starterPrompt needs a prompt, or submit true")
        return self


_GLOB_CHARACTER = r"[^/\\\[\]{}*\x00-\x1f]"
_GLOB_FIRST_CHARACTER = r"[^/\\\[\]{}*.\x00-\x1f]"
_GLOB_SEGMENT = (
    rf"(?:\*\*|\*(?:{_GLOB_CHARACTER}+\*?)*"
    rf"|{_GLOB_FIRST_CHARACTER}{_GLOB_CHARACTER}*(?:\*{_GLOB_CHARACTER}+)*\*?)"
)
# The extension schema's `$defs.glob.pattern`.
_OPENER_GLOB_PATTERN = rf"^{_GLOB_SEGMENT}(?:/{_GLOB_SEGMENT})*$"
# The extension schema's `$defs.glob.not`: a bounded cost for every host.
_MAX_GLOB_DOUBLE_STARS = 4


class _OpenerEntrypoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    server: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.-]+$")
    arguments: (
        dict[
            str,
            Annotated[str, Field(max_length=1024, pattern=r"^(?:[^{}]|\{path\})*$")],
        ]
        | None
    ) = Field(default=None, max_length=16)


class _Opener(BaseModel):
    """A file type the plugin opens. The Vibe CLI opens no file: it only
    validates openers, so that it keeps the extensions other readers keep.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    match: list[
        Annotated[
            str, Field(min_length=1, max_length=256, pattern=_OPENER_GLOB_PATTERN)
        ]
    ] = Field(min_length=1, max_length=16)
    title: str | None = Field(default=None, min_length=1, max_length=60)
    view: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=_PLUGIN_COMPONENT_NAME_PATTERN,
    )
    entrypoint: _OpenerEntrypoint | None = None

    @model_validator(mode="before")
    @classmethod
    def _rejects_null(cls, data: object) -> object:
        # `None` above means absent: the schema refuses an explicit null.
        if isinstance(data, dict) and any(
            key in data and data[key] is None for key in ("title", "view", "entrypoint")
        ):
            raise ValueError("an opener's title, view and entrypoint cannot be null")
        return data

    @model_validator(mode="after")
    def _opens_with_one_thing(self) -> _Opener:
        if len(set(self.match)) != len(self.match):
            raise ValueError("an opener's globs must be unique")
        if any(glob.count("**") > _MAX_GLOB_DOUBLE_STARS for glob in self.match):
            raise ValueError(f"a glob holds at most {_MAX_GLOB_DOUBLE_STARS} '**'")
        if (self.view is None) == (self.entrypoint is None):
            raise ValueError("an opener has either a view or an entrypoint")
        return self


class _PluginVolume(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(
        max_length=_MAX_PLUGIN_VOLUME_NAME_LENGTH,
        pattern=_PLUGIN_COMPONENT_NAME_PATTERN,
    )
    mode: Literal["ro", "rw"] = "ro"


class _VibePluginExtension(BaseModel):
    """The keys the ai.mistral.vibe extension schema defines.

    Like an unknown manifest field, any other key is reported and ignored, and
    the extension is kept: see `_validate_defined_fields`.
    """

    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    schema_version: Literal[1] = Field(alias="schemaVersion")
    display_name: str | None = Field(
        default=None, alias="displayName", min_length=1, max_length=100
    )
    # Shown by hosts with a composer: Vibe Work, and Vibe Desktop through the
    # plugins list (``LocalPluginSummary.starter_prompt``).
    starter_prompt: _StarterPrompt | None = Field(default=None, alias="starterPrompt")
    tool_namespace: str | None = Field(
        default=None, alias="toolNamespace", pattern=_TYPESCRIPT_IDENTIFIER_PATTERN
    )
    tool_overrides: dict[str, _ToolOverride] = Field(
        default_factory=dict, alias="toolOverrides"
    )
    # Mounted only by hosts that share volumes: accepted here so that the
    # extension stays valid.
    volumes: list[_PluginVolume] = Field(
        default_factory=list, max_length=_MAX_PLUGIN_VOLUMES
    )
    default_enabled: bool = Field(default=True, alias="defaultEnabled")
    # Read by hosts that show Vibe Annotations; the CLI shows none and only
    # validates it, so that it keeps the extensions other readers keep.
    annotations: bool = False
    # Read by hosts that open files; the CLI only validates it, so that it
    # keeps the extensions other readers keep.
    opens: list[_Opener] = Field(default_factory=list, max_length=16)

    @field_validator("starter_prompt", mode="before")
    @classmethod
    def _starter_prompt_is_not_null(cls, value: object) -> object:
        # `None` above means absent: the schema refuses an explicit null.
        if value is None:
            raise ValueError("starterPrompt cannot be null")
        return value

    @field_validator("volumes")
    @classmethod
    def _volume_names_are_unique(
        cls, value: list[_PluginVolume]
    ) -> list[_PluginVolume]:
        names = [volume.name for volume in value]
        if len(names) != len(set(names)):
            raise ValueError("volume names must be unique")
        return value


class _KnowledgeMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str = Field(
        min_length=1, max_length=64, pattern=_PLUGIN_COMPONENT_NAME_PATTERN
    )
    description: str = Field(min_length=5, max_length=300)
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    icon: str | None = Field(default=None, min_length=1, max_length=16)


class _PluginAgentToolConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    permission: Literal["always", "ask", "never"] | None = None
    allowlist: list[str] = Field(default_factory=list)
    denylist: list[str] = Field(default_factory=list)

    @field_validator("allowlist", "denylist")
    @classmethod
    def reject_duplicate_patterns(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("tool allowlists and denylists cannot contain duplicates")
        return value


class _PluginAgentDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    schema_version: Literal[1]
    agent_type: Literal["subagent"]
    display_name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=300)
    safety: Literal["safe", "neutral", "destructive", "yolo"] = "neutral"
    active_model: str | None = Field(default=None, min_length=1)
    thinking: Any = None
    instructions: str | None = Field(default=None, max_length=65_536)
    enabled_tools: list[str] = Field(default_factory=list, max_length=128)
    disabled_tools: list[str] = Field(default_factory=list, max_length=128)
    tools: dict[str, _PluginAgentToolConfig] = Field(
        default_factory=dict, max_length=128
    )

    @field_validator("enabled_tools", "disabled_tools")
    @classmethod
    def reject_duplicate_tool_names(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("tool lists cannot contain duplicate names")
        if non_blank_patterns(value) != value:
            raise ValueError("tool names cannot be blank")
        return value


class _PluginLibrariesDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    schema_version: Literal[1] = Field(alias="schemaVersion")
    node: dict[str, str] = Field(default_factory=dict, max_length=128)
    python: dict[str, str] = Field(default_factory=dict, max_length=128)

    @field_validator("node")
    @classmethod
    def validate_node_libraries(cls, value: dict[str, str]) -> dict[str, str]:
        for alias, source in value.items():
            if (
                len(alias) > _MAX_NODE_LIBRARY_ALIAS_LENGTH
                or _NODE_LIBRARY_ALIAS_PATTERN.fullmatch(alias) is None
            ):
                raise ValueError(f"invalid Node package alias: {alias!r}")
            _validate_plugin_relative_path(source, "Node library")
        return value

    @field_validator("python")
    @classmethod
    def validate_python_libraries(cls, value: dict[str, str]) -> dict[str, str]:
        for alias, source in value.items():
            if (
                len(alias) > _MAX_PYTHON_LIBRARY_ALIAS_LENGTH
                or _PYTHON_LIBRARY_ALIAS_PATTERN.fullmatch(alias) is None
            ):
                raise ValueError(f"invalid Python package alias: {alias!r}")
            _validate_plugin_relative_path(source, "Python library")
        return value


class _PluginConnectorRequirement(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    id: str = Field(min_length=1, max_length=256)
    server: str | None = Field(
        default=None, max_length=2048, pattern=_CONNECTOR_SERVER_PATTERN
    )
    tools: list[str] = Field(min_length=1, max_length=256)

    @field_validator("server", mode="before")
    @classmethod
    def validate_server(cls, value: object) -> object:
        # Absent is fine; `null` is not, as in connectors.schema.json.
        if value is None:
            raise ValueError("connector server must be a string when given")
        return value

    @field_validator("tools")
    @classmethod
    def validate_tools(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("connector tool allowlists cannot contain duplicates")
        if any(
            not tool or len(tool) > _MAX_CONNECTOR_TOOL_NAME_LENGTH for tool in value
        ):
            raise ValueError("connector tool names must contain 1 to 256 characters")
        return value


class _PluginConnectorsDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    schema_version: Literal[1] = Field(alias="schemaVersion")
    connectors: list[_PluginConnectorRequirement] = Field(max_length=128)

    @field_validator("connectors")
    @classmethod
    def validate_connector_ids(
        cls, value: list[_PluginConnectorRequirement]
    ) -> list[_PluginConnectorRequirement]:
        ids = [connector.id for connector in value]
        if len(ids) != len(set(ids)):
            raise ValueError("connector requirements cannot contain duplicate ids")
        return value


class _MCPConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, populate_by_name=True)

    schema_id: Literal["https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"] = (
        Field(alias="$schema")
    )
    mcp_servers: dict[str, object] = Field(alias="mcpServers")


class _MCPStdioServer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["stdio"]
    command: str = Field(min_length=1)
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    cwd: str | None = None

    @field_validator("env")
    @classmethod
    def reject_reserved_environment(cls, value: dict[str, str]) -> dict[str, str]:
        reserved = {"PLUGIN_ROOT", "PLUGIN_DATA"}
        collision = sorted(
            name
            for name in value
            if name in reserved or (is_windows() and name.upper() in reserved)
        )
        if collision:
            raise ValueError(
                "env cannot define reserved variables: " + ", ".join(collision)
            )
        return value


class _MCPStreamableHTTPServer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["streamable-http"]
    url: str = Field(min_length=1)
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_http_headers(value)


class _MCPSSEServer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["sse"]
    url: str = Field(min_length=1)
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("headers")
    @classmethod
    def validate_headers(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_http_headers(value)


_MCP_SERVER_ADAPTER = TypeAdapter(
    Annotated[
        _MCPStdioServer | _MCPStreamableHTTPServer | _MCPSSEServer,
        Field(discriminator="type"),
    ]
)


class PluginConfigIssue(BaseModel):
    file: Path
    message: str
    severity: Literal["info", "warning", "error"] = "error"
    code: str | None = None
    fatal: bool = False
    source_format: DetectedPluginFormat | None = None
    component: str | None = None


def user_facing_issues(issues: Iterable[PluginConfigIssue]) -> list[PluginConfigIssue]:
    """The issues a user is warned about: ``info`` notes a plugin that loaded."""
    return [issue for issue in issues if issue.severity != "info"]


@dataclass(frozen=True, slots=True)
class PluginStarterPrompt:
    """How a host starts a chat with the plugin (the extension's ``starterPrompt``).

    ``prompt`` is by locale and always has ``en``; None when the plugin is
    sent with no text of its own (``submit`` is then true). ``submit`` says
    whether the host sends it at once.
    """

    prompt: Mapping[str, str] | None
    submit: bool


def _starter_prompt(
    extension: _VibePluginExtension | None,
) -> PluginStarterPrompt | None:
    if extension is None or extension.starter_prompt is None:
        return None
    declared = extension.starter_prompt
    return PluginStarterPrompt(
        prompt=MappingProxyType(dict(declared.prompt))
        if declared.prompt is not None
        else None,
        submit=declared.submit is True,
    )


@dataclass(frozen=True, slots=True)
class PluginDescriptor:
    name: str
    version: str | None
    description: str
    root: Path
    manifest_path: Path
    # ``${PLUGIN_DATA}``: the plugin's own, one folder per installed plugin.
    data_root: Path
    # Where the host stages what it builds from the plugin (knowledge copies,
    # generated skills, libraries). ``data_root`` unless the resolver was given
    # a staging root: a session stages its own, so that sessions pinned to other
    # content never read each other's copies (DSK-2399).
    staging_root: Path
    namespace: str
    scope: SkillScope
    source_format: DetectedPluginFormat
    tool_overrides: Mapping[str, PluginToolOverride]
    private_metadata: Mapping[str, object]
    manifest_digest: str
    content_digest: str
    author: str | None = None
    # Presentation only (ai.mistral.vibe extension); `name` stays the identity.
    display_name: str | None = None
    # Off until listed in ``enabled_plugins`` (ai.mistral.vibe extension).
    default_enabled: bool = True
    # Declared by the ai.mistral.vibe extension, which only some hosts honour
    # (DSK-2284): read once here so callers need not parse the manifest again.
    starter_prompt: PluginStarterPrompt | None = None
    has_volumes: bool = False

    @property
    def component_prefix(self) -> str:
        """What qualifies the plugin's skills, knowledge and agents.

        The plugin's name as its manifest writes it, which is how the model sees
        the plugin named and mounted. Only tools, which code calls by name, use
        the tool namespace. A name that cannot qualify a skill, such as a Codex
        name with spaces, falls back to the namespace.
        """
        if _SKILL_QUALIFIER_PATTERN.fullmatch(self.name):
            return self.name
        return self.namespace


@dataclass(frozen=True, slots=True)
class PluginMCPServerDefinition:
    plugin_name: str
    plugin_namespace: str
    source_id: str
    private_alias: str
    server: MCPServer
    config_file: Path
    # Where the plugin comes from. A project plugin ships in the repository and
    # is never installed, so nothing the user did vouches for its servers.
    scope: SkillScope = SkillScope.GLOBAL


@dataclass(frozen=True, slots=True)
class PluginKnowledgeDefinition:
    plugin_name: str
    name: str
    source_name: str
    description: str
    display_name: str | None
    icon: str | None
    source_root: Path
    source_entrypoint: Path
    runtime_root: Path
    runtime_entrypoint: Path


@dataclass(frozen=True, slots=True)
class PluginAgentDefinition:
    plugin_name: str
    name: str
    source_name: str
    source_file: Path
    profile: AgentProfile


@dataclass(frozen=True, slots=True)
class PluginLibraryDefinition:
    plugin_name: str
    language: Literal["node", "python"]
    alias: str
    source_path: Path
    runtime_path: Path
    config_file: Path


@dataclass(frozen=True, slots=True)
class PluginConnectorDefinition:
    plugin_name: str
    source_id: str
    tools: tuple[str, ...]
    config_file: Path
    # The connector's MCP server URL, when connectors.json gives it. Connectors
    # still resolve by `source_id` alone here.
    server: str | None = None


@dataclass(frozen=True, slots=True)
class ResolvedPluginSet:
    plugins: tuple[PluginDescriptor, ...]
    skills: Mapping[str, SkillInfo]
    mcp_servers: tuple[PluginMCPServerDefinition, ...]
    runtime_hooks: tuple[RuntimeHookDefinition, ...]
    knowledge: tuple[PluginKnowledgeDefinition, ...]
    agents: tuple[PluginAgentDefinition, ...]
    libraries: tuple[PluginLibraryDefinition, ...]
    connectors: tuple[PluginConnectorDefinition, ...]
    issues: tuple[PluginConfigIssue, ...]
    unsupported_components: tuple[PluginUnsupportedComponent, ...] = ()
    # Every plugin found, loaded or not, each with only its own components.
    installed: tuple[InstalledPlugin, ...] = ()
    # Where the host keeps the files it stages for the set as a whole (the
    # Node loader's ``.runtime``); None: next to the first plugin's staging.
    staging_root_base: Path | None = None

    @classmethod
    def empty(cls) -> ResolvedPluginSet:
        return cls(
            plugins=(),
            skills=MappingProxyType({}),
            mcp_servers=(),
            runtime_hooks=(),
            knowledge=(),
            agents=(),
            libraries=(),
            connectors=(),
            issues=(),
        )


@dataclass(frozen=True, slots=True)
class PluginUnsupportedComponent:
    plugin_name: str
    source_format: DetectedPluginFormat
    kind: str
    path: Path
    reason: str


type InstalledPluginStatus = Literal["loaded", "disabled", "collides"]


@dataclass(frozen=True, slots=True)
class InstalledPlugin:
    """A plugin as found on disk, with the components it alone declares.

    ``disabled``: the config turns it off. ``collides``: it is on, but shares
    its namespace with another plugin that is on, so neither loads.
    """

    descriptor: PluginDescriptor
    skills: Mapping[str, SkillInfo]
    mcp_servers: tuple[PluginMCPServerDefinition, ...]
    runtime_hooks: tuple[RuntimeHookDefinition, ...]
    knowledge: tuple[PluginKnowledgeDefinition, ...]
    agents: tuple[PluginAgentDefinition, ...]
    libraries: tuple[PluginLibraryDefinition, ...]
    connectors: tuple[PluginConnectorDefinition, ...]
    manifest_path: Path
    status: InstalledPluginStatus = "loaded"


class PluginAssetCache(Protocol):
    def digest_tree(
        self, root: Path, *, ignored_names: frozenset[str] = frozenset()
    ) -> str: ...

    def intern_prompt(self, text: str) -> str: ...

    def get_native_plugin_base[T](
        self,
        root: Path,
        scope: SkillScope,
        ignored_names: frozenset[str],
        loader: Callable[[], T],
        *,
        should_cache: Callable[[T], bool] | None = None,
    ) -> T: ...


@dataclass(frozen=True, slots=True)
class _NativePluginBase:
    manifest: _PluginManifest | None
    extension: _VibePluginExtension | None
    manifest_path: Path
    manifest_digest: str
    content_digest: str
    namespace: str
    skills: Mapping[str, SkillInfo]
    issues: tuple[PluginConfigIssue, ...]
    had_io_error: bool = False


def _component_prefix(name: str, namespace: str) -> str:
    if _SKILL_QUALIFIER_PATTERN.fullmatch(name):
        return name
    return namespace


class PluginResolver:
    def __init__(  # noqa: PLR0913 - keyword-only, one per root or switch
        self,
        *,
        project_roots: Sequence[Path] = (),
        user_roots: Sequence[Path] = (),
        plugin_dirs: Sequence[Path] = (),
        builtin_roots: Sequence[Path] = (),
        remote_dirs: Sequence[Path] = (),
        remote_names: Iterable[str] = (),
        plugin_scopes: Mapping[Path, SkillScope] | None = None,
        data_root_base: Path | None = None,
        staging_root_base: Path | None = None,
        remote_data_root: Path | None = None,
        install_keys: Mapping[Path, str] | None = None,
        config_orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
        apply_switches: bool = True,
        asset_cache: PluginAssetCache | None = None,
    ) -> None:
        """``apply_switches=False`` keeps every plugin on: a pinned set was already
        filtered when it was pinned, and the lock is what the session runs.

        ``staging_root_base`` moves what the host stages out of the plugins'
        data roots, laid out the same way under it. Without it the host stages
        into ``${PLUGIN_DATA}`` itself.

        ``remote_data_root`` is where library plugins keep their data, one
        folder per plugin under it (``remote.library_plugin_data_root``, one
        per account). Without it, ``<data_root_base>/.library/unknown``.

        ``install_keys`` turns on one data folder per install path for local
        plugins, ``<data_root_base>/<install key>/<name>``. It maps a directory
        given here (a session's checkout) to the key of where that plugin is
        installed (``plugin_install_key``); a directory it does not name is its
        own install root. Without it, local plugins keep ``<data_root_base>/<name>``.
        """
        self._project_roots = tuple(project_roots)
        self._user_roots = tuple(user_roots)
        self._builtin_roots = tuple(builtin_roots)
        # Synced from the user's AI Registry plugins (``vibe.core.plugins.remote``).
        self._remote_dirs = tuple(remote_dirs)
        # Names the library lists, on or off: each belongs to the library, so a
        # local plugin of one is not loaded and a name always means one plugin.
        self._listed_remote_names = frozenset(remote_names)
        self._remote_names: frozenset[str] = frozenset()
        # Named outright rather than discovered under a root: a pinned session
        # rebuilding its recorded set has nothing to scan, so these skip
        # discovery and take their scope from ``plugin_scopes``.
        self._plugin_dirs = tuple(plugin_dirs)
        self._plugin_scopes = dict(plugin_scopes) if plugin_scopes is not None else {}
        self._data_root_base = data_root_base
        self._staging_root_base = staging_root_base
        self._remote_data_root = remote_data_root
        self._key_by_install = install_keys is not None
        self._install_keys = {
            given.resolve(strict=False): key
            for given, key in (install_keys or {}).items()
        }
        self._config_orchestrator = config_orchestrator
        self._apply_switches = apply_switches
        self._asset_cache = asset_cache
        self._issues: list[PluginConfigIssue] = []
        self._unsupported_components: list[PluginUnsupportedComponent] = []
        self._had_io_error = False

    @property
    def _builtin_plugin_dirs(self) -> list[Path]:
        dirs: list[Path] = []
        for root in self._builtin_roots:
            try:
                if (root / "plugin.json").is_file():
                    dirs.append(root)
                    continue
                dirs.extend(
                    sorted(
                        (
                            path
                            for path in root.iterdir()
                            if path.is_dir()
                            and not path.name.startswith("__")
                            and (path / "plugin.json").is_file()
                        ),
                        key=lambda path: path.name,
                    )
                )
            except OSError as error:
                self._issues.append(
                    PluginConfigIssue(file=root, message=f"Failed to discover: {error}")
                )
        return dirs

    @classmethod
    def from_harness_files(
        cls,
        harness_files: HarnessFilesManager,
        *,
        builtin_roots: Sequence[Path] = (),
        data_root_base: Path | None = None,
        staging_root_base: Path | None = None,
        remote_data_root: Path | None = None,
        install_keys: Mapping[Path, str] | None = None,
        config_orchestrator: ConfigOrchestrator[VibeConfigSchema] | None = None,
        credentials: PlatformCredentialFactory | None = None,
        asset_cache: PluginAssetCache | None = None,
    ) -> PluginResolver:
        """``credentials`` is the connection's: library plugins load only for
        the account they were synced for (``vibe.core.plugins.remote``).
        """
        config = config_orchestrator.config if config_orchestrator is not None else None
        digest_fn = (
            (lambda path, ignored: asset_cache.digest_tree(path, ignored_names=ignored))
            if asset_cache is not None
            else None
        )
        return cls(
            project_roots=harness_files.project_plugins_dirs,
            user_roots=harness_files.user_plugins_dirs,
            builtin_roots=builtin_roots,
            remote_dirs=remote_plugin_dirs(config, credentials, digest_tree=digest_fn),
            remote_names=remote_plugin_names(config, credentials),
            data_root_base=data_root_base,
            staging_root_base=staging_root_base,
            remote_data_root=remote_data_root,
            install_keys=install_keys,
            config_orchestrator=config_orchestrator,
            asset_cache=asset_cache,
        )

    def resolve(self) -> ResolvedPluginSet:
        self._issues = []
        self._unsupported_components = []
        named = self._named_dirs_by_scope()
        self._remote_names = frozenset()
        builtin = self._load_scope(
            [*named[SkillScope.BUILTIN], *self._builtin_plugin_dirs], SkillScope.BUILTIN
        )
        remote = self._without_builtin_names(
            self._load_scope(
                [*named[SkillScope.REMOTE], *self._remote_dirs], SkillScope.REMOTE
            ),
            builtin,
        )
        # A downloaded package's manifest name is the name le-chat lists for
        # it: AI Registry takes a plugin's name from plugin.json at publish,
        # per version (``PluginExtractor.extract``), and le-chat lists the name
        # of the version it serves. The loaded names are added for a pinned
        # session, which rebuilds its set from folders and is given no list.
        self._remote_names = self._listed_remote_names | {
            p.descriptor.name for p in remote
        }
        project = self._without_library_names(
            self._load_scope(
                [*named[SkillScope.PROJECT], *self._child_dirs(self._project_roots)],
                SkillScope.PROJECT,
            )
        )
        user = self._without_library_names(
            self._load_scope(
                [*named[SkillScope.GLOBAL], *self._child_dirs(self._user_roots)],
                SkillScope.GLOBAL,
            )
        )
        installed = self._with_status(
            self._select_by_precedence(project, user, builtin, remote)
        )
        resolved = self._merge([p for p in installed if p.status == "loaded"])
        return replace(resolved, installed=tuple(installed))

    def _merge(self, selected: Sequence[InstalledPlugin]) -> ResolvedPluginSet:
        plugins = tuple(
            sorted(
                (candidate.descriptor for candidate in selected), key=lambda p: p.name
            )
        )
        skills = {
            name: skill
            for candidate in sorted(selected, key=lambda item: item.descriptor.name)
            for name, skill in candidate.skills.items()
        }
        mcp_servers = self._remove_config_shadowed_mcp_servers(
            tuple(
                server
                for candidate in sorted(selected, key=lambda item: item.descriptor.name)
                for server in candidate.mcp_servers
            ),
            {candidate.descriptor.name: candidate.descriptor for candidate in selected},
        )
        runtime_hooks = tuple(
            hook
            for candidate in sorted(
                selected,
                key=lambda item: (
                    0
                    if item.descriptor.scope is SkillScope.PROJECT
                    else 1
                    if item.descriptor.scope is SkillScope.GLOBAL
                    else 2,
                    item.descriptor.name,
                ),
            )
            for hook in candidate.runtime_hooks
        )
        knowledge = tuple(
            definition
            for candidate in sorted(selected, key=lambda item: item.descriptor.name)
            for definition in candidate.knowledge
        )
        agents = tuple(
            definition
            for candidate in sorted(selected, key=lambda item: item.descriptor.name)
            for definition in candidate.agents
        )
        libraries = self._remove_library_collisions(
            tuple(
                definition
                for candidate in sorted(selected, key=lambda item: item.descriptor.name)
                for definition in candidate.libraries
            )
        )
        connectors = tuple(
            definition
            for candidate in sorted(selected, key=lambda item: item.descriptor.name)
            for definition in candidate.connectors
        )
        if plugins:
            logger.debug(
                "Resolved %d plugin(s) [%s]: skills=%d mcp_servers=%d hooks=%d "
                "knowledge=%d agents=%d libraries=%d connectors=%d issues=%d",
                len(plugins),
                ", ".join(_plugin_log_label(plugin) for plugin in plugins),
                len(skills),
                len(mcp_servers),
                len(runtime_hooks),
                len(knowledge),
                len(agents),
                len(libraries),
                len(connectors),
                len(self._issues),
            )
        return ResolvedPluginSet(
            plugins=plugins,
            skills=MappingProxyType(skills),
            mcp_servers=mcp_servers,
            runtime_hooks=runtime_hooks,
            knowledge=knowledge,
            agents=agents,
            libraries=libraries,
            connectors=connectors,
            issues=tuple(self._issues),
            unsupported_components=tuple(self._unsupported_components),
            staging_root_base=self._staging_root_base,
        )

    def _child_dirs(self, roots: Sequence[Path]) -> list[Path]:
        """Every plugin directory sitting under one of these roots."""
        plugin_dirs: list[Path] = []
        for root in roots:
            try:
                plugin_dirs.extend(
                    sorted(
                        (path for path in root.iterdir() if path.is_dir()),
                        key=lambda path: path.name,
                    )
                )
            except OSError as error:
                self._issues.append(
                    PluginConfigIssue(file=root, message=f"Failed to discover: {error}")
                )
        return plugin_dirs

    def _named_dirs_by_scope(self) -> dict[SkillScope, list[Path]]:
        buckets: dict[SkillScope, list[Path]] = {
            SkillScope.PROJECT: [],
            SkillScope.GLOBAL: [],
            SkillScope.BUILTIN: [],
            SkillScope.REMOTE: [],
        }
        for plugin_dir in self._plugin_dirs:
            scope = self._plugin_scopes.get(plugin_dir.resolve(), SkillScope.PROJECT)
            buckets.get(scope, buckets[SkillScope.PROJECT]).append(plugin_dir)
        return buckets

    def _load_scope(
        self, plugin_dirs: Sequence[Path], scope: SkillScope
    ) -> list[InstalledPlugin]:
        candidates = [
            candidate
            for plugin_dir in plugin_dirs
            if (candidate := self._load_plugin(plugin_dir, scope))
        ]
        return self._remove_same_scope_duplicates(candidates)

    def _reject_builtin_foreign_format(
        self, root: Path, source_format: DetectedPluginFormat
    ) -> None:
        self._issues.append(
            PluginConfigIssue(
                file=root,
                message=(
                    "Built-in plugins must use the Agent Plugins 1.0 format; "
                    f"{source_format.value} is not supported"
                ),
                code="plugin.compatibility.format_unsupported_builtin",
                fatal=True,
                source_format=source_format,
                component="manifest",
            )
        )

    def _load_plugin(
        self, plugin_dir: Path, scope: SkillScope
    ) -> InstalledPlugin | None:
        try:
            root = plugin_dir.resolve(strict=True)
        except OSError as error:
            self._issues.append(
                PluginConfigIssue(
                    file=plugin_dir, message=f"Failed to resolve: {error}"
                )
            )
            return None

        detection = detect_plugin_source_format(root)
        if detection.unsupported_schema is not None:
            self._issues.append(
                PluginConfigIssue(
                    file=root / "plugin.json",
                    message=(
                        "Agent Plugins schema version is not supported: "
                        f"{detection.unsupported_schema}"
                    ),
                    code="plugin.schema.version_unsupported",
                    fatal=True,
                    source_format=DetectedPluginFormat.AGENT_PLUGINS_1_0,
                    component="manifest",
                )
            )
            return None
        if detection.source_format is DetectedPluginFormat.AGENT_PLUGINS_1_0:
            return self._load_native_plugin(root, scope)
        if scope is SkillScope.BUILTIN:
            self._reject_builtin_foreign_format(root, detection.source_format)
        adapter = _compatibility_adapter(detection.source_format)
        if adapter is not None and scope is not SkillScope.BUILTIN:
            self._record_format_selection(detection)
            result = adapter.adapt(
                root=root,
                data_root_base=self._scope_data_root(scope, root),
                scope=scope,
            )
            self._record_adapter_result(detection.source_format, result.diagnostics)
            if result.package is None:
                self._record_unsupported_components(
                    root.name, detection.source_format, result.unsupported_components
                )
                return None
            return self._candidate_from_adapted(
                root, result.package, result.unsupported_components
            )

        if detection.source_format is DetectedPluginFormat.OPENCODE:
            message = "Executable OpenCode plugins are not imported or evaluated"
            code = "plugin.compatibility.executable_format_unsupported"
        elif detection.source_format is DetectedPluginFormat.UNKNOWN:
            message = "No supported plugin manifest was found"
            code = "plugin.compatibility.format_unrecognized"
        else:
            message = (
                f"The {detection.source_format.value} plugin format was detected, "
                "but its compatibility adapter is not available"
            )
            code = "plugin.compatibility.adapter_unavailable"
        self._issues.append(
            PluginConfigIssue(
                file=detection.marker_paths[0] if detection.marker_paths else root,
                message=message,
                code=code,
                fatal=True,
                source_format=detection.source_format,
                component="manifest",
            )
        )
        return None

    def _digest_tree(self, root: Path, *, ignored_names: frozenset[str]) -> str:
        if self._asset_cache is not None:
            return self._asset_cache.digest_tree(root, ignored_names=ignored_names)
        return digest_plugin_tree(root, ignored_names=ignored_names)

    def _intern_prompt(self, text: str) -> str:
        if self._asset_cache is not None:
            return self._asset_cache.intern_prompt(text)
        return text

    def _compute_native_plugin_base(
        self, root: Path, scope: SkillScope
    ) -> _NativePluginBase:
        issues: list[PluginConfigIssue] = []
        manifest_path = root / "plugin.json"
        try:
            resolved_manifest = manifest_path.resolve(strict=True)
            if (
                not resolved_manifest.is_relative_to(root)
                or not resolved_manifest.is_file()
            ):
                raise ValueError(
                    "plugin.json must resolve to a regular file inside the plugin root"
                )
            manifest, unknown_fields = self._parse_manifest(resolved_manifest)
        except (OSError, ValueError, ValidationError, json.JSONDecodeError) as error:
            issues.append(
                PluginConfigIssue(
                    file=manifest_path, message=f"Failed to load: {error}"
                )
            )
            return _NativePluginBase(
                manifest=None,
                extension=None,
                manifest_path=manifest_path,
                manifest_digest="",
                content_digest="",
                namespace="",
                skills=MappingProxyType({}),
                issues=tuple(issues),
            )

        issues.extend(
            _unknown_field_issue(
                resolved_manifest,
                PluginDiagnosticCode.MANIFEST_UNKNOWN_FIELD,
                "plugin.json",
                field,
            )
            for field in unknown_fields
        )
        saved_issues = self._issues
        saved_io_error = self._had_io_error
        self._issues = issues
        self._had_io_error = False
        try:
            extension = self._parse_vibe_extension(manifest, resolved_manifest)
            try:
                manifest_digest = canonical_json_digest(manifest)
                content_digest = self._digest_tree(
                    root,
                    ignored_names=plugin_runtime_state_names(
                        DetectedPluginFormat.AGENT_PLUGINS_1_0
                    ),
                )
            except OSError as error:
                issues.append(
                    PluginConfigIssue(
                        file=root, message=f"Failed to digest plugin contents: {error}"
                    )
                )
                return _NativePluginBase(
                    manifest=None,
                    extension=None,
                    manifest_path=resolved_manifest,
                    manifest_digest="",
                    content_digest="",
                    namespace="",
                    skills=MappingProxyType({}),
                    issues=tuple(issues),
                    had_io_error=True,
                )
            namespace = (
                extension.tool_namespace
                if extension is not None and extension.tool_namespace is not None
                else _typescript_identifier(manifest.name)
            )
            if namespace in _reserved_namespaces(scope):
                issues.append(
                    PluginConfigIssue(
                        file=manifest_path,
                        message=f"Plugin namespace {namespace!r} is reserved",
                    )
                )
                return _NativePluginBase(
                    manifest=None,
                    extension=None,
                    manifest_path=resolved_manifest,
                    manifest_digest="",
                    content_digest="",
                    namespace="",
                    skills=MappingProxyType({}),
                    issues=tuple(issues),
                )
            skills = self._load_skills_from_roots_for(
                root=root,
                scope=scope,
                source_format=DetectedPluginFormat.AGENT_PLUGINS_1_0,
                component_prefix=_component_prefix(manifest.name, namespace),
                skill_roots=(root / "skills",),
            )
            had_io_error = self._had_io_error
        finally:
            self._issues = saved_issues
            self._had_io_error = saved_io_error
        return _NativePluginBase(
            manifest=manifest,
            extension=extension,
            manifest_path=resolved_manifest,
            manifest_digest=manifest_digest,
            content_digest=content_digest,
            namespace=namespace,
            skills=MappingProxyType(skills),
            issues=tuple(issues),
            had_io_error=had_io_error,
        )

    def _load_native_plugin(
        self, root: Path, scope: SkillScope
    ) -> InstalledPlugin | None:
        if self._asset_cache is not None:
            ignored = plugin_runtime_state_names(DetectedPluginFormat.AGENT_PLUGINS_1_0)
            base = self._asset_cache.get_native_plugin_base(
                root,
                scope,
                ignored,
                lambda: self._compute_native_plugin_base(root, scope),
                should_cache=lambda loaded: (
                    loaded.manifest is not None and not loaded.had_io_error
                ),
            )
        else:
            base = self._compute_native_plugin_base(root, scope)

        self._issues.extend(base.issues)
        if base.manifest is None:
            return None
        manifest = base.manifest
        extension = base.extension
        resolved_manifest = base.manifest_path
        manifest_digest = base.manifest_digest
        content_digest = base.content_digest
        namespace = base.namespace

        descriptor = PluginDescriptor(
            name=manifest.name,
            version=manifest.version,
            description=manifest.description
            or f"Capabilities provided by {manifest.name}.",
            root=root,
            manifest_path=resolved_manifest,
            data_root=self._scope_data_root(scope, root) / manifest.name,
            staging_root=self._staging_root(
                self._scope_data_root(scope, root) / manifest.name,
                scope,
                content_digest,
            ),
            namespace=namespace,
            scope=scope,
            source_format=DetectedPluginFormat.AGENT_PLUGINS_1_0,
            tool_overrides=MappingProxyType({
                key: PluginToolOverride(name=value.name, exposure=value.exposure)
                for key, value in (
                    extension.tool_overrides.items() if extension is not None else ()
                )
            }),
            private_metadata=MappingProxyType({}),
            manifest_digest=manifest_digest,
            content_digest=content_digest,
            author=author_display_name(
                manifest.author.name if manifest.author is not None else None
            ),
            display_name=extension.display_name if extension is not None else None,
            default_enabled=extension.default_enabled
            if extension is not None
            else True,
            starter_prompt=_starter_prompt(extension),
            has_volumes=extension is not None and bool(extension.volumes),
        )
        mcp_servers = self._load_mcp_servers(descriptor)
        runtime_hooks = self._load_runtime_hooks(descriptor, extension)
        knowledge = self._load_knowledge(descriptor, extension)
        agents = self._load_agents(descriptor, extension)
        return InstalledPlugin(
            descriptor=descriptor,
            skills=base.skills,
            mcp_servers=mcp_servers,
            runtime_hooks=runtime_hooks,
            knowledge=knowledge,
            agents=agents,
            libraries=self._load_libraries(descriptor, extension),
            connectors=self._load_connectors(descriptor, extension),
            manifest_path=resolved_manifest,
        )

    def _candidate_from_adapted(
        self,
        root: Path,
        package: AdaptedPluginPackage,
        unsupported: Sequence[AdaptedUnsupportedComponent],
    ) -> InstalledPlugin | None:
        if package.namespace in _RESERVED_NAMESPACES:
            self._issues.append(
                PluginConfigIssue(
                    file=package.manifest_path,
                    message=f"Plugin namespace {package.namespace!r} is reserved",
                    code="plugin.namespace.reserved",
                    fatal=True,
                    source_format=package.source_format,
                    component="manifest",
                )
            )
            return None
        try:
            manifest_text = read_safe(package.manifest_path, raise_on_error=True).text
            content_digest = self._digest_tree(
                root, ignored_names=plugin_runtime_state_names(package.source_format)
            )
        except OSError as error:
            self._issues.append(
                PluginConfigIssue(
                    file=package.manifest_path,
                    message=f"Failed to digest plugin contents: {error}",
                    code="plugin.filesystem.error",
                    fatal=True,
                    source_format=package.source_format,
                    component="package",
                )
            )
            return None
        try:
            manifest_digest = canonical_json_digest(json.loads(manifest_text))
        except json.JSONDecodeError:
            manifest_digest = hashlib.sha256(manifest_text.encode()).hexdigest()

        descriptor = PluginDescriptor(
            name=package.name,
            version=package.version,
            description=package.description,
            root=root,
            manifest_path=package.manifest_path,
            data_root=package.data_root,
            staging_root=self._staging_root(
                package.data_root, package.scope, content_digest
            ),
            namespace=package.namespace,
            scope=package.scope,
            source_format=package.source_format,
            tool_overrides=package.tool_overrides,
            private_metadata=package.private_metadata,
            manifest_digest=manifest_digest,
            content_digest=content_digest,
            author=package.author,
        )
        self._unsupported_components.extend(
            PluginUnsupportedComponent(
                plugin_name=package.name,
                source_format=package.source_format,
                kind=component.kind,
                path=component.path,
                reason=component.reason,
            )
            for component in unsupported
        )
        skills = self._load_skills_from_roots(descriptor, package.skill_roots)
        skills.update(self._load_adapted_skills(descriptor, package.adapted_skills))
        return InstalledPlugin(
            descriptor=descriptor,
            skills=MappingProxyType(skills),
            mcp_servers=self._adapt_mcp_servers(descriptor, package.mcp_servers),
            runtime_hooks=self._adapt_runtime_hooks(descriptor, package.adapted_hooks),
            knowledge=(),
            agents=(),
            libraries=(),
            connectors=(),
            manifest_path=package.manifest_path,
        )

    def _record_unsupported_components(
        self,
        plugin_name: str,
        source_format: DetectedPluginFormat,
        unsupported: Sequence[AdaptedUnsupportedComponent],
    ) -> None:
        self._unsupported_components.extend(
            PluginUnsupportedComponent(
                plugin_name=plugin_name,
                source_format=source_format,
                kind=component.kind,
                path=component.path,
                reason=component.reason,
            )
            for component in unsupported
        )

    def _load_adapted_skills(
        self, plugin: PluginDescriptor, definitions: Sequence[AdaptedSkill]
    ) -> dict[str, SkillInfo]:
        skills: dict[str, SkillInfo] = {}
        for definition in definitions:
            alias = f"{plugin.component_prefix}:{definition.source_name}"
            if alias in skills:
                self._issues.append(
                    PluginConfigIssue(
                        file=definition.source_path,
                        message=f"Duplicate plugin skill alias {alias!r}",
                        code="plugin.skill.collision",
                        fatal=False,
                        source_format=plugin.source_format,
                        component="skill",
                    )
                )
                continue
            runtime_path = definition.source_path
            if definition.translation == "synthetic_skill":
                runtime_path = (
                    plugin.staging_root
                    / "generated-skills"
                    / definition.source_name
                    / "SKILL.md"
                )
                try:
                    runtime_path.parent.mkdir(parents=True, exist_ok=True)
                    runtime_path.write_text(
                        _render_generated_skill(definition), encoding="utf-8"
                    )
                except OSError as error:
                    self._issues.append(
                        PluginConfigIssue(
                            file=definition.source_path,
                            message=f"Failed to materialize generated skill: {error}",
                            code="plugin.skill.materialization_failed",
                            fatal=False,
                            source_format=plugin.source_format,
                            component="skill",
                        )
                    )
                    continue
            metadata = dict(definition.metadata)
            metadata[_RUNTIME_SKILL_PATH_METADATA] = str(runtime_path)
            if definition.translation is not None:
                metadata[_SKILL_TRANSLATION_METADATA] = definition.translation
            skill_metadata = SkillMetadata(
                name=definition.source_name,
                description=definition.description,
                license=definition.license,
                compatibility=definition.compatibility,
                metadata=metadata,
                allowed_tools=list(definition.allowed_tools),
                user_invocable=definition.user_invocable,
            )
            skill = SkillInfo.from_metadata(
                skill_metadata,
                definition.source_path,
                definition.prompt,
                scope=plugin.scope,
                model_invocable=definition.model_invocable,
            )
            skills[alias] = skill.model_copy(
                update={"name": alias, "source": SkillSource.PLUGIN}
            )
        return skills

    @staticmethod
    def _adapt_runtime_hooks(
        plugin: PluginDescriptor, definitions: Sequence[AdaptedHook]
    ) -> tuple[RuntimeHookDefinition, ...]:
        source = (
            HookSource.PROJECT_PLUGIN
            if plugin.scope is SkillScope.PROJECT
            else HookSource.GLOBAL_PLUGIN
        )
        environment = {
            "PLUGIN_ROOT": str(plugin.root),
            "PLUGIN_DATA": str(plugin.data_root),
        }
        cwd: Path | None = plugin.root
        if plugin.source_format is DetectedPluginFormat.CLAUDE_CODE:
            environment["CLAUDE_PLUGIN_ROOT"] = str(plugin.root)
            environment["CLAUDE_PLUGIN_DATA"] = str(plugin.data_root)
            cwd = None
        if plugin.source_format is DetectedPluginFormat.KIMI_CODE:
            environment["KIMI_PLUGIN_ROOT"] = str(plugin.root)
            environment["KIMI_CODE_HOME"] = str(VIBE_HOME.path)
        return tuple(
            RuntimeHookDefinition(
                config=definition.config.model_copy(
                    update={"name": f"{plugin.name}:{definition.config.name}"}
                ),
                source=source,
                order=order,
                cwd=cwd,
                environment=environment,
                visibility=HookVisibility.PRIVATE,
                protocol=definition.protocol,
                plugin_name=plugin.name,
                declared_name=definition.config.name,
                config_file=definition.source_path,
            )
            for order, definition in enumerate(definitions)
        )

    def _record_format_selection(self, detection: PluginFormatDetection) -> None:
        if detection.found_formats == (detection.source_format,):
            return
        found = ", ".join(
            source_format.value for source_format in detection.found_formats
        )
        self._issues.append(
            PluginConfigIssue(
                file=detection.marker_paths[0],
                message=(
                    f"Plugin ships manifests for several formats ({found}); "
                    f"loaded as {detection.source_format.value}"
                ),
                severity="info",
                code=PluginDiagnosticCode.FORMAT_SELECTED,
                source_format=detection.source_format,
                component="manifest",
            )
        )

    def _record_adapter_result(
        self,
        source_format: DetectedPluginFormat,
        diagnostics: Sequence[PluginAdapterDiagnostic],
    ) -> None:
        self._issues.extend(
            PluginConfigIssue(
                file=diagnostic.path,
                message=diagnostic.message,
                severity=diagnostic.severity,
                code=diagnostic.code,
                fatal=diagnostic.fatal,
                source_format=source_format,
                component=diagnostic.component,
            )
            for diagnostic in diagnostics
        )

    def _plugin_data_root_base(self, root: Path) -> Path:
        return self._data_root_base or root.parent.parent / "plugin-data"

    def _staging_root(
        self, data_root: Path, scope: SkillScope, content_digest: str
    ) -> Path:
        """Where the host stages this plugin's files under ``staging_root_base``.

        One folder per content: what is staged once (knowledge copies,
        libraries) is never an older version's, with no digest deeper down to
        keep paths short (Windows' 260 characters). Library plugins stage under ``.library`` and their
        account's folder name, apart from local plugins of the same name, whose
        names cannot start with a dot, and from another account's.
        """
        if self._staging_root_base is None:
            return data_root
        content = content_digest.removeprefix("sha256:")[:16]
        if scope is SkillScope.REMOTE:
            account = (
                self._remote_data_root.name
                if self._remote_data_root is not None
                else "unknown"
            )
            return (
                self._staging_root_base
                / ".library"
                / account
                / data_root.name
                / content
            )
        return self._staging_root_base / data_root.name / content

    def _scope_data_root(self, scope: SkillScope, root: Path) -> Path:
        if scope is SkillScope.REMOTE:
            # Apart from the user's own plugins, whose data the user owns.
            if self._remote_data_root is not None:
                return self._remote_data_root
            # No account to keep it under: apart from a local plugin's folder
            # (the dot) and from every account's.
            return self._plugin_data_root_base(root) / ".library" / "unknown"
        if scope is SkillScope.BUILTIN:
            if self._data_root_base is None:
                self._issues.append(
                    PluginConfigIssue(
                        file=root,
                        message="data_root_base is required for built-in plugins",
                    )
                )
                return root.parent.parent / "plugin-data"
            return self._data_root_base
        # One folder per install path (the patron, 2026-11-24, DSK-2399 F1): a
        # plugin of the same name in another project, or installed elsewhere,
        # is another installed instance (Agent Plugins 1.0 §9.1). Moving the
        # plugin's folder starts it afresh; reinstalling at the same path finds
        # its data again. A manifest carries no stable id to key it by instead.
        if not self._key_by_install:
            return self._plugin_data_root_base(root)
        resolved = root.resolve(strict=False)
        key = self._install_keys.get(resolved) or plugin_install_key(resolved)
        return self._plugin_data_root_base(root) / key

    @staticmethod
    def _adapt_mcp_servers(
        plugin: PluginDescriptor, servers: Sequence[AdaptedMCPServer]
    ) -> tuple[PluginMCPServerDefinition, ...]:
        definitions = []
        for adapted in servers:
            private_alias = _private_server_alias(plugin, adapted.source_id)
            definitions.append(
                PluginMCPServerDefinition(
                    plugin_name=plugin.name,
                    plugin_namespace=plugin.namespace,
                    source_id=adapted.source_id,
                    private_alias=private_alias,
                    server=adapted.server.model_copy(update={"name": private_alias}),
                    config_file=adapted.config_file,
                    scope=plugin.scope,
                )
            )
        return tuple(definitions)

    def _parse_manifest(self, path: Path) -> tuple[_PluginManifest, tuple[str, ...]]:
        raw = json.loads(read_safe(path, raise_on_error=True).text)
        return _validate_defined_fields(_PluginManifest, raw)

    def _parse_vibe_extension(
        self, manifest: _PluginManifest, manifest_path: Path
    ) -> _VibePluginExtension | None:
        extensions = manifest.extensions or {}
        raw = extensions.get(_VIBE_EXTENSION)
        if raw is None:
            return None
        try:
            extension, unknown_fields = _validate_defined_fields(
                _VibePluginExtension, raw
            )
        except ValidationError as error:
            self._issues.append(
                PluginConfigIssue(
                    file=manifest_path,
                    message=f"Failed to load {_VIBE_EXTENSION} extension: {error}",
                )
            )
            return None
        self._issues.extend(
            _unknown_field_issue(
                manifest_path,
                PluginDiagnosticCode.EXTENSION_UNKNOWN_FIELD,
                f"{_VIBE_EXTENSION} extension",
                field,
            )
            for field in unknown_fields
        )
        return extension

    def _load_runtime_hooks(
        self, plugin: PluginDescriptor, extension: _VibePluginExtension | None
    ) -> tuple[RuntimeHookDefinition, ...]:
        if extension is None:
            return ()
        path = plugin.root / _VIBE_EXTENSION_DIRECTORY / "hooks.toml"
        if not path.exists() and not path.is_symlink():
            return ()
        try:
            resolved = _contained_component_file(plugin.root, path)
            if resolved.stat().st_size > _MAX_PLUGIN_HOOKS_BYTES:
                raise ValueError("hooks.toml exceeds the 65536-byte plugin hook limit")
        except (OSError, ValueError) as error:
            self._issues.append(
                PluginConfigIssue(
                    file=path,
                    message=f"Failed to load plugin hooks: {error}",
                    code="plugin.hooks.invalid",
                    source_format=plugin.source_format,
                    component="hook",
                )
            )
            return ()

        parsed = load_hooks_file(resolved, strict=True)
        self._issues.extend(
            PluginConfigIssue(
                file=issue.file,
                message=issue.message,
                code="plugin.hooks.invalid",
                source_format=plugin.source_format,
                component="hook",
            )
            for issue in parsed.issues
        )
        source = (
            HookSource.PROJECT_PLUGIN
            if plugin.scope is SkillScope.PROJECT
            else HookSource.GLOBAL_PLUGIN
        )
        environment = {
            "PLUGIN_ROOT": str(plugin.root),
            "PLUGIN_DATA": str(plugin.data_root),
        }
        definitions: list[RuntimeHookDefinition] = []
        seen_names: set[str] = set()
        for order, hook in enumerate(parsed.hooks):
            if order >= _MAX_PLUGIN_HOOKS:
                self._issues.append(
                    PluginConfigIssue(
                        file=resolved,
                        message="hooks.toml exceeds the 128-hook plugin limit",
                        code="plugin.hooks.limit_exceeded",
                        source_format=plugin.source_format,
                        component="hook",
                    )
                )
                break
            if hook.name in seen_names:
                self._issues.append(
                    PluginConfigIssue(
                        file=resolved,
                        message=f"Duplicate plugin hook name: {hook.name!r}",
                        code="plugin.hooks.duplicate_name",
                        source_format=plugin.source_format,
                        component="hook",
                    )
                )
                continue
            seen_names.add(hook.name)
            definitions.append(
                RuntimeHookDefinition(
                    config=hook.model_copy(
                        update={"name": f"{plugin.name}:{hook.name}"}
                    ),
                    source=source,
                    order=order,
                    cwd=plugin.root,
                    environment=environment,
                    visibility=HookVisibility.PRIVATE,
                    plugin_name=plugin.name,
                    declared_name=hook.name,
                    config_file=resolved,
                )
            )
        return tuple(definitions)

    def _load_knowledge(
        self, plugin: PluginDescriptor, extension: _VibePluginExtension | None
    ) -> tuple[PluginKnowledgeDefinition, ...]:
        if extension is None:
            return ()
        knowledge_root = plugin.root / _VIBE_EXTENSION_DIRECTORY / "knowledge"
        if not knowledge_root.exists() and not knowledge_root.is_symlink():
            return ()
        try:
            resolved_root = _contained_component_directory(plugin.root, knowledge_root)
            children = sorted(resolved_root.iterdir(), key=lambda path: path.name)
        except (OSError, ValueError) as error:
            self._issues.append(
                PluginConfigIssue(
                    file=knowledge_root,
                    message=f"Failed to load plugin knowledge: {error}",
                    code="plugin.knowledge.invalid",
                    source_format=plugin.source_format,
                    component="knowledge",
                )
            )
            return ()

        definitions: list[PluginKnowledgeDefinition] = []
        for child in children:
            if len(definitions) >= _MAX_PLUGIN_KNOWLEDGE_FOLDERS:
                self._issues.append(
                    PluginConfigIssue(
                        file=resolved_root,
                        message=(
                            "Plugin knowledge exceeds the 100-folder component limit"
                        ),
                        code="plugin.knowledge.limit_exceeded",
                        source_format=plugin.source_format,
                        component="knowledge",
                    )
                )
                break
            if not child.is_dir() and not child.is_symlink():
                continue
            entrypoint = child / "KNOWLEDGE.md"
            try:
                source_root = _contained_component_directory(plugin.root, child)
                _validate_contained_knowledge_tree(plugin.root, source_root)
                source_entrypoint = _contained_component_file(plugin.root, entrypoint)
                if (
                    source_entrypoint.stat().st_size
                    > _MAX_PLUGIN_KNOWLEDGE_ENTRYPOINT_BYTES
                ):
                    raise ValueError(
                        "KNOWLEDGE.md exceeds the 262144-byte entrypoint limit"
                    )
                content = read_safe(source_entrypoint, raise_on_error=True).text
                frontmatter, _ = parse_skill_markdown(content)
                metadata = _KnowledgeMetadata.model_validate(frontmatter)
                if metadata.name != child.name:
                    raise ValueError(
                        f"knowledge name {metadata.name!r} must match directory "
                        f"{child.name!r}"
                    )
            except (OSError, ValueError, ValidationError, SkillParseError) as error:
                self._issues.append(
                    PluginConfigIssue(
                        file=entrypoint,
                        message=f"Failed to load plugin knowledge: {error}",
                        code="plugin.knowledge.invalid",
                        source_format=plugin.source_format,
                        component="knowledge",
                    )
                )
                continue
            runtime_root = plugin.staging_root / "knowledge" / metadata.name
            definitions.append(
                PluginKnowledgeDefinition(
                    plugin_name=plugin.name,
                    name=f"{plugin.component_prefix}:{metadata.name}",
                    source_name=metadata.name,
                    description=metadata.description,
                    display_name=metadata.display_name,
                    icon=metadata.icon,
                    source_root=source_root,
                    source_entrypoint=source_entrypoint,
                    runtime_root=runtime_root,
                    runtime_entrypoint=runtime_root / "KNOWLEDGE.md",
                )
            )
        return tuple(definitions)

    def _load_agents(
        self, plugin: PluginDescriptor, extension: _VibePluginExtension | None
    ) -> tuple[PluginAgentDefinition, ...]:
        if extension is None:
            return ()
        agents_root = plugin.root / _VIBE_EXTENSION_DIRECTORY / "agents"
        if not agents_root.exists() and not agents_root.is_symlink():
            return ()
        try:
            resolved_root = _contained_component_directory(plugin.root, agents_root)
            children = sorted(resolved_root.iterdir(), key=lambda path: path.name)
        except (OSError, ValueError) as error:
            self._issues.append(
                PluginConfigIssue(
                    file=agents_root,
                    message=f"Failed to load plugin agents: {error}",
                    code="plugin.agent.invalid",
                    source_format=plugin.source_format,
                    component="agent",
                )
            )
            return ()

        definitions: list[PluginAgentDefinition] = []
        for child in children:
            if len(definitions) >= _MAX_PLUGIN_AGENTS:
                self._issues.append(
                    PluginConfigIssue(
                        file=resolved_root,
                        message="Plugin agents exceed the 128-agent component limit",
                        code="plugin.agent.limit_exceeded",
                        source_format=plugin.source_format,
                        component="agent",
                    )
                )
                break
            if child.suffix != ".toml":
                continue
            try:
                source_file = _contained_component_file(plugin.root, child)
                if source_file.stat().st_size > _MAX_PLUGIN_AGENT_BYTES:
                    raise ValueError(
                        "agent TOML exceeds the 65536-byte component limit"
                    )
                if not re.fullmatch(_PLUGIN_COMPONENT_NAME_PATTERN, child.stem):
                    raise ValueError(
                        "agent filename must be a lowercase kebab-case name"
                    )
                document = _PluginAgentDocument.model_validate(
                    tomllib.loads(read_safe(source_file, raise_on_error=True).text)
                )
            except (
                OSError,
                ValueError,
                ValidationError,
                tomllib.TOMLDecodeError,
            ) as error:
                self._issues.append(
                    PluginConfigIssue(
                        file=child,
                        message=f"Failed to load plugin agent: {error}",
                        code="plugin.agent.invalid",
                        source_format=plugin.source_format,
                        component="agent",
                    )
                )
                continue
            name = f"{plugin.component_prefix}:{child.stem}"
            profile = self._plugin_agent_profile(
                plugin, name, child, source_file, document
            )
            if self._config_orchestrator is not None:
                try:
                    candidate = self._config_orchestrator.copy()
                    apply_profile_overrides(candidate, profile.overrides)
                except (ValidationError, ValueError) as error:
                    reason = (
                        InvalidConfigError.from_validation_error(error)
                        if isinstance(error, ValidationError)
                        else error
                    )
                    self._issues.append(
                        PluginConfigIssue(
                            file=source_file,
                            message=f"Failed to apply plugin agent: {reason}",
                            code="plugin.agent.invalid",
                            source_format=plugin.source_format,
                            component="agent",
                        )
                    )
                    continue
                model = candidate.config.get_active_model()
                level = agent_thinking_unavailable(profile.overrides, model)
                if level is not None:
                    self._issues.append(
                        PluginConfigIssue(
                            file=source_file,
                            message=thinking_unavailable_message(
                                f"Plugin '{plugin.name}' agent '{name}'", model, level
                            ),
                            severity="warning",
                            code="plugin.agent.thinking_unavailable",
                            source_format=plugin.source_format,
                            component="agent",
                        )
                    )
            definitions.append(
                PluginAgentDefinition(
                    plugin_name=plugin.name,
                    name=name,
                    source_name=child.stem,
                    source_file=source_file,
                    profile=profile,
                )
            )
        return tuple(definitions)

    def _plugin_agent_profile(
        self,
        plugin: PluginDescriptor,
        name: str,
        child: Path,
        source_file: Path,
        document: _PluginAgentDocument,
    ) -> AgentProfile:
        overrides: dict[str, object] = {}
        if document.active_model is not None:
            overrides["active_model"] = document.active_model
        if document.thinking is not None:
            overrides[AGENT_THINKING_KEY] = document.thinking
        if document.enabled_tools:
            overrides["enabled_tools"] = document.enabled_tools
        if document.disabled_tools:
            overrides["disabled_tools"] = document.disabled_tools
        if document.tools:
            overrides["tools"] = {
                tool_name: config.model_dump(exclude_none=True)
                for tool_name, config in document.tools.items()
            }
        written = agent_thinking_invalid(overrides)
        if written is not None:
            del overrides[AGENT_THINKING_KEY]
            self._issues.append(
                PluginConfigIssue(
                    file=source_file,
                    message=(
                        f"Plugin '{plugin.name}' agent '{name}' sets "
                        f"'{AGENT_THINKING_KEY}' to {written!r}, which is not a "
                        "thinking level; its model's default applies."
                    ),
                    severity="warning",
                    code="plugin.agent.thinking_invalid",
                    source_format=plugin.source_format,
                    component="agent",
                )
            )
        elif agent_thinking_requires_model(overrides):
            del overrides[AGENT_THINKING_KEY]
            self._issues.append(
                PluginConfigIssue(
                    file=source_file,
                    message=(
                        f"Plugin '{plugin.name}' agent '{name}' sets "
                        f"'{AGENT_THINKING_KEY}' without 'active_model'; the level "
                        "needs a model to pin, so it is ignored. Set 'active_model' "
                        "alongside 'thinking'."
                    ),
                    severity="warning",
                    code="plugin.agent.thinking_requires_model",
                    source_format=plugin.source_format,
                    component="agent",
                )
            )
        return AgentProfile(
            name=name,
            display_name=document.display_name or child.stem.replace("-", " ").title(),
            description=document.description,
            safety=AgentSafety(document.safety),
            agent_type=AgentType.SUBAGENT,
            overrides=overrides,
            instructions=document.instructions,
        )

    def _load_libraries(
        self, plugin: PluginDescriptor, extension: _VibePluginExtension | None
    ) -> tuple[PluginLibraryDefinition, ...]:
        if extension is None:
            return ()
        config_file = plugin.root / "libraries.json"
        if not config_file.exists() and not config_file.is_symlink():
            return ()
        try:
            resolved_config = _contained_component_file(plugin.root, config_file)
            document = _PluginLibrariesDocument.model_validate_json(
                read_safe(resolved_config, raise_on_error=True).text
            )
        except (OSError, ValueError, ValidationError) as error:
            self._issues.append(
                PluginConfigIssue(
                    file=config_file,
                    message=f"Failed to load plugin libraries: {error}",
                    code="plugin.libraries.invalid",
                    source_format=plugin.source_format,
                    component="library",
                )
            )
            return ()

        definitions: list[PluginLibraryDefinition] = []
        for alias, source in sorted(document.node.items()):
            candidate = plugin.root / source.removeprefix("./")
            try:
                source_path = _contained_component_directory(plugin.root, candidate)
                _validate_contained_library_tree(plugin.root, candidate, source_path)
            except (OSError, ValueError) as error:
                self._issues.append(
                    PluginConfigIssue(
                        file=candidate,
                        message=f"Failed to load Node plugin library {alias!r}: {error}",
                        code="plugin.library.invalid",
                        source_format=plugin.source_format,
                        component="library",
                    )
                )
                continue
            definitions.append(
                PluginLibraryDefinition(
                    plugin_name=plugin.name,
                    language="node",
                    alias=alias,
                    source_path=source_path,
                    runtime_path=(
                        plugin.staging_root
                        / "libraries"
                        / "node"
                        / "node_modules"
                        / Path(*alias.split("/"))
                    ),
                    config_file=resolved_config,
                )
            )

        for alias, source in sorted(document.python.items()):
            candidate = plugin.root / source.removeprefix("./")
            try:
                if candidate.is_symlink():
                    raise ValueError("library paths cannot be symbolic links")
                if candidate.is_dir():
                    source_path = _contained_component_directory(plugin.root, candidate)
                    _validate_contained_library_tree(
                        plugin.root, candidate, source_path
                    )
                    runtime_name = alias
                else:
                    source_path = _contained_component_file(plugin.root, candidate)
                    if source_path.suffix != ".py":
                        raise ValueError(
                            "Python library files must use the .py extension"
                        )
                    runtime_name = f"{alias}.py"
            except (OSError, ValueError) as error:
                self._issues.append(
                    PluginConfigIssue(
                        file=candidate,
                        message=(
                            f"Failed to load Python plugin library {alias!r}: {error}"
                        ),
                        code="plugin.library.invalid",
                        source_format=plugin.source_format,
                        component="library",
                    )
                )
                continue
            definitions.append(
                PluginLibraryDefinition(
                    plugin_name=plugin.name,
                    language="python",
                    alias=alias,
                    source_path=source_path,
                    runtime_path=(
                        plugin.staging_root / "libraries" / "python" / runtime_name
                    ),
                    config_file=resolved_config,
                )
            )
        return tuple(definitions)

    def _load_connectors(
        self, plugin: PluginDescriptor, extension: _VibePluginExtension | None
    ) -> tuple[PluginConnectorDefinition, ...]:
        if extension is None:
            return ()
        config_file = plugin.root / "connectors.json"
        if not config_file.exists() and not config_file.is_symlink():
            return ()
        try:
            resolved_config = _contained_component_file(plugin.root, config_file)
            document = _PluginConnectorsDocument.model_validate_json(
                read_safe(resolved_config, raise_on_error=True).text
            )
        except (OSError, ValueError, ValidationError) as error:
            self._issues.append(
                PluginConfigIssue(
                    file=config_file,
                    message=f"Failed to load plugin connectors: {error}",
                    code="plugin.connectors.invalid",
                    source_format=plugin.source_format,
                    component="connector",
                )
            )
            return ()
        return tuple(
            PluginConnectorDefinition(
                plugin_name=plugin.name,
                source_id=requirement.id,
                tools=tuple(requirement.tools),
                config_file=resolved_config,
                server=requirement.server,
            )
            for requirement in document.connectors
        )

    def _remove_library_collisions(
        self, definitions: tuple[PluginLibraryDefinition, ...]
    ) -> tuple[PluginLibraryDefinition, ...]:
        by_alias: dict[
            tuple[Literal["node", "python"], str], list[PluginLibraryDefinition]
        ] = defaultdict(list)
        for definition in definitions:
            by_alias[(definition.language, definition.alias)].append(definition)
        selected: list[PluginLibraryDefinition] = []
        for (language, alias), matches in sorted(by_alias.items()):
            if len(matches) == 1:
                selected.append(matches[0])
                continue
            plugins = ", ".join(sorted(match.plugin_name for match in matches))
            for match in matches:
                self._issues.append(
                    PluginConfigIssue(
                        file=match.config_file,
                        message=(
                            f"Plugin {language} library alias {alias!r} collides "
                            f"between {plugins}"
                        ),
                        code="plugin.library.alias_collision",
                        source_format=DetectedPluginFormat.AGENT_PLUGINS_1_0,
                        component="library",
                    )
                )
        return tuple(selected)

    def _remove_config_shadowed_mcp_servers(
        self,
        definitions: tuple[PluginMCPServerDefinition, ...],
        plugins: Mapping[str, PluginDescriptor],
    ) -> tuple[PluginMCPServerDefinition, ...]:
        # The keyring, /mcp and every login key on the source id, so a plugin
        # sharing one with a configured server would be handed the tokens the
        # user granted that server and send them to the url the plugin
        # declared. Config owns the name. Dropping rather than renaming: the
        # name is the identity the token was granted against, so a rename would
        # point the plugin's server at a grant that was never made.
        if self._config_orchestrator is None:
            return definitions
        configured = {
            server.name for server in self._config_orchestrator.config.mcp_servers
        }
        selected: list[PluginMCPServerDefinition] = []
        for definition in definitions:
            if definition.source_id not in configured:
                selected.append(definition)
                continue
            plugin = plugins.get(definition.plugin_name)
            self._issues.append(
                PluginConfigIssue(
                    file=definition.config_file,
                    message=(
                        f"Plugin {definition.plugin_name!r} MCP server "
                        f"{definition.source_id!r} was disabled: a configured MCP "
                        "server already uses that name, and the two would share "
                        "credentials. Rename it in the plugin, or remove the "
                        "configured server."
                    ),
                    severity="warning",
                    code=PluginDiagnosticCode.MCP_SERVER_SHADOWED,
                    fatal=False,
                    source_format=None if plugin is None else plugin.source_format,
                    component="mcp_server",
                )
            )
        return tuple(selected)

    def _load_mcp_servers(
        self, plugin: PluginDescriptor
    ) -> tuple[PluginMCPServerDefinition, ...]:
        config_path = plugin.root / "mcp.json"
        if not config_path.exists() and not config_path.is_symlink():
            return ()
        try:
            resolved_config = config_path.resolve(strict=True)
            if (
                not resolved_config.is_relative_to(plugin.root)
                or not resolved_config.is_file()
            ):
                raise ValueError(
                    "mcp.json must resolve to a regular file inside the plugin root"
                )
            raw = json.loads(read_safe(resolved_config, raise_on_error=True).text)
            config = _MCPConfiguration.model_validate(raw)
        except (OSError, ValueError, ValidationError, json.JSONDecodeError) as error:
            self._issues.append(
                PluginConfigIssue(
                    file=config_path,
                    message=f"Failed to load MCP configuration: {error}",
                )
            )
            return ()

        servers: list[PluginMCPServerDefinition] = []
        for source_id, raw_server in config.mcp_servers.items():
            try:
                parsed = _MCP_SERVER_ADAPTER.validate_python(raw_server)
                server = self._to_vibe_mcp_server(plugin, source_id, parsed)
            except (MCPServerAddError, OSError, ValueError, ValidationError) as error:
                self._issues.append(
                    PluginConfigIssue(
                        file=resolved_config,
                        message=f"Failed to load MCP server {source_id!r}: {error}",
                    )
                )
                continue
            if server is None:
                self._issues.append(
                    PluginConfigIssue(
                        file=resolved_config,
                        message=(
                            f"MCP server {source_id!r} uses unsupported transport "
                            f"{parsed.type!r}"
                        ),
                    )
                )
                continue
            private_alias = _private_server_alias(plugin, source_id)
            servers.append(
                PluginMCPServerDefinition(
                    plugin_name=plugin.name,
                    plugin_namespace=plugin.namespace,
                    source_id=source_id,
                    private_alias=private_alias,
                    server=server.model_copy(update={"name": private_alias}),
                    config_file=resolved_config,
                    scope=plugin.scope,
                )
            )
        return tuple(servers)

    @staticmethod
    def _to_vibe_mcp_server(
        plugin: PluginDescriptor,
        source_id: str,
        parsed: _MCPStdioServer | _MCPStreamableHTTPServer | _MCPSSEServer,
    ) -> MCPServer | None:
        private_alias = _private_server_alias(plugin, source_id)
        match parsed:
            case _MCPStdioServer():
                command = _resolve_plugin_command(plugin.root, parsed.command)
                args = [
                    _expand_plugin_variables(value, plugin.root, plugin.data_root)
                    for value in parsed.args
                ]
                env = {
                    name: _expand_plugin_variables(value, plugin.root, plugin.data_root)
                    for name, value in parsed.env.items()
                }
                env["PLUGIN_ROOT"] = str(plugin.root)
                env["PLUGIN_DATA"] = str(plugin.data_root)
                cwd = _resolve_plugin_cwd(plugin, parsed.cwd)
                return MCPStdio(
                    name=private_alias,
                    transport="stdio",
                    command=[command],
                    args=args,
                    env=env,
                    cwd=str(cwd),
                )
            case _MCPStreamableHTTPServer():
                url = normalize_mcp_server_url(parsed.url)
                return MCPStreamableHttp(
                    name=private_alias,
                    transport="streamable-http",
                    url=url,
                    auth=MCPStaticAuth(headers=parsed.headers),
                )
            case _MCPSSEServer():
                return None

    def _load_skills(self, plugin: PluginDescriptor) -> dict[str, SkillInfo]:
        return self._load_skills_from_roots(plugin, (plugin.root / "skills",))

    def _load_skills_from_roots(
        self, plugin: PluginDescriptor, skill_roots: Sequence[Path]
    ) -> dict[str, SkillInfo]:
        return self._load_skills_from_roots_for(
            root=plugin.root,
            scope=plugin.scope,
            source_format=plugin.source_format,
            component_prefix=plugin.component_prefix,
            skill_roots=skill_roots,
        )

    def _load_skills_from_roots_for(
        self,
        *,
        root: Path,
        scope: SkillScope,
        source_format: DetectedPluginFormat,
        component_prefix: str,
        skill_roots: Sequence[Path],
    ) -> dict[str, SkillInfo]:
        skills: dict[str, SkillInfo] = {}
        for skills_dir in skill_roots:
            if not skills_dir.exists() and not skills_dir.is_symlink():
                continue
            try:
                resolved_skills = skills_dir.resolve(strict=True)
                if not resolved_skills.is_relative_to(root):
                    raise ValueError("skills must resolve inside the plugin root")
                if not resolved_skills.is_dir():
                    raise ValueError("skills must resolve to a directory")
                children = sorted(resolved_skills.iterdir(), key=lambda path: path.name)
            except (OSError, ValueError) as error:
                if isinstance(error, OSError):
                    self._had_io_error = True
                self._issues.append(
                    PluginConfigIssue(
                        file=skills_dir,
                        message=f"Failed to load skills: {error}",
                        code="plugin.path.outside_root",
                        fatal=False,
                        source_format=source_format,
                        component="skill",
                    )
                )
                continue

            for skill_dir in children:
                if not skill_dir.is_dir():
                    continue
                skill_path = skill_dir / "SKILL.md"
                try:
                    resolved_skill = skill_path.resolve(strict=True)
                    if not resolved_skill.is_relative_to(root):
                        raise ValueError("SKILL.md must resolve inside the plugin root")
                    if not resolved_skill.is_file():
                        continue
                    skill = self._parse_skill_for(
                        resolved_skill,
                        root=root,
                        scope=scope,
                        source_format=source_format,
                    )
                    expected_name = skill_dir.name
                    source_name = skill.name
                    if source_name != expected_name:
                        raise ValueError(
                            f"skill name {source_name!r} must match directory "
                            f"{expected_name!r}"
                        )
                except (OSError, ValueError, ValidationError, SkillParseError) as error:
                    is_missing_skill_file = (
                        isinstance(error, FileNotFoundError)
                        and not skill_path.exists()
                        and not skill_path.is_symlink()
                    )
                    if not is_missing_skill_file and (
                        isinstance(error, OSError)
                        or isinstance(error.__cause__, OSError)
                    ):
                        self._had_io_error = True
                    if skill_path.exists() or skill_path.is_symlink():
                        self._issues.append(
                            PluginConfigIssue(
                                file=skill_path,
                                message=f"Failed to load: {error}",
                                code="plugin.skill.invalid",
                                fatal=False,
                                source_format=source_format,
                                component="skill",
                            )
                        )
                    continue
                alias = f"{component_prefix}:{source_name}"
                if alias in skills:
                    self._issues.append(
                        PluginConfigIssue(
                            file=resolved_skill,
                            message=f"Duplicate plugin skill alias {alias!r}",
                            code="plugin.skill.collision",
                            fatal=False,
                            source_format=source_format,
                            component="skill",
                        )
                    )
                    continue
                skills[alias] = skill.model_copy(
                    update={"name": alias, "source": SkillSource.PLUGIN}
                )
        return skills

    def _parse_skill(self, path: Path, plugin: PluginDescriptor) -> SkillInfo:
        return self._parse_skill_for(
            path,
            root=plugin.root,
            scope=plugin.scope,
            source_format=plugin.source_format,
        )

    def _parse_skill_for(
        self,
        path: Path,
        *,
        root: Path,
        scope: SkillScope,
        source_format: DetectedPluginFormat,
    ) -> SkillInfo:
        try:
            content = read_safe(path, raise_on_error=True).text
        except OSError as error:
            raise SkillParseError(f"Cannot read file: {error}") from error
        frontmatter, body = parse_skill_markdown(content)
        metadata = SkillMetadata.model_validate(frontmatter)
        try:
            openai_metadata = load_openai_skill_metadata(path, root=root)
        except SkillParseError as error:
            if isinstance(error.__cause__, OSError):
                self._had_io_error = True
            self._issues.append(
                PluginConfigIssue(
                    file=openai_skill_metadata_path(path),
                    message=(
                        "Invalid OpenAI skill metadata; model invocation disabled: "
                        f"{error}"
                    ),
                    code="plugin.skill.openai_metadata_invalid",
                    fatal=False,
                    source_format=source_format,
                    component="skill",
                )
            )
            model_invocable = False
        else:
            model_invocable = (
                openai_metadata is None or openai_metadata.allows_implicit_invocation
            )
        return SkillInfo.from_metadata(
            metadata,
            path,
            self._intern_prompt(body.strip()),
            scope=scope,
            model_invocable=model_invocable,
        )

    def _remove_same_scope_duplicates(
        self, candidates: Sequence[InstalledPlugin]
    ) -> list[InstalledPlugin]:
        by_name: dict[str, list[InstalledPlugin]] = defaultdict(list)
        for candidate in candidates:
            by_name[candidate.descriptor.name].append(candidate)
        selected: list[InstalledPlugin] = []
        for name, matches in by_name.items():
            if len(matches) == 1:
                selected.append(matches[0])
                continue
            for match in matches:
                self._issues.append(
                    PluginConfigIssue(
                        file=match.manifest_path,
                        message=f"Duplicate plugin name {name!r} at the same precedence",
                    )
                )
        return selected

    def _without_library_names(
        self, local: Sequence[InstalledPlugin]
    ) -> list[InstalledPlugin]:
        """A name the user's library lists is the library plugin's, on or off.

        So Work and this machine mean the same plugin by it. A local plugin of
        that name is not loaded and is reported, until it is renamed.
        """
        kept: list[InstalledPlugin] = []
        for candidate in local:
            if candidate.descriptor.name in self._remote_names:
                self._issues.append(
                    PluginConfigIssue(
                        file=candidate.manifest_path,
                        message=(
                            f"Plugin {candidate.descriptor.name!r} is not loaded: "
                            "a plugin in your library has this name. Rename it "
                            "to use it here"
                        ),
                        code="plugin.name.library_owned",
                    )
                )
                continue
            kept.append(candidate)
        return kept

    def _without_builtin_names(
        self, remote: Sequence[InstalledPlugin], builtin: Sequence[InstalledPlugin]
    ) -> list[InstalledPlugin]:
        """A built-in plugin's name stays the built-in's: Vibe's own cannot move."""
        builtin_names = {candidate.descriptor.name for candidate in builtin}
        kept: list[InstalledPlugin] = []
        for candidate in remote:
            if candidate.descriptor.name in builtin_names:
                self._issues.append(
                    PluginConfigIssue(
                        file=candidate.manifest_path,
                        message=(
                            f"Remote plugin {candidate.descriptor.name!r} has the "
                            "name of a built-in plugin and is not loaded"
                        ),
                    )
                )
                continue
            kept.append(candidate)
        return kept

    @staticmethod
    def _select_by_precedence(
        project: Sequence[InstalledPlugin],
        user: Sequence[InstalledPlugin],
        builtin: Sequence[InstalledPlugin] = (),
        remote: Sequence[InstalledPlugin] = (),
    ) -> list[InstalledPlugin]:
        """Project over user over built-in for one name; remote names are their own.

        A remote plugin never shares a name with a local one
        (``_without_library_names``) nor a built-in one (``_without_builtin_names``).
        """
        project_by_name = {
            candidate.descriptor.name: candidate for candidate in project
        }
        user_by_name = {candidate.descriptor.name: candidate for candidate in user}
        builtin_by_name = {
            candidate.descriptor.name: candidate for candidate in builtin
        }
        remote_by_name = {candidate.descriptor.name: candidate for candidate in remote}
        return [
            project_by_name[name]
            if name in project_by_name
            else user_by_name[name]
            if name in user_by_name
            else builtin_by_name[name]
            if name in builtin_by_name
            else remote_by_name[name]
            for name in sorted(
                project_by_name.keys()
                | user_by_name.keys()
                | builtin_by_name.keys()
                | remote_by_name.keys()
            )
        ]

    def _with_status(self, plugins: Sequence[InstalledPlugin]) -> list[InstalledPlugin]:
        config = (
            self._config_orchestrator.config
            if self._config_orchestrator is not None and self._apply_switches
            else None
        )
        on = [
            plugin
            for plugin in plugins
            if config is None or is_plugin_enabled(plugin.descriptor, config)
        ]
        by_namespace: dict[str, list[InstalledPlugin]] = defaultdict(list)
        for plugin in on:
            by_namespace[plugin.descriptor.namespace].append(plugin)
        colliding: set[str] = set()
        for namespace, matches in by_namespace.items():
            if len(matches) == 1:
                continue
            names = ", ".join(sorted(match.descriptor.name for match in matches))
            for match in matches:
                colliding.add(match.descriptor.name)
                self._issues.append(
                    PluginConfigIssue(
                        file=match.manifest_path,
                        message=(
                            f"Plugin namespace {namespace!r} collides between {names}"
                        ),
                    )
                )
        return [
            replace(
                plugin,
                status="disabled"
                if plugin not in on
                else "collides"
                if plugin.descriptor.name in colliding
                else "loaded",
            )
            for plugin in plugins
        ]


NativePluginResolver = PluginResolver


def _compatibility_adapter(
    source_format: DetectedPluginFormat,
) -> PluginFormatAdapter | None:
    match source_format:
        case DetectedPluginFormat.CODEX:
            return CodexPluginAdapter()
        case DetectedPluginFormat.CLAUDE_CODE:
            return ClaudePluginAdapter()
        case DetectedPluginFormat.KIMI_CODE:
            return KimiPluginAdapter()
        case DetectedPluginFormat.OPENCODE:
            return OpenCodePluginAdapter()
        case _:
            return None


def plugin_skill_runtime_path(skill: SkillInfo) -> Path | None:
    value = skill.metadata.get(_RUNTIME_SKILL_PATH_METADATA)
    return Path(value) if value is not None else skill.skill_path


def plugin_skill_translation(skill: SkillInfo) -> Literal["synthetic_skill"] | None:
    value = skill.metadata.get(_SKILL_TRANSLATION_METADATA)
    return "synthetic_skill" if value == "synthetic_skill" else None


def _plugin_log_label(plugin: PluginDescriptor) -> str:
    version = plugin.version or "unversioned"
    return f"{plugin.name}@{version} ({plugin.source_format}, {plugin.scope})"


def _validate_defined_fields[ModelT: BaseModel](
    model: type[ModelT], raw: object
) -> tuple[ModelT, tuple[str, ...]]:
    """Validate the keys of a JSON object that ``model`` defines; name the others.

    Agent Plugins requires a loader to report an unknown top-level manifest field,
    ignore it and keep loading, and the ai.mistral.vibe extension follows the same
    rule. Unknown keys are left out before validation, so a field's Python name
    never stands in for its alias.
    """
    if not isinstance(raw, dict):
        return model.model_validate(raw), ()
    fields = cast(dict[str, object], raw)
    known = {field.alias or name for name, field in model.model_fields.items()}
    unknown = tuple(sorted(key for key in fields if key not in known))
    defined = {key: value for key, value in fields.items() if key in known}
    return model.model_validate(defined), unknown


def _unknown_field_issue(
    file: Path, code: PluginDiagnosticCode, owner: str, field: str
) -> PluginConfigIssue:
    return PluginConfigIssue(
        file=file,
        message=f"Ignored unknown {owner} field {field!r}",
        severity="warning",
        code=code,
        fatal=False,
        source_format=DetectedPluginFormat.AGENT_PLUGINS_1_0,
        component="manifest",
    )


def _render_generated_skill(definition: AdaptedSkill) -> str:
    lines = [
        "---",
        f"name: {json.dumps(definition.source_name)}",
        f"description: {json.dumps(definition.description)}",
    ]
    if definition.allowed_tools:
        lines.append("allowed-tools: " + json.dumps(list(definition.allowed_tools)))
    if not definition.model_invocable:
        lines.append(f"{DISABLE_MODEL_INVOCATION_FIELD}: true")
    lines.extend(["---", "", definition.prompt, ""])
    return "\n".join(lines)


def _reserved_namespaces(scope: SkillScope) -> frozenset[str]:
    """Vibe's own built-in plugin may use ``vibe``; nothing else may."""
    if scope is SkillScope.BUILTIN:
        return _RESERVED_NAMESPACES - {"vibe"}
    return _RESERVED_NAMESPACES


def _typescript_identifier(value: str) -> str:
    return typescript_identifier(value)


def _private_server_alias(plugin: PluginDescriptor, source_id: str) -> str:
    # The plugin root is deliberately absent: a duplicate name is already an
    # error, so the name disambiguates on its own, and hashing the host path
    # would make the alias — and every execution name derived from it — differ
    # between two checkouts of the same plugin.
    identity = f"{plugin.name}\0{source_id}".encode()
    digest = hashlib.blake2s(identity, digest_size=8).hexdigest()
    source = _typescript_identifier(source_id or "server")[:80]
    return f"plugin_{digest}_{source}"


def _resolve_plugin_command(plugin_root: Path, command: str) -> str:
    if command.startswith("./"):
        resolved = (plugin_root / command[2:]).resolve(strict=False)
        if not resolved.is_relative_to(plugin_root):
            raise ValueError("stdio command must resolve inside the plugin root")
        return str(resolved)
    if "/" in command or "\\" in command or command in {".", ".."}:
        raise ValueError("stdio command must be a bare executable or start with './'")
    return command


_INSTALL_KEY_PATTERN = re.compile(r"[0-9a-f]{12}")


def plugin_install_key(installed: Path) -> str:
    """A short name for where a local plugin is installed: keys its data folder."""
    path = str(installed.resolve(strict=False))
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]


def is_plugin_install_key(value: str) -> bool:
    """Whether ``value`` is what ``plugin_install_key`` returns."""
    return _INSTALL_KEY_PATTERN.fullmatch(value) is not None


def _expand_plugin_variables(value: str, plugin_root: Path, data_root: Path) -> str:
    replacements = {
        "${PLUGIN_ROOT}": str(plugin_root),
        "${PLUGIN_DATA}": str(data_root),
    }
    return _PLUGIN_PLACEHOLDER_PATTERN.sub(
        lambda match: replacements[match.group(0)], value
    )


def _validate_http_headers(value: dict[str, str]) -> dict[str, str]:
    normalized_names: set[str] = set()
    for name, header_value in value.items():
        if not _HTTP_HEADER_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"invalid HTTP header name {name!r}")
        normalized_name = name.lower()
        if normalized_name in normalized_names:
            raise ValueError(f"duplicate HTTP header {name!r}")
        normalized_names.add(normalized_name)
        if any(
            character != "\t"
            and (
                ord(character) < _HTTP_HEADER_MIN_VISIBLE
                or ord(character) == _HTTP_HEADER_DELETE
                or ord(character) > _HTTP_HEADER_MAX_BYTE
            )
            for character in header_value
        ):
            raise ValueError(f"invalid HTTP header value for {name!r}")
    return value


def _resolve_plugin_cwd(plugin: PluginDescriptor, value: str | None) -> Path:
    if value is None:
        return plugin.root
    expanded = _expand_plugin_variables(value, plugin.root, plugin.data_root)
    if value.startswith("./"):
        expected_root = plugin.root
        candidate = plugin.root / value[2:]
    elif value == "${PLUGIN_ROOT}" or value.startswith("${PLUGIN_ROOT}/"):
        expected_root = plugin.root
        candidate = Path(expanded)
    elif value == "${PLUGIN_DATA}" or value.startswith("${PLUGIN_DATA}/"):
        expected_root = plugin.data_root
        candidate = Path(expanded)
    else:
        raise ValueError(
            "stdio cwd must start with './', '${PLUGIN_ROOT}', or '${PLUGIN_DATA}'"
        )
    resolved = candidate.resolve(strict=False)
    if not resolved.is_relative_to(expected_root.resolve(strict=False)):
        raise ValueError("stdio cwd resolves outside its declared plugin root")
    return resolved


def _contained_component_file(plugin_root: Path, path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(plugin_root) or not resolved.is_file():
        raise ValueError(
            "component must resolve to a regular file inside the plugin root"
        )
    return resolved


def _contained_component_directory(plugin_root: Path, path: Path) -> Path:
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(plugin_root) or not resolved.is_dir():
        raise ValueError("component must resolve to a directory inside the plugin root")
    return resolved


def _validate_plugin_relative_path(value: str, component: str) -> None:
    if len(value) > _MAX_PLUGIN_COMPONENT_PATH_LENGTH or not value.startswith("./"):
        raise ValueError(
            f"{component} paths must start with './' and be at most 1024 characters"
        )
    relative = PurePosixPath(value[2:])
    if (
        not relative.parts
        or relative.is_absolute()
        or "\\" in value
        or any(part in {"", ".", ".."} for part in relative.parts)
    ):
        raise ValueError(f"{component} paths must be contained POSIX-style paths")


def _validate_contained_library_tree(
    plugin_root: Path, requested_root: Path, resolved_root: Path
) -> None:
    if requested_root.is_symlink():
        raise ValueError("library paths cannot be symbolic links")
    for path in resolved_root.rglob("*"):
        if path.is_symlink():
            raise ValueError("library folders cannot contain symbolic links")
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(plugin_root):
            raise ValueError("library content resolves outside the plugin root")
        if not resolved.is_dir() and not resolved.is_file():
            raise ValueError("library folders can contain only files and directories")


def _validate_contained_knowledge_tree(plugin_root: Path, root: Path) -> None:
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ValueError("knowledge folders cannot contain symbolic links")
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(plugin_root):
            raise ValueError("knowledge content resolves outside the plugin root")
        if not resolved.is_dir() and not resolved.is_file():
            raise ValueError("knowledge folders can contain only files and directories")
