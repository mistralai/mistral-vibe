from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
import logging
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING

_SINGLE_CHANNEL_EXECUTOR_WORKERS = 8

if TYPE_CHECKING:
    from vibe.app_server._agent_socket import AgentSocketMount
    from vibe.app_server._shared_server import SharedServerEndpoint
    from vibe.app_server.transport import (
        BinaryLineReader,
        BinaryLineWriter,
        JsonRpcTransport,
    )

logger = logging.getLogger(__name__)


async def serve_stdio(
    *,
    reader: BinaryLineReader | None = None,
    writer: BinaryLineWriter | None = None,
    multiplex: bool = False,
    additional_builtin_plugin_roots: Sequence[Path] = (),
    agent_socket: AgentSocketMount | None = None,
    end_on_sigterm: bool = False,
    tune_gc: bool = False,
    target_sessions_possible: bool = True,
    startup_started_at: float | None = None,
    configure_stack: bool = True,
) -> None:
    """``end_on_sigterm``: SIGTERM ends the input as its end does; the process
    exits once serving has wound down. ``tune_gc``: freeze the loaded modules
    out of garbage collection and collect less often. Both for the process's
    own server only. ``target_sessions_possible`` is false when the client
    opens no Session: the GC tuning then never loads the target runtime.
    ``configure_stack`` is false when the console entry point already applied
    the launching environment before loading dotenv values.
    """
    from vibe._thread_stack import configure_thread_stack
    from vibe.app_server.transport import StdioJsonRpcTransport

    if configure_stack:
        configure_thread_stack()
    transport: JsonRpcTransport = (
        StdioJsonRpcTransport.from_standard_streams()
        if reader is None or writer is None
        else StdioJsonRpcTransport(reader, writer)
    )
    with ExitStack() as stack:
        if not multiplex:
            loop = asyncio.get_running_loop()
            executor = ThreadPoolExecutor(
                max_workers=_SINGLE_CHANNEL_EXECUTOR_WORKERS,
                thread_name_prefix="asyncio",
            )
            loop.set_default_executor(executor)
            # Do not wait on shutdown: SIGTERM exits while stdin.readline() is
            # still blocked in a worker thread, and blocking here would stall
            # before ending_on_sigterm's exit callback runs.
            stack.callback(executor.shutdown, wait=False)
        if end_on_sigterm:
            from vibe.app_server._termination import ending_on_sigterm

            transport = stack.enter_context(ending_on_sigterm(transport))
        await _serve(
            transport,
            multiplex=multiplex,
            additional_builtin_plugin_roots=additional_builtin_plugin_roots,
            agent_socket=agent_socket,
            tune_gc=tune_gc,
            target_sessions_possible=target_sessions_possible,
            startup_started_at=startup_started_at,
        )


async def _serve(
    transport: JsonRpcTransport,
    *,
    multiplex: bool,
    additional_builtin_plugin_roots: Sequence[Path],
    agent_socket: AgentSocketMount | None,
    tune_gc: bool,
    target_sessions_possible: bool = True,
    startup_started_at: float | None = None,
) -> None:
    from vibe._experimental_harness import require_experimental_harness
    from vibe.app_server._process_services import ProcessServices, StartupTiming
    from vibe.app_server._serving import serve_with
    from vibe.utils.api_keys import connection_api_key_policy, process_keyring_reads

    require_experimental_harness()

    if tune_gc:
        from vibe.app_server._gc_tuning import tune_gc_for_serving

        # Once what serving imports is loaded, and before any service exists,
        # so the freeze keeps little but modules.
        await tune_gc_for_serving(target_sessions_possible=target_sessions_possible)

    startup_timing = (
        None
        if startup_started_at is None
        else StartupTiming(
            startup_started_at,
            "agent_socket"
            if agent_socket is not None
            else "multiplex"
            if multiplex
            else "stdio",
        )
    )
    services = ProcessServices.create(startup_timing=startup_timing)
    try:
        with process_keyring_reads().off_loop(on_read=services.config_changes.publish):
            with (
                connection_api_key_policy(
                    allow_cli_oidc=False, allow_ambient_mistral_api_key=False
                )
                if multiplex
                else nullcontext()
            ):
                services.otel.start_configure()
                services.loop_health.start()
            services.worktrees.schedule_startup_sweep()
            if tune_gc:
                # The tuned collector leaves closed sessions' cycles for a long while.
                services.released_session_gc.start(services.open_sessions)
            await serve_with(
                transport,
                services,
                multiplex=multiplex,
                additional_builtin_plugin_roots=additional_builtin_plugin_roots,
                agent_socket=agent_socket,
            )
    finally:
        await services.close()


def parse_arguments(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the Mistral Vibe app server")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--multiplex",
        action="store_true",
        help="Serve isolated Unified Harness connections in one stdio process.",
    )
    # Experimental and hidden, like `vibe -p --agent-socket`, which passes it:
    # the protocol (vibe.app_server._agent_socket) may change without notice.
    mode.add_argument(
        "--agent-socket", type=Path, metavar="PATH", help=argparse.SUPPRESS
    )
    # Experimental, behind the shared app server flag (ADR 0023): the CLI
    # starts this process detached, and it serves the CLIs of one build on a
    # local socket (a named pipe on Windows) instead of stdio.
    mode.add_argument("--shared", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--build", metavar="ID", help=argparse.SUPPRESS)
    parser.add_argument("--run-dir", type=Path, metavar="PATH", help=argparse.SUPPRESS)
    parser.add_argument(
        "--additional-builtin-plugin-root",
        action="append",
        dest="additional_builtin_plugin_roots",
        default=[],
        type=Path,
        metavar="PATH",
        help=(
            "Directory to discover built-in plugins from, in addition to the "
            "ones shipped inside the package. May be given more than once."
        ),
    )
    parser.add_argument(
        "--cli-plugins",
        action="store_true",
        help="Also load the built-in plugins of the Vibe CLI, which passes it.",
    )
    parser.add_argument(
        "--no-target-preload",
        action="store_true",
        help=(
            "Do not load the target runtime before serving, for a client that "
            "opens no Session (the Vibe CLI's `config`, `mcp` and `logout` "
            "commands)."
        ),
    )
    parser.add_argument(
        "--disable-external-monitoring",
        action="store_true",
        help=(
            "Disable GrowthBook experiments, Vibe product analytics, crash "
            "reports and OpenTelemetry export for this server process."
        ),
    )
    args = parser.parse_args(argv)
    if args.shared:
        if args.build is None or args.run_dir is None:
            parser.error("--shared requires --build and --run-dir")
    elif args.build is not None or args.run_dir is not None:
        parser.error("--build and --run-dir require --shared")
    return args


def _builtin_plugin_roots(args: argparse.Namespace) -> list[Path]:
    """The extra built-in plugin roots ``args`` asks for, CLI ones first."""
    if not args.cli_plugins:
        return list(args.additional_builtin_plugin_roots)
    from vibe.app_server._plugins import packaged_cli_plugin_root

    return [packaged_cli_plugin_root(), *args.additional_builtin_plugin_roots]


_PROCESS_TITLE = "vibe-app-server"
_INTERNAL_MALLOC_ARENA_MARKER = "VIBE_INTERNAL_MALLOC_ARENA_DEFAULT"


def _scrub_internal_malloc_env() -> None:
    """Remove the CLI's default MALLOC_ARENA_MAX after glibc has read it so
    user tool and shell subprocesses do not inherit a 2-arena cap.
    """
    import os

    if os.environ.pop(_INTERNAL_MALLOC_ARENA_MARKER, None) is not None:
        os.environ.pop("MALLOC_ARENA_MAX", None)


def _set_process_title() -> None:
    # Cosmetic, so it must never block startup: setproctitle can fail on exotic
    # platforms or frozen builds. No-op for Windows Task Manager.
    try:
        import setproctitle

        setproctitle.setproctitle(_PROCESS_TITLE)
    except Exception:
        pass


def _configure_process_limits() -> None:
    from vibe._open_files import raise_open_file_limit
    from vibe._thread_stack import configure_thread_stack

    try:
        configure_thread_stack()
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    raise_open_file_limit()


def main(argv: Sequence[str] | None = None) -> None:
    started_at = time.monotonic()
    _scrub_internal_malloc_env()
    args = parse_arguments(argv)
    if args.shared and argv is None:
        # First: on Windows, out of a launcher's job, before anything else
        # runs twice (``_shared_restart``).
        from vibe.app_server._shared_restart import restart_out_of_launcher_job

        exit_code = restart_out_of_launcher_job()
        if exit_code is not None:
            sys.exit(exit_code)
    _configure_process_limits()

    from vibe.core.config._external_monitoring import (
        external_monitoring_disabled_by_env,
        set_external_monitoring_disabled,
    )
    from vibe.core.paths import bootstrap_vibe_home

    set_external_monitoring_disabled(
        args.disable_external_monitoring or external_monitoring_disabled_by_env()
    )

    if args.shared:
        # Before the home gate creates anything in it: run as another user
        # (``sudo`` keeps ``HOME`` on macOS), it would stay theirs. No stderr
        # log exists yet, so the reason goes to the starter's stderr only.
        _refuse_another_users_vibe_home()
    # Run the private-home gate before loading the normal runtime dependencies.
    bootstrap_vibe_home()
    shared = _prepare_shared(args) if args.shared else None
    from vibe._experimental_harness import ExperimentalHarnessUnavailableError
    from vibe.core.config.harness_files import init_harness_files_manager
    from vibe.core.paths import LOG_FILE
    from vibe.observability.logging import init_file_logging
    from vibe.observability.sentry import (
        claim_app_server_mode,
        claim_cli_crash_report_dsn,
    )

    _set_process_title()
    claim_cli_crash_report_dsn()
    claim_app_server_mode(shared=args.shared)
    from vibe.core.config import load_dotenv_values
    from vibe.core.utils.windows_asyncio import (
        silence_proactor_transport_teardown_warnings,
    )

    silence_proactor_transport_teardown_warnings()
    # The gate must run before the harness files manager and file logging:
    # their mkdir(parents=True) calls are otherwise the first to materialize
    # ~/.vibe, at permissive modes.
    init_file_logging(LOG_FILE.path)
    load_dotenv_values()
    agent_socket = (
        None if args.agent_socket is None else _connect_agent_socket(args.agent_socket)
    )
    if agent_socket is None or agent_socket.sandbox is None:
        init_harness_files_manager("user", "project")
    else:
        # The project lives in the sandbox: its files on this host's disk at
        # the same path are not the project's.
        init_harness_files_manager("user")
    # The Unified Harness is the required default runtime: a missing,
    # incompatible, or failed Runtime must abort startup with an actionable
    # error instead of serving on the legacy fallback. Stdout stays clean for
    # the JSON-RPC stream; the error goes to stderr with a non-zero exit.
    try:
        if shared is not None:
            from vibe.app_server._shared_serving import serve_shared

            asyncio.run(
                serve_shared(
                    shared,
                    additional_builtin_plugin_roots=_builtin_plugin_roots(args),
                    startup_started_at=started_at,
                    tune_gc=True,
                )
            )
            return
        asyncio.run(
            serve_stdio(
                multiplex=args.multiplex,
                configure_stack=False,
                additional_builtin_plugin_roots=_builtin_plugin_roots(args),
                agent_socket=agent_socket,
                end_on_sigterm=True,
                tune_gc=True,
                target_sessions_possible=not args.no_target_preload,
                startup_started_at=started_at,
            )
        )
    except ExperimentalHarnessUnavailableError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        _neutralize_stdout()


def _refuse_another_users_vibe_home() -> None:
    from vibe.app_server._shared_server import (
        SharedServerRefused,
        refuse_another_users_vibe_home,
    )
    from vibe.core.paths import VIBE_HOME

    try:
        refuse_another_users_vibe_home(VIBE_HOME.path)
    except SharedServerRefused as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(e.exit_code)


def _prepare_shared(args: argparse.Namespace) -> SharedServerEndpoint:
    """Detach, check, elect and listen, before the runtime loads: a server
    that must not serve exits fast, with the reason last in its stderr log.
    """
    import os

    from vibe.app_server._shared_server import (
        SharedServerRefused,
        prepare_shared_server,
    )
    from vibe.core.paths import VIBE_HOME

    try:
        return prepare_shared_server(
            build=args.build,
            # Absolute before the server leaves its starting folder, but not
            # resolved: the run directory itself must not be a symlink.
            run_dir=Path(os.path.abspath(args.run_dir.expanduser())),
            vibe_home=VIBE_HOME.path,
        )
    except SharedServerRefused as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(e.exit_code)


def _connect_agent_socket(path: Path) -> AgentSocketMount:
    """Handshake before serving: whether the server serves a sandbox decides
    which harness files load. A failed handshake fails every session open.
    """
    from vibe.app_server import _agent_socket

    return asyncio.run(_agent_socket.AgentSocketMount.connect(path.expanduser()))


def _neutralize_stdout() -> None:
    """Prevent a disconnected client from breaking the interpreter's final flush."""
    import os
    import sys

    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
    except OSError:
        return
    try:
        os.dup2(devnull, sys.stdout.fileno())
    except (OSError, ValueError):
        pass
    finally:
        os.close(devnull)
