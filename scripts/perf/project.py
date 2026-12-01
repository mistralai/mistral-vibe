"""The synthetic project the bench's sessions work in.

    make_project(path, seed, files=200)

Creates a git repository at ``path``: seeded Python modules of varied sizes in a few packages (the
``workload.ANCHOR_FILES`` always among them), a README, ``qa_test.py`` (prints pytest-like progress
for the number of seconds given as its argument while using one core), a ``.gitignore`` that leaves
out ``data/`` and ``.perf-project`` (seed and size). The files land in a dozen commits with a fixed
author and fixed dates, and git runs without the user's or system config, so a seed always gives
the same tree and the same commit ids. Calling it again on the same path resets the project.
"""

from __future__ import annotations

import os
from pathlib import Path
import random
import shutil
import subprocess

from scripts.perf.workload import ANCHOR_FILES, BIG_FILES_DIR, README, TEST_SCRIPT

PACKAGES = ("alpha", "beta", "gamma", "delta", "epsilon")
COMMITS = 12
AUTHOR = ("Perf Bench", "perf-bench@example.invalid")
EPOCH = 1_700_000_000
CLASS_SHARE = 0.3
STAMP = ".perf-project"

TEST_SCRIPT_BODY = '''\
"""Stand-in for a test run: prints pytest-like progress for N seconds while using one core."""

import sys
import time

end = time.time() + float(sys.argv[1] if len(sys.argv) > 1 else 30)
count = 0
while time.time() < end:
    busy_until = time.time() + 0.05
    while time.time() < busy_until:
        pass
    count += 1
    print(f"tests/test_mod_{count % 40}.py::test_case_{count} PASSED", flush=True)
print(f"===== {count} passed =====")
'''

NOUNS = (
    "record cache index buffer queue token event frame packet entry span batch "
    "cursor window segment table column ledger shard chunk"
).split()
VERBS = (
    "load store merge split render parse encode decode flush scan sort filter "
    "build apply reset check"
).split()


def _module(rng: random.Random, name: str, functions: int) -> str:
    lines = [
        f'"""The {name} module: helpers that {rng.choice(VERBS)} {rng.choice(NOUNS)}s."""',
        "",
    ]
    lines += ["from __future__ import annotations", "", "import math", ""]
    for index in range(functions):
        verb, noun = rng.choice(VERBS), rng.choice(NOUNS)
        factor = rng.randint(2, 97)
        lines += [
            "",
            f"def {verb}_{noun}_{index}(values: list[int], limit: int = {factor}) -> int:",
            f'    """{verb.capitalize()} each {noun} and keep those under the limit."""',
            "    total = 0",
            "    for value in values:",
            f"        if value * {factor} % (limit + 1) < limit:",
            f"            total += int(math.sqrt(abs(value))) + {index}",
            "    return total",
        ]
        if rng.random() < CLASS_SHARE:
            lines += [
                "",
                f"class {noun.capitalize()}{index}:",
                f'    """A {noun} the {name} module keeps."""',
                "",
                "    def __init__(self, size: int) -> None:",
                "        self.size = size",
                "",
                "    def grow(self, by: int) -> int:",
                "        self.size += by",
                "        return self.size",
            ]
    return "\n".join(lines) + "\n"


def _layout(rng: random.Random, files: int) -> list[tuple[str, int]]:
    """(path, function count) of every module; anchors are large, the rest log-uniform."""
    paths = [(path, 120) for path in ANCHOR_FILES]
    taken: set[str] = set(ANCHOR_FILES)
    index = 0
    while len(paths) < max(files, len(ANCHOR_FILES)):
        package = PACKAGES[index % len(PACKAGES)]
        path = f"{package}/{rng.choice(VERBS)}_{rng.choice(NOUNS)}_{index}.py"
        index += 1
        if path in taken:
            continue
        taken.add(path)
        paths.append((path, int(2 ** rng.uniform(1, 7))))
    return paths


def _readme(files: list[str]) -> str:
    listing = "\n".join(f"- `{path}`" for path in sorted(files)[:40])
    return (
        "# Perf project\n\n"
        "A synthetic project for the Vibe app server load tests. Nothing here is real code.\n\n"
        f"Run the tests with `python3 {TEST_SCRIPT} <seconds>`.\n\n"
        "## Modules\n\n" + listing + "\n"
    )


def _git(path: Path, *args: str, date: int | None = None) -> None:
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": AUTHOR[0],
        "GIT_AUTHOR_EMAIL": AUTHOR[1],
        "GIT_COMMITTER_NAME": AUTHOR[0],
        "GIT_COMMITTER_EMAIL": AUTHOR[1],
    }
    if date is not None:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"{date} +0000"
    subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            f"user.name={AUTHOR[0]}",
            "-c",
            f"user.email={AUTHOR[1]}",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=path,
        env=env,
        check=True,
        capture_output=True,
    )


def make_project(path: Path, seed: int, *, files: int = 200) -> None:
    """Create the project at ``path``, or bring an earlier one back to its committed state.

    An existing project of the same seed and size is reset (``git reset --hard``, ``git clean``);
    one of another seed or size is replaced. Any other non-empty directory is refused.
    """
    stamp = f"seed={seed} files={files}\n"
    stamp_path = path / STAMP
    if path.exists() and any(path.iterdir()):
        if not stamp_path.exists():
            raise FileExistsError(f"{path} is not empty and not a perf project")
        if stamp_path.read_text() == stamp:
            _git(path, "reset", "-q", "--hard", "HEAD")
            _git(path, "clean", "-q", "-ffdx")
            return
        subprocess.run(["chmod", "-R", "u+w", str(path)], check=False)
        shutil.rmtree(path)
    path.mkdir(parents=True, exist_ok=True)
    rng = random.Random(f"project|{seed}")
    layout = _layout(rng, files)
    _git(path, "init", "-q", "-b", "main")
    batches = [layout[i::COMMITS] for i in range(COMMITS)]
    for number, batch in enumerate(batches):
        for relative, functions in batch:
            target = path / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(_module(rng, target.stem, functions))
        if number == 0:
            (path / README).write_text(_readme([p for p, _ in layout]))
            (path / TEST_SCRIPT).write_text(TEST_SCRIPT_BODY)
            (path / ".gitignore").write_text(f"{BIG_FILES_DIR}/\n__pycache__/\n")
            stamp_path.write_text(stamp)
            for package in PACKAGES:
                (path / package).mkdir(exist_ok=True)
                (path / package / "__init__.py").write_text("")
        _git(path, "add", "-A")
        message = "Initial layout" if number == 0 else f"Add batch {number} of modules"
        _git(path, "commit", "-q", "-m", message, date=EPOCH + number * 3600)
