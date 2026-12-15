from __future__ import annotations

from pathlib import Path

from git import Repo
from pydantic import JsonValue
import pytest

pytest.importorskip("mistralai_vibe_local_harness.vibe")

from mistralai_vibe_local_harness.protocol import (
    RustAlwaysHookSelector as Always,
    RustHarnessHookBinding,
    RustHookToolCall,
    RustPostToolCallHookInput,
    RustProtocolError,
    RustRuntimeBuiltinToolCall,
    RustTextContentBlock,
    RustToolFailureResult,
    RustToolSuccessResult,
)
from mistralai_vibe_local_harness.vibe import (
    CompiledHooks,
    HookContext,
    LocalRuntimeAdapterConfig,
)
from vibe.app_server._agents_md_hooks import (
    AGENTS_MD_HOOK_BINDING_ID,
    agents_md_hook,
    merge_agents_md_hook,
    register_access_roots,
)
from vibe.core.config.harness_files import HarnessFilesManager
from vibe.core.git.worktree import WorktreeRepository
from vibe.core.trusted_folders import trusted_folders_manager
from vibe.utils import VIBE_WARNING_TAG


@pytest.fixture()
def _trusted_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(trusted_folders_manager, "is_trusted", lambda _, **__: True)
    monkeypatch.setattr(
        trusted_folders_manager, "find_trust_root", lambda path: path.resolve()
    )
    return tmp_path


def _context(tmp_path: Path, session_id: str = "session-1") -> HookContext:
    # Production adapter configs always list the cwd among workspace_roots
    # (it is the file sandbox), so tests default to that shape: trust-gating
    # regressions surface instead of hiding behind the empty default.
    return HookContext(
        config=LocalRuntimeAdapterConfig.at(cwd=tmp_path, roots=(tmp_path,)),
        messages=(),
        session_id=session_id,
    )


def _read_call(path: str) -> RustHookToolCall:
    return RustHookToolCall(
        action_id="action-1",
        call_id="call-1",
        call=RustRuntimeBuiltinToolCall(
            name="file_system.read_file", arguments={"path": path}
        ),
    )


def _hook_input(
    call: RustHookToolCall, result: RustToolSuccessResult | RustToolFailureResult
) -> RustPostToolCallHookInput:
    return RustPostToolCallHookInput(tool_call=call, tool_result=result)


def _success() -> RustToolSuccessResult:
    return RustToolSuccessResult(content=[RustTextContentBlock(text="hello")])


@pytest.mark.asyncio
async def test_read_appends_undiscovered_agents_md(
    tmp_path: Path, _trusted_project: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("# Sub instructions", encoding="utf-8")
    (sub / "file.py").write_text("hello", encoding="utf-8")

    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=tmp_path)
    )
    result = await handler(
        _hook_input(_read_call("sub/file.py"), _success()), _context(tmp_path)
    )

    appended = result.output.tool_result.content[-1]
    assert isinstance(appended, RustTextContentBlock)
    assert appended.text == (
        f"<{VIBE_WARNING_TAG}>\nContents of {sub.resolve()}/AGENTS.md (project "
        "instructions for this directory):\n\n# Sub instructions\n"
        f"</{VIBE_WARNING_TAG}>"
    )
    # The read's own content is preserved ahead of the injected section.
    original = result.output.tool_result.content[0]
    assert isinstance(original, RustTextContentBlock)
    assert original.text == "hello"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("structured", "rendered"),
    [
        (
            {"path": "sub/file.py", "content": "héllo\n", "lines_read": 1},
            '{"path":"sub/file.py","content":"héllo\\n","lines_read":1}',
        ),
        ("plain output", "plain output"),
    ],
)
async def test_a_structured_only_result_keeps_its_output_ahead_of_the_agents_md(
    tmp_path: Path, _trusted_project: Path, structured: JsonValue, rendered: str
) -> None:
    """*Prepare*: A read result with no content, its output only in
        structured_content, under a directory with its own AGENTS.md.
    *Do*: Run the hook on it.
    *Assert*: The content shows the model that output, rendered as Core
        would render it alone, then the AGENTS.md section.
    """
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("# Sub instructions", encoding="utf-8")
    (sub / "file.py").write_text("héllo\n", encoding="utf-8")
    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=tmp_path)
    )
    read_result = RustToolSuccessResult(structured_content=structured)

    result = await handler(
        _hook_input(_read_call("sub/file.py"), read_result), _context(tmp_path)
    )

    output, section = result.output.tool_result.content
    assert isinstance(output, RustTextContentBlock)
    assert output.text == rendered
    assert isinstance(section, RustTextContentBlock)
    assert "# Sub instructions" in section.text
    assert result.output.tool_result.structured_content == structured


@pytest.mark.asyncio
async def test_a_result_with_no_output_gets_only_the_agents_md(
    tmp_path: Path, _trusted_project: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("# Sub instructions", encoding="utf-8")
    (sub / "file.py").write_text("", encoding="utf-8")
    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=tmp_path)
    )

    result = await handler(
        _hook_input(_read_call("sub/file.py"), RustToolSuccessResult()),
        _context(tmp_path),
    )

    (section,) = result.output.tool_result.content
    assert isinstance(section, RustTextContentBlock)
    assert "# Sub instructions" in section.text


@pytest.mark.asyncio
async def test_injection_deduplicates_per_session(
    tmp_path: Path, _trusted_project: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("# Sub", encoding="utf-8")
    (sub / "a.py").write_text("a", encoding="utf-8")
    (sub / "b.py").write_text("b", encoding="utf-8")

    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=tmp_path)
    )
    first = await handler(
        _hook_input(_read_call("sub/a.py"), _success()), _context(tmp_path)
    )
    second = await handler(
        _hook_input(_read_call("sub/b.py"), _success()), _context(tmp_path)
    )
    assert len(first.output.tool_result.content) == 2
    # Same session: the directory's doc is already injected, so the result
    # passes through untouched.
    assert len(second.output.tool_result.content) == 1

    # A different session (or subagent) starts with a fresh dedup set.
    third = await handler(
        _hook_input(_read_call("sub/b.py"), _success()),
        _context(tmp_path, session_id="session-2"),
    )
    assert len(third.output.tool_result.content) == 2


@pytest.mark.asyncio
async def test_a_doc_already_appended_leaves_the_budget_to_the_next(
    tmp_path: Path, _trusted_project: Path
) -> None:
    """*Prepare*: An AGENTS.md 10 bytes short of the 1 MiB budget, and one of 16
    bytes below it.
    *Do*: Read a file beside the first, then one beside the second.
    *Assert*: The second read appends the second doc whole: the first, already
        appended, is not read again and takes none of its budget.
    """
    # Prepare
    inner = tmp_path / "pkg" / "mod"
    inner.mkdir(parents=True)
    (tmp_path / "pkg" / "AGENTS.md").write_text("a" * 1_048_566, encoding="utf-8")
    (inner / "AGENTS.md").write_text("0123456789ABCDEF", encoding="utf-8")
    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=tmp_path)
    )

    # Do
    await handler(_hook_input(_read_call("pkg/a.py"), _success()), _context(tmp_path))
    result = await handler(
        _hook_input(_read_call("pkg/mod/b.py"), _success()), _context(tmp_path)
    )

    # Assert
    appended = result.output.tool_result.content[-1]
    assert isinstance(appended, RustTextContentBlock)
    assert appended.text == (
        f"<{VIBE_WARNING_TAG}>\nContents of {inner.resolve()}/AGENTS.md (project "
        "instructions for this directory):\n\n0123456789ABCDEF\n"
        f"</{VIBE_WARNING_TAG}>"
    )


@pytest.mark.asyncio
async def test_non_read_calls_and_failures_pass_through(
    tmp_path: Path, _trusted_project: Path
) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    (sub / "AGENTS.md").write_text("# Sub", encoding="utf-8")
    (sub / "file.py").write_text("hello", encoding="utf-8")

    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=tmp_path)
    )

    write_call = RustHookToolCall(
        action_id="action-1",
        call_id="call-1",
        call=RustRuntimeBuiltinToolCall(
            name="file_system.write_file",
            arguments={"path": "sub/file.py", "content": "x"},
        ),
    )
    write_result = await handler(
        _hook_input(write_call, _success()), _context(tmp_path)
    )
    assert len(write_result.output.tool_result.content) == 1

    failure = RustToolFailureResult(
        content=[], error=RustProtocolError(code="io", message="boom", retryable=False)
    )
    failed_read = await handler(
        _hook_input(_read_call("sub/file.py"), failure), _context(tmp_path)
    )
    assert failed_read.output.tool_result is failure


@pytest.mark.asyncio
async def test_untrusted_cwd_does_not_inject_despite_production_roots(
    tmp_path: Path, _trusted_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for the trust gate: production adapter configs list
    the cwd among workspace_roots, but an untrusted cwd must still inject
    nothing — the handler drops the cwd from the roots it passes to
    ``for_session`` so the trust gate stays in charge of it.
    """
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "AGENTS.md").write_text("# Outside", encoding="utf-8")
    (outside / "file.py").write_text("hello", encoding="utf-8")

    # Untrusted project layer: the cwd contributes no project root.
    monkeypatch.setattr(trusted_folders_manager, "is_trusted", lambda _, **__: False)
    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=tmp_path)
    )
    result = await handler(
        _hook_input(_read_call("outside/file.py"), _success()), _context(tmp_path)
    )
    assert len(result.output.tool_result.content) == 1


@pytest.mark.asyncio
async def test_an_entered_worktree_injects_no_agents_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A session that entered an untrusted worktree carrying a
        nested AGENTS.md, then a second one.
    *Do*: Read a file under the first.
    *Assert*: Its AGENTS.md is not injected.
    """
    # Prepare
    repo = Repo.init(tmp_path / "repo", initial_branch="main")
    repo.config_writer().set_value("user", "name", "T").release()
    repo.config_writer().set_value("user", "email", "t@e.com").release()
    (tmp_path / "repo" / "file.txt").write_text("x\n", encoding="utf-8")
    repo.index.add(["file.txt"])
    repo.index.commit("initial")
    with WorktreeRepository.open(tmp_path / "repo") as repository:
        worktree = repository.prepare_auto(suggested_name="pr").root.resolve()
        current = repository.prepare_auto(suggested_name="next").root.resolve()
    (worktree / "sub").mkdir()
    (worktree / "sub" / "AGENTS.md").write_text("# Theirs", encoding="utf-8")
    (worktree / "sub" / "file.py").write_text("hello", encoding="utf-8")
    checkout = (tmp_path / "repo").resolve()
    monkeypatch.setattr(
        trusted_folders_manager, "is_trusted", lambda path, **__: path == checkout
    )
    handler = agents_md_hook(
        HarnessFilesManager(sources=("user", "project"), cwd=checkout)
    )
    context = HookContext(
        config=LocalRuntimeAdapterConfig.at(cwd=current, roots=(current, worktree)),
        messages=(),
        session_id="session-1",
    )

    # Do
    result = await handler(
        _hook_input(_read_call(str(worktree / "sub" / "file.py")), _success()), context
    )

    # Assert
    assert len(result.output.tool_result.content) == 1


@pytest.mark.asyncio
async def test_a_read_in_an_access_root_brings_in_no_agents_md(tmp_path: Path) -> None:
    primary, other = (tmp_path / "primary").resolve(), (tmp_path / "other").resolve()
    primary.mkdir()
    (other / "sub").mkdir(parents=True)
    (other / "sub" / "AGENTS.md").write_text("# Other", encoding="utf-8")
    (other / "sub" / "file.py").write_text("hello", encoding="utf-8")
    register_access_roots(primary, (primary, other), (other,))
    handler = agents_md_hook(HarnessFilesManager(sources=("user", "project")))
    context = HookContext(
        config=LocalRuntimeAdapterConfig.at(cwd=primary, roots=(primary, other)),
        messages=(),
        session_id="session-1",
    )

    result = await handler(
        _hook_input(_read_call(str(other / "sub" / "file.py")), _success()), context
    )

    assert len(result.output.tool_result.content) == 1


def test_merge_binds_the_hook_without_touching_handlers() -> None:
    merged = merge_agents_md_hook(CompiledHooks())
    assert [binding.id for binding in merged.bindings] == [AGENTS_MD_HOOK_BINDING_ID]
    assert merged.bindings[0].point == "post_tool_call"
    # The handler stays Host-global: a session's handler map is the foreign
    # channel, which surfaces public run notices a builtin must not emit.
    assert not merged.handlers.post_tool_call


def test_merge_takes_an_order_unique_against_foreign_bindings() -> None:
    # Foreign hooks are numbered 0..n-1 by enumerate and the Core rejects a
    # duplicate order across all bindings, so the builtin must slot after the
    # last one — a constant order would break every session with user hooks.
    foreign = RustHarnessHookBinding(
        id="user:guard", point="pre_tool_call", order=0, selector=Always()
    )
    merged = merge_agents_md_hook(
        CompiledHooks(bindings=(foreign, foreign.model_copy(update={"order": 3})))
    )
    builtin = merged.bindings[-1]
    assert builtin.id == AGENTS_MD_HOOK_BINDING_ID
    assert builtin.order == 4
    assert [binding.order for binding in merged.bindings] == [0, 3, 4]


def test_a_workspace_reads_only_the_access_roots_registered_for_it(
    tmp_path: Path,
) -> None:
    """*Prepare*: Access roots registered for two workspaces of one cwd.
    *Do*: Look up a third workspace of that cwd holding both sets of roots.
    *Assert*: It borrows neither registration: a workspace's access roots are
        the ones registered for exactly it.
    """
    from mistralai_vibe_local_harness.vibe import SessionWorkspace
    from vibe.app_server._agents_md_hooks import access_roots_for, register_access_roots

    cwd, other, attachments = (
        tmp_path / "project",
        tmp_path / "other",
        tmp_path / "attachments",
    )
    register_access_roots(cwd, (cwd, other), (other,))
    register_access_roots(cwd, (cwd, other, attachments), (attachments,))

    holding_both = SessionWorkspace(
        cwd=cwd, roots=(cwd, other, attachments, tmp_path / "more")
    )

    assert access_roots_for(holding_both) == ()
