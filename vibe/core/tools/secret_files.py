"""Files that often hold API keys or tokens, wherever they are mentioned.

Shell startup files, git config and credentials, and other agents' credential
files. One list for every guard that treats them as secrets; the user's
``sensitive_patterns`` add more.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from pathlib import PurePath
import re
import sys

from vibe.core.paths import HISTORY_FILE, LOG_DIR
from vibe.core.tools.utils import matches_sensitive_pattern

SECRET_FILE_SUFFIXES: tuple[tuple[str, ...], ...] = (
    (".zshrc",),
    (".zshenv",),
    (".zprofile",),
    (".zlogin",),
    (".bashrc",),
    (".bash_profile",),
    (".bash_login",),
    (".profile",),
    (".gitconfig",),
    (".git-credentials",),
    (".netrc",),
    (".git", "config"),
    (".git", "config.worktree"),
    # ``*`` stands for any worktree's name.
    (".git", "worktrees", "*", "config.worktree"),
    (".config", "git", "config"),
    (".config", "git", "credentials"),
    (".vibe", ".env"),
    (".claude", ".credentials.json"),
    (".codex", "auth.json"),
    (".gem", "credentials"),
)

# Home folders and files that hold keys, tokens, passwords or cookies, relative
# to the home directory. A prompt reaching one is never remembered, and no
# remembered folder may contain one. A read grant may widen into any other
# folder under the home directory, so this list is the boundary: add a tool's
# token store here.
CREDENTIAL_STORES: tuple[str, ...] = (
    ".aws",
    ".azure",
    ".cache/huggingface/token",
    ".cargo/credentials",
    ".cargo/credentials.toml",
    ".config/BraveSoftware",
    ".config/chromium",
    ".config/configstore",
    ".config/doctl",
    ".config/gcloud",
    ".config/gh",
    ".config/git/credentials",
    ".config/github-copilot",
    ".config/glab-cli",
    ".config/google-chrome",
    ".config/hub",
    ".config/op",
    ".config/rclone",
    ".config/sops",
    ".docker",
    ".gem/credentials",
    ".git-credentials",
    ".gnupg",
    ".gradle/gradle.properties",
    ".huggingface/token",
    ".kube",
    ".m2/settings-security.xml",
    ".m2/settings.xml",
    ".local/share/keyrings",
    ".local/share/python_keyring",
    ".mozilla",
    ".netrc",
    ".npmrc",
    ".oci",
    ".password-store",
    ".pypirc",
    ".ssh",
    ".terraform.d/credentials.tfrc.json",
    ".thunderbird",
    ".vault-token",
    "Library/Keychains",
    "AppData/Local/Microsoft/Credentials",
    "AppData/Local/Microsoft/Vault",
    "AppData/Roaming/GitHub CLI",
    "AppData/Roaming/gcloud",
    "AppData/Roaming/Microsoft/Credentials",
    "AppData/Roaming/Microsoft/Crypto",
    "AppData/Roaming/Microsoft/Protect",
    "AppData/Roaming/Microsoft/Vault",
)


def suffix_names(suffixes: Iterable[tuple[str, ...]]) -> re.Pattern[str]:
    """Any of ``suffixes`` as a whole path tail, a ``*`` segment standing for
    one path segment.
    """
    return re.compile(
        r"(?<![\w.-])(?:"
        + "|".join("/".join(_segment(part) for part in suffix) for suffix in suffixes)
        + r")(?![\w.-])",
        re.IGNORECASE,
    )


def _segment(part: str) -> str:
    return r"[^/\s'\"]+" if part == "*" else re.escape(part)


SECRET_FILE = suffix_names(SECRET_FILE_SUFFIXES)

# Vibe's own records of earlier prompts and tool output, secrets included.
SECRET_FOLDERS = re.compile(
    r"(?<![\w.-])\.vibe/(?:logs(?:/|$)|vibehistory$)", re.IGNORECASE
)

# A relative name sits below some directory: ``**/.env`` matches it only there.
_SOMEWHERE = "/unknown"
FOLDS_CASE = sys.platform in {"darwin", "win32"}
_DRIVE = re.compile(r"[A-Za-z]:/")


def is_secret_file(path: str, sensitive_patterns: Sequence[str] = ()) -> bool:
    text = path.replace("\\", "/")
    if SECRET_FILE.search(text) or SECRET_FOLDERS.search(text):
        return True
    if _in_vibe_records(PurePath(text)):
        return True
    if not sensitive_patterns:
        return False
    placed = (
        text if text.startswith("/") or _DRIVE.match(text) else f"{_SOMEWHERE}/{text}"
    )
    return matches_sensitive_pattern(placed, list(sensitive_patterns))


def in_credential_store(path: str, home: PurePath) -> bool:
    """Whether ``path`` is one of ``CREDENTIAL_STORES`` under ``home``, or in one.

    The comparison ignores case on every platform, so ``~/.AWS`` counts on
    Linux too: a grant must not reach a store through another spelling.
    """
    target = PurePath(path.replace("\\", "/").casefold())
    home_dir = PurePath(str(home).casefold())
    return any(
        target == store or store in target.parents
        for store in (PurePath(home_dir, name.casefold()) for name in CREDENTIAL_STORES)
    )


def _in_vibe_records(path: PurePath) -> bool:
    path = _folded(path)
    return path == _folded(HISTORY_FILE.path) or path.is_relative_to(
        _folded(LOG_DIR.path)
    )


def _folded(path: PurePath) -> PurePath:
    return PurePath(str(path).casefold()) if FOLDS_CASE else PurePath(path)


__all__ = [
    "CREDENTIAL_STORES",
    "FOLDS_CASE",
    "SECRET_FILE",
    "SECRET_FILE_SUFFIXES",
    "SECRET_FOLDERS",
    "in_credential_store",
    "is_secret_file",
    "suffix_names",
]
