"""Tests for the forge sync module (vibe.core.git.forge_sync).

Pure parser fixture tests over recorded gh/glab JSON shapes — no network,
no CLI invocation, no repository.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, cast

import pytest

from vibe.core.git.forge_sync import (
    ForgeSyncError,
    GitHubPullRequestRef,
    derive_pr_status,
    parse_github_pull_request,
    parse_glab_mr_view,
    parse_glab_pipeline,
    parse_glab_pipeline_jobs,
)
from vibe.core.session.artifacts import GitLabMergeRequestDetails


def _check_run(
    name: str,
    conclusion: str | None,
    *,
    required: bool = True,
    workflow: str = "CI",
    started_at: str = "2026-10-20T10:00:00Z",
) -> dict[str, object]:
    return {
        "__typename": "CheckRun",
        "name": name,
        "conclusion": conclusion,
        "startedAt": started_at,
        "detailsUrl": f"https://github.com/runs/{name}",
        "isRequired": required,
        "checkSuite": {"workflowRun": {"workflow": {"name": workflow}}},
    }


def _github_page(
    contexts: list[dict[str, object]] | None = None,
    *,
    check_suites: list[dict[str, object]] | None = None,
    **overrides: object,
) -> dict[str, object]:
    """One page of ``gh api graphql --paginate`` for the PR query."""
    pull_request: dict[str, object] = {
        "title": "Fix login bug",
        "state": "OPEN",
        "isDraft": False,
        "headRefName": "fix/login",
        "headRepository": {"nameWithOwner": "o/r"},
        "baseRefName": "main",
        "author": {"login": "pierre"},
        "createdAt": "2026-10-20T10:00:00Z",
        "closedAt": None,
        "mergedAt": None,
        "mergeCommit": None,
        "mergeStateStatus": "CLEAN",
        "reviewDecision": "APPROVED",
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "checkSuites": {"nodes": check_suites or []},
                        "statusCheckRollup": {
                            "contexts": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": contexts or [],
                            }
                        },
                    }
                }
            ]
        },
    }
    pull_request.update(overrides)
    return {"data": {"repository": {"pullRequest": pull_request}}}


class TestParseGithubPullRequest:
    def test_a_pull_request_whose_head_repository_is_gone(self):
        snapshot = parse_github_pull_request(
            [_github_page(headRepository=None)], checked_at="T1"
        )
        assert snapshot.source_repository is None

    def test_open_pr(self):
        snapshot = parse_github_pull_request([_github_page()], checked_at="T1")
        assert snapshot.state == "open"
        assert snapshot.title == "Fix login bug"
        assert snapshot.source_branch == "fix/login"
        assert snapshot.source_repository == "o/r"
        assert snapshot.target_branch == "main"
        assert snapshot.author == "pierre"
        assert snapshot.created_at == "2026-10-20T10:00:00Z"
        assert snapshot.review_decision == "APPROVED"
        assert snapshot.merge_status == "mergeable"
        # No check: the provider answered, no check gates the merge.
        assert snapshot.checks is not None
        assert snapshot.checks.state == "none"
        assert snapshot.checks.checked_at == "T1"

    def test_lifecycle(self):
        assert (
            parse_github_pull_request([_github_page(isDraft=True)], "").state == "draft"
        )
        merged = parse_github_pull_request(
            [
                _github_page(
                    state="MERGED",
                    mergedAt="2026-10-21T09:00:00Z",
                    mergeCommit={"oid": "abc123"},
                )
            ],
            "",
        )
        assert merged.state == "merged"
        assert merged.merged_at == "2026-10-21T09:00:00Z"
        assert merged.merge_commit_sha == "abc123"
        assert parse_github_pull_request([_github_page(state="CLOSED")], "").state == (
            "closed"
        )

    def test_queued_pr(self):
        # GitHub PullRequest.isInMergeQueue is independent of its OPEN state.
        # https://docs.github.com/en/graphql/reference/pulls#pullrequest
        snapshot = parse_github_pull_request([_github_page(isInMergeQueue=True)], "")
        assert snapshot.state == "open"
        assert snapshot.is_in_merge_queue is True
        unqueued = parse_github_pull_request([_github_page(isInMergeQueue=False)], "")
        assert unqueued.is_in_merge_queue is False

    @pytest.mark.parametrize(
        ("fields", "enabled"),
        [
            ({}, None),
            (
                {
                    "autoMergeRequest": None,
                    "baseRepository": {"autoMergeAllowed": True},
                },
                False,
            ),
            (
                {
                    "autoMergeRequest": {"enabledAt": "2026-11-30T10:00:00Z"},
                    "baseRepository": {"autoMergeAllowed": True},
                },
                True,
            ),
            (
                {
                    "autoMergeRequest": None,
                    "baseRepository": {"autoMergeAllowed": False},
                },
                None,
            ),
            (
                {
                    "isDraft": True,
                    "autoMergeRequest": None,
                    "baseRepository": {"autoMergeAllowed": True},
                },
                None,
            ),
            (
                {
                    "state": "MERGED",
                    "autoMergeRequest": None,
                    "baseRepository": {"autoMergeAllowed": True},
                },
                None,
            ),
        ],
    )
    def test_auto_merge_is_known_only_where_it_applies(
        self, fields, enabled: bool | None
    ):
        snapshot = parse_github_pull_request([_github_page(**fields)], "")
        assert snapshot.is_auto_merge_enabled is enabled

    @pytest.mark.parametrize(
        ("merge_state", "expected"),
        [
            ("CLEAN", "mergeable"),
            ("HAS_HOOKS", "mergeable"),
            # Only optional checks failed: reported apart, never blocking.
            ("UNSTABLE", "mergeable"),
            ("BLOCKED", "blocked"),
            # Branch protection requires an up-to-date branch: GitHub refuses
            # the merge until it is updated.
            ("BEHIND", "blocked"),
            ("DIRTY", "conflicting"),
            # GitHub is still computing it.
            ("UNKNOWN", None),
        ],
    )
    def test_merge_state(self, merge_state: str, expected: str | None):
        snapshot = parse_github_pull_request(
            [_github_page(mergeStateStatus=merge_state)], ""
        )
        assert snapshot.merge_status == expected

    def test_only_required_checks_gate_the_merge(self):
        snapshot = parse_github_pull_request(
            [
                _github_page([
                    _check_run("test", "SUCCESS"),
                    _check_run("label check", "FAILURE", required=False),
                ])
            ],
            "",
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pass"
        assert [check.name for check in snapshot.checks.checks] == ["CI / test"]
        assert snapshot.optional_checks_state == "fail"

    @pytest.mark.parametrize("conclusion", ["SKIPPED", "NEUTRAL"])
    def test_skipped_and_neutral_checks_pass(self, conclusion: str):
        snapshot = parse_github_pull_request(
            [_github_page([_check_run("build", conclusion)])], ""
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pass"

    def test_a_check_without_conclusion_is_pending(self):
        snapshot = parse_github_pull_request(
            [_github_page([_check_run("build", None)])], ""
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pending"

    def test_the_latest_run_of_a_check_wins(self):
        # A re-run adds a run to the rollup; the cancelled one is superseded.
        snapshot = parse_github_pull_request(
            [
                _github_page([
                    _check_run("build", "CANCELLED", started_at="2026-10-20T10:00:00Z"),
                    _check_run("build", "SUCCESS", started_at="2026-10-20T10:05:00Z"),
                ])
            ],
            "",
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pass"
        assert len(snapshot.checks.checks) == 1

    def test_a_queued_rerun_supersedes_the_finished_run(self):
        # A queued re-run has no start time yet: it is still the latest run.
        rerun = _check_run("build", None)
        rerun["startedAt"] = None
        snapshot = parse_github_pull_request(
            [_github_page([_check_run("build", "FAILURE"), rerun])], ""
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pending"

    def test_checks_of_other_workflows_are_other_checks(self):
        snapshot = parse_github_pull_request(
            [
                _github_page([
                    _check_run("build", "SUCCESS", workflow="Web"),
                    _check_run("build", "FAILURE", workflow="Desktop"),
                ])
            ],
            "",
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "fail"

    def test_a_required_check_of_a_workflow_that_failed_to_start_fails(self):
        snapshot = parse_github_pull_request(
            [
                _github_page(
                    [_check_run("tests", "SKIPPED", workflow="Kazekit")],
                    check_suites=[
                        {
                            "conclusion": "SUCCESS",
                            "workflowRun": {"workflow": {"name": "Kazekit"}},
                        },
                        {
                            "conclusion": "STARTUP_FAILURE",
                            "workflowRun": {"workflow": {"name": "Kazekit"}},
                        },
                    ],
                )
            ],
            "",
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "fail"

    def test_a_restarted_workflow_is_not_a_startup_failure(self):
        snapshot = parse_github_pull_request(
            [
                _github_page(
                    [_check_run("tests", "SKIPPED", workflow="Kazekit")],
                    check_suites=[
                        {
                            "conclusion": "STARTUP_FAILURE",
                            "workflowRun": {"workflow": {"name": "Kazekit"}},
                        },
                        {
                            "conclusion": "SUCCESS",
                            "workflowRun": {"workflow": {"name": "Kazekit"}},
                        },
                    ],
                )
            ],
            "",
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pass"

    def test_status_contexts_count(self):
        snapshot = parse_github_pull_request(
            [
                _github_page([
                    {
                        "__typename": "StatusContext",
                        "context": "buildkite/dashboard-prs",
                        "state": "FAILURE",
                        "targetUrl": "https://buildkite.com/1",
                        "isRequired": True,
                    }
                ])
            ],
            "",
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "fail"
        assert snapshot.checks.checks[0].name == "buildkite/dashboard-prs"

    def test_checks_on_later_pages_count(self):
        first = _github_page([_check_run("lint", "SUCCESS")])
        second = _github_page([_check_run("test", "FAILURE")])
        snapshot = parse_github_pull_request([first, second], "")
        assert snapshot.checks is not None
        assert snapshot.checks.state == "fail"
        assert len(snapshot.checks.checks) == 2

    def test_malformed_payload_raises(self):
        with pytest.raises(ForgeSyncError):
            parse_github_pull_request([], "")
        with pytest.raises(ForgeSyncError):
            parse_github_pull_request([{"data": {"repository": None}}], "")
        with pytest.raises(ForgeSyncError):
            parse_github_pull_request([_github_page(state="MAYBE")], "")


class TestParseGlabMrView:
    def _payload(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "iid": 7,
            "title": "Add feature",
            "state": "opened",
            "draft": False,
            "web_url": "https://gitlab.com/team/project/-/merge_requests/7",
            "source_branch": "feat/x",
            "target_branch": "main",
            "author": {"username": "pierre"},
            "created_at": "2026-10-20T10:00:00Z",
            "updated_at": "2026-10-20T12:00:00Z",
            "closed_at": None,
            "merged_at": None,
            "merge_commit_sha": None,
            "detailed_merge_status": "mergeable",
            "merge_status": "can_be_merged",
        }
        payload.update(overrides)
        return payload

    def test_open_mr(self):
        snapshot = parse_glab_mr_view(self._payload())
        assert snapshot.state == "open"
        assert snapshot.title == "Add feature"
        assert snapshot.source_branch == "feat/x"
        assert snapshot.author == "pierre"

    def test_draft_mr(self):
        snapshot = parse_glab_mr_view(self._payload(draft=True))
        assert snapshot.state == "draft"

    def test_merged_and_closed(self):
        assert parse_glab_mr_view(self._payload(state="merged")).state == "merged"
        assert parse_glab_mr_view(self._payload(state="closed")).state == "closed"

    def test_pipeline_summary(self):
        pipeline = {
            "id": 42,
            "iid": 9,
            "status": "success",
            "web_url": "https://gl/p/9",
        }
        snapshot = parse_glab_mr_view(self._payload(), pipeline=pipeline)
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pass"

    def test_pipeline_jobs_detail_the_pipeline_status(self):
        pipeline = {"id": 42, "status": "failed"}
        # The listing may miss the failed job (it was not fetched); the
        # pipeline status covers every job.
        jobs = [{"name": "rspec", "status": "success", "web_url": "https://gl/j/1"}]
        snapshot = parse_glab_mr_view(
            self._payload(), pipeline=pipeline, pipeline_jobs=jobs
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "fail"
        assert [c.name for c in snapshot.checks.checks] == ["rspec"]

    def test_jobs_allowed_to_fail_do_not_gate_the_merge(self):
        jobs = [
            {"name": "rspec", "status": "success"},
            {"name": "audit", "status": "failed", "allow_failure": True},
        ]
        snapshot = parse_glab_mr_view(
            self._payload(), pipeline={"status": "success"}, pipeline_jobs=jobs
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pass"
        assert snapshot.optional_checks_state == "fail"

    def test_a_blocking_manual_job_holds_the_checks(self):
        jobs = [
            {"name": "deploy", "status": "manual"},
            {"name": "smoke", "status": "manual", "allow_failure": True},
        ]
        snapshot = parse_glab_mr_view(
            self._payload(), pipeline={"status": "manual"}, pipeline_jobs=jobs
        )
        assert snapshot.checks is not None
        assert snapshot.checks.state == "pending"
        assert [c.status for c in snapshot.checks.checks] == ["pending"]
        # Nobody has to run an optional manual job.
        assert snapshot.optional_checks_state == "pass"

    def test_no_pipeline_is_no_data(self):
        snapshot = parse_glab_mr_view(self._payload(), pipeline=None)
        assert snapshot.checks is None

    def test_approvals_approved(self):
        snapshot = parse_glab_mr_view(
            self._payload(), approvals={"approved": True, "approved_by": [{"user": {}}]}
        )
        assert snapshot.review_decision == "APPROVED"

    def test_approvals_required(self):
        snapshot = parse_glab_mr_view(
            self._payload(), approvals={"approved": False, "approvals_required": 2}
        )
        assert snapshot.review_decision == "REVIEW_REQUIRED"

    def test_unresolved_discussions_map_to_changes_requested(self):
        snapshot = parse_glab_mr_view(
            self._payload(detailed_merge_status="discussions_not_resolved")
        )
        assert snapshot.review_decision == "CHANGES_REQUESTED"

    @pytest.mark.parametrize(
        ("detailed_merge_status", "expected"),
        [
            ("mergeable", "mergeable"),
            # GitHub's BEHIND: GitLab refuses the merge until a rebase.
            ("need_rebase", "blocked"),
            ("conflict", "conflicting"),
            ("cannot_be_merged", "conflicting"),
            ("blocked_status", "blocked"),
            # Reported by the checks and review statuses instead.
            ("ci_still_running", None),
            ("not_approved", None),
        ],
    )
    def test_merge_status(self, detailed_merge_status: str, expected: str | None):
        snapshot = parse_glab_mr_view(
            self._payload(detailed_merge_status=detailed_merge_status)
        )
        assert snapshot.merge_status == expected

    def test_malformed_payload_raises(self):
        with pytest.raises(ForgeSyncError):
            parse_glab_mr_view("nope")
        with pytest.raises(ForgeSyncError):
            parse_glab_mr_view({"title": "no state"})


class TestParseGlabPipelineHelpers:
    def test_pipeline_none_is_none(self):
        assert parse_glab_pipeline(None, checked_at="") is None

    def test_failed_pipeline(self):
        summary = parse_glab_pipeline({"status": "failed"}, checked_at="T")
        assert summary is not None
        assert summary.state == "fail"

    def test_skipped_pipeline_passes(self):
        summary = parse_glab_pipeline({"status": "skipped"}, checked_at="T")
        assert summary is not None
        assert summary.state == "pass"

    def test_jobs_non_list_is_none(self):
        assert parse_glab_pipeline_jobs({"nope": 1}) is None

    def test_jobs_empty_is_none(self):
        assert parse_glab_pipeline_jobs([]) is None


# Shared with le-chat-web's getPullRequestStatus, whose test reads this file.
_STATUS_CASES = json.loads(
    (Path(__file__).parent / "pull_request_status_cases.json").read_text(
        encoding="utf-8"
    )
)


@pytest.mark.parametrize(
    "case", [pytest.param(case, id=case["name"]) for case in _STATUS_CASES]
)
def test_derive_pr_status_matches_the_clients(case: dict[str, Any]):
    status_input = case["input"]
    if "state" not in status_input:
        # Stored artifacts always have a lifecycle state.
        assert case["cliStatus"] is None
        assert case["cliReason"] is None
        return
    assert derive_pr_status(
        status_input["state"],
        status_input.get("checksStatus"),
        status_input.get("reviewDecision"),
        status_input.get("mergeStatus"),
    ) == (case["cliStatus"], case["cliReason"])


def _gh_process(stdout: str = "", stderr: str = "", returncode: int = 0):
    import subprocess

    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def _batch_answer(*pull_requests: dict[str, object] | None, errors=None) -> str:
    """A batched GraphQL answer: one alias per PR (``null`` when missing)."""
    data: dict[str, object] = {
        "rateLimit": {
            "remaining": 4200,
            "limit": 5000,
            "resetAt": "2026-10-29T10:00:00Z",
        }
    }
    for index, pull_request in enumerate(pull_requests):
        data[f"p{index}"] = (
            None if pull_request is None else {"pullRequest": pull_request}
        )
    return json.dumps({"data": data, **({"errors": errors} if errors else {})})


def _pull_request(page: dict[str, object]) -> dict[str, Any]:
    return cast(Any, page)["data"]["repository"]["pullRequest"]


class TestBatchedGitHubReads:
    def test_a_batch_reads_each_pull_request_and_the_quota(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        found = _pull_request(_github_page([_check_run("lint", "FAILURE")]))
        # A missing PR is null in the data and gh exits with an error.
        monkeypatch.setattr(
            fs,
            "_run_process",
            lambda cmd, env_name, host, label: _gh_process(
                _batch_answer(found, None, errors=[{"type": "NOT_FOUND"}]), returncode=1
            ),
        )
        first = fs.GitHubPullRequestRef("o", "r", 1)
        missing = fs.GitHubPullRequestRef("o", "r", 2)

        results, quota = fs.read_github_pull_requests(
            "gh", "github.com", [first, missing], "T1"
        )

        snapshot = results[first]
        assert isinstance(snapshot, fs.PullRequestSnapshot)
        assert snapshot.checks is not None
        assert snapshot.checks.state == "fail"
        assert isinstance(results[missing], fs.ForgeSyncError)
        assert quota is not None
        assert (quota.remaining, quota.limit) == (4200, 5000)

    def test_checks_beyond_the_first_page_count(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        first_page = _pull_request(_github_page([_check_run("lint", "SUCCESS")]))
        first_page["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"][
            "pageInfo"
        ] = {"hasNextPage": True, "endCursor": "MTAw"}
        commands: list[list[str]] = []

        def run(cmd, env_name, host, label):
            commands.append(cmd)
            if "--paginate" in cmd:
                # The rest of the checks, back to back from the cursor.
                return _gh_process(
                    json.dumps(_github_page([_check_run("test", "FAILURE")]))
                )
            return _gh_process(_batch_answer(first_page))

        monkeypatch.setattr(fs, "_run_process", run)
        ref = fs.GitHubPullRequestRef("o", "r", 1)

        results, _quota = fs.read_github_pull_requests("gh", "github.com", [ref], "T")

        snapshot = results[ref]
        assert isinstance(snapshot, fs.PullRequestSnapshot)
        assert snapshot.checks is not None
        assert [c.name for c in snapshot.checks.checks] == ["CI / lint", "CI / test"]
        assert "endCursor=MTAw" in commands[1]

    def test_a_host_without_is_required_counts_every_check(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        monkeypatch.setattr(fs, "_HOSTS_WITHOUT_IS_REQUIRED", set())
        page = _pull_request(_github_page([_check_run("lint", "FAILURE")]))
        del page["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"][
            "nodes"
        ][0]["isRequired"]
        queries: list[str] = []

        def run(cmd, env_name, host, label):
            query = cmd[-1]
            queries.append(query)
            if "isRequired" in query:
                # An older GitHub Enterprise rejects the whole query.
                return _gh_process(
                    json.dumps({"errors": [{"message": "Field 'isRequired' ..."}]}),
                    returncode=1,
                )
            return _gh_process(_batch_answer(page))

        monkeypatch.setattr(fs, "_run_process", run)
        ref = fs.GitHubPullRequestRef("o", "r", 1)

        results, _quota = fs.read_github_pull_requests("gh", "ghe.corp", [ref], "T")

        snapshot = results[ref]
        assert isinstance(snapshot, fs.PullRequestSnapshot)
        assert snapshot.checks is not None
        assert snapshot.checks.state == "fail"
        assert len(queries) == 2

    @pytest.mark.parametrize("checks_first", [True, False])
    def test_a_host_without_merge_queue_can_still_sync(self, monkeypatch, checks_first):
        import vibe.core.git.forge_sync as fs

        monkeypatch.setattr(fs, "_HOSTS_WITHOUT_FIELDS", {})
        page = _pull_request(_github_page())
        queries: list[str] = []

        def run(cmd, env_name, host, label):
            query = cmd[-1]
            queries.append(query)
            if host.lower() == "ghe.corp" and "isInMergeQueue" in query:
                # GitHub GraphQL reports missing PullRequest fields as undefinedField.
                return _gh_process(
                    json.dumps({
                        "errors": [
                            {
                                "extensions": {
                                    "code": "undefinedField",
                                    "fieldName": "isInMergeQueue",
                                }
                            }
                        ]
                    }),
                    returncode=1,
                )
            return _gh_process(_batch_answer(page))

        monkeypatch.setattr(fs, "_run_process", run)
        refs = [fs.GitHubPullRequestRef("o", "r", 1)]

        def full_read():
            snapshot = fs.read_github_pull_requests("gh", "ghe.corp", refs, "T")[0][
                refs[0]
            ]
            assert isinstance(snapshot, fs.PullRequestSnapshot)
            assert snapshot.state == "open"
            assert snapshot.is_in_merge_queue is False

        def check_read():
            assert fs.read_github_checks("gh", "GHE.corp", refs)[0][refs[0]] is not None

        first, second = (
            (check_read, full_read) if checks_first else (full_read, check_read)
        )
        first()
        second()
        assert ["isInMergeQueue" in query for query in queries] == [True, False, False]

        fs.read_github_checks("gh", "github.com", refs)
        assert "isInMergeQueue" in queries[-1]

    def test_a_host_without_auto_merge_can_still_sync(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        monkeypatch.setattr(fs, "_HOSTS_WITHOUT_FIELDS", {})
        page = _pull_request(_github_page())
        queries: list[str] = []

        def run(cmd, env_name, host, label):
            query = cmd[-1]
            queries.append(query)
            unknown = [field for field in ("autoMergeAllowed",) if field in query]
            if unknown:
                return _gh_process(
                    json.dumps({
                        "errors": [
                            {"extensions": {"code": "undefinedField", "fieldName": f}}
                            for f in unknown
                        ]
                    }),
                    returncode=1,
                )
            return _gh_process(_batch_answer(page))

        monkeypatch.setattr(fs, "_run_process", run)
        refs = [fs.GitHubPullRequestRef("o", "r", 1)]

        snapshot = fs.read_github_pull_requests("gh", "ghe.corp", refs, "T")[0][refs[0]]
        fs.read_github_checks("gh", "ghe.corp", refs)

        assert isinstance(snapshot, fs.PullRequestSnapshot)
        assert snapshot.is_auto_merge_enabled is None
        assert len(queries) == 3
        assert "autoMergeAllowed" not in queries[1]
        assert "autoMergeRequest" in queries[1]

    def test_the_check_fingerprint_follows_auto_merge(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        queries: list[str] = []
        answers = iter([
            _batch_answer({"headRefOid": "a", "autoMergeRequest": None}),
            _batch_answer({
                "headRefOid": "a",
                "autoMergeRequest": {"enabledAt": "2026-11-30T10:00:00Z"},
            }),
        ])

        def run(cmd, env_name, host, label):
            queries.append(cmd[-1])
            return _gh_process(next(answers))

        monkeypatch.setattr(fs, "_run_process", run)
        ref = fs.GitHubPullRequestRef("o", "r", 1)

        def fingerprint() -> str | None:
            checked = fs.read_github_checks("gh", "github.com", [ref])[0][ref]
            return None if checked is None else checked.status

        assert fingerprint() != fingerprint()
        assert "autoMergeRequest { enabledAt }" in queries[0]

    def test_the_check_fingerprint_follows_the_checks(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        answers = iter([
            _batch_answer({"headRefOid": "a", "rollup": "PENDING"}),
            _batch_answer({"headRefOid": "a", "rollup": "PENDING"}),
            _batch_answer({"headRefOid": "a", "rollup": "SUCCESS"}),
        ])
        monkeypatch.setattr(
            fs,
            "_run_process",
            lambda cmd, env_name, host, label: _gh_process(next(answers)),
        )
        ref = fs.GitHubPullRequestRef("o", "r", 1)

        def fingerprint() -> str | None:
            checked = fs.read_github_checks("gh", "github.com", [ref])[0][ref]
            return None if checked is None else checked.status

        first = fingerprint()
        assert first is not None
        assert fingerprint() == first
        assert fingerprint() != first

    @pytest.mark.parametrize(
        ("stderr", "reset_at"),
        [
            ("API rate limit exceeded for user", 1_700_000_000.0),
            # Lifts sooner than the quota resets: the caller's delay applies.
            ("You have exceeded a secondary rate limit", None),
        ],
    )
    def test_rate_limit_reset(self, monkeypatch, stderr: str, reset_at: float | None):
        import vibe.core.git.forge_sync as fs

        def run(cmd, env_name, host, label):
            if cmd[1:3] == ["api", "rate_limit"]:
                return _gh_process("1700000000\n")
            return _gh_process(stderr=stderr, returncode=1)

        monkeypatch.setattr(fs, "_run_process", run)
        with pytest.raises(fs.RateLimitedSyncError) as raised:
            fs.read_github_checks(
                "gh", "github.com", [fs.GitHubPullRequestRef("o", "r", 1)]
            )
        assert raised.value.reset_at == reset_at


class TestSetGitHubAutoMerge:
    @staticmethod
    def _repository(
        *,
        auto_merge: bool = False,
        squash: bool = True,
        merge: bool = True,
        default: str | None = None,
    ) -> str:
        return json.dumps({
            "data": {
                "repository": {
                    "squashMergeAllowed": squash,
                    "mergeCommitAllowed": merge,
                    "rebaseMergeAllowed": True,
                    "viewerDefaultMergeMethod": default,
                    "pullRequest": {
                        "id": "PR_node",
                        "autoMergeRequest": (
                            {"enabledAt": "2026-11-30T10:00:00Z"}
                            if auto_merge
                            else None
                        ),
                    },
                }
            }
        })

    def _run(self, monkeypatch, answers: list[str]) -> list[str]:
        import vibe.core.git.forge_sync as fs

        queries: list[str] = []
        pending = iter(answers)

        def run(cmd, env_name, host, label):
            queries.append(cmd[-1])
            return _gh_process(next(pending))

        monkeypatch.setattr(fs, "_run_process", run)
        return queries

    @pytest.mark.parametrize(
        ("squash", "merge", "method"),
        [(True, True, "SQUASH"), (False, True, "MERGE"), (False, False, "REBASE")],
    )
    def test_enables_with_the_first_allowed_method(
        self, monkeypatch, squash: bool, merge: bool, method: str
    ):
        import vibe.core.git.forge_sync as fs

        queries = self._run(
            monkeypatch,
            [
                self._repository(squash=squash, merge=merge),
                json.dumps({"data": {"enablePullRequestAutoMerge": {}}}),
            ],
        )

        fs.set_github_auto_merge(
            "gh", "github.com", fs.GitHubPullRequestRef("o", "r", 1), enabled=True
        )

        assert len(queries) == 2
        assert "enablePullRequestAutoMerge" in queries[1]
        assert '"PR_node"' in queries[1]
        assert f"mergeMethod: {method}" in queries[1]

    @pytest.mark.parametrize(
        ("merge", "default", "method"),
        [(True, "MERGE", "MERGE"), (False, "MERGE", "SQUASH")],
    )
    def test_prefers_the_viewers_default_method_when_allowed(
        self, monkeypatch, merge: bool, default: str, method: str
    ):
        import vibe.core.git.forge_sync as fs

        queries = self._run(
            monkeypatch,
            [
                self._repository(merge=merge, default=default),
                json.dumps({"data": {"enablePullRequestAutoMerge": {}}}),
            ],
        )

        fs.set_github_auto_merge(
            "gh", "github.com", fs.GitHubPullRequestRef("o", "r", 1), enabled=True
        )

        assert f"mergeMethod: {method}" in queries[1]

    def test_enables_on_a_host_without_the_viewers_default_method(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        monkeypatch.setattr(fs, "_HOSTS_WITHOUT_FIELDS", {})
        unknown = json.dumps({
            "errors": [
                {
                    "extensions": {
                        "code": "undefinedField",
                        "fieldName": "viewerDefaultMergeMethod",
                    }
                }
            ]
        })
        queries = self._run(
            monkeypatch,
            [
                unknown,
                self._repository(),
                json.dumps({"data": {"enablePullRequestAutoMerge": {}}}),
            ],
        )

        fs.set_github_auto_merge(
            "gh", "ghe.corp", fs.GitHubPullRequestRef("o", "r", 1), enabled=True
        )

        assert "viewerDefaultMergeMethod" not in queries[1]
        assert "mergeMethod: SQUASH" in queries[2]

    def test_disables(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        queries = self._run(
            monkeypatch,
            [
                self._repository(auto_merge=True),
                json.dumps({"data": {"disablePullRequestAutoMerge": {}}}),
            ],
        )

        fs.set_github_auto_merge(
            "gh", "github.com", fs.GitHubPullRequestRef("o", "r", 1), enabled=False
        )

        assert "disablePullRequestAutoMerge" in queries[1]

    @pytest.mark.parametrize("enabled", [True, False])
    def test_does_nothing_when_github_already_matches(self, monkeypatch, enabled):
        import vibe.core.git.forge_sync as fs

        queries = self._run(monkeypatch, [self._repository(auto_merge=enabled)])

        fs.set_github_auto_merge(
            "gh", "github.com", fs.GitHubPullRequestRef("o", "r", 1), enabled=enabled
        )

        assert len(queries) == 1

    def test_github_refusal_carries_its_words(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        self._run(
            monkeypatch,
            [
                self._repository(),
                json.dumps({
                    "data": {"enablePullRequestAutoMerge": None},
                    "errors": [{"message": "Pull request is in clean status"}],
                }),
            ],
        )

        with pytest.raises(fs.GitHubRefusedError, match="clean status"):
            fs.set_github_auto_merge(
                "gh", "github.com", fs.GitHubPullRequestRef("o", "r", 1), enabled=True
            )

    def test_a_missing_pull_request_fails(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        self._run(monkeypatch, [json.dumps({"data": {"repository": None}})])

        with pytest.raises(fs.ForgeSyncError, match="no pull request 1"):
            fs.set_github_auto_merge(
                "gh", "github.com", fs.GitHubPullRequestRef("o", "r", 1), enabled=True
            )


class TestSubscribedGitHubReads:
    # sha256 of the queries sent for MistralAI/Dashboard#40557 before
    # subscriptions existed: an unsubscribed PR must cost exactly the same.
    _CHECK_QUERY_SHA256 = (
        "952af52ba55a40e090737e082ffbab85e28594154e4f08f044bcd5afe9604f45"
    )
    _FULL_QUERY_SHA256 = (
        "312f1c87b5fc2c7275fc0750a8367f2c27cd0f75aa12763f9e105de19cee6c14"
    )
    _REF = GitHubPullRequestRef("MistralAI", "Dashboard", 40557)

    @staticmethod
    def _queries(monkeypatch, answer: str = '{"data": {}}') -> list[str]:
        import vibe.core.git.forge_sync as fs

        queries: list[str] = []

        def run(cmd, env_name, host, label):
            queries.append(cmd[-1].removeprefix("query="))
            return _gh_process(answer)

        monkeypatch.setattr(fs, "_run_process", run)
        return queries

    def test_unsubscribed_queries_are_unchanged(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        queries = self._queries(monkeypatch)

        fs.read_github_checks("gh", "github.com", [self._REF])
        fs.read_github_pull_requests("gh", "github.com", [self._REF], "T")

        assert [hashlib.sha256(query.encode()).hexdigest() for query in queries] == [
            self._CHECK_QUERY_SHA256,
            self._FULL_QUERY_SHA256,
        ]

    def test_only_subscribed_pull_requests_read_their_activity(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        other = GitHubPullRequestRef("o", "r", 1)
        queries = self._queries(monkeypatch)

        fs.read_github_checks(
            "gh", "github.com", [self._REF, other], frozenset({self._REF})
        )
        fs.read_github_pull_requests(
            "gh", "github.com", [self._REF, other], "T", frozenset({self._REF})
        )

        for query in queries:
            subscribed, unsubscribed = query.split(" p1: ")
            assert "reviews" in subscribed
            assert "reviews" not in unsubscribed
            # Conversation comments never wake a session.
            assert "comments { totalCount }" not in query
        assert "reviewThreads" in queries[1].split(" p1: ")[0]

    def test_the_status_fingerprint_ignores_the_subscription(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        check: dict[str, object] = {"headRefOid": "a", "rollup": "PENDING"}
        activity: dict[str, object] = {"reviews": {"totalCount": 1}}
        answers = iter([
            _batch_answer(check),
            _batch_answer({**check, **activity}),
            _batch_answer({**check, "reviews": {"totalCount": 2}}),
        ])
        monkeypatch.setattr(
            fs,
            "_run_process",
            lambda cmd, env_name, host, label: _gh_process(next(answers)),
        )
        subscribed = frozenset({self._REF})

        plain = fs.read_github_checks("gh", "github.com", [self._REF])[0][self._REF]
        first = fs.read_github_checks("gh", "github.com", [self._REF], subscribed)[0][
            self._REF
        ]
        second = fs.read_github_checks("gh", "github.com", [self._REF], subscribed)[0][
            self._REF
        ]

        assert plain is not None and first is not None and second is not None
        assert plain.activity is None
        assert plain.status == first.status == second.status
        assert first.activity is not None
        assert first.activity != second.activity

    def test_a_subscribed_read_parses_the_review_threads(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        pull_request = _pull_request(_github_page([_check_run("lint", "SUCCESS")]))
        pull_request.update({
            "updatedAt": "2026-11-03T10:00:00Z",
            "headRefOid": "abc123",
            "reviewThreads": {
                "nodes": [
                    {
                        "isResolved": False,
                        "comments": {
                            "nodes": [
                                {
                                    "databaseId": 42,
                                    "bodyText": "Rename this",
                                    "url": "https://github.com/c/42",
                                    "author": {"__typename": "User", "login": "ana"},
                                    "authorAssociation": "MEMBER",
                                },
                                # A deleted account.
                                {
                                    "databaseId": 43,
                                    "bodyText": "+1",
                                    "url": "https://github.com/c/43",
                                    "author": None,
                                    "authorAssociation": "NONE",
                                },
                                {"bodyText": "no id"},
                            ]
                        },
                    },
                    {"isResolved": True, "comments": {"nodes": []}},
                ]
            },
            "reviews": {
                "nodes": [
                    {
                        "databaseId": 7,
                        "state": "CHANGES_REQUESTED",
                        "bodyText": "Needs tests",
                        "url": "https://github.com/r/7",
                        "author": {"__typename": "User", "login": "ana"},
                        "authorAssociation": "MEMBER",
                    },
                    {"state": "APPROVED"},
                ]
            },
        })
        self._queries(monkeypatch, _batch_answer(pull_request))

        results, _quota = fs.read_github_pull_requests(
            "gh", "github.com", [self._REF], "T", frozenset({self._REF})
        )

        snapshot = results[self._REF]
        assert isinstance(snapshot, fs.PullRequestSnapshot)
        assert snapshot.activity == fs.PullRequestActivity(
            head_sha="abc123",
            updated_at="2026-11-03T10:00:00Z",
            threads=(
                fs.ReviewThread(
                    resolved=False,
                    comments=(
                        fs.ReviewComment(
                            id=42,
                            body="Rename this",
                            url="https://github.com/c/42",
                            author_login="ana",
                            author_type="User",
                            author_association="MEMBER",
                        ),
                        fs.ReviewComment(
                            id=43,
                            body="+1",
                            url="https://github.com/c/43",
                            author_login="",
                            author_type="",
                            author_association="NONE",
                        ),
                    ),
                ),
                fs.ReviewThread(resolved=True),
            ),
            reviews=(
                fs.Review(
                    id=7,
                    body="Needs tests",
                    url="https://github.com/r/7",
                    author_login="ana",
                    author_type="User",
                    author_association="MEMBER",
                    state="CHANGES_REQUESTED",
                ),
            ),
        )

    def test_an_unsubscribed_read_has_no_activity(self):
        snapshot = parse_github_pull_request(
            [_github_page([_check_run("lint", "SUCCESS")])], "T"
        )

        assert snapshot.activity is None


class TestFetchGitLabMergeRequest:
    def test_gitlab_missing_cli_raises(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        monkeypatch.setattr(fs, "find_cli_binary", lambda name: None)
        details = GitLabMergeRequestDetails(
            repo_host="gitlab.com",
            repo_id=None,
            project_path="team/project",
            merge_request_iid=7,
            state="open",
            source_branch="feat/x",
            target_branch="main",
            author="pierre",
            provider_created_at=None,
            provider_updated_at=None,
            provider_closed_at=None,
            provider_merged_at=None,
            merge_commit_sha=None,
            pr_status=None,
            checks=None,
        )
        with pytest.raises(ForgeSyncError):
            fs.fetch_gitlab_merge_request(details, checked_at="")


class TestReadGitHubPullRequestAuthor:
    @pytest.mark.parametrize(
        ("author", "expected"),
        [
            pytest.param({"login": "pierre"}, "pierre", id="an-account"),
            pytest.param(None, None, id="a-deleted-account"),
        ],
    )
    def test_it_reads_the_signed_in_login_and_the_author(
        self, monkeypatch, author: dict[str, str] | None, expected: str | None
    ):
        import vibe.core.git.forge_sync as fs

        commands: list[list[str]] = []

        def run(cmd, env_name, host, label):
            commands.append(cmd)
            return _gh_process(
                json.dumps({
                    "data": {
                        "viewer": {"login": "me"},
                        "repository": {"pullRequest": {"author": author}},
                    }
                })
            )

        monkeypatch.setattr(fs, "_run_process", run)

        result = fs.read_github_pull_request_author(
            "gh", "github.com", fs.GitHubPullRequestRef("@o", "r", 7)
        )

        assert result == ("me", expected)
        assert ["-f", "owner=@o"] == commands[0][5:7]
        assert ["-F", "number=7"] == commands[0][-2:]

    def test_a_missing_pull_request_fails(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        monkeypatch.setattr(
            fs,
            "_run_process",
            lambda cmd, env_name, host, label: _gh_process(
                json.dumps({
                    "data": {"viewer": {"login": "me"}, "repository": None},
                    "errors": [{"type": "NOT_FOUND"}],
                }),
                returncode=1,
            ),
        )

        with pytest.raises(ForgeSyncError):
            fs.read_github_pull_request_author(
                "gh", "github.com", fs.GitHubPullRequestRef("o", "r", 7)
            )


class TestResolveGitHubPullRequestNumber:
    def test_gh_resolves_the_number_in_the_checkout(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        calls: list[tuple[list[str], str, str | None]] = []

        def run(cmd, env_name, host, label, cwd=None):
            calls.append((cmd, f"{env_name}={host}", cwd))
            return _gh_process(json.dumps({"url": "https://github.com/o/r/pull/7"}))

        monkeypatch.setattr(fs, "_run_process", run)

        url = fs.resolve_github_pull_request_number("gh", "/repo", 7)

        assert url == "https://github.com/o/r/pull/7"
        assert calls == [
            (["gh", "pr", "view", "7", "--json", "url"], "GH_HOST=github.com", "/repo")
        ]

    def test_without_a_number_gh_resolves_the_checkout_s_branch(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        calls: list[list[str]] = []

        def run(cmd, env_name, host, label, cwd=None):
            calls.append(cmd)
            return _gh_process(json.dumps({"url": "https://github.com/o/r/pull/5"}))

        monkeypatch.setattr(fs, "_run_process", run)

        url = fs.resolve_github_pull_request_number("gh", "/repo", None)

        assert url == "https://github.com/o/r/pull/5"
        assert calls == [["gh", "pr", "view", "--json", "url"]]

    def test_a_number_gh_cannot_resolve_fails(self, monkeypatch):
        import vibe.core.git.forge_sync as fs

        monkeypatch.setattr(
            fs,
            "_run_process",
            lambda cmd, env_name, host, label, cwd=None: _gh_process(
                stderr="no pull requests found", returncode=1
            ),
        )

        with pytest.raises(ForgeSyncError, match="no pull requests found"):
            fs.resolve_github_pull_request_number("gh", "/repo", 7)
