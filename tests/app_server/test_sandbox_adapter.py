"""Sessions whose workspace lives behind a Sandbox Adapter.

The adapter here runs every command in a real subprocess and reads files from
disk, so a sandboxed session and a host session over the same directory must
see the same workspace. What differs is the path the data takes, which the
adapter records.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import replace
import json
import os
from pathlib import Path, PureWindowsPath
import sys
from typing import Any, cast

import pytest

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai.vibe.harness._project_instructions import LookupRequest

from mistralai_vibe_local_harness.protocol import (
    RustHookToolCall,
    RustPostToolCallHookInput,
    RustPostToolCallHookResult,
    RustRuntimeBuiltinToolCall,
    RustRuntimeBuiltinToolName,
    RustTextContentBlock,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe import (
    HookContext,
    LocalRuntimeAdapterConfig,
    SandboxCommandTimeoutError,
    SandboxExecResult,
)
from tests.app_server._loop_errors import own_loop_errors, own_records
from tests.stubs.local_sandbox import (
    EXECUTE_COMPLETION,
    SANDBOX_ONLY_VARIABLE,
    SUB_DOC,
    RecordingSandbox,
    Script,
    ScriptedModel,
    build_trusted_project,
    run_turn,
)
from vibe.app_server import _agents_md_hooks, _sandbox_workspace
from vibe.app_server._agents_md_hooks import agents_md_hook
from vibe.app_server._process_services import ProcessServices
from vibe.app_server._runtime import HarnessProcess
from vibe.app_server.local import (
    ClientDescriptor,
    LocalHarnessHost,
    LocalHarnessOptions,
)
from vibe.app_server.protocol import ClientCapabilities, ClientInfo, SessionOptions
from vibe.app_server.run_export import HeadlessUsageError
from vibe.core.agents.models import ApprovalPolicyName
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.utils.agents_md import AgentsMdDoc

pytestmark = [
    # Whole sessions with subprocess tools: slower than a unit test under load.
    pytest.mark.timeout(60),
    pytest.mark.skipif(
        sys.platform == "win32", reason="the sandbox runs POSIX command lines"
    ),
]

_PARENT_TASK = "PARENT_TASK"
_CHILD_TASK = "CHILD_TASK"

_PARENT_PROGRAM = f"""
async function main() {{
  let processes;
  try {{
    processes = tools.process && tools.process.start
      ? await tools.process.start({{command: "sleep 1"}})
      : "process tools off";
  }} catch (error) {{
    processes = "failed: " + error.message;
  }}
  await tools.agents.spawn({{name: "reader", instructions: "Follow the message.", message: {json.dumps(_CHILD_TASK)}}});
  // Spawn does not wait. Keep this Turn open until the child's Turn ends, so
  // the child runs before the headless run finishes.
  let child;
  for (let attempt = 0; attempt < 50; attempt++) {{
    const {{agents}} = await tools.agents.list({{}});
    child = agents.find((agent) => agent.name === "reader");
    if (child && child.status !== "running") break;
    await tools.self.sleep({{seconds: 0.2}});
  }}
  return {{processes: JSON.stringify(processes), child}};
}}
"""

_CHILD_PROGRAM = f"""
async function main() {{
  const notes = await tools.file_system.read_file({{path: "sub/notes.txt"}});
  const mark = await tools.file_system.bash({{command: "echo ${SANDBOX_ONLY_VARIABLE}"}});
  return {{notes, mark}};
}}
"""

# Each task's tool calls, in order, before its final answer. The parent reads
# with a direct call, whose result the AGENTS.md hook extends.
_SCRIPTS: dict[str, Script] = {
    _PARENT_TASK: [
        ("read_file", {"path": "sub/notes.txt"}),
        ("run_typescript", {"code": _PARENT_PROGRAM}),
    ],
    _CHILD_TASK: [("run_typescript", {"code": _CHILD_PROGRAM})],
}


_WAITING_PARENT_TASK = "WAITING_PARENT_TASK"
_SLOW_CHILD_TASK = "SLOW_CHILD_TASK"

_SPAWN_PROGRAM = f"""
async function main() {{
  return await tools.agents.spawn({{name: "reader", instructions: "Follow the message.", message: {json.dumps(_SLOW_CHILD_TASK)}}});
}}
"""

_SLOW_CHILD_PROGRAM = """
async function main() {
  return await tools.file_system.read_file({path: "sub/notes.txt"});
}
"""

# The parent spawns, then calls the direct ``wait`` tool on its own.
_WAITING_SCRIPTS: dict[str, Script] = {
    _WAITING_PARENT_TASK: [
        ("run_typescript", {"code": _SPAWN_PROGRAM}),
        ("wait", {"timeout_ms": 20_000}),
    ],
    _SLOW_CHILD_TASK: [("run_typescript", {"code": _SLOW_CHILD_PROGRAM})],
}


@pytest.fixture()
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return build_trusted_project(tmp_path / "project", monkeypatch)


@pytest.fixture()
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """The directories each AGENTS.md lookup run in a sandbox looks in."""
    looked_in: list[list[str]] = []
    lookup_command = _sandbox_workspace.lookup_command

    def recording(
        root: str, folders: Sequence[str], names: Sequence[str], budget: int
    ) -> LookupRequest:
        looked_in.append(list(folders))
        return lookup_command(root, folders, names, budget)

    monkeypatch.setattr(_sandbox_workspace, "lookup_command", recording)
    return looked_in


def test_a_sandboxed_session_never_loads_project_files(
    tmp_path: Path, process_services: ProcessServices
) -> None:
    """*Prepare*: Project config, skills and hooks would come from the host's disk.
    *Do*: Build a sandboxed harness process that asks for them.
    *Assert*: Host project sources are refused; user-only sources are accepted.
    """
    sandbox = RecordingSandbox(tmp_path)

    with pytest.raises(HeadlessUsageError, match="cannot load project files"):
        HarnessProcess(
            HarnessFilesManager(sources=("user", "project")),
            sandbox=sandbox,
            services=process_services,
        )
    HarnessProcess(sandbox=sandbox, services=process_services)


@pytest.mark.asyncio
async def test_the_agents_md_hook_reads_subdirectory_docs_through_the_adapter(
    project: Path, lookups: list[list[str]]
) -> None:
    """*Prepare*: The AGENTS.md hook on a host session and on a sandboxed one.
    *Do*: Read a file in a subdirectory twice in each session.
    *Assert*: Both append the same doc once, and the sandboxed one looked it
    up through the adapter, in one command.
    """
    # Prepare
    sandbox = RecordingSandbox(project)
    hook = agents_md_hook(HarnessFilesManager(sources=("user", "project")))
    host = LocalRuntimeAdapterConfig.at(cwd=project, roots=(project,))
    sandboxed = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )

    # Do
    results = []
    for session_id, config in (("host", host), ("sandbox", sandboxed)):
        context = HookContext(config=config, messages=(), session_id=session_id)
        for _ in range(2):
            result = await hook(_read_input("sub/notes.txt"), context)
            results.append([
                block.text
                for block in result.output.tool_result.content
                if isinstance(block, RustTextContentBlock)
            ])

    # Assert
    host_first, host_second, sandbox_first, sandbox_second = results
    assert sandbox_first == host_first
    assert SUB_DOC in sandbox_first[-1]
    assert host_second == sandbox_second == ["first note"]
    assert lookups == [[str(project / "sub")]]
    assert len(sandbox.commands) == 1


@pytest.mark.parametrize(
    ("write_tool", "write_arguments"),
    [
        (
            "file_system.write_file",
            {"path": "pkg/mod/AGENTS.md", "content": "# Module rules"},
        ),
        (
            "file_system.edit",
            {
                "file_path": "pkg/mod/AGENTS.md",
                "old_string": "",
                "new_string": "# Module rules",
            },
        ),
    ],
    ids=["write_file", "edit"],
)
@pytest.mark.asyncio
async def test_the_agents_md_hook_looks_in_each_sandbox_directory_once(
    project: Path,
    lookups: list[list[str]],
    write_tool: RustRuntimeBuiltinToolName,
    write_arguments: dict[str, Any],
) -> None:
    """*Prepare*: A sandboxed session over a tree with no AGENTS.md below its root.
    *Do*: Read files in it repeatedly, between Vibe's own writes of AGENTS.md
    files and bash commands, one naming AGENTS.md.
    *Assert*: The sandbox is asked for each directory's doc once, and again
    only after a write of that doc or a command naming one, but never for a
    doc already appended; the docs written are appended.
    """
    # Prepare
    deep = project / "pkg" / "mod"
    deep.mkdir(parents=True)
    for name in ("a.py", "b.py"):
        (deep / name).write_text("x\n", encoding="utf-8")
    sandbox = RecordingSandbox(project)
    hook = agents_md_hook(HarnessFilesManager(sources=("user",)))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )
    context = HookContext(config=config, messages=(), session_id="sandbox")
    pkg, mod = str(project / "pkg"), str(deep)

    # Do
    for read in ("pkg/mod/a.py", "pkg/mod/b.py", "pkg/mod/a.py", "pkg/x.py"):
        assert _appended(await hook(_read_input(read), context)) == []
    first_lookups = list(lookups)
    (deep / "AGENTS.md").write_text("# Module rules", encoding="utf-8")
    await hook(_call_input(write_tool, write_arguments), context)
    after_write = _appended(await hook(_read_input("pkg/mod/a.py"), context))
    lookups_after_write = lookups[len(first_lookups) :]
    await hook(_call_input("file_system.bash", {"command": "ls pkg"}), context)
    await hook(_read_input("pkg/mod/b.py"), context)
    lookups_after_other_command = lookups[
        len(first_lookups) + len(lookups_after_write) :
    ]
    (project / "pkg" / "AGENTS.md").write_text("# Package rules", encoding="utf-8")
    await hook(
        _call_input(
            "file_system.bash", {"command": "echo '# Package rules' > pkg/AGENTS.md"}
        ),
        context,
    )
    seen = len(lookups)
    after_command = _appended(await hook(_read_input("pkg/mod/b.py"), context))
    lookups_after_command = lookups[seen:]

    # Assert
    assert first_lookups == [[pkg, mod]]
    assert lookups_after_write == [[mod]]
    assert len(after_write) == 1 and "# Module rules" in after_write[0]
    assert lookups_after_other_command == []
    assert lookups_after_command == [[pkg]]
    assert len(after_command) == 1 and "# Package rules" in after_command[0]
    assert "# Module rules" not in after_command[0]


class _HeldCommandsSandbox(RecordingSandbox):
    """A Recording Sandbox whose commands answer only once ``release`` is
    set, with the output they had when they were run.
    """

    def __init__(self, workspace: Path) -> None:
        super().__init__(workspace)
        self.release = asyncio.Event()
        self.waiting = asyncio.Event()

    async def execute(
        self, command: str, cwd: str, timeout: float | None
    ) -> SandboxExecResult:
        result = await super().execute(command, cwd, timeout)
        self.waiting.set()
        await self.release.wait()
        return result


class _FailingCommandsSandbox(RecordingSandbox):
    """A Recording Sandbox whose first command gets ``failure``, or raises it."""

    def __init__(self, workspace: Path, failure: SandboxExecResult | Exception) -> None:
        super().__init__(workspace)
        self.failure: SandboxExecResult | Exception | None = failure

    async def execute(
        self, command: str, cwd: str, timeout: float | None
    ) -> SandboxExecResult:
        failure, self.failure = self.failure, None
        if isinstance(failure, Exception):
            raise failure
        if failure is not None:
            return failure
        return await super().execute(command, cwd, timeout)


@pytest.mark.asyncio
async def test_a_doc_written_while_its_directory_is_read_is_looked_up_again(
    project: Path, lookups: list[list[str]]
) -> None:
    """*Prepare*: A sandboxed session over a tree with no AGENTS.md below its
    root, whose sandbox holds commands until released.
    *Do*: Read a file; while the hook waits for the directory's doc, write
    that doc with Vibe's own tool; then release the read and read again.
    *Assert*: The first read, which found no doc, appends none; the second
    looks the directory up again and appends it: the first lookup, back after
    the write, did not mark the directory as checked.
    """
    # Prepare
    (project / "pkg").mkdir()
    (project / "pkg" / "a.py").write_text("x\n", encoding="utf-8")
    sandbox = _HeldCommandsSandbox(project)
    hook = agents_md_hook(HarnessFilesManager(sources=("user",)))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )
    context = HookContext(config=config, messages=(), session_id="sandbox")
    doc = project / "pkg" / "AGENTS.md"

    # Do
    first = asyncio.ensure_future(hook(_read_input("pkg/a.py"), context))
    await sandbox.waiting.wait()
    doc.write_text("# Package rules", encoding="utf-8")
    await hook(
        _call_input(
            "file_system.write_file",
            {"path": "pkg/AGENTS.md", "content": "# Package rules"},
        ),
        context,
    )
    sandbox.release.set()
    first_appended = _appended(await first)
    second_appended = _appended(await hook(_read_input("pkg/a.py"), context))

    # Assert
    assert lookups == [[str(doc.parent)], [str(doc.parent)]]
    assert first_appended == []
    assert len(second_appended) == 1 and "# Package rules" in second_appended[0]


@pytest.mark.parametrize(
    "failure",
    [
        ConnectionError("sandbox is gone"),
        SandboxExecResult(exit_code=-1, stdout="", stderr=""),
    ],
    ids=["sandbox-gone", "exited-with-an-error"],
)
@pytest.mark.asyncio
async def test_a_directory_whose_doc_read_failed_is_looked_up_again(
    project: Path, failure: SandboxExecResult | Exception
) -> None:
    """*Prepare*: A sandboxed session over a tree with an AGENTS.md below its
    root, whose sandbox fails the first command, or whose first lookup exits
    with an error.
    *Do*: Read a file in that directory twice.
    *Assert*: The second read looks the directory up again and appends its
    doc: the failed lookup did not mark it as checked.
    """
    # Prepare
    (project / "pkg").mkdir()
    (project / "pkg" / "a.py").write_text("x\n", encoding="utf-8")
    (project / "pkg" / "AGENTS.md").write_text("# Package rules", encoding="utf-8")
    sandbox = _FailingCommandsSandbox(project, failure)
    hook = agents_md_hook(HarnessFilesManager(sources=("user",)))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )
    context = HookContext(config=config, messages=(), session_id="sandbox")

    # Do
    first = _appended(await hook(_read_input("pkg/a.py"), context))
    second = _appended(await hook(_read_input("pkg/a.py"), context))

    # Assert
    assert first == []
    assert len(second) == 1 and "# Package rules" in second[0]


@pytest.mark.parametrize("sandboxed", [False, True], ids=["host", "sandbox"])
@pytest.mark.asyncio
async def test_the_docs_one_read_brings_in_share_one_budget(
    project: Path, sandboxed: bool
) -> None:
    """*Prepare*: Three nested AGENTS.md below the root: the outermost 10 bytes
    short of the 1 MiB budget, the next 18 bytes with CRLF line ends and a
    character the budget splits, the innermost 6.
    *Do*: Read a file in the innermost directory, on the host or in a sandbox.
    *Assert*: The outermost is whole, the next cut at the 10 bytes left, its
    split character dropped and its line ends LF, with a note, and the
    innermost not shown, with a note naming its path.
    """
    # Prepare
    deep = project / "pkg" / "mod" / "deep"
    deep.mkdir(parents=True)
    (project / "pkg" / "AGENTS.md").write_text("a" * 1_048_566, encoding="utf-8")
    (project / "pkg" / "mod" / "AGENTS.md").write_bytes("0123\r\n567é9ABCDEF".encode())
    (deep / "AGENTS.md").write_text("# Deep", encoding="utf-8")
    sandbox = RecordingSandbox(project) if sandboxed else None
    hook = agents_md_hook(HarnessFilesManager(sources=("user", "project")))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )
    context = HookContext(config=config, messages=(), session_id="session")

    # Do
    appended = _appended(await hook(_read_input("pkg/mod/deep/x.py"), context))

    # Assert
    section = "Contents of {} (project instructions for this directory):\n\n{}"
    pkg, mod = project / "pkg", project / "pkg" / "mod"
    assert appended == [
        "<vibe_warning>\n"
        + "\n\n".join([
            section.format(f"{pkg}/AGENTS.md", "a" * 1_048_566),
            section.format(
                f"{mod}/AGENTS.md",
                "0123\n567\n\n"
                f"[Cut at 10 of 18 bytes: read {mod}/AGENTS.md for the rest.]",
            ),
            section.format(
                f"{deep}/AGENTS.md", f"[Not shown, 6 bytes: read {deep}/AGENTS.md.]"
            ),
        ])
        + "\n</vibe_warning>"
    ]


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (b"# Rules\r\nline two\r\n", "# Rules\nline two"),
        ("\ufeff# Rules\nline two\n".encode(), "# Rules\nline two"),
        ("# Rules\nline two\n".encode("utf-16"), "# Rules\nline two"),
        ("Use café here.\n".encode("cp1252"), "Use café here."),
    ],
    ids=["crlf", "utf-8-bom", "utf-16", "cp1252"],
)
@pytest.mark.asyncio
async def test_a_sandbox_doc_is_decoded_as_the_host_decodes_it(
    project: Path, content: bytes, text: str
) -> None:
    """*Prepare*: An AGENTS.md below the root with CRLF line ends, a byte-order
    mark, in UTF-16 or in a legacy single-byte encoding.
    *Do*: Read a file below it, on the host and in a sandbox.
    *Assert*: Both append the same text, with no byte-order mark, LF line
    ends and the legacy encoding's character.
    """
    # Prepare
    (project / "pkg").mkdir()
    (project / "pkg" / "AGENTS.md").write_bytes(content)
    hook = agents_md_hook(HarnessFilesManager(sources=("user", "project")))

    # Do
    appended = []
    for sandbox in (None, RecordingSandbox(project)):
        config = LocalRuntimeAdapterConfig.at(
            cwd=project, roots=(project,), sandbox=sandbox
        )
        context = HookContext(config=config, messages=(), session_id=str(sandbox))
        appended.append(_appended(await hook(_read_input("pkg/x.py"), context)))

    # Assert
    host, sandboxed = appended
    assert (
        host
        == sandboxed
        == [
            f"<vibe_warning>\nContents of {project}/pkg/AGENTS.md (project instructions"
            f" for this directory):\n\n{text}\n</vibe_warning>"
        ]
    )


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (
            "rules.md",
            [
                "<vibe_warning>\nContents of {pkg}/AGENTS.md (project instructions"
                " for this directory):\n\n# Linked rules\n</vibe_warning>"
            ],
        ),
        ("../../outside.md", []),
    ],
    ids=["inside-the-root", "outside-the-root"],
)
@pytest.mark.asyncio
async def test_a_linked_sandbox_doc_is_read_only_inside_the_root(
    project: Path, target: str, expected: list[str]
) -> None:
    """*Prepare*: An AGENTS.md below a sandbox's root that is a symbolic link,
    to a file in the root or to one outside it.
    *Do*: Read a file below it.
    *Assert*: The file it links to is appended only when it is in the root.
    """
    # Prepare
    pkg = project / "pkg"
    pkg.mkdir()
    (pkg / "rules.md").write_text("# Linked rules", encoding="utf-8")
    (project.parent / "outside.md").write_text("# Linked rules", encoding="utf-8")
    (pkg / "AGENTS.md").symlink_to(target)
    hook = agents_md_hook(HarnessFilesManager(sources=("user",)))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=RecordingSandbox(project)
    )
    context = HookContext(config=config, messages=(), session_id="sandbox")

    # Do
    appended = _appended(await hook(_read_input("pkg/x.py"), context))

    # Assert
    assert appended == [text.format(pkg=pkg) for text in expected]


@pytest.mark.parametrize(
    "blank",
    [
        "\ufeff".encode(),
        "\u00a0\n".encode(),
        "\u3000\n".encode(),
        "  \n".encode("utf-16"),
        "\u00a0 \u00a0\r\n".encode("cp1252"),
    ],
    ids=[
        "utf-8-bom-only",
        "no-break-space",
        "ideographic-space",
        "utf-16-spaces",
        "cp1252-no-break-spaces",
    ],
)
@pytest.mark.asyncio
async def test_a_doc_of_blank_space_is_left_out_on_the_host_and_in_a_sandbox(
    project: Path, blank: bytes
) -> None:
    """*Prepare*: An AGENTS.md below the root holding nothing but blank space
    that is not ASCII, or a byte-order mark, and a doc below it.
    *Do*: Read a file beside the inner doc twice, on the host and in a
    sandbox, after writing text into the blank doc in between.
    *Assert*: Both leave the blank doc out of the first read and append its
    text on the second: it never counted as appended.
    """
    # Prepare
    (project / "pkg" / "mod").mkdir(parents=True)
    (project / "pkg" / "AGENTS.md").write_bytes(blank)
    (project / "pkg" / "mod" / "AGENTS.md").write_text("# Module", encoding="utf-8")
    hook = agents_md_hook(HarnessFilesManager(sources=("user", "project")))
    write = _call_input(
        "file_system.write_file", {"path": "pkg/AGENTS.md", "content": "# Package"}
    )

    # Do
    appended = []
    for sandbox in (None, RecordingSandbox(project)):
        (project / "pkg" / "AGENTS.md").write_bytes(blank)
        config = LocalRuntimeAdapterConfig.at(
            cwd=project, roots=(project,), sandbox=sandbox
        )
        context = HookContext(config=config, messages=(), session_id=str(sandbox))
        first = _appended(await hook(_read_input("pkg/mod/x.py"), context))
        (project / "pkg" / "AGENTS.md").write_text("# Package", encoding="utf-8")
        await hook(write, context)
        second = _appended(await hook(_read_input("pkg/mod/x.py"), context))
        appended.append((first, second))

    # Assert
    section = "Contents of {} (project instructions for this directory):\n\n{}"
    assert (
        appended[0]
        == appended[1]
        == (
            [
                "<vibe_warning>\n"
                + section.format(f"{project}/pkg/mod/AGENTS.md", "# Module")
                + "\n</vibe_warning>"
            ],
            [
                "<vibe_warning>\n"
                + section.format(f"{project}/pkg/AGENTS.md", "# Package")
                + "\n</vibe_warning>"
            ],
        )
    )


@pytest.mark.parametrize("sandboxed", [False, True], ids=["host", "sandbox"])
@pytest.mark.asyncio
async def test_a_doc_the_budget_left_out_comes_with_the_next_read(
    project: Path, sandboxed: bool
) -> None:
    """*Prepare*: An AGENTS.md of the whole 1 MiB budget below the root, and
    one of 13 bytes below it.
    *Do*: Read a file beside the inner doc twice, on the host or in a sandbox.
    *Assert*: The first read appends the outer doc whole and a note for the
    inner one; the second appends the inner one whole.
    """
    # Prepare
    inner = project / "pkg" / "mod"
    inner.mkdir(parents=True)
    (project / "pkg" / "AGENTS.md").write_text("a" * 1_048_576, encoding="utf-8")
    (inner / "AGENTS.md").write_text("# Inner rules", encoding="utf-8")
    sandbox = RecordingSandbox(project) if sandboxed else None
    hook = agents_md_hook(HarnessFilesManager(sources=("user", "project")))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )
    context = HookContext(config=config, messages=(), session_id="session")

    # Do
    first = _appended(await hook(_read_input("pkg/mod/x.py"), context))
    second = _appended(await hook(_read_input("pkg/mod/y.py"), context))

    # Assert
    section = "Contents of {} (project instructions for this directory):\n\n{}"
    doc = f"{inner}/AGENTS.md"
    assert first == [
        "<vibe_warning>\n"
        + section.format(f"{project}/pkg/AGENTS.md", "a" * 1_048_576)
        + "\n\n"
        + section.format(doc, f"[Not shown, 13 bytes: read {doc}.]")
        + "\n</vibe_warning>"
    ]
    assert second == [
        "<vibe_warning>\n" + section.format(doc, "# Inner rules") + "\n</vibe_warning>"
    ]


class _AlwaysFailingSandbox(RecordingSandbox):
    """A Recording Sandbox whose commands all get ``failure``, or raise it."""

    def __init__(self, workspace: Path, failure: SandboxExecResult | Exception) -> None:
        super().__init__(workspace)
        self.failure = failure

    async def execute(
        self, command: str, cwd: str, timeout: float | None
    ) -> SandboxExecResult:
        self.commands.append(command)
        if isinstance(self.failure, Exception):
            raise self.failure
        return self.failure


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (
            SandboxExecResult(
                exit_code=4, stdout=";", stderr="the lookup needs base64 and head\n"
            ),
            "The AGENTS.md lookup below {project} exited with 4: the lookup needs "
            "base64 and head",
        ),
        (
            SandboxCommandTimeoutError("stopped", timeout=30.0),
            "The AGENTS.md lookup below {project} did not end within 30s",
        ),
    ],
    ids=["no-base64", "timed-out"],
)
@pytest.mark.asyncio
async def test_a_session_stops_looking_after_three_failed_lookups(
    project: Path,
    caplog: pytest.LogCaptureFixture,
    failure: SandboxExecResult | Exception,
    message: str,
) -> None:
    """*Prepare*: A sandboxed session whose every AGENTS.md lookup fails: it
    exits with 4, as in a sandbox with no ``base64``, or times out.
    *Do*: Read a file below the root five times, then once in another session.
    *Assert*: The first session runs three lookups, logs the first failure as
    a warning and its stop as an error, naming the last failure; the other
    session still looks; every read passes through.
    """
    # Prepare
    caplog.set_level("WARNING", logger="vibe")
    (project / "pkg").mkdir()
    sandbox = _AlwaysFailingSandbox(project, failure)
    hook = agents_md_hook(HarnessFilesManager(sources=("user",)))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )

    # Do
    appended = []
    commands = []
    with own_loop_errors() as loop_errors:
        for session_id in ("first",) * 5 + ("second",):
            context = HookContext(config=config, messages=(), session_id=session_id)
            appended.extend(_appended(await hook(_read_input("pkg/a.py"), context)))
            commands.append(len(sandbox.commands))

    # Assert
    error = message.format(project=project)
    assert appended == []
    assert commands == [1, 2, 3, 3, 3, 4]
    assert loop_errors == []
    assert [
        (record.levelname, record.getMessage()) for record in own_records(caplog)
    ] == [
        ("WARNING", f"Session first, failure 1 of 3: {error}"),
        (
            "ERROR",
            "Session first stops looking for AGENTS.md files after 3 failures; "
            f"the last: {error}",
        ),
        ("WARNING", f"Session second, failure 1 of 3: {error}"),
    ]


class _GoneSandbox(RecordingSandbox):
    """A Recording Sandbox that cannot be reached."""

    async def execute(
        self, command: str, cwd: str, timeout: float | None
    ) -> SandboxExecResult:
        self.commands.append(command)
        raise ConnectionError("sandbox is gone")


@pytest.mark.asyncio
async def test_a_lookup_the_sandbox_fails_is_tried_again_and_logged_once(
    project: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """*Prepare*: A sandboxed session whose sandbox cannot be reached.
    *Do*: Read a file below the root twice.
    *Assert*: Both reads look the docs up and pass through; the session logs
    one warning.
    """
    # Prepare
    caplog.set_level("WARNING", logger="vibe")
    (project / "pkg").mkdir()
    sandbox = _GoneSandbox(project)
    hook = agents_md_hook(HarnessFilesManager(sources=("user",)))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )
    context = HookContext(config=config, messages=(), session_id="session")

    # Do
    with own_loop_errors() as loop_errors:
        appended = [
            *_appended(await hook(_read_input("pkg/a.py"), context)),
            *_appended(await hook(_read_input("pkg/a.py"), context)),
        ]

    # Assert
    assert appended == []
    assert len(sandbox.commands) == 2
    assert loop_errors == []
    assert [record.getMessage() for record in own_records(caplog)] == [
        "Session session, failure 1 of 3: Sandbox failed to look up AGENTS.md "
        f"below {project}: sandbox is gone"
    ]


@pytest.mark.parametrize("sandboxed", [False, True], ids=["host", "sandbox"])
@pytest.mark.asyncio
async def test_a_read_path_that_cannot_be_resolved_is_not_a_failed_lookup(
    project: Path, caplog: pytest.LogCaptureFixture, sandboxed: bool
) -> None:
    """*Prepare*: An AGENTS.md below the root.
    *Do*: Read a path in the home of a user that does not exist three times,
    then a file beside the doc, on the host or in a sandbox.
    *Assert*: The first three reads pass through without a lookup or a log;
    the last one appends the doc.
    """
    # Prepare
    caplog.set_level("WARNING", logger="vibe")
    (project / "pkg").mkdir()
    (project / "pkg" / "AGENTS.md").write_text("# Package", encoding="utf-8")
    sandbox = RecordingSandbox(project) if sandboxed else None
    hook = agents_md_hook(HarnessFilesManager(sources=("user", "project")))
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=sandbox
    )
    context = HookContext(config=config, messages=(), session_id="session")

    # Do
    with own_loop_errors() as loop_errors:
        unresolved = [
            _appended(await hook(_read_input("~nonexistent-user/x"), context))
            for _ in range(3)
        ]
        appended = _appended(await hook(_read_input("pkg/a.py"), context))

    # Assert
    assert unresolved == [[], [], []]
    assert appended == [
        "<vibe_warning>\nContents of "
        f"{project}/pkg/AGENTS.md (project instructions for this directory):\n\n"
        "# Package\n</vibe_warning>"
    ]
    assert loop_errors == []
    assert own_records(caplog) == []
    assert sandbox is None or len(sandbox.commands) == 1


@pytest.mark.asyncio
async def test_a_host_session_keeps_looking_after_failed_reads(
    project: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: An AGENTS.md below the root, on a host whose look for docs
    fails for files named ``broken.py``.
    *Do*: Read ``broken.py`` four times, then a file beside the doc.
    *Assert*: The failed reads pass through and log one warning; the last
    read appends the doc.
    """
    # Prepare
    caplog.set_level("WARNING", logger="vibe")
    (project / "pkg").mkdir()
    (project / "pkg" / "AGENTS.md").write_text("# Package", encoding="utf-8")
    find = HarnessFilesManager.find_subdirectory_agents_md

    def failing_find(
        self: HarnessFilesManager, file_path: Path, *, skip: Collection[Path] = ()
    ) -> list[AgentsMdDoc]:
        if file_path.name == "broken.py":
            raise PermissionError("no access")
        return find(self, file_path, skip=skip)

    monkeypatch.setattr(
        HarnessFilesManager, "find_subdirectory_agents_md", failing_find
    )
    hook = agents_md_hook(HarnessFilesManager(sources=("user", "project")))
    config = LocalRuntimeAdapterConfig.at(cwd=project, roots=(project,))
    context = HookContext(config=config, messages=(), session_id="session")

    # Do
    with own_loop_errors() as loop_errors:
        failed = [
            _appended(await hook(_read_input("pkg/broken.py"), context))
            for _ in range(4)
        ]
        appended = _appended(await hook(_read_input("pkg/a.py"), context))

    # Assert
    assert failed == [[], [], [], []]
    assert appended == [
        "<vibe_warning>\nContents of "
        f"{project}/pkg/AGENTS.md (project instructions for this directory):\n\n"
        "# Package\n</vibe_warning>"
    ]
    assert loop_errors == []
    assert [
        (record.levelname, record.getMessage()) for record in own_records(caplog)
    ] == [("WARNING", "Session session could not read AGENTS.md files: no access")]


@pytest.mark.asyncio
async def test_a_write_unchecks_its_directory_whatever_the_hosts_paths_are(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A sandboxed session that has looked in a directory, on a host
    whose paths are Windows paths, written with backslashes.
    *Do*: Write that directory's AGENTS.md with Vibe's own tool.
    *Assert*: The directory is unchecked: its file name is read from the
    sandbox's POSIX path.
    """
    # Prepare
    monkeypatch.setattr(
        _agents_md_hooks,
        "sandbox_path",
        lambda path, cwd=None: PureWindowsPath(os.path.join(cwd or "", path)),
    )
    config = LocalRuntimeAdapterConfig.at(
        cwd=project, roots=(project,), sandbox=RecordingSandbox(project)
    )
    context = HookContext(config=config, messages=(), session_id="session")
    checked = {cast(Path, PureWindowsPath(project / "pkg"))}
    write = RustRuntimeBuiltinToolCall(
        name="file_system.write_file",
        arguments={"path": "pkg/AGENTS.md", "content": "# Package"},
    )

    # Do
    _agents_md_hooks._forget_changed_lookups(checked, write, context)

    # Assert
    assert checked == set()


@pytest.mark.parametrize("sandboxed", [False, True], ids=["host", "sandbox"])
@pytest.mark.asyncio
async def test_a_subagent_works_in_its_parents_workspace(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    lookups: list[list[str]],
    sandboxed: bool,
) -> None:
    """*Prepare*: A scripted parent that reads a file, tries a process tool,
    spawns a subagent that reads a file and runs a command, and lists its
    children until that one is done.
    *Do*: Run it headless on the host and against a Sandbox Adapter.
    *Assert*: Both see the same workspace and docs and start the process, the
    sandboxed ones through the adapter. The child ends idle and its completion
    reaches the parent's next model request.
    """
    # Prepare
    scripted = ScriptedModel(_SCRIPTS)
    monkeypatch.setattr(EXECUTE_COMPLETION, scripted)
    sandbox = RecordingSandbox(project) if sandboxed else None
    monkeypatch.setenv("XDG_STATE_HOME", str(project.parent / "state"))
    host = LocalHarnessHost()

    # Do
    stop = await run_turn(host, _options(project, sandbox), _PARENT_TASK)
    await host.close()

    # Assert
    assert stop is None
    parent = scripted.final_input(_PARENT_TASK)
    child = scripted.final_input(_CHILD_TASK)
    assert SUB_DOC in parent
    assert "first note" in child
    assert "processId" in parent
    # Spawn returns at once; the child's result is pushed to the parent as a
    # notification, not returned by a wait.
    assert _program_result(scripted)["child"]["status"] == "idle"
    assert "Subagent reader completed turn 1." in parent
    if sandbox is None:
        return
    operations = sandbox.helper_operations
    assert [str(project / "sub")] in lookups
    tool_operations = [
        operation for operation in operations if not operation.startswith("skills-")
    ]
    assert "process" in tool_operations
    # The child's first command reads the login profile in a run of its own.
    assert sorted(op for op in tool_operations if op != "process") == [
        "bash",
        "file",
        "file",
        "login-env",
    ]
    assert "inside" in child


@pytest.mark.parametrize("sandboxed", [False, True], ids=["host", "sandbox"])
@pytest.mark.asyncio
async def test_a_parent_that_waits_gets_its_subagents_answer(
    project: Path, monkeypatch: pytest.MonkeyPatch, sandboxed: bool
) -> None:
    """*Prepare*: A scripted parent that spawns a subagent, then calls ``wait``.
    *Do*: Run it headless on the host and against a Sandbox Adapter.
    *Assert*: The wait wakes on the child's result, which reaches the parent's
    next model request in the same Turn.
    """
    # Prepare
    scripted = ScriptedModel(_WAITING_SCRIPTS)
    monkeypatch.setattr(EXECUTE_COMPLETION, _child_ends_after_parent_waits(scripted))
    sandbox = RecordingSandbox(project) if sandboxed else None
    monkeypatch.setenv("XDG_STATE_HOME", str(project.parent / "state"))
    host = LocalHarnessHost()

    # Do
    stop = await run_turn(host, _options(project, sandbox), _WAITING_PARENT_TASK)
    await host.close()

    # Assert
    assert stop is None
    assert "first note" in scripted.final_input(_SLOW_CHILD_TASK)
    [waited] = [
        message
        for message in scripted.final_requests[_WAITING_PARENT_TASK]
        if message.get("role") == "tool" and message.get("name") == "wait"
    ]
    assert json.loads(waited["content"][0]["text"]) == {"reason": "input_available"}
    assert "Subagent reader completed turn 1." in scripted.final_input(
        _WAITING_PARENT_TASK
    )


def _child_ends_after_parent_waits(
    scripted: ScriptedModel,
) -> Callable[..., Awaitable[Any]]:
    """The child's last model call is held until the parent's model asked for
    ``wait``. A result that lands before that request goes into it, so the
    wait would find no input and run to its timeout.
    """
    parent_waits = asyncio.Event()

    async def complete(
        action: Any, messages: list[Any], *args: Any, **kwargs: Any
    ) -> Any:
        dumped = [
            message.model_dump(mode="json", by_alias=True) for message in messages
        ]
        is_parent = any(
            message.get("role") == "user"
            and _WAITING_PARENT_TASK in json.dumps(message)
            for message in dumped
        )
        tool_results = sum(1 for message in dumped if message.get("role") == "tool")
        if not is_parent and tool_results:
            await parent_waits.wait()
        result = await scripted(action, messages, *args, **kwargs)
        if is_parent and tool_results == 1:
            parent_waits.set()
        return result

    return complete


def _program_result(scripted: ScriptedModel) -> dict[str, Any]:
    """What the parent's ``run_typescript`` program returned."""
    [result] = [
        message
        for message in scripted.final_requests[_PARENT_TASK]
        if message.get("role") == "tool" and message.get("name") == "run_typescript"
    ]
    return json.loads(result["content"][0]["text"])


def _options(project: Path, sandbox: RecordingSandbox | None) -> LocalHarnessOptions:
    return LocalHarnessOptions(
        client=ClientDescriptor(
            info=ClientInfo(name="vibe_test", title="Vibe test", version="0"),
            capabilities=ClientCapabilities(callback_kinds=["approval", "user_input"]),
        ),
        session_options=SessionOptions(
            cwd=None if sandbox is not None else str(project),
            approval_policy=ApprovalPolicyName.AUTO_APPROVE,
            trust_workspace=sandbox is None,
            headless=True,
        ),
        sandbox=sandbox,
    )


def _read_input(path: str) -> RustPostToolCallHookInput:
    return _call_input("file_system.read_file", {"path": path})


def _call_input(
    name: RustRuntimeBuiltinToolName, arguments: dict[str, Any]
) -> RustPostToolCallHookInput:
    return RustPostToolCallHookInput(
        tool_call=RustHookToolCall(
            action_id="action-1",
            call_id="call-1",
            call=RustRuntimeBuiltinToolCall(name=name, arguments=arguments),
        ),
        tool_result=RustToolSuccessResult(
            content=[RustTextContentBlock(text="first note")]
        ),
    )


def _appended(result: RustPostToolCallHookResult) -> list[str]:
    return [
        block.text
        for block in result.output.tool_result.content[1:]
        if isinstance(block, RustTextContentBlock)
    ]


@pytest.mark.asyncio
async def test_an_auto_approve_sandboxed_start_keeps_other_session_grants(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: Another session's trust grant on the sandbox's workspace.
    *Do*: Start a sandboxed session there with auto-approve, which rebuilds its
    context for the auto-approve policy.
    *Assert*: It runs that policy and the other session's grant stays: a
    sandboxed build grants no trust, so the rebuild has none to revoke.
    """
    # Prepare
    from vibe.core.trusted_folders import trusted_folders_manager

    monkeypatch.setenv("XDG_STATE_HOME", str(project.parent / "state"))
    monkeypatch.setattr(trusted_folders_manager, "_session_trusted", [])
    trusted_folders_manager.trust_for_session(project)
    options = _options(project, RecordingSandbox(project))
    options = replace(
        options,
        session_options=options.session_options.model_copy(
            update={
                "approval_policy": None,
                "auto_approve": True,
                "trust_workspace": True,
            }
        ),
    )
    host = LocalHarnessHost()

    # Do
    session = await host.start(options)
    try:
        policy = session.resources.agents.active_policy.name
        grants = trusted_folders_manager._session_trusted.count(str(project.resolve()))
    finally:
        await session.close()
        await host.close()

    # Assert
    assert policy == ApprovalPolicyName.AUTO_APPROVE
    assert grants == 1
