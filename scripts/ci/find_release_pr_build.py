"""Find the release PR run that built the published release's exact source."""

from __future__ import annotations

from collections.abc import Callable, Iterable
import json
import os
import subprocess
from typing import Any

_WORKFLOW = "release.yml"

# Keep in sync with the upload-artifact names in release.yml.
DIST_ARTIFACTS = frozenset({
    "sdist",
    "wheel-linux-x86_64",
    "wheel-linux-aarch64",
    "wheel-linux-x86_64-musl",
    "wheel-darwin-x86_64",
    "wheel-darwin-aarch64",
    "wheel-windows-x86_64",
})


def reusable_run(
    runs: Iterable[dict[str, Any]],
    repository: str,
    release_tree: str,
    tree_of: Callable[[str], str],
    has_dists: Callable[[int], bool],
) -> int | None:
    for run in runs:
        head_repository = run.get("head_repository") or {}
        if head_repository.get("full_name") != repository:
            continue
        if run["event"] != "pull_request" or run["conclusion"] != "success":
            continue
        if tree_of(run["head_sha"]) == release_tree and has_dists(run["id"]):
            return run["id"]
    return None


def find_reusable_run(
    gh: Callable[[str], Any], repository: str, tag: str, release_sha: str
) -> int | None:
    def tree_of(sha: str) -> str:
        return gh(f"repos/{repository}/git/commits/{sha}")["tree"]["sha"]

    def has_dists(run_id: int) -> bool:
        artifacts = gh(f"repos/{repository}/actions/runs/{run_id}/artifacts")
        live = {a["name"] for a in artifacts["artifacts"] if not a["expired"]}
        return DIST_ARTIFACTS <= live

    # The release sync names the release PR branch release/vX.Y.Z after the tag.
    runs = gh(
        f"repos/{repository}/actions/workflows/{_WORKFLOW}/runs"
        f"?event=pull_request&status=success&branch=release/{tag}&per_page=20"
    )["workflow_runs"]
    return reusable_run(runs, repository, tree_of(release_sha), tree_of, has_dists)


def _gh(path: str) -> Any:
    result = subprocess.run(
        ["gh", "api", path], check=True, capture_output=True, text=True
    )
    return json.loads(result.stdout)


def main(gh: Callable[[str], Any] = _gh) -> None:
    tag = os.environ["GITHUB_REF_NAME"]
    run_id = find_reusable_run(
        gh, os.environ["GITHUB_REPOSITORY"], tag, os.environ["GITHUB_SHA"]
    )
    if run_id is None:
        print(f"No release/{tag} PR run built this exact tree: building from scratch")
    else:
        print(f"Publishing the distributions of release PR run {run_id}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        output.write(f"run_id={run_id or ''}\n")


if __name__ == "__main__":
    main()
