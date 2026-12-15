"""Builtin post-tool hook that lazily injects subdirectory AGENTS.md docs.

The Unified Harness core never loads AGENTS.md docs; the host composes the
startup section (user doc plus the project-root-to-trust-root chain) into the
session system instructions. The legacy ``read_file`` tool additionally
discovered AGENTS.md files between a read file's parent and its project root
and appended them to the tool result once per directory — lazy discovery that
has no runtime equivalent. This builtin hook restores that parity: every
unified session's Core binds it, and the Runtime appends newly discovered docs
to ``file_system.read_file`` results with the same rendering and
once-per-directory dedup as the legacy tool.

The handler registers Host-globally (``configure_hook_handlers``), the channel
for always-bound builtins: per-session ``hook_handlers`` are the *foreign*
hooks, and ids there surface public run notices, which a silent builtin must
not. The binding rides the session's compiled hooks so the Core dispatches it
and persists it for resume; subagent Cores inherit capabilities, so they
dispatch it too. The handler rebuilds a per-session
``HarnessFilesManager`` view from the session workspace (its additional roots
minus the cwd, so the trust gate stays in charge of the cwd) and dedups per
session id, so one Host-global closure serves every session and subagent.

A session whose tools run in a sandbox reads the docs through its Sandbox
Adapter instead, between the read file's directory and the open root holding
it, with the same rendering and dedup, in one command per read. That command
is a round trip to the sandbox, so the session remembers which directories it
has looked in and does not look again, with or without a doc there. A
``write_file`` or ``edit`` on an AGENTS.md makes its directory unchecked
again, and a ``bash`` command whose text names AGENTS.md makes every directory
unchecked again, so a doc the model writes is found on its next read below
it. A doc that appears any other way (a script, ``git checkout``, an archive,
a link whose target is written later) in a directory already looked in is not
found. A failed lookup, of any kind, is tried again on the next read, and
logged once per kind of failure; after ``_MAX_FAILURES`` of them the session
stops looking and logs that it did. A host session reads from its own disk,
which costs little, and keeps looking every time: a failure there is logged
once per kind, and not counted.

The docs one read brings in share ``AGENTS_MD_MAX_BYTES``, outermost first: a
doc past it is cut, with a note naming its path for the model to read the rest.
Only a doc shown in full counts as appended: one cut short because the docs
before it used the budget comes again with the next read below it.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from mistralai.vibe.harness._project_instructions import (
    is_instruction_file,
    names_an_instruction_file,
    nested_block,
    section,
    shown_in_full,
)
from mistralai.vibe.harness._tool_result_text import structured_content_text

from mistralai_vibe_local_harness.protocol import (
    RustAlwaysHookSelector,
    RustContentBlock,
    RustHarnessHookBinding,
    RustPostToolCallHookInput,
    RustPostToolCallHookResult,
    RustPostToolCallOutput,
    RustRuntimeBuiltinToolCall,
    RustTextContentBlock,
    RustToolResult,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe import (
    CompiledHooks,
    HookContext,
    HookHandlers,
    PostToolCallHookHandler,
    SessionWorkspace,
    sandbox_path,
)
from vibe.app_server._worktree_session import session_harness_files
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.paths.conventions import AGENTS_MD_FILENAME, AGENTS_MD_MAX_BYTES
from vibe.observability.logging import logger
from vibe.utils import VIBE_WARNING_TAG
from vibe.utils.agents_md import AgentsMdDoc

if TYPE_CHECKING:
    from mistralai_vibe_local_harness.vibe import SandboxAdapter

AGENTS_MD_HOOK_BINDING_ID = "builtin:agents_md"
_READ_FILE_TOOL_NAME = "file_system.read_file"
_BASH_TOOL_NAME = "file_system.bash"
# The builtins that write a file, with the argument naming it.
_WRITE_TOOL_PATH_ARGUMENTS = {
    "file_system.write_file": "path",
    "file_system.edit": "file_path",
}

_INSTRUCTION_FILES = (AGENTS_MD_FILENAME,)
# Failed lookups, of any kind, after which a sandboxed session stops looking:
# each costs a sandbox command, and may wait for its time limit. A lookup that
# works in between does not reset the count.
_MAX_FAILURES = 3

# Each session workspace's access roots, by its cwd and roots: subagents share the workspace.
_ACCESS_ROOTS: dict[tuple[Path, tuple[Path, ...]], tuple[Path, ...]] = {}


def register_access_roots(
    cwd: Path, roots: Sequence[Path], access_roots: Sequence[Path]
) -> None:
    """Keeps the hook from reading AGENTS.md in a workspace's access roots."""
    if access_roots:
        _ACCESS_ROOTS[(cwd, tuple(roots))] = tuple(access_roots)


def _passthrough(tool_result: RustToolResult) -> RustPostToolCallHookResult:
    return RustPostToolCallHookResult(
        output=RustPostToolCallOutput(tool_result=tool_result)
    )


def _model_visible_content(tool_result: RustToolResult) -> list[RustContentBlock]:
    """The content blocks the model reads for ``tool_result``.

    A successful result shows the model its ``structured_content`` only when
    its ``content`` is empty, as ``structured_content_text`` renders it:
    rendering it here the same way keeps that output visible once a block is
    appended to ``content``.
    """
    if tool_result.content:
        return list(tool_result.content)
    structured = tool_result.structured_content
    if structured is None:
        return []
    return [RustTextContentBlock(text=structured_content_text(structured))]


def access_roots_for(workspace: SessionWorkspace) -> tuple[Path, ...]:
    """The access roots registered for exactly ``workspace``."""
    return _ACCESS_ROOTS.get((workspace.cwd, tuple(workspace.roots)), ())


def _session_files(
    harness_files: HarnessFilesManager, context: HookContext
) -> HarnessFilesManager:
    workspace = context.config.workspace
    access = access_roots_for(workspace)
    return session_harness_files(
        harness_files,
        workspace.cwd,
        [root for root in workspace.roots if root not in access],
        access,
    )


def _read_file_path(
    call: RustRuntimeBuiltinToolCall, context: HookContext
) -> Path | None:
    raw_path = call.arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    try:
        # A home that does not exist (``~nobody``) raises RuntimeError.
        path = Path(raw_path).expanduser()
        if not path.is_absolute():
            path = context.config.workspace.cwd / path
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


async def _sandbox_docs(
    sandbox: SandboxAdapter,
    call: RustRuntimeBuiltinToolCall,
    context: HookContext,
    checked: set[Path],
    shown: set[Path],
) -> list[AgentsMdDoc]:
    from vibe.app_server._sandbox_workspace import find_sandbox_subdirectory_agents_md

    raw_path = call.arguments.get("path")
    if not isinstance(raw_path, str) or not raw_path.strip():
        return []
    workspace = context.config.workspace
    path = sandbox_path(raw_path, cwd=workspace.cwd)
    return await find_sandbox_subdirectory_agents_md(
        sandbox, path, workspace.roots, checked=checked, skip=shown
    )


def _forget_changed_lookups(
    checked: set[Path], call: RustRuntimeBuiltinToolCall, context: HookContext
) -> None:
    """Uncheck the sandbox directories where ``call`` may have added a doc.

    Only Vibe's own writes and a ``bash`` command naming AGENTS.md are seen;
    see the module docstring. The name is compared without case, as a
    case-insensitive file system would read either spelling.
    """
    path_argument = _WRITE_TOOL_PATH_ARGUMENTS.get(call.name)
    if path_argument is not None:
        raw_path = call.arguments.get(path_argument)
        if not isinstance(raw_path, str) or not raw_path.strip():
            return
        path = sandbox_path(raw_path.strip(), cwd=context.config.workspace.cwd)
        if is_instruction_file(path.as_posix(), _INSTRUCTION_FILES):
            checked.discard(path.parent)
        return
    if call.name != _BASH_TOOL_NAME:
        return
    command = call.arguments.get("command")
    if isinstance(command, str) and names_an_instruction_file(
        command, _INSTRUCTION_FILES
    ):
        checked.clear()


async def _new_docs(
    harness_files: HarnessFilesManager,
    call: RustRuntimeBuiltinToolCall,
    context: HookContext,
    checked: set[Path],
    injected: set[str],
) -> list[AgentsMdDoc]:
    """The docs a read file brings in that the session does not have yet.

    The directories whose doc the session already has are not read again, so
    the docs read share their budget only with the ones the model gets.
    """
    shown = {Path(key) for key in injected}
    sandbox = context.config.sandbox
    if sandbox is not None:
        return await _sandbox_docs(sandbox, call, context, checked, shown)
    path = _read_file_path(call, context)
    if path is None:
        return []
    return _session_files(harness_files, context).find_subdirectory_agents_md(
        path, skip=shown
    )


def _first_of_its_kind(
    warned: dict[str, set[type[Exception]]], session_key: str, error: Exception
) -> bool:
    """Whether ``error`` is the first failure of its kind in the session."""
    kinds = warned.setdefault(session_key, set())
    if type(error) in kinds:
        return False
    kinds.add(type(error))
    return True


def _count_failure(
    failures: dict[str, int],
    warned: dict[str, set[type[Exception]]],
    session_key: str,
    error: Exception,
) -> None:
    """Count a failed sandbox lookup of a session, log it once per kind of
    failure, and log the session's last one when it stops looking.
    """
    session = session_key or "?"
    count = failures[session_key] = failures.get(session_key, 0) + 1
    if _first_of_its_kind(warned, session_key, error):
        logger.warning(
            "Session %s, failure %d of %d: %s", session, count, _MAX_FAILURES, error
        )
    if count == _MAX_FAILURES:
        logger.error(
            "Session %s stops looking for AGENTS.md files after %d failures; "
            "the last: %s",
            session,
            count,
            error,
        )


def agents_md_hook(harness_files: HarnessFilesManager) -> PostToolCallHookHandler:
    """The post-tool hook body. ``injected`` dedups per session.

    ``checked`` holds, per sandboxed session, the directories already looked
    in for a doc (see the module docstring), and ``failures`` how many of a
    sandboxed session's lookups failed: at ``_MAX_FAILURES`` it stops looking.
    A host session's failures are not counted.

    Handlers run on the event loop, so mutation of the per-session sets is
    single-threaded per process.
    """
    injected: dict[str, set[str]] = {}
    checked: dict[str, set[Path]] = {}
    failures: dict[str, int] = {}
    warned: dict[str, set[type[Exception]]] = {}

    async def handler(
        hook_input: RustPostToolCallHookInput, context: HookContext
    ) -> RustPostToolCallHookResult:
        tool_result = hook_input.tool_result
        call = hook_input.tool_call.call
        if not isinstance(call, RustRuntimeBuiltinToolCall):
            return _passthrough(tool_result)
        session_key = context.session_id or ""
        session_checked = checked.setdefault(session_key, set())
        if context.config.sandbox is not None:
            _forget_changed_lookups(session_checked, call, context)
        if call.name != _READ_FILE_TOOL_NAME:
            return _passthrough(tool_result)
        if (
            not isinstance(tool_result, RustToolSuccessResult)
            or failures.get(session_key, 0) >= _MAX_FAILURES
        ):
            return _passthrough(tool_result)
        session_injected = injected.setdefault(session_key, set())
        try:
            docs = await _new_docs(
                harness_files, call, context, session_checked, session_injected
            )
        except Exception as error:
            if context.config.sandbox is not None:
                _count_failure(failures, warned, session_key, error)
            elif _first_of_its_kind(warned, session_key, error):
                logger.warning(
                    "Session %s could not read AGENTS.md files: %s",
                    session_key or "?",
                    error,
                )
            return _passthrough(tool_result)
        if not docs:
            return _passthrough(tool_result)
        session_injected.update(
            str(doc.directory)
            for doc in docs
            if shown_in_full(doc.file, AGENTS_MD_MAX_BYTES)
        )
        text = nested_block(
            [
                section(f"{doc.directory}/{AGENTS_MD_FILENAME}", doc.text)
                for doc in docs
            ],
            tag=VIBE_WARNING_TAG,
        )
        return RustPostToolCallHookResult(
            output=RustPostToolCallOutput(
                tool_result=tool_result.model_copy(
                    update={
                        "content": [
                            *_model_visible_content(tool_result),
                            RustTextContentBlock(text=text),
                        ]
                    }
                )
            )
        )

    return handler


def agents_md_hook_handlers(harness_files: HarnessFilesManager) -> HookHandlers:
    """The Host-global builtin registry payload for ``configure_hook_handlers``."""
    return HookHandlers(
        post_tool_call={AGENTS_MD_HOOK_BINDING_ID: agents_md_hook(harness_files)}
    )


def merge_agents_md_hook(hooks: CompiledHooks) -> CompiledHooks:
    """Bind the AGENTS.md builtin hook point on a session's Core.

    Only the binding: the handler is Host-global (see ``agents_md_hook_handlers``),
    so it never lands in the per-session handler map that marks hooks foreign.

    The order must be unique among all bindings: the Core's config validation
    rejects a duplicate ``order`` outright, and foreign hooks are numbered
    ``0..n-1`` by enumerate, so a constant ``0`` would collide with the first
    user hook and make every session with a hooks.toml file unfetchable.
    Slot the builtin after the last existing binding instead.
    """
    binding = RustHarnessHookBinding(
        id=AGENTS_MD_HOOK_BINDING_ID,
        point="post_tool_call",
        order=max((binding.order for binding in hooks.bindings), default=-1) + 1,
        selector=RustAlwaysHookSelector(),
    )
    return replace(hooks, bindings=(*hooks.bindings, binding))


__all__ = [
    "AGENTS_MD_HOOK_BINDING_ID",
    "agents_md_hook",
    "agents_md_hook_handlers",
    "merge_agents_md_hook",
    "register_access_roots",
]
