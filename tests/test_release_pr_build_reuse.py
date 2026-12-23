from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts/ci/find_release_pr_build.py"
_REPO = "mistralai/mistral-vibe"
_TREES = {"head-ok": "release-tree", "head-stale": "other-tree"}


@pytest.fixture(scope="module")
def finder() -> ModuleType:
    spec = importlib.util.spec_from_file_location("find_release_pr_build", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run(run_id: int, **overrides: Any) -> dict[str, Any]:
    run = {
        "id": run_id,
        "event": "pull_request",
        "conclusion": "success",
        "head_sha": "head-ok",
        "head_repository": {"full_name": _REPO},
    }
    return run | overrides


def _pick(finder: ModuleType, runs: list[dict[str, Any]], with_dists: set[int]) -> Any:
    return finder.reusable_run(
        runs, _REPO, "release-tree", _TREES.__getitem__, with_dists.__contains__
    )


def test_picks_the_newest_run_that_built_the_released_tree(finder: ModuleType) -> None:
    runs = [_run(3, head_sha="head-stale"), _run(2), _run(1)]

    assert _pick(finder, runs, {1, 2, 3}) == 2


@pytest.mark.parametrize(
    "run",
    [
        _run(1, head_sha="head-stale"),
        _run(1, conclusion="failure"),
        _run(1, event="workflow_dispatch"),
        _run(1, head_repository={"full_name": "someone/fork"}),
        _run(1, head_repository=None),
    ],
)
def test_rebuilds_when_no_run_built_this_exact_release(
    finder: ModuleType, run: dict[str, Any]
) -> None:
    assert _pick(finder, [run], {1}) is None


def test_skips_a_run_without_distributions(finder: ModuleType) -> None:
    assert _pick(finder, [_run(2), _run(1)], {1}) == 1


def _fake_api(
    runs: list[dict[str, Any]], artifacts: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "repos/mistralai/mistral-vibe/actions/workflows/release.yml/runs"
        "?event=pull_request&status=success&branch=release/v1.2.3&per_page=20": {
            "workflow_runs": runs
        },
        "repos/mistralai/mistral-vibe/git/commits/tag-sha": {
            "tree": {"sha": "release-tree"}
        },
        "repos/mistralai/mistral-vibe/git/commits/head-ok": {
            "tree": {"sha": "release-tree"}
        },
        "repos/mistralai/mistral-vibe/actions/runs/7/artifacts": {
            "artifacts": artifacts
        },
    }


_ALL = {"sdist", "wheel-darwin-x86_64", "wheel-darwin-aarch64", "wheel-linux-x86_64"}
_ALL |= {"wheel-linux-aarch64", "wheel-linux-x86_64-musl", "wheel-windows-x86_64"}


@pytest.mark.parametrize(
    "runs,live,expired,output",
    [
        ([_run(7)], _ALL, set(), "run_id=7\n"),
        ([_run(7)], _ALL - {"sdist"}, {"sdist"}, "run_id=\n"),
        ([_run(7)], _ALL - {"wheel-darwin-x86_64"}, set(), "run_id=\n"),
        ([], _ALL, set(), "run_id=\n"),
    ],
)
def test_main_writes_the_release_pr_run_for_the_tag(
    finder: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runs: list[dict[str, Any]],
    live: set[str],
    expired: set[str],
    output: str,
) -> None:
    github_output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_REPOSITORY", _REPO)
    monkeypatch.setenv("GITHUB_REF_NAME", "v1.2.3")
    monkeypatch.setenv("GITHUB_SHA", "tag-sha")
    monkeypatch.setenv("GITHUB_OUTPUT", str(github_output))
    artifacts = [{"name": n, "expired": False} for n in live]
    artifacts += [{"name": n, "expired": True} for n in expired]

    finder.main(_fake_api(runs, artifacts).__getitem__)

    assert github_output.read_text() == output
