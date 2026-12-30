from __future__ import annotations

import sys

if __name__ == "__main__" and sys.argv[1:2] == ["--internal-output-discard"]:
    from vibe.app_server._posix_output_discard import main as _output_discard_main

    raise SystemExit(_output_discard_main(sys.argv[2:]))

if __name__ == "__main__" and sys.argv[1:]:
    from mistralai.vibe.harness._frozen_helpers import dispatch_frozen_helper

    if (exit_code := dispatch_frozen_helper()) is not None:
        raise SystemExit(exit_code)

import argparse
import asyncio
from dataclasses import dataclass
import os
from pathlib import Path
import selectors
import stat
from typing import TYPE_CHECKING

from vibe import __version__
from vibe._experimental_harness import (
    ExperimentalHarnessUnavailableError,
    require_experimental_harness,
)
from vibe.cli.launcher import exec_rust_cli
from vibe.core.config.default_orchestrator import build_default_orchestrator
from vibe.core.config.harness_files import init_harness_files_manager
from vibe.core.paths import LOG_FILE, VIBE_HOME, bootstrap_vibe_home
from vibe.core.utils.windows_asyncio import silence_proactor_transport_teardown_warnings
from vibe.observability.logging import init_file_logging
from vibe.utils.platform import is_windows

if TYPE_CHECKING:
    from collections.abc import Callable

    from vibe.core.config import VibeConfigSchema
    from vibe.core.config.orchestrator import ConfigOrchestrator

# Read by vibe-rs; an env var rather than a flag so an older vibe-rs ignores it.
SETUP_ENTRYPOINT_ENV = "VIBE_SETUP_ENTRYPOINT"
# Hidden mode the bundled vibe-rs spawns for `--setup`: only setup/* RPCs work, the
# bundle lacks vibe-app-server's built-in skills and backend adapter.
SETUP_APP_SERVER_FLAG = "--setup-app-server"
# The harness re-executes sys.executable with it to start PTY processes.
POSIX_PTY_HELPER_FLAG = "--internal-posix-pty-helper"


@dataclass
class Arguments:
    setup: bool


def parse_arguments() -> Arguments:
    parser = argparse.ArgumentParser(description="Run Mistral Vibe in ACP mode")
    parser.add_argument(
        "-v", "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--setup",
        action="store_true",
        help="Sign in to Mistral or register an API key, then exit",
    )
    args = parser.parse_args()
    return Arguments(setup=args.setup)


def _run_setup() -> None:
    # A frozen bundle ships no vibe-app-server: vibe-rs spawns this executable.
    frozen = getattr(sys, "frozen", False)
    exec_rust_cli(
        ["--setup"],
        extra_env={SETUP_ENTRYPOINT_ENV: "acp"},
        app_server_cmd=[sys.executable, SETUP_APP_SERVER_FLAG] if frozen else None,
    )


def _crash_reporting_tags() -> dict[str, str]:
    from vibe.core.telemetry.build_metadata import build_launch_context

    return build_launch_context(
        agent_entrypoint="acp",
        agent_version=__version__,
        client_name="vibe_acp",
        client_version=__version__,
    ).sentry_tags()


def _crash_reports_root() -> Path:
    return VIBE_HOME.path / "crash-reports"


def _held_crash_reports_dir() -> Path:
    from vibe.observability.held_reports import held_reports_dir

    return held_reports_dir(_crash_reports_root() / "vibe-acp", os.getcwd(), os.environ)


def _hold_crash_reports() -> None:
    """Until the config gate is known, crash reports wait on disk."""
    from vibe.observability.sentry import hold_crash_reports

    try:
        hold_crash_reports(
            _held_crash_reports_dir(), headless=True, tags=_crash_reporting_tags()
        )
    except Exception:
        pass  # error reporting disabled


def _stop_holding_crash_reports() -> None:
    from vibe.observability.sentry import init_sentry

    try:
        init_sentry(enabled=False, headless=True, tags={})
    except Exception:
        pass  # error reporting disabled


def _report_startup_failure(error: BaseException, *, fatal: bool) -> None:
    from vibe.observability.sentry import capture_sentry_exception

    capture_sentry_exception(error, fatal=fatal, tags={"vibe_boundary": "acp_startup"})


class ConfigLoadError(Exception):
    """A config that failed to load, without its values: they can hold secrets."""


def _without_values(error: BaseException) -> ConfigLoadError:
    """Keeps each error's type down the cause chain, a layer error's layer, and
    a validation error's field paths and error types.
    """
    from pydantic import ValidationError

    from vibe.core.config.layer import ConfigLayerError

    detail = type(error).__name__
    if isinstance(error, ConfigLayerError):
        detail += f": Layer '{error.layer_name}'"
    elif isinstance(error, ValidationError):
        fields = error.errors(include_input=False, include_url=False)
        detail += ": " + ", ".join(
            f"{'.'.join(map(str, field['loc']))} {field['type']}" for field in fields
        )
    stripped = ConfigLoadError(detail).with_traceback(error.__traceback__)
    cause = error.__cause__ or error.__context__
    if cause is not None:
        stripped.__cause__ = _without_values(cause)
    return stripped


def _user_can_fix(error: Exception) -> bool:
    """Whether session start answers this config failure as the user's to fix."""
    from vibe.app_server._config_errors import USER_CONFIG_ERRORS, user_config_error
    from vibe.core.config.builder import InvalidConfigError

    if isinstance(error, InvalidConfigError):
        return True
    return (
        isinstance(error, USER_CONFIG_ERRORS) and user_config_error(error) is not None
    )


def _apply_held_org_config(orchestrator: ConfigOrchestrator[VibeConfigSchema]) -> bool:
    """Applies the org's enforced config held on disk, never fetched, so the
    gate sees an org opt-out. False when that config's state is unknown.
    """
    from vibe.app_server._admin_config import apply_held_admin_config
    from vibe.app_server._org_config_service import OrgConfigService

    async def apply() -> bool:
        key = OrgConfigService.key_for(orchestrator)
        if key is None:
            # Without a Mistral provider no org applies; with one but no
            # credential, its account is not known yet.
            return orchestrator.config.get_mistral_provider() is None
        service = OrgConfigService()
        try:
            held = await service.load(key)
            if held is None:
                return False
            _tried, failure = await apply_held_admin_config(orchestrator, held)
            return failure is None
        finally:
            await service.close()

    try:
        return asyncio.run(apply())
    except Exception:
        return False


def _start_crash_reporting(config: VibeConfigSchema, *, org_config_known: bool) -> None:
    from vibe.core.config._self_hosted import (
        crash_reports_allowed,
        log_self_hosted_services,
    )
    from vibe.observability.held_reports import discard
    from vibe.observability.sentry import init_sentry, release_held_crash_reports

    log_self_hosted_services(config)
    enabled = crash_reports_allowed(config)
    try:
        init_sentry(enabled=enabled, headless=True, tags=_crash_reporting_tags())
        if not enabled:
            discard(_crash_reports_root())
        # Sent only once the org's config is known: it can turn them off.
        elif org_config_known:
            release_held_crash_reports(_held_crash_reports_dir())
    except Exception:
        pass  # error reporting disabled


def _selector_accepts(fd: int) -> bool:
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, selectors.EVENT_READ)
    except (OSError, ValueError):
        return False
    return True


def _unusable_stdio() -> str | None:
    # Windows serves ACP stdio from threads, which accept any handle.
    if is_windows():
        return None
    for name, stream in (("stdin", sys.stdin), ("stdout", sys.stdout)):
        try:
            mode = os.fstat(stream.fileno()).st_mode
        except (AttributeError, OSError, ValueError):
            return f"{name} is closed"
        if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode) or stat.S_ISCHR(mode)):
            return f"{name} is a file"
    # Devices such as /dev/null pass the mode check but cannot be polled.
    if not _selector_accepts(sys.stdin.fileno()):
        return "stdin cannot be polled"
    return None


def _load_config_and_start_crash_reporting() -> ConfigOrchestrator | None:
    try:
        orchestrator = asyncio.run(build_default_orchestrator())
    except Exception as error:
        # Session start answers a config the user can fix as a configuration
        # error: not a crash. Held, like every report of a launch whose config
        # never loads.
        if not _user_can_fix(error):
            _report_startup_failure(_without_values(error), fatal=False)
        return None
    org_config_known = _apply_held_org_config(orchestrator)
    _start_crash_reporting(orchestrator.config, org_config_known=org_config_known)
    return orchestrator


def _check_startup_folder() -> None:
    try:
        os.getcwd()
    except FileNotFoundError:
        print(
            "Error: the folder vibe-acp was started in no longer exists. "
            "Reopen your project, or restart your editor, then try again.",
            file=sys.stderr,
        )
        sys.exit(1)
    except OSError:
        # Keep the existing downstream handling and reporting for other failures.
        pass


def _import_acp_server() -> Callable[..., None]:
    """Exit with a reinstall hint when the install mixes package versions."""
    try:
        from vibe.acp.agent import run_acp_server
    except ImportError as error:
        module = (error.name or "").partition(".")[0]
        # Not installed at all, or Vibe's own code: a real crash to report.
        if module in {"", "vibe"} or (installed := _installed_version(module)) is None:
            raise
        print(
            f"Error: Vibe's installation is broken: the installed {installed} "
            "is not the version Vibe needs. Reinstall Vibe, then restart your editor.",
            file=sys.stderr,
        )
        sys.exit(1)
    return run_acp_server


def _installed_version(module: str) -> str | None:
    from importlib.metadata import PackageNotFoundError, packages_distributions, version

    for distribution in packages_distributions().get(module, []):
        try:
            return f"{distribution} {version(distribution)}"
        except PackageNotFoundError:
            pass
    return None


def main() -> None:
    from vibe.app_server._background_worker_process import (
        FLAG as BACKGROUND_WORKER_FLAG,
    )

    if sys.argv[1:2] == [POSIX_PTY_HELPER_FLAG]:
        from mistralai_vibe_local_harness.vibe._processes._posix_helper import (
            main as pty_helper_main,
        )

        raise SystemExit(pty_helper_main(sys.argv[2:]))
    # A frozen bundle runs itself as the background worker of its in-process
    # app server: it has no interpreter to start one with.
    if sys.argv[1:2] == [BACKGROUND_WORKER_FLAG]:
        from vibe.app_server._background_worker_process import (
            main as background_worker_main,
        )

        background_worker_main(sys.argv[1:])
        return
    if sys.argv[1:2] == [SETUP_APP_SERVER_FLAG]:
        from vibe.app_server.stdio import main as app_server_main

        app_server_main(sys.argv[2:])
        return
    args = parse_arguments()
    if args.setup:
        # Before the dotenv load: vibe-rs must tell ~/.vibe/.env keys from real env.
        _run_setup()
        return
    if (problem := _unusable_stdio()) is not None:
        print(
            "Error: vibe-acp must be launched by an ACP client, such as an editor, "
            f"over stdio pipes ({problem}).",
            file=sys.stderr,
        )
        sys.exit(1)
    _check_startup_folder()

    from vibe._open_files import raise_open_file_limit
    from vibe._thread_stack import configure_thread_stack

    try:
        configure_thread_stack()
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    raise_open_file_limit()

    # Configure line buffering for subprocess communication
    sys.stdout.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]
    sys.stderr.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]
    sys.stdin.reconfigure(line_buffering=True)  # pyright: ignore[reportAttributeAccessIssue]
    silence_proactor_transport_teardown_warnings()

    # The gate must run before the harness files manager and file logging:
    # their mkdir(parents=True) calls are otherwise the first to materialize
    # ~/.vibe, at permissive modes.
    bootstrap_vibe_home()
    init_harness_files_manager("user", "project")
    init_file_logging(LOG_FILE.path)

    from vibe.core.config import load_dotenv_values

    environ_before_dotenv_load = os.environ.copy()
    load_dotenv_values()
    # After the `.env` load, whose `VIBE_*` values key the held reports.
    _hold_crash_reports()

    run_acp_server = _import_acp_server()

    orchestrator = _load_config_and_start_crash_reporting()

    # The Unified Harness is the required default runtime. Fail before the
    # ACP server starts serving: a missing or incompatible Runtime must abort
    # startup with an actionable error, not surface as a per-session failure
    # on the live protocol.
    try:
        require_experimental_harness()
        if orchestrator is None:
            # Startup is over and no gate came: hold no more than its failures.
            _stop_holding_crash_reports()
        run_acp_server(environ_before_dotenv_load=environ_before_dotenv_load)
    except ExperimentalHarnessUnavailableError as e:
        # The folder can be deleted after the first check, while startup runs.
        _check_startup_folder()
        _report_startup_failure(e, fatal=True)
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
