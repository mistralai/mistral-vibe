"""The modules the shared app server imports in the background soon after it
serves, instead of the first time a session needs them (VIBE-6873).

An update replaces the files of the install the shared server runs from while
it keeps serving the windows it has (``InstallWatch``). A module it imports
after that comes from the new version and may not match the old modules
already loaded: Sentry VIBE-ACP-1EC is a lazy import of
``_subagent_permissions`` that failed in a 3.2.0 process running over 3.2.1
files, so every new session failed. A shared server lives longer and serves
more windows than a private one, so it imports them while nothing has
replaced them yet. The per-version install (VIBE-6432) is the real fix.

``EAGER_IMPORTS`` lists every module that the app server's packages import
inside a function, on every platform; ``PLATFORM_EAGER_IMPORTS`` those of one
platform; ``NOT_EAGER`` the ones left lazy, with the reason.
``tests/app_server/test_eager_imports.py`` fails when a lazy import is in
none of them.

The thread shares the interpreter with the event loop. While it imports a
module, a request that needs the same module waits for that import to finish,
up to about 0.5 s (the MCP SDK). If a session and the thread import two
mutually dependent modules at the same instant, Python raises
``_DeadlockError`` in one of them: the thread skips that module, and a session
start that hits it fails once and works when retried.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
import contextlib
import importlib
import sys
import threading
import time

from vibe.core.paths import DEFAULT_TOOL_DIR
from vibe.observability.logging import logger

# Long enough for the window that started the server to open its session.
EAGER_IMPORT_DELAY_S = 5.0

# The guard sees ``import`` statements, and resolves a name a package serves
# through ``__getattr__`` to the submodule its table names. Any other
# ``importlib.import_module`` load is missed: the builtin tools, which the
# tool manager finds by file name, are listed by ``builtin_tool_modules``.
EAGER_IMPORTS: tuple[str, ...] = (
    "brotli",
    "charset_normalizer",
    "croniter",
    "cryptography.exceptions",
    "cryptography.hazmat.primitives.ciphers.aead",
    "dateutil.tz",
    "dotenv",
    "dotenv.variables",
    "git",
    "git.exc",
    "git.refs.symbolic",
    "google.auth",
    "google.auth.exceptions",
    "google.auth.transport.requests",
    "httpx2",
    "jsonschema",
    "jsonschema.exceptions",
    "keyring.errors",
    "mcp",
    "mcp.client.auth",
    "mcp.client.stdio",
    "mcp.client.streamable_http",
    "mcp.shared.auth",
    "mcp.types",
    "mcp.types.version",
    "mistralai.client",
    "mistralai.client.errors",
    "mistralai.client.models",
    "mistralai.vibe.harness._project_instructions",
    "mistralai_vibe_local_harness",
    "mistralai_vibe_local_harness.protocol",
    "mistralai_vibe_local_harness.session_api.app_server.session.models",
    "mistralai_vibe_local_harness.session_api.app_server.session.models.callbacks",
    "mistralai_vibe_local_harness.session_api.app_server.session.procedures",
    "mistralai_vibe_local_harness.session_api.app_server.session.transport",
    "mistralai_vibe_local_harness.session_api.session_values",
    "mistralai_vibe_local_harness.session_protocol",
    "mistralai_vibe_local_harness.vibe",
    "mistralai_vibe_local_harness.vibe._history",
    "mistralai_vibe_local_harness.vibe._mcp_apps",
    "mistralai_vibe_local_harness.vibe._mcp_models",
    "mistralai_vibe_local_harness.vibe._mcp_naming",
    "mistralai_vibe_local_harness.vibe._mcp_runtime",
    "mistralai_vibe_local_harness.vibe._mcp_sampling",
    "mistralai_vibe_local_harness.vibe._mcp_transport",
    "mistralai_vibe_local_harness.vibe._permissions",
    "mistralai_vibe_local_harness.vibe._session_api_content",
    "mistralai_vibe_local_harness.vibe._session_api_entries",
    "mistralai_vibe_local_harness.vibe._session_api_state",
    "mistralai_vibe_local_harness.vibe._session_api_transport",
    "mistralai_vibe_local_harness.vibe._subagents._configuration",
    "mistralai_vibe_local_harness.vibe.adapters.generic._anthropic",
    "mistralai_vibe_local_harness.vibe.adapters.generic._bedrock",
    "mistralai_vibe_local_harness.vibe.adapters.generic._openai_responses",
    "mistralai_vibe_local_harness.vibe.adapters.generic._vertex",
    "mistralai_vibe_local_harness.vibe.completion_profile",
    "mistralai_vibe_local_harness.vibe.plugins",
    "pydantic",
    "referencing",
    "referencing.exceptions",
    "requests",
    "sentry_sdk",
    "sentry_sdk.envelope",
    "sentry_sdk.integrations.asyncio",
    "sentry_sdk.integrations.logging",
    "sentry_sdk.transport",
    "setproctitle",
    "tomlkit",
    "tomlkit.items",
    "vibe",
    "vibe._experimental_harness",
    "vibe._open_files",
    "vibe._thread_stack",
    "vibe.app_server._agent_socket",
    "vibe.app_server._agents_md_hooks",
    "vibe.app_server._cached_layers",
    "vibe.app_server._completion_attribution",
    "vibe.app_server._completion_facts",
    "vibe.app_server._config_introspect",
    "vibe.app_server._context_breakdown",
    "vibe.app_server._credential_selection",
    "vibe.app_server._cut_session_reader",
    "vibe.app_server._gc_tuning",
    "vibe.app_server._hook_compile",
    "vibe.app_server._local_mcp_tools",
    "vibe.app_server._local_plugins_controller",
    "vibe.app_server._local_projects",
    "vibe.app_server._local_skills_controller",
    "vibe.app_server._loop_preview",
    "vibe.app_server._mcp_paths",
    "vibe.app_server._model",
    "vibe.app_server._platform_credential_headers",
    "vibe.app_server._platform_credential_lenders",
    "vibe.app_server._platform_credentials",
    "vibe.app_server._plugin_mcp",
    "vibe.app_server._plugin_mention",
    "vibe.app_server._plugins",
    "vibe.app_server._process_services",
    "vibe.app_server._projection",
    "vibe.app_server._provider_auth",
    "vibe.app_server._provider_credentials",
    "vibe.app_server._run_channel",
    "vibe.app_server._runtime",
    "vibe.app_server._sandbox_skills",
    "vibe.app_server._sandbox_workspace",
    "vibe.app_server._serving",
    "vibe.app_server._session_api_commands",
    "vibe.app_server._session_api_path",
    "vibe.app_server._session_api_projection",
    "vibe.app_server._session_backend_port",
    "vibe.app_server._session_compat",
    "vibe.app_server._session_config_cache",
    "vibe.app_server._shared_restart",
    "vibe.app_server._shared_server",
    "vibe.app_server._shared_serving",
    "vibe.app_server._skill_invocation",
    "vibe.app_server._skills",
    "vibe.app_server._storage_usage.sizes_portable",
    "vibe.app_server._subagent_permissions",
    "vibe.app_server._subagent_runs",
    "vibe.app_server._target_display_content",
    "vibe.app_server._target_images",
    "vibe.app_server._termination",
    "vibe.app_server._tool_bridge",
    "vibe.app_server._unified_harness_backend_adapter",
    "vibe.app_server._unified_import_writer",
    "vibe.app_server._unified_permissions",
    "vibe.app_server.approvals.gate",
    "vibe.app_server.host",
    "vibe.app_server.mcp_catalog",
    "vibe.app_server.models",
    "vibe.app_server.plugin_catalog",
    "vibe.app_server.server",
    "vibe.app_server.session",
    "vibe.app_server.smart_approve",
    "vibe.app_server.transport",
    "vibe.app_server.web_tools._html",
    "vibe.app_server.web_tools._ssrf",
    "vibe.cli.audio_player.audio_player",
    "vibe.cli.audio_recorder.audio_recorder",
    "vibe.cli.launcher",
    "vibe.cli.lazy_audio_managers",
    "vibe.cli.narrator_manager.narrator_manager",
    "vibe.cli.transcribe.factory",
    "vibe.cli.transcribe.mistral_transcribe_client",
    "vibe.cli.tts.factory",
    "vibe.cli.tts.mistral_tts_client",
    "vibe.cli.voice_manager.voice_manager",
    "vibe.core.agents.models",
    "vibe.core.auth._mcp_oauth_provider",
    "vibe.core.build_id",
    "vibe.core.config._defaults",
    "vibe.core.config._external_monitoring",
    "vibe.core.config._migration",
    "vibe.core.config._self_hosted",
    "vibe.core.config._setting_keys",
    "vibe.core.config.default_orchestrator",
    "vibe.core.config.harness_files._harness_manager",
    "vibe.core.config.layers.growthbook",
    "vibe.core.config.models",
    "vibe.core.config.otel",
    "vibe.core.config.vibe_schema",
    "vibe.core.experiments.models",
    "vibe.core.git.errors",
    "vibe.core.git.repo",
    "vibe.core.llm.completion",
    "vibe.core.paths",
    "vibe.core.platform_auth",
    "vibe.core.platform_auth._api_key",
    "vibe.core.platform_auth._http",
    "vibe.core.platform_auth._mistral",
    "vibe.core.plugins._catalog",
    "vibe.core.plugins._compatibility",
    "vibe.core.plugins._materialize",
    "vibe.core.plugins._naming",
    "vibe.core.plugins._native",
    "vibe.core.plugins._redaction",
    "vibe.core.plugins._snapshot",
    "vibe.core.plugins.remote",
    "vibe.core.prompts",
    "vibe.core.skills.models",
    "vibe.core.telemetry.build_metadata",
    "vibe.core.telemetry.send",
    "vibe.core.tools.builtins.ask_user_question",
    "vibe.core.tools.builtins.bash",
    "vibe.core.tools.builtins.experimental_bash",
    "vibe.core.tools.builtins.web_fetch",
    "vibe.core.tools.builtins.windows_shell",
    "vibe.core.tools.connectors.connector_registry",
    "vibe.core.tools.connectors.counts",
    "vibe.core.tools.manager",
    "vibe.core.tools.mcp.registry",
    "vibe.core.utils.file_lock",
    "vibe.core.utils.windows_asyncio",
    "vibe.observability.logging",
    "vibe.observability.sentry",
    "vibe.plugins.builtins",
    "vibe.plugins.cli",
    "vibe.questions",
    "vibe.setup.auth._auth_mechanism",
    "vibe.setup.auth._cli_oidc_platform_credentials",
    "vibe.setup.auth._oidc_config",
    "vibe.setup.auth._oidc_credentials",
    "vibe.setup.auth._oidc_migration",
    "vibe.setup.auth._oidc_recovery",
    "vibe.setup.auth._oidc_runtime",
    "vibe.setup.auth._oidc_service",
    "vibe.setup.auth._oidc_tenant",
    "vibe.setup.auth.api_key_persistence",
    "vibe.setup.auth.auth_state",
    "vibe.setup.auth.onboarding_context",
    "vibe.setup.auth.sign_out",
    "vibe.setup.auth.whoami",
    "vibe.utils._truststore_anchors",
    "vibe.utils.api_keys",
    "vibe.utils.env_names",
    "vibe.utils.http",
    "vibe.utils.io",
    "vibe.utils.keyring",
    "vibe.utils.keyring_reads",
    "vibe.utils.session_environment",
    "vibe.utils.tool_presentation",
)

_POSIX: tuple[str, ...] = (
    "mistralai_vibe_local_harness.vibe._processes._posix",
    "mistralai_vibe_local_harness.vibe._processes._sandbox",
)

PLATFORM_EAGER_IMPORTS: Mapping[str, tuple[str, ...]] = {
    "darwin": (
        *_POSIX,
        "vibe.app_server._storage_usage.sizes_darwin",
        "vibe.core.git.worktree.copy_on_write._darwin",
    ),
    "linux": (
        *_POSIX,
        "jeepney.wrappers",
        "keyring.backends.SecretService",
        "secretstorage",
        "vibe.core.git.worktree.copy_on_write._linux",
    ),
    "win32": (
        "mistralai_vibe_local_harness.vibe._processes._windows",
        "mistralai_vibe_local_harness.vibe._processes._windows_job",
        "vibe.app_server._shared_pipe",
        "vibe.app_server._win_security",
        "vibe.core.tools.builtins.managed_shell._windows",
    ),
}

_TARGET_RUNTIME = (
    "Only target runtime Sessions import it (experimental_target_runtime, off"
    " by default), and it loads that runtime's SDK: about 75 MB and 0.45 s more"
    " on harness 0.1.49 (HAR-1784)."
    " A process that expects target Sessions loads it before it serves"
    " (_target_preload)."
)
_OTEL_OBSERVABILITY = (
    "Only target runtime Sessions and opt-in process OTel (enable_otel,"
    " off by default) import it, keeping the OTel observability SDK off the"
    " default startup path."
)

NOT_EAGER: Mapping[str, str] = {
    "mistralai.observability.otel": _OTEL_OBSERVABILITY,
    "mistralai.vibe.harness.runtime.completion.credentials": _TARGET_RUNTIME,
    "mistralai.vibe.harness.runtime.genai_telemetry_sink": _OTEL_OBSERVABILITY,
    "opentelemetry.exporter.http.transport._base": _OTEL_OBSERVABILITY,
    "opentelemetry.exporter.otlp.proto.http.trace_exporter": _OTEL_OBSERVABILITY,
    "opentelemetry.sdk._logs.export": _OTEL_OBSERVABILITY,
    "opentelemetry.sdk.metrics.export": _OTEL_OBSERVABILITY,
    "vibe.app_server._local_genai_spans": _OTEL_OBSERVABILITY,
    "vibe.app_server._target_observations": _TARGET_RUNTIME,
    "vibe.app_server._target_recovery": _TARGET_RUNTIME,
    "vibe.app_server._target_session_errors": _TARGET_RUNTIME,
    "vibe.app_server._target_session_store": _TARGET_RUNTIME,
    "vibe.app_server._target_summarize": _TARGET_RUNTIME,
    "vibe.app_server._target_utility_completion": _TARGET_RUNTIME,
    "vibe.setup.auth._oidc_otel": _OTEL_OBSERVABILITY,
}


def eager_imports(platform: str) -> tuple[str, ...]:
    """The modules a shared server on ``platform`` imports eagerly."""
    return (*EAGER_IMPORTS, *PLATFORM_EAGER_IMPORTS.get(platform, ()))


def builtin_tool_modules() -> tuple[str, ...]:
    """The builtin tool modules, found as the tool manager finds them. The
    thread imports them itself: the manager's tool cache lasts for the
    process, so a tool that failed to load there would never come back.
    """
    return tuple(
        f"vibe.core.tools.builtins.{path.stem}"
        for path in sorted(DEFAULT_TOOL_DIR.path.glob("*.py"))
        if not path.name.startswith("_")
    )


def import_eagerly(
    install_changed: Callable[[], bool],
    stop: threading.Event,
    modules: tuple[str, ...] | None = None,
) -> None:
    """Import ``modules`` (this platform's ``eager_imports`` and
    ``builtin_tool_modules``), until ``stop`` is set. Stops too once the
    install changed: what it would import now is the new version's.
    """
    started = time.monotonic()
    cpu_started = time.thread_time()
    imported = 0
    failed: list[str] = []
    if modules is None:
        modules = (*eager_imports(sys.platform), *builtin_tool_modules())
    for name in modules:
        if stop.is_set():
            return
        if install_changed():
            logger.info("Eager imports stopped: the install changed")
            return
        if name in sys.modules:
            continue
        try:
            importlib.import_module(name)
        # An optional extra (voice) or a platform library may be missing: its
        # feature then fails as it does today, and serving goes on.
        except Exception as e:
            failed.append(f"{name} ({type(e).__name__})")
        else:
            imported += 1
    logger.info(
        "Imported %d modules eagerly in %d ms (%d ms of CPU)",
        imported,
        (time.monotonic() - started) * 1000,
        (time.thread_time() - cpu_started) * 1000,
    )
    if failed:
        logger.info("Could not import eagerly: %s", ", ".join(failed))


@contextlib.contextmanager
def importing_eagerly(
    install_changed: Callable[[], bool], *, delay_s: float = EAGER_IMPORT_DELAY_S
) -> Iterator[None]:
    """Imports the modules in a background thread meanwhile, ``delay_s``
    after it starts: the first window's hello, ``initialize`` and session
    start do not wait for them, nor share the interpreter with them.
    """
    stop = threading.Event()

    def run() -> None:
        if not stop.wait(delay_s):
            import_eagerly(install_changed, stop)

    threading.Thread(target=run, name="vibe-eager-imports", daemon=True).start()
    try:
        yield
    finally:
        stop.set()


__all__ = [
    "EAGER_IMPORTS",
    "EAGER_IMPORT_DELAY_S",
    "NOT_EAGER",
    "PLATFORM_EAGER_IMPORTS",
    "builtin_tool_modules",
    "eager_imports",
    "import_eagerly",
    "importing_eagerly",
]
