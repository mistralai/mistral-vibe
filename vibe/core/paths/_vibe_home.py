from __future__ import annotations

import os
import stat

from vibe import VIBE_ROOT
from vibe.core.experiments._constants import (
    EVAL_CACHE_FILE_NAME,
    HELD_EVAL_CACHE_FILE_NAME,
)
from vibe.observability.logging import logger
from vibe.utils.paths import GlobalPath
from vibe.utils.platform import is_windows
from vibe.utils.vibe_home import get_vibe_home

VIBE_HOME = GlobalPath(get_vibe_home)
GLOBAL_ENV_FILE = GlobalPath(lambda: VIBE_HOME.path / ".env")
AUTH_MECHANISM_FILE = GlobalPath(lambda: VIBE_HOME.path / "auth_mechanism.json")
SESSION_LOG_DIR = GlobalPath(lambda: VIBE_HOME.path / "logs" / "session")
WORKTREES_DIR = GlobalPath(lambda: VIBE_HOME.path / "worktrees")
# Every plugin's ``${PLUGIN_DATA}``: one folder per installed plugin, kept
# between sessions and across updates (Agent Plugins 1.0 §9.1, DSK-2399).
PLUGIN_DATA_DIR = GlobalPath(lambda: VIBE_HOME.path / "plugin-data")
# What the host stages from a plugin outside a session (knowledge copies,
# libraries): never in ``${PLUGIN_DATA}``, which is the plugin's own.
PLUGIN_STAGING_DIR = GlobalPath(lambda: VIBE_HOME.path / "plugin-staging")
# The working folders of projectless sessions, never trusted.
SCRATCH_DIR = GlobalPath(lambda: VIBE_HOME.path / "scratch")
TRUSTED_FOLDERS_FILE = GlobalPath(lambda: VIBE_HOME.path / "trusted_folders.toml")
LOG_DIR = GlobalPath(lambda: VIBE_HOME.path / "logs")
LOG_FILE = GlobalPath(lambda: VIBE_HOME.path / "logs" / "vibe.log")
CACHE_FILE = GlobalPath(lambda: VIBE_HOME.path / "cache.toml")
PROJECTS_FILE = GlobalPath(lambda: VIBE_HOME.path / "projects.toml")
LOCAL_PROJECTS_FILE = GlobalPath(lambda: VIBE_HOME.path / "local_projects.toml")
CONNECTOR_BOOTSTRAP_CACHE_FILE = GlobalPath(
    lambda: VIBE_HOME.path / "connector_bootstrap_cache.json"
)
EXPERIMENT_EVAL_CACHE_FILE = GlobalPath(lambda: VIBE_HOME.path / EVAL_CACHE_FILE_NAME)
EXPERIMENT_HELD_EVAL_CACHE_FILE = GlobalPath(
    lambda: VIBE_HOME.path / HELD_EVAL_CACHE_FILE_NAME
)
MANAGED_CONFIG_CACHE_FILE = GlobalPath(
    lambda: VIBE_HOME.path / "managed_config_cache.json"
)
MODEL_CATALOG_CACHE_FILE = GlobalPath(
    lambda: VIBE_HOME.path / "model_catalog_cache.json"
)
WHOAMI_CACHE_FILE = GlobalPath(lambda: VIBE_HOME.path / "whoami_cache.json")
UTILITY_MODEL_CACHE_FILE = GlobalPath(
    lambda: VIBE_HOME.path / "utility_model_cache.json"
)
HISTORY_FILE = GlobalPath(lambda: VIBE_HOME.path / "vibehistory")

DEFAULT_TOOL_DIR = GlobalPath(lambda: VIBE_ROOT / "core" / "tools" / "builtins")

_GROUP_OTHER = 0o077


def restrict_vibe_home_permissions() -> None:
    """Create the Vibe home owner-only and strip group/other bits from it.

    No single call site creates the home directory — many ``mkdir(parents=True)``
    calls materialize it implicitly — so the gate both creates it with a
    restrictive mode before anything else can, and tightens an existing one.
    Failures never block startup.
    """
    if is_windows():
        return
    home = VIBE_HOME.path
    try:
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        mode = stat.S_IMODE(os.lstat(home).st_mode)
        if mode & _GROUP_OTHER:
            os.chmod(home, mode & ~_GROUP_OTHER)
    except OSError as e:
        logger.debug("Could not restrict Vibe home permissions: %s", e)


def bootstrap_vibe_home() -> None:
    """Create the Vibe home owner-only and seed the history file.

    Both entrypoints (CLI and ACP) call this before anything else writes
    under the home.
    """
    restrict_vibe_home_permissions()
    history_file = HISTORY_FILE.path
    if history_file.exists():
        return
    try:
        history_file.parent.mkdir(parents=True, exist_ok=True)
        # The history file records typed prompts, so it is created owner-only;
        # an existing file keeps its current mode.
        history_file.touch(mode=0o600, exist_ok=True)
        history_file.write_text("Hello Vibe!\n", "utf-8")
    except Exception as e:
        logger.error("Could not create history file: %s", e)
