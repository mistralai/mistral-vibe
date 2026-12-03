from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
from contextlib import ExitStack
import logging
from pathlib import Path
import sys
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from vibe.app_server._agent_socket import AgentSocketMount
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
    startup_started_at: float | None = None,
) -> None:
    """``end_on_sigterm``: SIGTERM ends the input as its end does; the process
    exits once serving has wound down. ``tune_gc``: freeze the loaded modules
    out of garbage collection and collect less often. Both for the process's
    own server only.
    """
    from vibe.app_server.transport import StdioJsonRpcTransport

    transport: JsonRpcTransport = (
        StdioJsonRpcTransport.from_standard_streams()
        if reader is None or writer is None
        else StdioJsonRpcTransport(reader, writer)
    )
    with ExitStack() as stack:
        if end_on_sigterm:
            from vibe.app_server._termination import ending_on_sigterm

            transport = stack.enter_context(ending_on_sigterm(transport))
        await _serve(
            transport,
            multiplex=multiplex,
            additional_builtin_plugin_roots=additional_builtin_plugin_roots,
            agent_socket=agent_socket,
            tune_gc=tune_gc,
            startup_started_at=startup_started_at,
        )


async def _serve(
    transport: JsonRpcTransport,
    *,
    multiplex: bool,
    additional_builtin_plugin_roots: Sequence[Path],
    agent_socket: AgentSocketMount | None,
    tune_gc: bool,
    startup_started_at: float | None = None,
) -> None:
    from vibe._experimental_harness import require_experimental_harness
    from vibe.app_server._process_services import ProcessServices, StartupTiming
    from vibe.app_server._serving import serve_with

    require_experimental_harness()

    if tune_gc:
        from vibe.app_server._gc_tuning import tune_gc_for_serving

        # Once what serving imports is loaded, and before any service exists,
        # so the freeze keeps little but modules.
        tune_gc_for_serving()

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
        services.worktrees.schedule_startup_sweep()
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
    return parser.parse_args(argv)


def _builtin_plugin_roots(args: argparse.Namespace) -> list[Path]:
    """The extra built-in plugin roots ``args`` asks for, CLI ones first."""
    if not args.cli_plugins:
        return list(args.additional_builtin_plugin_roots)
    from vibe.app_server._plugins import packaged_cli_plugin_root

    return [packaged_cli_plugin_root(), *args.additional_builtin_plugin_roots]


_PROCESS_TITLE = "vibe-app-server"


def _set_process_title() -> None:
    # Cosmetic, so it must never block startup: setproctitle can fail on exotic
    # platforms or frozen builds. No-op for Windows Task Manager.
    try:
        import setproctitle

        setproctitle.setproctitle(_PROCESS_TITLE)
    except Exception:
        pass


def main(argv: Sequence[str] | None = None) -> None:
    started_at = time.monotonic()
    args = parse_arguments(argv)
    from vibe.core.paths import bootstrap_vibe_home

    # Run the private-home gate before loading the normal runtime dependencies.
    bootstrap_vibe_home()
    from vibe._experimental_harness import ExperimentalHarnessUnavailableError
    from vibe.core.config.harness_files import init_harness_files_manager
    from vibe.core.paths import LOG_FILE
    from vibe.observability.logging import init_file_logging
    from vibe.observability.sentry import claim_cli_crash_report_dsn

    _set_process_title()
    claim_cli_crash_report_dsn()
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
        asyncio.run(
            serve_stdio(
                multiplex=args.multiplex,
                additional_builtin_plugin_roots=_builtin_plugin_roots(args),
                agent_socket=agent_socket,
                end_on_sigterm=True,
                tune_gc=True,
                startup_started_at=started_at,
            )
        )
    except ExperimentalHarnessUnavailableError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    finally:
        _neutralize_stdout()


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
