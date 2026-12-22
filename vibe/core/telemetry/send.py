from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field as dataclass_field
from enum import Enum
import math
from types import NoneType, UnionType
from typing import TYPE_CHECKING, Any, Literal, Union, get_args, get_origin
from urllib.parse import urljoin

import httpx2

from vibe import __version__
from vibe.core.config import ProviderConfig, VibeConfigSchema
from vibe.core.config._external_monitoring import is_external_monitoring_disabled
from vibe.core.config.admin_config import AdminConfigOutcome
from vibe.core.platform_auth import (
    AuthTelemetry,
    AuthTelemetryProvider,
    PlatformCredentialFactory,
    PlatformCredentialRequired,
    PlatformCredentialTarget,
)
from vibe.core.platform_auth._mistral import (
    MistralCredentials,
    fetched_for_current_account,
    is_user_principal,
    mistral_credentials,
    resolve_principal,
    resolve_snapshot,
)
from vibe.core.telemetry.build_metadata import build_base_metadata
from vibe.core.telemetry.types import (
    AttachmentKind,
    ExperimentAssignment,
    LaunchContext,
    TelemetryCallType,
    TelemetryRuntime,
)
from vibe.core.utils.shell import ManualShellEnvironment
from vibe.observability.logging import logger
from vibe.utils.api_keys import resolve_api_key
from vibe.utils.http import (
    VibeAsyncHTTPClient,
    build_ssl_context,
    get_server_url_from_api_base,
    get_user_agent,
)

if TYPE_CHECKING:
    from vibe.core.experiments.active import ExperimentSurface
    from vibe.core.experiments.models import ExperimentAttributes
    from vibe.core.skills.models import SkillSource

_DEFAULT_TELEMETRY_BASE_URL = "https://api.mistral.ai"
_DATALAKE_EVENTS_PATH = "/v1/datalake/events"

type SubagentOperation = Literal[
    "list", "list_configs", "spawn", "wait", "send_message", "interrupt", "close"
]
type SubagentOutcome = Literal["success", "failure", "timeout"]
type SubagentProfileSource = Literal["generic", "vibe_profile"]
# What moved the session to another mode: the user, the org config disabling its
# mode, or a move (a worktree) to a folder without its mode. Resuming a session
# whose saved mode is gone is not a move: it starts in the default mode.
type AgentModeTrigger = Literal["user", "org_policy", "agent_unavailable"]

type DrivePathForm = Literal["backslash", "forward_slash", "git_bash"]
type ShellRepeatKind = Literal["exact", "path_respelled"]
type ManualShellStatus = Literal["success", "error", "cancelled"]
type ManualShellErrorType = Literal["nonzero_exit", "timeout", "execution_error"]


@dataclass(frozen=True, slots=True)
class ShellCallQuality:
    """Why a shell call may have been wasted, without its command or output.

    ``drive_path_forms``: the Windows drive spellings the command uses
    (``C:\\``, ``C:/``, ``/c/``). ``is_stderr_discarded``: the command sends
    stderr nowhere or silences PowerShell errors. ``is_output_empty``: nothing
    in stdout and stderr, including notes the runtime adds there (a timeout);
    None for a skipped or cancelled call (``status`` ``skipped``), which may
    never have run. ``is_exit_nonzero``: the command exited with a non-zero
    code, a timeout included (``status`` stays ``success`` for it); None when
    no exit code was reported (a tool error) or the call is skipped. ``repeat_kind`` compares the command with
    every earlier shell call of the same Turn to settle: the same text, or the
    same once drive paths, separators, quotes and spaces are spelled one way.
    """

    command_environment: Literal["unix", "git_bash", "powershell"]
    drive_path_forms: tuple[DrivePathForm, ...]
    is_stderr_discarded: bool
    is_output_empty: bool | None
    is_exit_nonzero: bool | None
    repeat_kind: ShellRepeatKind | None


@dataclass(frozen=True, slots=True)
class SkillCounts:
    """``load_failures`` counts one per file and problem, as /skills lists them."""

    loaded: int
    load_failures: int
    by_source: Mapping[str, int]


@dataclass(frozen=True, slots=True)
class ClientHookCounts:
    """Per-type and failure-policy counts of client-callback hooks."""

    by_type: Mapping[str, int] = dataclass_field(default_factory=dict)
    strict: int = 0
    fail_open: int = 0


type ConfigValue = bool | int | float | str | None


def config_snapshot(config: VibeConfigSchema) -> dict[str, ConfigValue]:
    """The live bool, number and enum settings; strings and lists can hold PII."""
    snapshot: dict[str, ConfigValue] = {}
    for name, field in type(config).model_fields.items():
        if field.deprecated or not _is_safe_config_type(field.annotation):
            continue
        value = getattr(config, name)
        if isinstance(value, Enum):
            value = value.value
        # JSON has no inf or nan: one would drop the whole event.
        if isinstance(value, float) and not math.isfinite(value):
            value = None
        snapshot[name] = value
    return snapshot


def _is_safe_config_type(annotation: Any) -> bool:
    if get_origin(annotation) in {Union, UnionType}:
        return all(_is_safe_config_type(arg) for arg in get_args(annotation))
    if annotation is NoneType:
        return True
    return isinstance(annotation, type) and issubclass(
        annotation, (bool, int, float, Enum)
    )


def get_mistral_provider_and_api_key(
    config: VibeConfigSchema,
) -> tuple[ProviderConfig, str] | None:
    """Resolve a Mistral provider and its API key, or None.

    Prefers the active provider when it is a Mistral provider; otherwise
    falls back to the first configured Mistral provider. Returns a key
    only when a Mistral provider is found, to avoid leaking third-party
    credentials to Mistral-controlled endpoints (telemetry, A/B test
    evaluation, ...).
    """
    try:
        provider = config.get_mistral_provider()
    except Exception:
        return None
    if provider is None:
        return None
    env_var = provider.api_key_env_var
    api_key = resolve_api_key(env_var)
    if api_key is None:
        return None
    return provider, api_key


def mistral_credential_cache_key(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
) -> str | None:
    """Stable, anonymous cache key for the Mistral credential and tenant.

    The shared key for managed config, experiment eval, and model catalog:
    the credential's principal (the hashed API key, or the user and tenant).
    None means no credential or no known principal, so the caller has no
    entry to read or write. Never refreshes nor reaches the network.
    """
    mistral = mistral_credentials(config, credentials)
    if mistral is None:
        return None
    return mistral.cached_principal()


async def resolve_credential_cache_key(
    config: VibeConfigSchema, credentials: PlatformCredentialFactory | None = None
) -> str | None:
    """The principal a fetch starts under, resolving the credential when it is
    not known yet (a token refresh, a tenant discovery).

    Pass it to the store as ``fetched_for``: a user token's principal, unlike
    an API key's, does not name the material a request carried, so the store
    keeps only a response fetched for the account still signed in. ``None``
    when it cannot be resolved in time (fetch, but cache nothing).
    """
    mistral = mistral_credentials(config, credentials)
    if mistral is None:
        return None
    return await resolve_principal(mistral)


def credential_cache_key_is_current(
    fetched_for: str,
    config: VibeConfigSchema | None = None,
    credentials: PlatformCredentialFactory | None = None,
) -> bool:
    """``fetched_for_current_account`` for a fetch that holds the config."""
    mistral = mistral_credentials(config, credentials) if config is not None else None
    if mistral is None:
        return not is_user_principal(fetched_for)
    return fetched_for_current_account(mistral.credentials, fetched_for)


def _subagent_depth(caller_agent_path: str) -> int:
    """Depth of the subagent level an operation acts on: the caller's depth + 1.

    Agent paths are absolute (``/root``, ``/root/research``), so the number of
    segments is the caller's depth (root = 0) plus one.
    """
    segments = [segment for segment in caller_agent_path.split("/") if segment]
    if not caller_agent_path.startswith("/") or not segments:
        raise ValueError(f"not an absolute agent path: {caller_agent_path!r}")
    return len(segments)


def send_unified_subagent_tool_call_finished(
    client: TelemetryClient,
    *,
    operation: SubagentOperation,
    outcome: SubagentOutcome,
    model: str,
    caller_agent_path: str,
    profile_source: SubagentProfileSource | None = None,
    message_id: str | None = None,
) -> None:
    """Record one terminal Unified subagent operation without user content.

    Stateful subagent effects are produced by Harness Core rather than the
    legacy ``ResolvedToolCall`` path. Keep their analytics on the existing
    tool-finished event while exposing only the approved low-cardinality
    dimensions. In particular, never add agent names, child IDs, prompts,
    paths, or error messages here: ``caller_agent_path`` is reduced to the
    ``subagent_depth`` integer and never emitted.
    """
    core_operation = "stop" if operation == "close" else operation
    payload: dict[str, Any] = {
        # An analytics key, not a wire name: Core's tools are now `agents.*`,
        # but this keeps the pre-rename `subagent.<op>` spelling on purpose so
        # dashboards built on it stay continuous. Do not rename it.
        "tool_name": f"subagent.{core_operation}",
        "status": "success" if outcome == "success" else "failure",
        "decision": None,
        "approval_type": None,
        "agent_profile_name": None,
        "model": model,
        "nb_files_created": 0,
        "nb_files_modified": 0,
        "file_extension": None,
        "message_id": message_id,
        "subagent_operation": operation,
        "subagent_outcome": outcome,
        "subagent_depth": _subagent_depth(caller_agent_path),
    }
    if profile_source is not None:
        payload["subagent_profile_source"] = profile_source
    client.send_telemetry_event("vibe.tool_call_finished", payload)


def send_unified_tool_call_finished(  # noqa: PLR0913
    client: TelemetryClient,
    *,
    tool_name: str,
    status: Literal["success", "failure", "skipped"],
    model: str,
    agent_profile_name: str | None,
    approval_policy: str | None = None,
    nb_files_created: int = 0,
    nb_files_modified: int = 0,
    file_extension: str | None = None,
    message_id: str | None = None,
    decision: Literal["execute", "skip"] | None = None,
    approval_type: Literal["always", "never", "ask"] | None = None,
    approval_source: Literal["config", "smart", "user", "bypass", "never"]
    | None = None,
    error_code: str | None = None,
    error_reason: str | None = None,
    shell_call: ShellCallQuality | None = None,
    approval_reason: str | None = None,
    grant_scope_kind: str | None = None,
    session_id: str | None = None,
    parent_session_id: str | None = None,
    skill_source: SkillSource | None = None,
    skill_id: str | None = None,
) -> None:
    """Record a terminal Unified tool call, excluding subagent operations.

    The harness runs tool calls in Core, so they never pass through the legacy
    ``ResolvedToolCall`` path. Hand-build the ``vibe.tool_call_finished``
    payload with the legacy loop's property names, sourcing name/status/file
    counts from the reconciled effect and ``decision``/``approval_type``/
    ``approval_source`` from the effect state. A shell call adds
    ``shell_call``'s fields; never its command or output. ``approval_reason``
    says why the call ran, was blocked or reached the user, and
    ``grant_scope_kind`` which kind of remembered answer let it run
    (``GrantScopeKind`` values, comma-joined when several; ``exact_call`` when
    the Runtime remembered the exact call): enums only, never the call's
    arguments. A skill load also names how the skill was installed and, for a
    shared skill, its registry id; never the skill's name.
    """
    payload: dict[str, Any] = {
        "tool_name": tool_name,
        "status": status,
        "decision": decision,
        "approval_type": approval_type,
        "approval_source": approval_source,
        "agent_profile_name": agent_profile_name,
        "approval_policy": approval_policy,
        "model": model,
        "nb_files_created": nb_files_created,
        "nb_files_modified": nb_files_modified,
        "file_extension": file_extension,
        "message_id": message_id,
        "error_code": error_code,
        "error_reason": error_reason,
        "approval_reason": approval_reason,
        "grant_scope_kind": grant_scope_kind,
    }
    if shell_call is not None:
        payload |= {
            "command_environment": shell_call.command_environment,
            "drive_path_forms": list(shell_call.drive_path_forms),
            "is_stderr_discarded": shell_call.is_stderr_discarded,
            "is_output_empty": shell_call.is_output_empty,
            "is_exit_nonzero": shell_call.is_exit_nonzero,
            "repeat_kind": shell_call.repeat_kind,
        }
    if skill_source is not None:
        payload["skill_source"] = skill_source.value
    if skill_id is not None:
        payload["skill_id"] = skill_id
    if session_id is not None:
        payload["session_id"] = session_id
        payload["parent_session_id"] = parent_session_id
    client.send_telemetry_event("vibe.tool_call_finished", payload)


class TelemetryClient:  # noqa: PLR0904 - one typed send_* method per event
    def __init__(
        self,
        config_getter: Callable[[], VibeConfigSchema],
        session_id_getter: Callable[[], str | None] | None = None,
        parent_session_id_getter: Callable[[], str | None] | None = None,
        launch_context: LaunchContext | None = None,
        experiments_getter: Callable[[], list[ExperimentAssignment]] | None = None,
        user_plan_getter: Callable[[], str | None] | None = None,
        experiment_attributes_getter: (
            Callable[[], ExperimentAttributes | None] | None
        ) = None,
        harness_backend: ExperimentSurface | None = None,
        runtime: TelemetryRuntime | None = None,
        credentials: PlatformCredentialFactory | None = None,
    ) -> None:
        self._config_getter = config_getter
        self._credentials = credentials
        self._session_id_getter = session_id_getter
        self._parent_session_id_getter = parent_session_id_getter
        self._launch_context = launch_context
        self._experiments_getter = experiments_getter
        self._user_plan_getter = user_plan_getter
        self._experiment_attributes_getter = experiment_attributes_getter
        self._harness_backend = harness_backend
        self._runtime: TelemetryRuntime | None = runtime
        self._client: VibeAsyncHTTPClient | None = None
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self.last_correlation_id: str | None = None

    def _get_telemetry_url(self, api_base: str) -> str:
        base = get_server_url_from_api_base(api_base) or _DEFAULT_TELEMETRY_BASE_URL
        return urljoin(base.rstrip("/"), _DATALAKE_EVENTS_PATH)

    def _mistral(self) -> MistralCredentials | None:
        return mistral_credentials(self._config_getter(), self._credentials)

    def _is_enabled(self) -> bool:
        if is_external_monitoring_disabled():
            return False
        try:
            return self._config_getter().enable_telemetry
        except Exception:
            return False

    def is_active(self) -> bool:
        return self._is_enabled() and self._mistral() is not None

    def current_auth_telemetry(self) -> AuthTelemetry | None:
        """Current non-secret auth metadata when telemetry is enabled and active."""
        if not self._is_enabled():
            return None
        mistral = self._mistral()
        if mistral is None:
            return None
        return self._resolve_auth_telemetry(mistral)

    def has_oidc_credential(self) -> bool:
        """Whether telemetry is active and currently backed by an OIDC credential."""
        auth = self.current_auth_telemetry()
        return auth is not None and auth.auth_mechanism == "oidc"

    def _resolve_auth_telemetry(
        self, mistral: MistralCredentials
    ) -> AuthTelemetry | None:
        if not isinstance(mistral.credentials, AuthTelemetryProvider):
            return None
        try:
            return mistral.credentials.auth_telemetry()
        except Exception:
            return None

    @property
    def client(self) -> VibeAsyncHTTPClient:
        if self._client is None:
            self._client = VibeAsyncHTTPClient(
                timeout=httpx2.Timeout(5.0),
                limits=httpx2.Limits(max_keepalive_connections=5, max_connections=10),
                verify=build_ssl_context(),
            )
        return self._client

    @property
    def session_id(self) -> str | None:
        if self._session_id_getter is None:
            return None
        return self._session_id_getter()

    @property
    def parent_session_id(self) -> str | None:
        if self._parent_session_id_getter is None:
            return None
        return self._parent_session_id_getter()

    @property
    def user_plan(self) -> str | None:
        if self._user_plan_getter is None:
            return None
        return self._user_plan_getter()

    def build_client_event_metadata(
        self, *, auth_telemetry: AuthTelemetry | None = None
    ) -> dict[str, Any]:
        experiment_assignments = (
            self._experiments_getter() if self._experiments_getter is not None else None
        )
        attributes = (
            self._experiment_attributes_getter()
            if self._experiment_attributes_getter is not None
            else None
        )
        return build_base_metadata(
            launch_context=self._launch_context,
            session_id=self.session_id,
            parent_session_id=self.parent_session_id,
            experiment_assignments=experiment_assignments,
            user_plan=self.user_plan,
            experiment_attributes=(
                # mode="json" so nested enums (harness, terminal_emulator)
                # serialize to their string values, matching the top-level fields
                # and keeping the payload/logs free of Python enum reprs.
                attributes.model_dump(mode="json", exclude_none=True)
                if attributes
                else None
            ),
            harness_backend=self._harness_backend,
            runtime=self._runtime,
            auth_mechanism=(
                auth_telemetry.auth_mechanism if auth_telemetry is not None else None
            ),
            auth_mechanism_source=(
                auth_telemetry.auth_mechanism_source
                if auth_telemetry is not None
                else None
            ),
            credential_source=(
                auth_telemetry.credential_source if auth_telemetry is not None else None
            ),
        )

    def send_telemetry_event(
        self,
        event_name: str,
        properties: dict[str, Any],
        *,
        correlation_id: str | None = None,
    ) -> None:
        if not self._is_enabled():
            return
        mistral = self._mistral()
        if mistral is None:
            return
        credentials = mistral.credentials
        telemetry_url = self._get_telemetry_url(mistral.provider.api_base)
        user_agent = get_user_agent(mistral.provider.backend)
        auth_telemetry = self._resolve_auth_telemetry(mistral)
        properties = (
            self.build_client_event_metadata(auth_telemetry=auth_telemetry) | properties
        )
        logger.debug(
            "telemetry event=%s properties=%s correlation_id=%s",
            event_name,
            properties,
            correlation_id,
        )

        payload: dict[str, Any] = {"event": event_name, "properties": properties}
        if correlation_id:
            payload["correlation_id"] = correlation_id

        async def _send() -> None:
            try:
                # Bound credential resolution (a token refresh) too.
                async with asyncio.timeout(5):
                    snapshot = await resolve_snapshot(credentials, telemetry_url)
                    if isinstance(snapshot, PlatformCredentialRequired):
                        return
                    extra: dict[str, Any] = (
                        {}
                        if snapshot.follows_redirects
                        else {"follow_redirects": False}
                    )
                    response = await self.client.post(
                        telemetry_url,
                        json=payload,
                        headers={
                            "Content-Type": "application/json",
                            **snapshot.headers,
                            "User-Agent": user_agent,
                        },
                        **extra,
                    )
                    if response.status_code == httpx2.codes.UNAUTHORIZED:
                        await credentials.reject(
                            PlatformCredentialTarget(telemetry_url),
                            observed=snapshot.identity,
                            reason="http_unauthorized",
                        )
            except Exception:
                pass  # Silently swallow all exceptions for fire-and-forget telemetry

        task = asyncio.create_task(_send())
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    async def aclose(self) -> None:
        try:
            if self._pending_tasks:
                await asyncio.gather(*self._pending_tasks, return_exceptions=True)
        except BaseException:
            pending = [t for t in list(self._pending_tasks) if not t.done()]
            for task in pending:
                task.cancel()
            if pending:
                with suppress(BaseException):
                    await asyncio.gather(*pending, return_exceptions=True)
            raise
        finally:
            if self._client is not None:
                client = self._client
                self._client = None
                with suppress(Exception):
                    await client.aclose()

    def send_auto_compact_triggered(
        self,
        *,
        nb_context_tokens_before: int,
        auto_compact_threshold: int,
        status: Literal["success", "failure", "cancelled"],
        session_id: str | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        payload = {
            "nb_context_tokens_before": nb_context_tokens_before,
            "auto_compact_threshold": auto_compact_threshold,
            "status": status,
        }
        if session_id is not None:
            payload["session_id"] = session_id
            payload["parent_session_id"] = parent_session_id
        self.send_telemetry_event("vibe.auto_compact_triggered", payload)

    def send_compaction_failed(
        self,
        *,
        reason: Literal["tool_call", "empty_summary"],
        session_id: str | None = None,
        parent_session_id: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"reason": reason}
        if session_id is not None:
            payload["session_id"] = session_id
            payload["parent_session_id"] = parent_session_id
        self.send_telemetry_event("vibe.compaction_failed", payload)

    def send_new_session(  # noqa: PLR0913 - one keyword per event property
        self,
        has_agents_md: bool,
        skills: SkillCounts,
        nb_mcp_servers: int,
        nb_models: int,
        *,
        has_outside_workdir_deny: bool,
        nb_post_agent_scoped_hooks: int,
        nb_post_agent_main_hooks: int,
        nb_hooks_by_type: Mapping[str, int] | None = None,
        client_hooks: ClientHookCounts | None = None,
        started_by_session_id: str | None = None,
        start_link: Literal["attached", "detached"] | None = None,
    ) -> None:
        lc = self._launch_context
        hooks_counts = client_hooks or ClientHookCounts()
        payload = {
            "has_agents_md": has_agents_md,
            "nb_skills": skills.loaded,
            "nb_skill_load_failures": skills.load_failures,
            **{
                f"nb_skills_{source}": count
                for source, count in skills.by_source.items()
            },
            "nb_mcp_servers": nb_mcp_servers,
            "nb_models": nb_models,
            "has_outside_workdir_deny": has_outside_workdir_deny,
            "nb_post_agent_scoped_hooks": nb_post_agent_scoped_hooks,
            "nb_post_agent_main_hooks": nb_post_agent_main_hooks,
            # One count per hook type (``nb_hooks_pre_tool``...), plugins and
            # client hooks included.
            **{
                f"nb_hooks_{hook_type}": count
                for hook_type, count in (nb_hooks_by_type or {}).items()
            },
            **{
                f"nb_client_hooks_{hook_type}": count
                for hook_type, count in hooks_counts.by_type.items()
            },
            "nb_client_hooks_strict": hooks_counts.strict,
            "nb_client_hooks_fail_open": hooks_counts.fail_open,
            "entrypoint": lc.agent_entrypoint if lc else "unknown",
            "host_kind": "local",
            "version": __version__,
            "client_name": lc.client_name if lc else None,
            "client_version": lc.client_version if lc else None,
            "terminal_emulator": (
                lc.terminal_emulator.value
                if lc and lc.terminal_emulator is not None
                else None
            ),
            "config": config_snapshot(self._config_getter()),
        }
        if start_link is not None:
            payload["started_by_session_id"] = started_by_session_id
            payload["start_link"] = start_link
        self.send_telemetry_event("vibe.new_session", payload)

    def send_session_closed(self, *, reason: str) -> None:
        # ``exit``, ``clear``, ``other`` or ``client_disconnected``.
        self.send_telemetry_event("vibe.session_closed", {"reason": reason})

    def send_config_updated(
        self, *, fields: list[str], target_layers: list[str]
    ) -> None:
        # Field names only: values and the client's free-text reason can hold PII.
        payload = {"fields": fields, "target_layers": target_layers}
        self.send_telemetry_event("vibe.config.updated", payload)

    def send_agent_mode_selected(
        self, *, from_agent: str, to_agent: str, trigger: AgentModeTrigger
    ) -> None:
        """Record the session moving from one agent to another."""
        payload = {"from_agent": from_agent, "to_agent": to_agent, "trigger": trigger}
        self.send_telemetry_event("vibe.agent_mode.selected", payload)

    def send_approval_policy_selected(
        self, *, from_policy: str, to_policy: str, trigger: AgentModeTrigger
    ) -> None:
        """Record the session moving from one approval policy to another."""
        payload = {
            "from_policy": from_policy,
            "to_policy": to_policy,
            "trigger": trigger,
        }
        self.send_telemetry_event("vibe.approval_policy.selected", payload)

    def send_tool_approval_resolved(  # noqa: PLR0913 - one keyword per event property
        self,
        *,
        tool_name: str,
        decision: str,
        path_scope: str | None,
        agent_profile_name: str | None,
        approval_policy: str | None,
        wait_ms: int,
        is_subagent: bool,
        has_feedback: bool,
        message_id: str | None,
        prompt_source: str | None = None,
        has_remember_option: bool | None = None,
        grant_scope_kind: str | None = None,
        classifier_risk_level: str | None = None,
    ) -> None:
        """Record the user's answer to one tool approval prompt.

        ``vibe.tool_call_finished`` sees only whether the call ran: not how far
        an approval reaches (once, session, permanently, path scope), a turn
        the answer cancelled, or how long the user took. ``has_feedback`` stands
        for the free-text reason, which is never sent. ``agent_profile_name`` and
        ``approval_policy`` are None for a subagent's prompt, which runs under
        the subagent's profile. ``prompt_source`` is why the gate asked,
        ``has_remember_option`` whether the prompt offered an answer that outlives the
        call, ``grant_scope_kind`` the kind of call a remembering answer covers
        (``GrantScopeKind`` values, comma-joined when several), and
        ``classifier_risk_level`` the smart approve classifier's level when it
        ran: enums only.
        """
        payload = {
            "tool_name": tool_name,
            "decision": decision,
            "path_scope": path_scope,
            "agent_profile_name": agent_profile_name,
            "approval_policy": approval_policy,
            "wait_ms": wait_ms,
            "is_subagent": is_subagent,
            "has_feedback": has_feedback,
            "message_id": message_id,
            "prompt_source": prompt_source,
            "has_remember_option": has_remember_option,
            "grant_scope_kind": grant_scope_kind,
            "classifier_risk_level": classifier_risk_level,
        }
        self.send_telemetry_event("vibe.tool_approval.resolved", payload)

    def send_tool_approval_list_viewed(
        self, *, session_count: int, permanent_count: int
    ) -> None:
        """Record that the remembered-approvals list was opened."""
        self.send_telemetry_event(
            "vibe.tool_approval.list.viewed",
            {"session_count": session_count, "permanent_count": permanent_count},
        )

    def send_tool_approval_revoked(
        self,
        *,
        target: str,
        lifetime: str | None,
        revoked_count: int,
        failed_count: int,
        scope_kinds: list[str],
        failure_reason: str | None,
    ) -> None:
        """Record one request to revoke remembered approvals.

        Scope kinds only: a scope's subject names commands and paths.
        """
        self.send_telemetry_event(
            "vibe.tool_approval.revoked",
            {
                "target": target,
                "lifetime": lifetime,
                "revoked_count": revoked_count,
                "failed_count": failed_count,
                "scope_kinds": scope_kinds,
                "failure_reason": failure_reason,
            },
        )

    def send_turn_failed(
        self, *, error_code: str | None, http_status: int | None, message_id: str | None
    ) -> None:
        payload = {
            "error_code": error_code,
            "http_status": http_status,
            "message_id": message_id,
        }
        self.send_telemetry_event("vibe.turn.failed", payload)

    def send_remote_plugins_sync_done(
        self,
        *,
        status: str,
        error_type: str | None,
        skip_reason: str | None,
        trigger: str,
        listed_count: int,
        enabled_count: int,
        downloaded_count: int,
        failed_count: int,
        duration_ms: int,
    ) -> None:
        """One sync of the user's plugin library (``vibe.core.plugins.remote``).

        Counts and codes only: plugin names, ids and messages stay out.
        """
        payload = {
            "status": status,
            "error_type": error_type,
            "skip_reason": skip_reason,
            "trigger": trigger,
            "listed_count": listed_count,
            "enabled_count": enabled_count,
            "downloaded_count": downloaded_count,
            "failed_count": failed_count,
            "duration_ms": duration_ms,
        }
        self.send_telemetry_event("vibe.remote_plugins.sync.done", payload)

    def send_hook_triggered(
        self,
        *,
        hook_type: str,
        from_plugin: bool,
        from_client: bool = False,
        outcome: Literal["allow", "deny", "rewrite", "timeout", "malformed", "error"]
        | None = None,
        on_error: Literal["allow", "block"] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"hook_type": hook_type, "from_plugin": from_plugin}
        if from_client:
            payload["from_client"] = True
        if outcome is not None:
            payload["outcome"] = outcome
        if on_error is not None:
            payload["on_error"] = on_error
        self.send_telemetry_event("vibe.hook.triggered", payload)

    def send_admin_config_applied(
        self,
        *,
        outcome: AdminConfigOutcome,
        enforced_keys: list[str] | None = None,
        error: str | None = None,
    ) -> None:
        payload: dict[str, Any] = {"outcome": outcome.value}
        if enforced_keys is not None:
            payload["nb_enforced_fields"] = len(enforced_keys)
        if error is not None:
            payload["has_error"] = True
        self.send_telemetry_event("vibe.admin_config_applied", payload)

    def send_onboarding_api_key_added(self, *, custom_domain: bool = False) -> None:
        self.send_telemetry_event(
            "vibe.onboarding_api_key_added",
            {"version": __version__, "custom_domain": custom_domain},
        )

    def send_request_sent(
        self,
        *,
        model: str,
        nb_context_chars: int,
        nb_context_messages: int,
        nb_prompt_chars: int,
        call_type: TelemetryCallType,
        reasoning_effort: str,
        message_id: str | None = None,
        attachment_counts: dict[AttachmentKind, int] | None = None,
    ) -> None:
        payload = {
            "model": model,
            "reasoning_effort": reasoning_effort,
            "nb_context_chars": nb_context_chars,
            "nb_context_messages": nb_context_messages,
            "nb_prompt_chars": nb_prompt_chars,
            "call_source": "vibe_code",
            "call_type": call_type,
            "message_id": message_id,
            "attachment_counts": {
                kind.value: count
                for kind, count in (attachment_counts or {}).items()
                if count > 0
            },
        }
        self.send_telemetry_event("vibe.request_sent", payload)

    def send_tool_call_detected(
        self,
        *,
        model: str,
        backend: str,
        api_style: str,
        call_type: TelemetryCallType,
        reasons: list[str],
        nb_unusable_attempts: int,
        nb_dropped_tool_calls: int,
        status: Literal["success", "error"],
        message_id: str | None = None,
    ) -> None:
        """Record one model request whose responses broke the tool call contract.

        Sent once per request, when it ends, and only when the runtime had to
        repair at least one response. Carries counts and closed values only:
        never tool names, arguments, or response text.
        """
        payload = {
            "model": model,
            "backend": backend,
            "api_style": api_style,
            "call_source": "vibe_code",
            "call_type": call_type,
            "message_id": message_id,
            "reasons": reasons,
            "nb_unusable_attempts": nb_unusable_attempts,
            "nb_dropped_tool_calls": nb_dropped_tool_calls,
            "status": status,
        }
        self.send_telemetry_event("vibe.tool_call.detected", payload)

    def send_ready(
        self,
        *,
        init_duration_ms: int,
        startup_properties: dict[str, int | str] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"init_duration_ms": init_duration_ms}
        if startup_properties:
            payload.update(startup_properties)
        self.send_telemetry_event("vibe.ready", payload)

    def send_user_rating_feedback(self, rating: int, model: str) -> None:
        self.send_telemetry_event(
            "vibe.user_rating_feedback",
            {"rating": rating, "version": __version__, "model": model},
            correlation_id=self.last_correlation_id,
        )

    def send_manual_shell_done(
        self,
        *,
        status: ManualShellStatus,
        is_exit_nonzero: bool | None,
        command_environment: ManualShellEnvironment,
        duration_ms: int,
        error_type: ManualShellErrorType | None = None,
    ) -> None:
        """Record one human-initiated `!` shell command at terminal settlement.

        Carries closed enums and timing only: never command text, stdout/stderr,
        working directory, or error messages.
        """
        payload: dict[str, Any] = {
            "command_kind": "manual_shell",
            "status": status,
            "is_exit_nonzero": is_exit_nonzero,
            "command_environment": command_environment,
            "duration_ms": duration_ms,
        }
        if error_type is not None:
            payload["error_type"] = error_type
        self.send_telemetry_event("vibe.command.done", payload)

    def send_oidc_token_store_fallback(
        self,
        *,
        token_store: str,
        fallback_reason: str | None = None,
        trigger: Literal["refresh"] = "refresh",
    ) -> None:
        """Record an OIDC token refresh falling back to a non-keyring store.

        Carries closed-vocabulary dimensions only: never tokens, file paths,
        or raw backend error messages.
        """
        payload: dict[str, Any] = {
            "token_store": token_store,
            "trigger": trigger,
            "metadata": {},
        }
        if fallback_reason is not None:
            payload["fallback_reason"] = fallback_reason
        self.send_telemetry_event("vibe.oidc_token_store.fallback", payload)

    def send_oidc_refresh_rejected(
        self,
        *,
        error_code: Literal["invalid_grant"] = "invalid_grant",
        token_store: str,
        hours_since_last_refresh: float | None = None,
    ) -> None:
        """Record an OIDC refresh token permanently rejected by the IdP.

        Carries closed-vocabulary dimensions and rounded hours since the last
        token refresh only: never tokens, file paths, user identifiers, or raw
        IdP error strings.
        """
        payload: dict[str, Any] = {
            "error_code": error_code,
            "token_store": token_store,
            "metadata": {},
        }
        if hours_since_last_refresh is not None:
            payload["hours_since_last_refresh"] = hours_since_last_refresh
        self.send_telemetry_event("vibe.oidc_refresh.rejected", payload)
