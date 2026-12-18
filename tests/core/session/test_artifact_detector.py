"""Tests for the session artifact detector (vibe.core.session.artifact_detector)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
from typing import Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from vibe.core.session.artifact_detector import (
    CheckedOutPullRequest,
    DetectedPullRequest,
    cli_binary_source,
    extract_checked_out_prs,
    extract_draft_from_command,
    extract_pr_from_tool_result,
    extract_prs_from_output,
    find_cli_binary,
    is_pr_creation_command,
    pr_creation_limit,
    pr_creation_output_first,
    pr_creation_tool_provider,
    resolve_checked_out_pr,
    resolve_gitlab_repo_id,
    resolve_own_branch_pr,
)
from vibe.utils.session_environment import SessionEnvironment, using_session_environment


class TestIsPrCreationCommand:
    def test_gh_pr_create(self):
        assert is_pr_creation_command("gh pr create --title 'Fix bug'") == "github"
        assert is_pr_creation_command("gh pr create --fill") == "github"

    def test_glab_mr_create(self):
        assert is_pr_creation_command("glab mr create -t 'Fix'") == "gitlab"

    def test_not_pr_creation(self):
        assert is_pr_creation_command("gh pr list") is None
        assert is_pr_creation_command("glab mr list") is None
        assert is_pr_creation_command("git push origin main") is None
        assert is_pr_creation_command("echo hello") is None

    def test_case_insensitive(self):
        assert is_pr_creation_command("GH PR CREATE") == "github"
        assert is_pr_creation_command("Glab Mr Create") == "gitlab"

    def test_search_commands_do_not_match(self):
        """A creation command quoted or echoed by another command is not one."""
        assert is_pr_creation_command("rg 'gh pr create'") is None
        assert is_pr_creation_command('rg "gh pr create"') is None
        assert is_pr_creation_command("rg 'glab mr create'") is None
        assert is_pr_creation_command("echo gh pr create") is None
        assert is_pr_creation_command('echo "a && gh pr create"') is None

    def test_compound_commands_match(self):
        """A creation starting a command position still matches."""
        assert is_pr_creation_command("git push && gh pr create --fill") == "github"
        assert is_pr_creation_command("git push; glab mr create -t 'Fix'") == "gitlab"
        assert is_pr_creation_command("git push\ngh pr create") == "github"
        assert is_pr_creation_command("(gh pr create --fill)") == "github"
        assert is_pr_creation_command("cat x | glab mr create") == "gitlab"
        assert is_pr_creation_command("  gh pr create --fill") == "github"

    def test_creation_behind_shell_reserved_words_matches(self):
        assert (
            is_pr_creation_command("for b in x y; do gh pr create --head $b; done")
            == "github"
        )
        assert is_pr_creation_command("if true; then gh pr create; fi") == "github"
        assert is_pr_creation_command("if x; then :; else gh pr create; fi") == "github"
        assert is_pr_creation_command("while read b; do glab mr create; done") == (
            "gitlab"
        )
        assert is_pr_creation_command("{ gh pr create; }") == "github"
        assert is_pr_creation_command("echo do gh pr create") is None

    def test_compound_close_then_create_matches(self):
        """The real-world compound command: cd && close && create."""
        cmd = (
            'cd "/tmp/worktree" && gh pr close 66122 --comment "Closing." '
            "&& gh pr create --base main --draft "
            '--title "docs: tweak" --body "Body." --head artifact-autoopen-test-1'
        )
        assert is_pr_creation_command(cmd) == "github"

    def test_reopen_matches(self):
        assert is_pr_creation_command("gh pr reopen 123") == "github"
        assert is_pr_creation_command("git push && gh pr reopen 123") == "github"
        assert is_pr_creation_command("glab mr reopen 7") == "gitlab"
        assert is_pr_creation_command("gh pr close 123") is None

    def test_global_flags_between_cli_and_subcommand(self):
        """``gh -R o/r pr create`` / ``glab --hostname h mr create`` match."""
        assert is_pr_creation_command("gh -R org/repo pr create") == "github"
        assert is_pr_creation_command("gh --repo org/repo pr create") == "github"
        assert is_pr_creation_command("gh --repo=org/repo pr create") == "github"
        assert (
            is_pr_creation_command("gh --hostname github.example.com pr create")
            == "github"
        )
        assert is_pr_creation_command("glab -R group/proj mr create") == "gitlab"
        assert (
            is_pr_creation_command("glab --hostname gitlab.example.com mr create")
            == "gitlab"
        )
        assert is_pr_creation_command("gh -R org/repo pr reopen 5") == "github"

    def test_path_qualified_binary(self):
        """``/usr/local/bin/gh pr create`` matches; a bare lookalike does not."""
        assert is_pr_creation_command("/usr/local/bin/gh pr create") == "github"
        assert is_pr_creation_command("/usr/bin/glab mr create") == "gitlab"
        assert is_pr_creation_command("echo /usr/local/bin/gh pr create") is None
        assert is_pr_creation_command("notgh pr create") is None

    @pytest.mark.parametrize(
        "command",
        [
            "perl -e 'alarm 90; exec @ARGV' gh pr create --draft --title 'T' 2>&1 | tail -3",
            "cd ~/dev/other && perl -e 'alarm 90; exec @ARGV' gh pr create --fill",
            "timeout 90 gh pr create --fill",
            "env GH_HOST=github.com gh pr create --fill",
            "GH_TOKEN=x gh pr create --fill",
            "nohup gh pr create --fill",
            "command gh pr create --fill",
            "exec gh pr create --fill",
            "sudo -u me /usr/local/bin/gh pr create --fill",
            "timeout 60 glab mr create -t 'Fix'",
            "timeout 60 gh pr reopen 5",
        ],
    )
    def test_wrapped_creation_matches(self, command: str):
        """A creation run through a wrapper (``perl -e 'alarm'``, ``timeout``,
        ``env``...) is still one.
        """
        assert is_pr_creation_command(command) is not None

    def test_creation_after_a_heredoc_with_an_apostrophe_matches(self):
        command = (
            "cat > /tmp/pr.md <<'EOF'\n"
            "Leave a running operation's receipt to it.\n"
            "EOF\n"
            "cd /tmp/wt && perl -e 'alarm 90; exec @ARGV' gh pr create "
            '--title "fix: keep an operation\'s receipt" --body-file /tmp/pr.md'
        )
        assert is_pr_creation_command(command) == "github"
        assert (
            is_pr_creation_command(
                "gh pr create --body-file - <<'EOF'\nIt's done.\nEOF"
            )
            == "github"
        )

    @pytest.mark.parametrize(
        "command",
        [
            "cat > pr.md <<'PR-BODY'\nit's\nPR-BODY\ngh pr create --title 'x'",
            "cat > pr.md <<'END.md'\nit's\nEND.md\ngh pr create --title 'x'",
            "cat > pr.md <<\\EOF\nit's\nEOF\ngh pr create --title 'x'",
            "gh pr create --body \"$(cat <<'EOF'\nIt's done.\nEOF\n)\"",
            "rg 'a <<EOF'\ngh pr create --fill\nEOF",
            "echo $((1<<2))\ngh pr create --fill\n2",
            "cat > pr.md <<'EOF'\nIt's done.\nEOF\nls **/*(.) ; gh pr create --title 'x'",
            "cat <<EOF\n$(gh pr create --fill)\nEOF",
            "cat <<EOF\n${x:-$(gh pr create --fill)}\nEOF",
            pytest.param(
                "cat > pr.md <<EOF\nRun `gh pr create` later\nEOF",
                marks=pytest.mark.xfail(
                    strict=True,
                    reason="tree-sitter-bash does not parse backticks in a"
                    " heredoc body, so the body is blanked whole",
                ),
            ),
        ],
    )
    def test_creation_around_any_heredoc_matches(self, command: str):
        assert is_pr_creation_command(command) == "github"

    @pytest.mark.parametrize(
        "command",
        [
            "echo gh pr create",
            "cat > notes.md <<EOFX\nEOF\nthen run gh pr create\nEOFX",
            "cat > notes.md <<EOF\nthen run gh pr create\nEOF",
            "cat > notes.md <<-'EOF'\n\tthen run gh pr create\n\tEOF\ngit status",
            "printf '%s' gh pr create",
            "git commit -m 'use gh pr create'",
            "foo-gh pr create",
            "my_gh pr create",
            "gh.sh pr create",
            "ssh pr create",
            "echo done # gh pr create",
        ],
    )
    def test_text_mentioning_a_creation_does_not_match(self, command: str):
        assert is_pr_creation_command(command) is None

    @pytest.mark.parametrize(
        "command",
        [
            "cat > notes.md <<EOF\n  EOF\nthen run gh pr create\nEOF",
            "cat > notes.md <<-EOF\n  EOF\nthen run gh pr create\nEOF",
            "cat > notes.md <<EOF\nEOF \nthen run gh pr create\nEOF",
        ],
    )
    @pytest.mark.xfail(
        strict=True,
        reason="tree-sitter-bash ends a heredoc on an indented or padded"
        " delimiter line; bash does not",
    )
    def test_heredoc_ended_only_by_the_exact_delimiter_line(self, command: str):
        assert is_pr_creation_command(command) is None

    @pytest.mark.parametrize(
        "command",
        [
            "cat <<A <<B\na\nA\nit's\nB\ngh pr create --title 'x'",
            "cat > pr.md <<EOF\nIt's ${x\nEOF\ngh pr create --title 'x'",
        ],
    )
    @pytest.mark.xfail(
        strict=True,
        reason="a heredoc body inside or after an ERROR node is kept as code,"
        " as before parsing",
    )
    def test_creation_after_a_heredoc_the_grammar_cannot_read(self, command: str):
        assert is_pr_creation_command(command) == "github"


class TestPrCreationLimit:
    def test_counts_creation_and_reopen_segments(self):
        assert pr_creation_limit("gh pr create --fill") == 1
        assert pr_creation_limit("gh pr list && gh pr create --fill") == 1
        assert pr_creation_limit("gh pr create -H a; gh pr reopen 5") == 2
        assert pr_creation_limit("glab mr create && glab mr create") == 2
        assert pr_creation_limit("gh pr list") == 0

    def test_a_creation_in_a_loop_is_unbounded(self):
        assert (
            pr_creation_limit("for b in x y; do gh pr create --head $b; done") is None
        )
        assert (
            pr_creation_limit("while read b; do git push; glab mr create; done") is None
        )
        assert pr_creation_limit("for b in x\ndo\n  gh pr create\ndone") is None
        assert pr_creation_limit("git branch | xargs -I{} gh pr create -H {}") is None

    def test_a_creation_after_a_loop_is_counted(self):
        assert (
            pr_creation_limit("for b in x y; do git push $b; done; gh pr create") == 1
        )


def _gh(ref: str, *repo_args: str) -> CheckedOutPullRequest:
    return CheckedOutPullRequest(provider="github", ref=ref, repo_args=repo_args)


def _glab(ref: str, *repo_args: str) -> CheckedOutPullRequest:
    return CheckedOutPullRequest(provider="gitlab", ref=ref, repo_args=repo_args)


class TestExtractCheckedOutPrs:
    @pytest.mark.parametrize(
        ("command", "expected"),
        [
            ("gh pr checkout 123", [_gh("123")]),
            ("gh pr checkout -b x 7", [_gh("7")]),
            ("gh pr checkout --branch=x 8 --force", [_gh("8")]),
            (
                "gh pr checkout https://github.com/o/r/pull/44",
                [_gh("https://github.com/o/r/pull/44")],
            ),
            ("gh pr checkout my-branch", [_gh("my-branch")]),
            ("glab mr checkout 3", [_glab("3")]),
            ("glab mr checkout !4 -t", [_glab("!4")]),
            (
                "glab mr checkout https://gitlab.com/g/s/p/-/merge_requests/6",
                [_glab("https://gitlab.com/g/s/p/-/merge_requests/6")],
            ),
            ("/usr/bin/gh.exe pr checkout 5", [_gh("5")]),
            ("gh.exe pr checkout 5; glab.exe mr checkout 6", [_gh("5"), _glab("6")]),
            ("gh pr checkout 5 && gh pr checkout 5", [_gh("5")]),
            ("gh -R o/r pr checkout 9", [_gh("9", "-R", "o/r")]),
            ("gh --repo=o/r pr checkout 9", [_gh("9", "--repo=o/r")]),
            ("gh pr checkout 9 -R o/r", [_gh("9", "-R", "o/r")]),
            ("gh pr checkout 9 --repo=o/r", [_gh("9", "--repo=o/r")]),
            ("glab -R g/p mr checkout 3", [_glab("3", "-R", "g/p")]),
            ("glab mr checkout 3 --repo g/p", [_glab("3", "--repo", "g/p")]),
            (
                "gh -R o/r pr checkout https://github.com/o/r/pull/9",
                [_gh("https://github.com/o/r/pull/9", "-R", "o/r")],
            ),
            ('gh pr checkout "feature-x"', [_gh("feature-x")]),
            (
                "gh pr checkout 'https://github.com/o/r/pull/4'",
                [_gh("https://github.com/o/r/pull/4")],
            ),
            ('gh pr checkout "a;b" && echo done', [_gh("a;b")]),
            ('gh -R "o/r" pr checkout "7"', [_gh("7", "-R", "o/r")]),
            ('glab mr checkout "3" --repo "g/p"', [_glab("3", "--repo", "g/p")]),
            ('echo "gh pr checkout 5"', []),
            ("gh --hostname ghe.example.com pr checkout 5", []),
            ("gh pr checkout", []),
            ("echo gh pr checkout 5", []),
            ("rg 'gh pr checkout 5'", []),
            ("git checkout main", []),
            ("gh pr view 5", []),
            ("cd /tmp/other && gh pr checkout 12", []),
            ("(cd ../other; gh pr checkout 12)", []),
            ("pushd ../other && glab mr checkout 3", []),
            ("cd ../other && gh -R o/x pr checkout 12", [_gh("12", "-R", "o/x")]),
            (
                "cd ../other && gh pr checkout https://github.com/o/x/pull/12",
                [_gh("https://github.com/o/x/pull/12")],
            ),
            ("gh pr checkout 9 && cd ..", [_gh("9")]),
            ("(gh pr checkout 12)", [_gh("12")]),
            ("$(glab mr checkout 3)", [_glab("3")]),
            ("FOO=1 cd /other && gh pr checkout 12", []),
            ("builtin cd /other; gh pr checkout 12", []),
            ("command pushd /other && gh pr checkout 12", []),
            ("GH_REPO=o/x gh pr checkout 12", []),
            ("export GH_HOST=ghe.example.com; gh -R o/x pr checkout 12", []),
            ("GITLAB_HOST=gl.example.com glab mr checkout 3", []),
            ("CD ..\\other && gh pr checkout 12", []),
            ("Set-Location ..\\other; gh pr checkout 12", []),
            ("Push-Location ..\\other; gh pr checkout 12", []),
            ('$env:GH_REPO = "o/x"; gh pr checkout 12', []),
        ],
    )
    def test_checked_out_prs(self, command: str, expected: list[CheckedOutPullRequest]):
        assert extract_checked_out_prs(command) == expected


class TestResolveCheckedOutPr:
    @pytest.mark.asyncio
    async def test_github_ref_is_resolved_with_gh_pr_view_in_the_checkout(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: f"/usr/bin/{name}",
        )
        run = AsyncMock(return_value=b'{"url": "https://github.com/o/r/pull/9"}')
        monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)

        detected = await resolve_checked_out_pr(_gh("my-branch", "-R", "o/r"), "/repo")

        assert detected == DetectedPullRequest(
            provider="github",
            url="https://github.com/o/r/pull/9",
            host="github.com",
            owner="o",
            repo="r",
            number=9,
        )
        run.assert_awaited_once()
        assert run.await_args is not None
        assert run.await_args.args == (
            [
                "/usr/bin/gh",
                "pr",
                "view",
                "--json",
                "url,headRefName,isCrossRepository,state",
                "-R",
                "o/r",
                "--",
                "my-branch",
            ],
        )
        assert run.await_args.kwargs["cwd"] == "/repo"

    @pytest.mark.asyncio
    async def test_gitlab_ref_is_resolved_with_glab_mr_view_in_the_checkout(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: f"/usr/bin/{name}",
        )
        run = AsyncMock(
            return_value=(
                b'{"iid": 4, "web_url": "https://gitlab.com/g/p/-/merge_requests/4"}'
            )
        )
        monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)

        detected = await resolve_checked_out_pr(_glab("!4", "--repo=g/p"), "/repo")

        assert detected == DetectedPullRequest(
            provider="gitlab",
            url="https://gitlab.com/g/p/-/merge_requests/4",
            host="gitlab.com",
            project_path="g/p",
            iid=4,
        )
        assert run.await_args is not None
        assert run.await_args.args == (
            [
                "/usr/bin/glab",
                "mr",
                "view",
                "--output",
                "json",
                "--repo=g/p",
                "--",
                "!4",
            ],
        )
        assert run.await_args.kwargs["cwd"] == "/repo"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider", ["github", "gitlab"])
    @pytest.mark.parametrize("branch", ["--web", "-x"])
    async def test_a_branch_that_looks_like_a_flag_is_passed_as_the_ref(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider: Literal["github", "gitlab"],
        branch: str,
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: f"/usr/bin/{name}",
        )
        run = AsyncMock(return_value=None)
        monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)

        assert await resolve_own_branch_pr(provider, branch, "/repo") is None

        assert run.await_args is not None
        argv = run.await_args.args[0]
        assert argv[-2:] == ["--", branch]
        assert argv.index(branch) == len(argv) - 1

    @pytest.mark.asyncio
    async def test_the_lookup_runs_in_cwd_without_stdin(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/gh",
        )
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(
            return_value=(b'{"url": "https://github.com/o/r/pull/5"}', b"")
        )

        with patch(
            "asyncio.create_subprocess_exec", return_value=mock_proc
        ) as mock_exec:
            detected = await resolve_checked_out_pr(_gh("5"), "/repo")

        assert detected is not None
        assert detected.url == "https://github.com/o/r/pull/5"
        assert mock_exec.call_args.args == (
            "/usr/bin/gh",
            "pr",
            "view",
            "--json",
            "url,headRefName,isCrossRepository,state",
            "--",
            "5",
        )
        assert mock_exec.call_args.kwargs["cwd"] == "/repo"
        assert mock_exec.call_args.kwargs["stdin"] is asyncio.subprocess.DEVNULL

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("checkout", "expected"),
        [
            (
                _gh("https://github.com/o/r/pull/44", "-R", "o/r"),
                DetectedPullRequest(
                    provider="github",
                    url="https://github.com/o/r/pull/44",
                    host="github.com",
                    owner="o",
                    repo="r",
                    number=44,
                ),
            ),
            (
                _glab("https://gitlab.com/g/s/p/-/merge_requests/6"),
                DetectedPullRequest(
                    provider="gitlab",
                    url="https://gitlab.com/g/s/p/-/merge_requests/6",
                    host="gitlab.com",
                    project_path="g/s/p",
                    iid=6,
                ),
            ),
        ],
    )
    async def test_a_url_ref_needs_no_cli(
        self,
        monkeypatch: pytest.MonkeyPatch,
        checkout: CheckedOutPullRequest,
        expected: DetectedPullRequest,
    ):
        find = MagicMock()
        run = AsyncMock()
        monkeypatch.setattr("vibe.core.session.artifact_detector.find_cli_binary", find)
        monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)

        assert await resolve_checked_out_pr(checkout, None) == expected
        find.assert_not_called()
        run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_no_checkout_resolves_nothing(self, monkeypatch: pytest.MonkeyPatch):
        run = AsyncMock()
        monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)

        assert await resolve_checked_out_pr(_gh("5"), None) is None
        run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_missing_cli_resolves_nothing(self, monkeypatch: pytest.MonkeyPatch):
        run = AsyncMock()
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary", lambda name: None
        )
        monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)

        assert await resolve_checked_out_pr(_glab("3"), "/repo") is None
        run.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("checkout", "stdout"),
        [
            (_gh("5"), None),
            (_gh("5"), b"not json"),
            (_gh("5"), b"[]"),
            (_gh("5"), b'{"url": null}'),
            (_gh("5"), b'{"url": "https://gitlab.com/g/p/-/merge_requests/5"}'),
            (_glab("5"), b'{"url": "https://gitlab.com/g/p/-/merge_requests/5"}'),
        ],
        ids=[
            "command-failed",
            "not-json",
            "not-an-object",
            "null-url",
            "gh-gives-a-gitlab-url",
            "glab-without-web-url",
        ],
    )
    async def test_a_failed_or_unmatched_lookup_resolves_nothing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        checkout: CheckedOutPullRequest,
        stdout: bytes | None,
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: f"/usr/bin/{name}",
        )
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector._run_cli",
            AsyncMock(return_value=stdout),
        )

        assert await resolve_checked_out_pr(checkout, "/repo") is None

    @pytest.mark.asyncio
    async def test_a_failing_command_resolves_nothing(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/gh",
        )
        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.communicate = AsyncMock(
            return_value=(b"", b"no pull requests found for branch")
        )

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            assert await resolve_checked_out_pr(_gh("my-branch"), "/repo") is None


class TestResolveOwnBranchPr:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "stdout", "expected"),
        [
            (
                "github",
                {
                    "url": "https://github.com/o/r/pull/9",
                    "headRefName": "fix/login",
                    "isCrossRepository": False,
                    "state": "OPEN",
                },
                "https://github.com/o/r/pull/9",
            ),
            (
                "github",
                {
                    "url": "https://github.com/o/r/pull/9",
                    "headRefName": "fix/login",
                    "isCrossRepository": True,
                    "state": "OPEN",
                },
                None,
            ),
            (
                "github",
                {
                    "url": "https://github.com/o/r/pull/9",
                    "headRefName": "fix/login",
                    "state": "OPEN",
                },
                None,
            ),
            (
                "github",
                {
                    "url": "https://github.com/o/r/pull/9",
                    "headRefName": "other",
                    "isCrossRepository": False,
                    "state": "OPEN",
                },
                None,
            ),
            (
                "gitlab",
                {
                    "web_url": "https://gitlab.com/g/p/-/merge_requests/4",
                    "source_branch": "fix/login",
                    "source_project_id": 7,
                    "target_project_id": 7,
                    "state": "opened",
                },
                "https://gitlab.com/g/p/-/merge_requests/4",
            ),
            (
                "gitlab",
                {
                    "web_url": "https://gitlab.com/g/p/-/merge_requests/4",
                    "source_branch": "fix/login",
                    "source_project_id": 8,
                    "target_project_id": 7,
                    "state": "opened",
                },
                None,
            ),
            (
                "gitlab",
                {
                    "web_url": "https://gitlab.com/g/p/-/merge_requests/4",
                    "source_branch": "fix/login",
                    "state": "opened",
                },
                None,
            ),
        ],
        ids=[
            "github-same-repository",
            "github-fork",
            "github-unknown-repository",
            "github-other-branch",
            "gitlab-same-project",
            "gitlab-fork",
            "gitlab-unknown-project",
        ],
    )
    async def test_only_a_pull_request_from_the_same_repository_counts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider: Literal["github", "gitlab"],
        stdout: dict[str, object],
        expected: str | None,
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: f"/usr/bin/{name}",
        )
        run = AsyncMock(return_value=json.dumps(stdout).encode())
        monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)

        detected = await resolve_own_branch_pr(provider, "fix/login", "/worktree")

        assert (None if detected is None else detected.url) == expected
        assert run.await_args is not None
        assert run.await_args.args[0][-2:] == ["--", "fix/login"]
        assert run.await_args.kwargs["cwd"] == "/worktree"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("provider", "state", "expected"),
        [
            ("github", "OPEN", True),
            ("github", "MERGED", False),
            ("github", "CLOSED", False),
            ("github", None, False),
            ("gitlab", "opened", True),
            ("gitlab", "merged", False),
            ("gitlab", "closed", False),
            ("gitlab", "locked", False),
        ],
    )
    async def test_only_an_open_pull_request_counts(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider: Literal["github", "gitlab"],
        state: str | None,
        expected: bool,
    ):
        view: dict[str, object] = (
            {
                "url": "https://github.com/o/r/pull/9",
                "headRefName": "fix/login",
                "isCrossRepository": False,
                "isDraft": True,
            }
            if provider == "github"
            else {
                "web_url": "https://gitlab.com/g/p/-/merge_requests/4",
                "source_branch": "fix/login",
                "source_project_id": 7,
                "target_project_id": 7,
                "draft": True,
            }
        )
        if state is not None:
            view["state"] = state
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: f"/usr/bin/{name}",
        )
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector._run_cli",
            AsyncMock(return_value=json.dumps(view).encode()),
        )

        detected = await resolve_own_branch_pr(provider, "fix/login", "/worktree")

        assert (detected is not None) == expected

    @pytest.mark.asyncio
    async def test_a_checked_out_pull_request_counts_whatever_its_state(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: f"/usr/bin/{name}",
        )
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector._run_cli",
            AsyncMock(
                return_value=b'{"url": "https://github.com/o/r/pull/9", "state": "MERGED"}'
            ),
        )

        detected = await resolve_checked_out_pr(_gh("9"), "/repo")

        assert detected is not None
        assert detected.number == 9


class TestExtractPrFromOutput:
    def test_github_url_in_stdout(self):
        stdout = "https://github.com/mistralai/vibe/pull/123"
        [result] = extract_prs_from_output(stdout, "")
        assert result.provider == "github"
        assert result.host == "github.com"
        assert result.owner == "mistralai"
        assert result.repo == "vibe"
        assert result.number == 123

    def test_github_url_in_stderr(self):
        stderr = (
            "remote: Create a pull request for 'fix' on GitHub by visiting:\n"
            "remote:      https://github.com/org/repo/pull/42\n"
        )
        [result] = extract_prs_from_output("", stderr)
        assert result.provider == "github"
        assert result.number == 42

    def test_github_enterprise(self):
        """GitHub Enterprise — host captured from the URL."""
        stdout = "https://github.mycompany.com/mistralai/vibe/pull/456"
        [result] = extract_prs_from_output(stdout, "")
        assert result.provider == "github"
        assert result.host == "github.mycompany.com"
        assert result.owner == "mistralai"
        assert result.repo == "vibe"
        assert result.number == 456

    def test_gitlab_mr_url(self):
        stdout = "https://gitlab.com/group/project/-/merge_requests/7"
        [result] = extract_prs_from_output(stdout, "")
        assert result.provider == "gitlab"
        assert result.host == "gitlab.com"
        assert result.project_path == "group/project"
        assert result.iid == 7
        assert result.repo_id is None

    def test_gitlab_self_hosted(self):
        stdout = "https://gitlab.mycompany.com/team/subgroup/proj/-/merge_requests/99"
        [result] = extract_prs_from_output(stdout, "")
        assert result.provider == "gitlab"
        assert result.host == "gitlab.mycompany.com"
        assert result.project_path == "team/subgroup/proj"
        assert result.iid == 99

    def test_every_distinct_url_is_returned(self):
        stdout = (
            "https://github.com/org/repo/pull/1\n"
            "https://github.com/org/repo/pull/2\n"
            "https://github.com/org/repo/pull/1\n"
        )
        assert [pr.number for pr in extract_prs_from_output(stdout, "")] == [1, 2]

    def test_listed_urls_before_a_creation_are_not_returned(self):
        command = "gh pr list --json url --jq '.[].url' && gh pr create --fill"
        stdout = (
            "https://github.com/org/repo/pull/1\n"
            "https://github.com/org/repo/pull/2\n"
            "https://github.com/org/repo/pull/3\n"
        )
        [result] = extract_prs_from_output(stdout, "", limit=pr_creation_limit(command))
        assert result.number == 3

    def test_two_creations_return_the_last_two_urls(self):
        command = "gh pr list && gh pr create --head a && gh pr create --head b"
        stdout = (
            "https://github.com/org/repo/pull/1\n"
            "https://github.com/org/repo/pull/2\n"
            "https://github.com/org/repo/pull/3\n"
        )
        detected = extract_prs_from_output(stdout, "", limit=pr_creation_limit(command))
        assert [pr.number for pr in detected] == [2, 3]

    def test_a_url_printed_after_a_creation_is_not_returned(self):
        command = "gh pr create --fill && gh pr view 999 --json url --jq .url"
        stdout = (
            "https://github.com/org/repo/pull/5\nhttps://github.com/org/repo/pull/999\n"
        )
        [result] = extract_prs_from_output(
            stdout,
            "",
            limit=pr_creation_limit(command),
            from_start=pr_creation_output_first(command),
        )
        assert result.number == 5

    def test_creations_print_first_only_when_gh_runs_only_after_them(self):
        assert pr_creation_output_first("gh pr create && gh pr view 9") is True
        assert (
            pr_creation_output_first("git push && gh pr create && gh pr view") is True
        )
        assert pr_creation_output_first("gh pr list && gh pr create") is False
        assert pr_creation_output_first("gh pr list; gh pr create; gh pr view") is False
        assert pr_creation_output_first("gh pr create --fill") is False

    def test_a_gh_mention_that_prints_no_pr_url_is_not_output(self):
        assert pr_creation_output_first("which gh && gh pr create && gh pr view")
        assert pr_creation_output_first("cd ~/gh && gh pr create && gh pr view")
        assert pr_creation_output_first("echo gh pr list; gh pr create; gh pr view")

    def test_a_creation_in_a_loop_returns_every_url(self):
        command = "gh pr list; for b in a b; do git push; gh pr create --head $b; done"
        stdout = (
            "https://github.com/org/repo/pull/1\n"
            "https://github.com/org/repo/pull/2\n"
            "https://github.com/org/repo/pull/3\n"
        )
        detected = extract_prs_from_output(stdout, "", limit=pr_creation_limit(command))
        assert [pr.number for pr in detected] == [1, 2, 3]

    def test_the_last_printed_url_wins_under_a_limit(self):
        stdout = (
            "https://github.com/org/repo/pull/1\n"
            "https://github.com/org/repo/pull/2\n"
            "https://github.com/org/repo/pull/1\n"
        )
        [result] = extract_prs_from_output(stdout, "", limit=1)
        assert result.number == 1

    def test_no_url(self):
        assert extract_prs_from_output("Creating pull request...", "") == []
        assert extract_prs_from_output("", "") == []

    def test_github_reopen_full_output(self):
        """gh pr reopen prints owner/repo#N without a URL; the caller fills the host."""
        [detected] = extract_prs_from_output(
            "\u2713 Reopened pull request mistralai/dashboard#67176 (Fix bug)\n", ""
        )
        assert detected.provider == "github"
        assert detected.owner == "mistralai"
        assert detected.repo == "dashboard"
        assert detected.number == 67176
        assert detected.url == ""
        assert detected.host == ""

    def test_github_reopen_number_only_output(self):
        [detected] = extract_prs_from_output("reopened #67176\n", "")
        assert detected.provider == "github"
        assert detected.number == 67176
        assert detected.owner is None
        assert detected.url == ""

    def test_every_reopened_pr_is_returned(self):
        stdout = (
            "\u2713 Reopened pull request org/repo#1 (A)\n"
            "\u2713 Reopened pull request org/repo#2 (B)\n"
        )
        assert [pr.number for pr in extract_prs_from_output(stdout, "")] == [1, 2]
        detected = extract_prs_from_output("reopened #1\nreopened #2\n", "")
        assert [pr.number for pr in detected] == [1, 2]
        detected = extract_prs_from_output(
            "Reopened merge request !3\nReopened merge request !4\n", ""
        )
        assert [pr.iid for pr in detected] == [3, 4]

    def test_github_reopen_does_not_match_close_output(self):
        """A close confirmation alone is not a reopen detection."""
        assert extract_prs_from_output("closed #65834\n", "") == []

    def test_gitlab_reopen_iid_output(self):
        [detected] = extract_prs_from_output("\u2713 Reopened merge request !7\n", "")
        assert detected.provider == "gitlab"
        assert detected.iid == 7
        assert detected.url == ""

    def test_github_preferred_over_gitlab(self):
        """If both URLs appear, GitHub is checked first."""
        text = (
            "https://github.com/org/repo/pull/1\n"
            "https://gitlab.com/org/repo/-/merge_requests/2"
        )
        [result] = extract_prs_from_output(text, "")
        assert result.provider == "github"

    def test_provider_preferred_over_other_provider_url(self):
        """The provider detected from the command wins over a URL of the other
        provider mentioned in the output (e.g. an MR description linking a
        GitHub PR).
        """
        text = (
            "https://github.com/org/repo/pull/1\n"
            "https://gitlab.com/org/repo/-/merge_requests/2"
        )
        [result] = extract_prs_from_output(text, "", provider="gitlab")
        assert result.provider == "gitlab"
        assert result.iid == 2

        [result] = extract_prs_from_output(text, "", provider="github")
        assert result.provider == "github"
        assert result.number == 1

    def test_provider_falls_back_to_other_provider_url(self):
        """A provider whose own URL is absent still records the other one."""
        text = "https://github.com/org/repo/pull/1"
        [result] = extract_prs_from_output(text, "", provider="gitlab")
        assert result.provider == "github"
        assert result.number == 1

    def test_provider_preferred_for_reopen_output(self):
        """A reopen confirmation is matched for the detected provider."""
        [detected] = extract_prs_from_output(
            "https://github.com/org/repo/pull/1\n\u2713 Reopened merge request !7\n",
            "",
            provider="gitlab",
        )
        assert detected.provider == "gitlab"
        assert detected.iid == 7


class TestExtractDraftFromCommand:
    def test_gh_draft_long(self):
        assert extract_draft_from_command("gh pr create --draft", "github") is True

    def test_gh_draft_short(self):
        assert extract_draft_from_command("gh pr create -d", "github") is True

    def test_glab_draft_long(self):
        assert extract_draft_from_command("glab mr create --draft", "gitlab") is True

    def test_glab_d_is_description_not_draft(self):
        """For glab, -d means --description, NOT --draft."""
        assert (
            extract_draft_from_command('glab mr create -d "my description"', "gitlab")
            is False
        )

    def test_not_draft(self):
        assert (
            extract_draft_from_command("gh pr create --title 'Fix'", "github") is False
        )
        assert extract_draft_from_command("glab mr create -t 'Fix'", "gitlab") is False

    def test_quoted_args_do_not_poison_draft(self):
        """A ``--draft``/``-d`` inside a quoted title or body is text."""
        assert (
            extract_draft_from_command(
                "gh pr create --title 'Add --draft support'", "github"
            )
            is False
        )
        assert (
            extract_draft_from_command(
                "gh pr create --body 'fix -d the thing'", "github"
            )
            is False
        )
        # The real flag is still detected alongside quoted text.
        assert (
            extract_draft_from_command(
                "gh pr create --draft --title 'Add --draft support'", "github"
            )
            is True
        )

    def test_several_creations_are_drafts_only_when_all_are(self):
        assert (
            extract_draft_from_command(
                "gh pr create -H a --draft && gh pr create -H b", "github"
            )
            is False
        )
        assert (
            extract_draft_from_command(
                "gh pr create -H a --draft && gh pr create -H b -d", "github"
            )
            is True
        )

    def test_heredoc_body_does_not_change_the_draft_flag(self):
        body = "cat > pr.md <<'EOF'\nIt's run with --draft first.\nEOF\n"
        assert (
            extract_draft_from_command(
                body + "perl -e 'alarm 90; exec @ARGV' gh pr create --draft", "github"
            )
            is True
        )
        assert (
            extract_draft_from_command(
                body + "gh pr create --body-file pr.md", "github"
            )
            is False
        )


class TestFindCliBinary:
    def test_system_binary_found(self, monkeypatch):
        """A — system binary found via shutil.which."""
        monkeypatch.setattr("shutil.which", lambda name, path=None: "/usr/local/bin/gh")
        assert find_cli_binary("gh") == "/usr/local/bin/gh"

    def test_bundled_binary_fallback(self, monkeypatch, tmp_path):
        """C — fallback to bundled binary."""
        monkeypatch.setattr("shutil.which", lambda name, path=None: None)
        bundled = tmp_path / "vibe" / "bin" / "gh"
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        monkeypatch.setattr("vibe.VIBE_ROOT", tmp_path / "vibe")
        # Re-import to pick up the patched VIBE_ROOT
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.VIBE_ROOT", tmp_path / "vibe"
        )
        assert find_cli_binary("gh") == str(bundled)

    def test_not_found(self, monkeypatch):
        """Neither system nor bundled → None."""
        monkeypatch.setattr("shutil.which", lambda name, path=None: None)
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.VIBE_ROOT", Path("/nonexistent")
        )
        assert find_cli_binary("gh") is None

    def test_prefers_system_over_bundled(self, monkeypatch, tmp_path):
        """A is prioritized over C."""
        bundled = tmp_path / "vibe" / "bin" / "gh"
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.VIBE_ROOT", tmp_path / "vibe"
        )
        monkeypatch.setattr("shutil.which", lambda name, path=None: "/usr/local/bin/gh")
        assert find_cli_binary("gh") == "/usr/local/bin/gh"


class TestCliBinarySource:
    def test_system(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda name, path=None: "/usr/bin/gh")
        assert cli_binary_source("gh") == "system"

    def test_bundled(self, monkeypatch, tmp_path):
        monkeypatch.setattr("shutil.which", lambda name, path=None: None)
        bundled = tmp_path / "vibe" / "bin" / "glab"
        bundled.parent.mkdir(parents=True)
        bundled.touch()
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.VIBE_ROOT", tmp_path / "vibe"
        )
        assert cli_binary_source("glab") == "bundled"

    def test_none(self, monkeypatch):
        monkeypatch.setattr("shutil.which", lambda name, path=None: None)
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.VIBE_ROOT", Path("/nonexistent")
        )
        assert cli_binary_source("gh") == "none"


class TestResolveGitlabRepoId:
    @pytest.mark.asyncio
    async def test_success(self, monkeypatch):
        """glab api returns a project with an id."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/glab",
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b'{"id": 12345}', b""))

        with patch(
            "asyncio.create_subprocess_exec", return_value=mock_proc
        ) as mock_exec:
            result = await resolve_gitlab_repo_id("gitlab.com", "org/repo")
            assert result == 12345
            # Verify the command
            call_args = mock_exec.call_args
            assert call_args.args[0] == "/usr/bin/glab"
            assert "projects/org%2Frepo" in call_args.args[2]

    @pytest.mark.asyncio
    async def test_glab_not_installed(self, monkeypatch):
        """glab absent → None."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary", lambda name: None
        )
        result = await resolve_gitlab_repo_id("gitlab.com", "org/repo")
        assert result is None

    @pytest.mark.asyncio
    async def test_api_failure(self, monkeypatch):
        """glab api returns non-zero → None."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/glab",
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.communicate = AsyncMock(return_value=(b"", b"error"))

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await resolve_gitlab_repo_id("gitlab.com", "org/repo")
            assert result is None

    @pytest.mark.asyncio
    async def test_timeout_kills_process(self, monkeypatch):
        """On timeout, the process is killed."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/glab",
        )

        mock_proc = MagicMock()
        mock_proc.communicate = AsyncMock(side_effect=TimeoutError())
        mock_proc.kill = MagicMock()
        mock_proc.wait = AsyncMock()

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await resolve_gitlab_repo_id("gitlab.com", "org/repo", timeout=0.1)
            assert result is None
            mock_proc.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_cancellation_kills_process(self, monkeypatch):
        """A cancelled drain kills the child instead of leaking it."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/glab",
        )

        mock_proc = MagicMock()
        mock_proc.communicate = AsyncMock(side_effect=asyncio.CancelledError())
        mock_proc.kill = MagicMock()
        mock_proc.wait = AsyncMock()

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            with pytest.raises(asyncio.CancelledError):
                await resolve_gitlab_repo_id("gitlab.com", "org/repo")
            mock_proc.kill.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalid_json(self, monkeypatch):
        """Invalid JSON response → None."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/glab",
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b"not json", b""))

        with patch("asyncio.create_subprocess_exec", return_value=mock_proc):
            result = await resolve_gitlab_repo_id("gitlab.com", "org/repo")
            assert result is None

    @pytest.mark.asyncio
    async def test_self_hosted_passes_gitlab_host(self, monkeypatch):
        """Non-gitlab.com host is passed via GITLAB_HOST env var."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/glab",
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b'{"id": 42}', b""))

        with patch(
            "asyncio.create_subprocess_exec", return_value=mock_proc
        ) as mock_exec:
            result = await resolve_gitlab_repo_id("gitlab.mycompany.com", "org/repo")
            assert result == 42
            env = mock_exec.call_args.kwargs["env"]
            assert env["GITLAB_HOST"] == "gitlab.mycompany.com"

    @pytest.mark.asyncio
    async def test_stdin_is_devnull(self, monkeypatch):
        """The glab child never inherits the app-server's stdin (stdio RPC)."""
        monkeypatch.setattr(
            "vibe.core.session.artifact_detector.find_cli_binary",
            lambda name: "/usr/bin/glab",
        )

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.communicate = AsyncMock(return_value=(b'{"id": 1}', b""))

        with patch(
            "asyncio.create_subprocess_exec", return_value=mock_proc
        ) as mock_exec:
            await resolve_gitlab_repo_id("gitlab.com", "org/repo")
            assert mock_exec.call_args.kwargs["stdin"] is asyncio.subprocess.DEVNULL


# github-mcp-server v2.3.0 (pkg/github/pullrequests.go, CreatePullRequest),
# which connector_github_app runs: captured from a real call.
GH_MCP_CREATE_OUTPUT = (
    '{"id":"5645630404",'
    '"url":"https://github.com/doulmi/vibe-demo-archive-on-merge/pull/12"}'
)
GH_MCP_CREATE_INPUT = {
    "owner": "doulmi",
    "repo": "vibe-demo-archive-on-merge",
    "base": "main",
    "head": "dsk-2805-capture",
    "title": "capture",
    "draft": True,
}
# zereight gitlab-mcp (index.ts, create_merge_request): JSON.stringify of the
# GitLab merge request.
GITLAB_MCP_CREATE_OUTPUT = (
    '{"id":901,"iid":5,"project_id":42,"title":"Fix","draft":false,'
    '"web_url":"https://gitlab.com/group/proj/-/merge_requests/5"}'
)


class TestPrCreationToolProvider:
    @pytest.mark.parametrize(
        ("tool_name", "provider"),
        [
            ("connector_github_app.create_pull_request", "github"),
            ("mcp_github.create_pull_request", "github"),
            ("create_pull_request", "github"),
            ("mcp_github.createPullRequest", "github"),
            ("mcp_gitlab_ab12cd34.create_merge_request", "gitlab"),
            ("connector_gitlab.CreateMergeRequest", "gitlab"),
        ],
    )
    def test_creation_tools(self, tool_name: str, provider: str):
        assert pr_creation_tool_provider(tool_name) == provider

    @pytest.mark.parametrize(
        "tool_name",
        [
            "connector_github_app.create_pull_request_review_comment_reply",
            "mcp_github.create_pull_request_with_copilot",
            "mcp_github.list_pull_requests",
            "mcp_gitlab.create_merge_request_thread",
            "create_pull_request.run",
            "bash",
        ],
    )
    def test_other_tools(self, tool_name: str):
        assert pr_creation_tool_provider(tool_name) is None


class TestExtractPrFromToolResult:
    def test_github_mcp_server_minimal_response(self):
        assert extract_pr_from_tool_result(
            "github", GH_MCP_CREATE_INPUT, GH_MCP_CREATE_OUTPUT
        ) == DetectedPullRequest(
            provider="github",
            url="https://github.com/doulmi/vibe-demo-archive-on-merge/pull/12",
            host="github.com",
            owner="doulmi",
            repo="vibe-demo-archive-on-merge",
            number=12,
            draft=True,
        )

    def test_full_pull_request_json_prefers_html_url(self):
        output = (
            '{"number":7,"url":"https://api.github.com/repos/Acme/Tools/pulls/7",'
            '"html_url":"https://github.com/Acme/Tools/pull/7"}'
        )
        detected = extract_pr_from_tool_result(
            "github", {"owner": "acme", "repo": "tools"}, output
        )
        assert detected is not None
        assert detected.url == "https://github.com/Acme/Tools/pull/7"
        assert detected.draft is False

    def test_github_enterprise_host(self):
        detected = extract_pr_from_tool_result(
            "github",
            {"owner": "o", "repo": "r"},
            '{"url":"https://github.example.com/o/r/pull/3"}',
        )
        assert detected is not None
        assert detected.host == "github.example.com"

    def test_gitlab_merge_request(self):
        assert extract_pr_from_tool_result(
            "gitlab",
            {"project_id": "group/proj", "draft": True},
            GITLAB_MCP_CREATE_OUTPUT,
        ) == DetectedPullRequest(
            provider="gitlab",
            url="https://gitlab.com/group/proj/-/merge_requests/5",
            host="gitlab.com",
            project_path="group/proj",
            iid=5,
            repo_id=42,
            draft=True,
        )

    @pytest.mark.parametrize("project_id", [None, True, 0, "42"])
    def test_gitlab_project_id_must_be_a_positive_int(self, project_id: object):
        output = (
            '{"web_url":"https://gitlab.com/g/p/-/merge_requests/1",'
            f'"project_id":{json.dumps(project_id)}}}'
        )
        detected = extract_pr_from_tool_result("gitlab", {}, output)
        assert detected is not None
        assert detected.repo_id is None

    @pytest.mark.parametrize(
        "tool_input",
        [
            {"owner": "someone", "repo": "vibe-demo-archive-on-merge"},
            {"owner": "doulmi", "repo": "other"},
            {"repo": "vibe-demo-archive-on-merge"},
            {"owner": 1, "repo": "vibe-demo-archive-on-merge"},
        ],
    )
    def test_github_repository_must_match_the_input(self, tool_input: dict):
        assert (
            extract_pr_from_tool_result("github", tool_input, GH_MCP_CREATE_OUTPUT)
            is None
        )

    @pytest.mark.parametrize(
        "output",
        [
            "",
            "Created https://github.com/doulmi/vibe-demo-archive-on-merge/pull/12",
            '["https://github.com/doulmi/vibe-demo-archive-on-merge/pull/12"]',
            '{"id":"1"}',
            '{"url":"https://api.github.com/repos/doulmi/vibe-demo-archive-on-merge/pulls/12"}',
            '{"web_url":"https://gitlab.com/g/p/-/merge_requests/1"}',
        ],
    )
    def test_no_pull_request_in_the_output(self, output: str):
        assert (
            extract_pr_from_tool_result("github", GH_MCP_CREATE_INPUT, output) is None
        )

    @pytest.mark.parametrize("draft", ["true", 1, None])
    def test_only_a_boolean_true_draft_counts(self, draft: object):
        tool_input = {**GH_MCP_CREATE_INPUT, "draft": draft}
        detected = extract_pr_from_tool_result(
            "github", tool_input, GH_MCP_CREATE_OUTPUT
        )
        assert detected is not None
        assert detected.draft is False


@pytest.mark.asyncio
async def test_a_checkout_lookup_runs_gh_with_its_clients_token_not_the_process_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """*Prepare*: A ``GH_TOKEN`` in the process and another a client sent.
    *Do*: Resolve a checked-out PR for that client's session.
    *Assert*: ``gh pr view`` runs with the client's token.
    """
    from vibe.utils.session_environment import (
        SessionEnvironment,
        using_session_environment,
    )

    # Prepare
    monkeypatch.setenv("GH_TOKEN", "process-token")
    monkeypatch.setattr(
        "vibe.core.session.artifact_detector.find_cli_binary",
        lambda name: f"/usr/bin/{name}",
    )
    run = AsyncMock(return_value=b'{"url": "https://github.com/o/r/pull/9"}')
    monkeypatch.setattr("vibe.core.session.artifact_detector._run_cli", run)
    environment = SessionEnvironment.from_client({"GH_TOKEN": "client-token"})

    # Do
    with using_session_environment(environment):
        detected = await resolve_checked_out_pr(_gh("my-branch"), "/repo")

    # Assert
    assert detected is not None
    assert run.await_args is not None
    assert run.await_args.kwargs["env"]["GH_TOKEN"] == "client-token"


def _fake_binary(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True)
    binary = folder / name
    binary.write_text("#!/bin/sh\n", encoding="utf-8")
    binary.chmod(0o755)
    return binary


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executables")
def test_a_session_finds_gh_on_its_client_path_not_on_the_process_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A ``gh`` on the process's ``PATH`` and another on the
      ``PATH`` a client sent.
    *Do*: Find ``gh`` for that client's session, then for the process.
    *Assert*: The session gets its client's ``gh``; the process its own.
    """
    # Prepare
    process_gh = _fake_binary(tmp_path / "process", "gh")
    client_gh = _fake_binary(tmp_path / "client", "gh")
    monkeypatch.setenv("PATH", str(process_gh.parent))
    environment = SessionEnvironment.from_client({"PATH": str(client_gh.parent)})

    # Do
    with using_session_environment(environment):
        for_session = find_cli_binary("gh")
        source = cli_binary_source("gh")
    for_process = find_cli_binary("gh")

    # Assert
    assert for_session == str(client_gh)
    assert source == "system"
    assert for_process == str(process_gh)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX executables")
def test_a_session_whose_client_has_no_gh_never_runs_the_process_gh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """*Prepare*: A ``gh`` only on the process's ``PATH``; a client whose
      ``PATH`` has none, and no bundled ``gh``.
    *Do*: Find ``gh`` for that client's session.
    *Assert*: None: the session never runs another terminal's ``gh``.
    """
    # Prepare
    process_gh = _fake_binary(tmp_path / "process", "gh")
    (tmp_path / "client").mkdir()
    monkeypatch.setenv("PATH", str(process_gh.parent))
    monkeypatch.setattr(
        "vibe.core.session.artifact_detector.VIBE_ROOT", tmp_path / "no-bundle"
    )
    environment = SessionEnvironment.from_client({"PATH": str(tmp_path / "client")})

    # Do
    with using_session_environment(environment):
        found = find_cli_binary("gh")

    # Assert
    assert found is None
