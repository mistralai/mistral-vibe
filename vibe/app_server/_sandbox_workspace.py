"""Workspace context read through a Sandbox Adapter instead of the host.

When a session's tools run in a sandbox, the files and the repository the model
works on live there, not on the host. The project context (absolute path and
git metadata) and the AGENTS.md docs the host would read from its own disk are
read through the adapter instead, and rendered exactly as the host renders
them.
"""

from __future__ import annotations

import asyncio
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from pathlib import Path
import re
import secrets
import shlex
from typing import TYPE_CHECKING

from mistralai.vibe.harness._project_instructions import (
    FoundFile,
    folders_to_read,
    lookup_command,
    shown_in_full,
)

from mistralai_vibe_local_harness.vibe import (
    SANDBOX_FAILURES,
    SandboxCommandTimeoutError,
    SandboxUnavailableError,
    sandbox_path,
)
from vibe.core.paths.conventions import AGENTS_MD_FILENAME, AGENTS_MD_MAX_BYTES
from vibe.core.system_prompt import (
    GIT_TIMEOUT_MESSAGE,
    GIT_UNAVAILABLE_MESSAGE,
    format_git_context,
    git_metadata_args,
    render_project_context,
)
from vibe.observability.logging import logger
from vibe.utils.agents_md import AgentsMdDoc, AgentsMdLookupError, agents_md_text
from vibe.utils.io import decode_safe

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import SandboxAdapter
    from vibe.core.config import ProjectContextConfig

_SANDBOX_GIT_TIMEOUT_SECONDS = 10.0
# One lookup brings up to AGENTS_MD_MAX_BYTES back, in base64.
_AGENTS_MD_LOOKUP_TIMEOUT_SECONDS = 30.0
_INSTRUCTION_FILES = (AGENTS_MD_FILENAME,)
_GIT_COMMANDS = 3
# Where a trusted workspace keeps the project sources the host loads: config,
# agents, skills, tools, hooks, plugins and prompts. Only its skills are read
# from a sandbox.
_PROJECT_DIR = ".vibe"
_READ_PROJECT_SOURCES = (".vibe/skills",)
_PROJECT_SOURCES_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True, slots=True)
class SandboxWorkspaceContext:
    """What a session's system instructions take from its sandbox workspace."""

    project_context: str
    project_docs: list[tuple[Path, str]]


async def read_sandbox_workspace_context(
    sandbox: SandboxAdapter,
    config: ProjectContextConfig,
    *,
    cwd: Path,
    roots: Sequence[Path],
) -> SandboxWorkspaceContext:
    """Read the project context and the open roots' AGENTS.md docs.

    ``roots`` are the session's open directories, the cwd first. The sandbox
    has no trust store: its workspace stands for the host's trust root, so the
    cwd's docs are read from the cwd up to the workspace when it lies inside
    it, as the host reads them up to the trusted folder. Every other root
    contributes its own AGENTS.md only, as an added directory does on the host.
    """
    trust_root = sandbox_path(sandbox.workspace)
    git_status, docs = await asyncio.gather(
        sandbox_git_status(sandbox, config, cwd=cwd),
        _root_docs(sandbox, roots, trust_root=trust_root),
    )
    return SandboxWorkspaceContext(
        project_context=render_project_context(str(cwd), git_status), project_docs=docs
    )


async def sandbox_git_status(
    sandbox: SandboxAdapter, config: ProjectContextConfig, *, cwd: Path
) -> str:
    """The git metadata section, as the host renders it for a local repository.

    The git commands run in one sandbox call, with a time limit of
    ``_SANDBOX_GIT_TIMEOUT_SECONDS`` rather than ``config.timeout_seconds``:
    that is sized for git on the host, and one round trip to a sandbox can
    take longer by itself.
    """
    branch_args, remote_args, log_args = git_metadata_args(config.default_commit_count)
    marker = f"vibe-git-{secrets.token_hex(8)}"
    script = "; ".join(
        f"{_git_command(args)}; printf '\\n{marker} %s\\n' \"$?\""
        for args in (branch_args, remote_args, log_args)
    )
    try:
        result = await sandbox.execute(script, str(cwd), _SANDBOX_GIT_TIMEOUT_SECONDS)
    except TimeoutError:
        return GIT_TIMEOUT_MESSAGE
    except SANDBOX_FAILURES as exc:
        raise SandboxUnavailableError(f"Sandbox failed to run git: {exc}") from exc
    outputs = _split_git_outputs(result.stdout, marker)
    if outputs is None:
        return GIT_UNAVAILABLE_MESSAGE
    branch, remote, log = outputs
    if branch is None or log is None:
        return GIT_UNAVAILABLE_MESSAGE
    return format_git_context(branch.strip(), remote, log)


def _git_command(args: list[str]) -> str:
    # The same overrides the host applies: no fsmonitor hook from the
    # repository's own config, and no optional locks.
    return shlex.join(["git", "-c", "core.fsmonitor=", "--no-optional-locks", *args])


def _split_git_outputs(
    stdout: str, marker: str
) -> tuple[str | None, str | None, str | None] | None:
    """Each command's output, or None for one that failed; None as a whole
    when the output is not the three commands' (the shell did not run them).
    """
    parts = re.split(rf"\n{re.escape(marker)} (\d+)\n", stdout)
    if len(parts) != _GIT_COMMANDS * 2 + 1:
        return None
    outputs = [
        output if code == "0" else None
        for output, code in zip(parts[0:-1:2], parts[1::2], strict=True)
    ]
    return outputs[0], outputs[1], outputs[2]


async def find_sandbox_subdirectory_agents_md(
    sandbox: SandboxAdapter,
    file_path: Path,
    roots: Sequence[Path],
    *,
    checked: set[Path] | None = None,
    skip: Collection[Path] = (),
) -> list[AgentsMdDoc]:
    """AGENTS.md docs between a read file's directory and its open root.

    The root itself is excluded: its doc is already in the system
    instructions. Ordered outermost first, like the host's lookup, read in one
    sandbox command from the 32 directories nearest the file, and sharing
    ``AGENTS_MD_MAX_BYTES``: a doc past it is cut, with a note. A doc that is
    blank space only is left out.

    ``checked`` holds the directories already looked up, and ``skip`` those
    whose doc the session already has: neither is read again. The directories
    read here are added to ``checked`` before the command runs, so a write
    that removes one while it is in flight is not undone. They are taken out
    again if the lookup fails in any way or is cancelled, for the next read to
    look again, and so is that of a doc the budget did not let be shown in
    full, for a later read to show it.

    The sandbox's paths are POSIX paths, given to the lookup as such whatever
    the host's own paths are like.
    """
    path = sandbox_path(file_path)
    for root in roots:
        root = sandbox_path(root)
        if path == root or not path.is_relative_to(root):
            continue
        directories = [
            directory
            for directory in map(
                type(root),
                folders_to_read(
                    root.as_posix(), path.parent.as_posix(), include_root=False
                ),
            )
            if directory not in skip and (checked is None or directory not in checked)
        ]
        if not directories:
            return []
        if checked is not None:
            checked.update(directories)
        try:
            files = await _look_up_agents_md(sandbox, root, directories)
        except BaseException:
            if checked is not None:
                checked.difference_update(directories)
            raise
        docs = [
            AgentsMdDoc(type(root)(file.directory), text, file)
            for file in files
            if (text := agents_md_text(file))
        ]
        if checked is not None:
            checked.difference_update(
                doc.directory
                for doc in docs
                if not shown_in_full(doc.file, AGENTS_MD_MAX_BYTES)
            )
        return docs
    return []


async def _look_up_agents_md(
    sandbox: SandboxAdapter, root: Path, directories: Sequence[Path]
) -> list[FoundFile]:
    lookup = lookup_command(
        root.as_posix(),
        [directory.as_posix() for directory in directories],
        _INSTRUCTION_FILES,
        AGENTS_MD_MAX_BYTES,
    )
    # The lookup names every path in full: run from "/", it does not fail
    # while the workspace is gone, for example as it is being recreated.
    try:
        result = await sandbox.execute(
            lookup.command, "/", _AGENTS_MD_LOOKUP_TIMEOUT_SECONDS
        )
    except SandboxCommandTimeoutError as exc:
        limit = exc.timeout or _AGENTS_MD_LOOKUP_TIMEOUT_SECONDS
        raise TimeoutError(
            f"The AGENTS.md lookup below {root} did not end within {limit:g}s"
        ) from exc
    except SANDBOX_FAILURES as exc:
        raise SandboxUnavailableError(
            f"Sandbox failed to look up AGENTS.md below {root}: "
            f"{str(exc) or type(exc).__name__}"
        ) from exc
    if result.exit_code != 0:
        stderr = result.stderr.strip()[:500]
        raise AgentsMdLookupError(
            f"The AGENTS.md lookup below {root} exited with {result.exit_code}"
            + (f": {stderr}" if stderr else "")
        )
    try:
        return lookup.parse(result.stdout).files
    except ValueError as exc:
        raise AgentsMdLookupError(
            f"The AGENTS.md lookup below {root} printed what it could not read: {exc}"
        ) from exc


async def find_ignored_project_sources(
    sandbox: SandboxAdapter, *, cwd: Path
) -> list[str]:
    """The project sources in the sandbox's ``cwd`` that a session ignores.

    Of the project's own files, only AGENTS.md docs and skills are read from
    a sandbox: loading its project config, hooks, tools or plugins would run
    code the sandbox controls on the host.
    A sandbox that cannot answer has none to report; the session reports the
    failure itself.
    """
    command = (
        f"for source in {shlex.quote(_PROJECT_DIR)}/*; do "
        'if [ -e "$source" ]; then echo "$source"; fi; done'
    )
    try:
        result = await sandbox.execute(
            command, str(cwd), _PROJECT_SOURCES_TIMEOUT_SECONDS
        )
    except SANDBOX_FAILURES:
        return []
    return sorted(
        line
        for line in result.stdout.splitlines()
        if line.startswith(f"{_PROJECT_DIR}/") and line not in _READ_PROJECT_SOURCES
    )


async def warn_of_ignored_project_sources(sandbox: SandboxAdapter) -> None:
    """Log the project sources a sandboxed run ignores in the sandbox's workspace."""
    ignored = await find_ignored_project_sources(
        sandbox, cwd=sandbox_path(sandbox.workspace)
    )
    if ignored:
        logger.warning(
            "The sandbox working directory has %s, which a sandboxed run "
            "ignores: of the project's own files, only AGENTS.md files and skills "
            "are read from the sandbox.",
            ", ".join(ignored),
        )


async def _root_docs(
    sandbox: SandboxAdapter, roots: Sequence[Path], *, trust_root: Path
) -> list[tuple[Path, str]]:
    directories: dict[Path, None] = {}
    for index, root in enumerate(sandbox_path(root) for root in roots):
        stop = trust_root if index == 0 and root.is_relative_to(trust_root) else root
        # Outermost first, like the host's walk up to its trust root.
        directories.update(dict.fromkeys(reversed(_walk_up(root, stop))))
    unique = list(directories)
    docs = await asyncio.gather(
        *(_read_agents_md(sandbox, directory) for directory in unique)
    )
    return [
        (directory, content)
        for directory, content in zip(unique, docs, strict=True)
        if content
    ]


def _walk_up(start: Path, stop: Path) -> list[Path]:
    """``start`` and its parents up to ``stop``, inclusive, innermost first."""
    directories = [start]
    while directories[-1] != stop:
        directories.append(directories[-1].parent)
    return directories


async def _read_agents_md(sandbox: SandboxAdapter, directory: Path) -> str:
    path = str(directory / AGENTS_MD_FILENAME)
    try:
        raw = await sandbox.read_file(path, AGENTS_MD_MAX_BYTES)
    except SANDBOX_FAILURES as exc:
        raise SandboxUnavailableError(f"Sandbox failed to read {path}: {exc}") from exc
    if raw is None:
        return ""
    return decode_safe(raw).text.strip()


__all__ = [
    "AGENTS_MD_MAX_BYTES",
    "SandboxWorkspaceContext",
    "find_ignored_project_sources",
    "find_sandbox_subdirectory_agents_md",
    "read_sandbox_workspace_context",
    "sandbox_git_status",
    "warn_of_ignored_project_sources",
]
