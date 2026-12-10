"""What to run: a build of the app server (a checkout of some ref) on a given runtime.

A ``Variant`` is ``<ref>`` or ``<ref>@<runtime>``. The ref is any git revision of the repository
that holds this tool, or a path to an existing checkout. The runtime picks how new Sessions run:

- ``local``: the local runtime behind the Session API (the default);
- ``local-direct``: the local runtime without the Session API;
- ``target``: the target runtime (new Sessions are created on it).

The runtime is chosen through the app server's public config switches, so the bench never reaches
into either runtime.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import functools
import os
from pathlib import Path
import shlex
import shutil
import subprocess

RUNTIMES: dict[str, dict[str, str]] = {
    "local": {
        "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API": "true",
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME": "false",
    },
    "local-direct": {
        "VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API": "false",
        "VIBE_EXPERIMENTAL_TARGET_RUNTIME": "false",
    },
    "target": {"VIBE_EXPERIMENTAL_TARGET_RUNTIME": "true"},
}

PASSED_ENV = frozenset({
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TMPDIR",
    "TERM",
    "TZ",
    "LANG",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
})
PASSED_ENV_PREFIXES = ("LC_", "XDG_")
SERVER_MAIN = "from vibe.app_server.stdio import main; main()"
BUILD_ID_MAIN = (
    "from vibe.core.build_id import current_build_id; print(current_build_id() or '')"
)
DEFAULT_PYTHON = "uv run --frozen --project {vibe} python"


@dataclass(frozen=True)
class Variant:
    ref: str
    runtime: str = "local"

    @classmethod
    def parse(cls, text: str) -> Variant:
        ref, _, runtime = text.partition("@")
        runtime = runtime or "local"
        if runtime not in RUNTIMES:
            raise ValueError(
                f"unknown runtime {runtime!r}; pick one of {sorted(RUNTIMES)}"
            )
        return cls(ref or "HEAD", runtime)

    @property
    def label(self) -> str:
        path = Path(self.ref).expanduser()
        ref = path.resolve().name if path.is_dir() else self.ref
        safe = "".join(c if c.isalnum() or c in "-." else "-" for c in ref)
        return safe if self.runtime == "local" else f"{safe}@{self.runtime}"


def repo_root(start: Path) -> Path:
    out = subprocess.run(
        ["git", "-C", str(start), "rev-parse", "--show-toplevel"],
        check=True,
        capture_output=True,
        text=True,
    )
    return Path(out.stdout.strip())


def vibe_dir_of(tree: Path) -> Path:
    """The ``vibe`` project inside a checkout: ``<tree>/vibe`` in a monorepo, else the tree."""
    return tree / "vibe" if (tree / "vibe" / "pyproject.toml").exists() else tree


def resolve_sha(repo: Path, ref: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def checkout(repo: Path, ref: str, cache: Path) -> tuple[Path, str]:
    """A detached worktree of ``ref`` under ``cache``, reused across runs; ``ref`` may be a path."""
    as_path = Path(ref).expanduser()
    if as_path.is_dir():
        tree = repo_root(as_path)
        return tree, resolve_sha(tree, "HEAD")
    sha = resolve_sha(repo, ref)
    tree = cache / "trees" / sha[:12]
    if not (tree / ".git").exists():
        if tree.exists():
            shutil.rmtree(tree)
            subprocess.run(["git", "-C", str(repo), "worktree", "prune"], check=False)
        tree.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "--detach", str(tree), sha],
            check=True,
            capture_output=True,
        )
    return tree, sha


@functools.cache
def interpreter(python: tuple[str, ...]) -> tuple[str, ...]:
    """The interpreter itself when ``python`` goes through ``uv run``.

    ``uv run`` stays the parent of the Python it starts, so a server launched through it would
    have the wrapper's pid, and per-process CPU and memory would measure the wrapper.
    """
    if Path(python[0]).name != "uv":
        return python
    out = subprocess.run(
        [*python, "-c", "import sys; print(sys.executable)"],
        capture_output=True,
        text=True,
        check=True,
    )
    return (out.stdout.strip().splitlines()[-1],)


@dataclass(frozen=True)
class Launcher:
    """How to start one app-server process of a variant."""

    variant: Variant
    tree: Path
    sha: str
    python: str = DEFAULT_PYTHON
    pythonpath: str = ""

    @property
    def vibe_dir(self) -> Path:
        return vibe_dir_of(self.tree)

    def python_command(self) -> list[str]:
        """The variant's interpreter, without the ``uv run`` wrapper."""
        python = [
            part.format(vibe=self.vibe_dir, tree=self.tree)
            for part in shlex.split(self.python)
        ]
        return list(interpreter(tuple(python)))

    def command(self, flags: Sequence[str] = ("--multiplex",)) -> list[str]:
        return [*self.python_command(), "-c", SERVER_MAIN, *flags]

    def build_id(self, env: Mapping[str, str]) -> str:
        """The build id the variant's app server computes for itself; a shared server refuses
        to start for any other. Empty when the variant cannot tell (``vibe.core.build_id``).

        ``-P``: the working folder holds a ``vibe`` package of its own, which must not shadow the
        one the server imports.
        """
        out = subprocess.run(
            [*self.python_command(), "-P", "-c", BUILD_ID_MAIN],
            capture_output=True,
            text=True,
            env=dict(env),
            cwd=self.vibe_dir,
            timeout=120,
            check=True,
        )
        return out.stdout.strip()

    def env(
        self,
        home: Path,
        *,
        probe_dir: Path | None = None,
        probe_path: Path | None = None,
        extra: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """The server's environment: the allowlisted part of ours plus the bench's switches.

        A compared ref runs code nobody reviewed on this machine yet, so no token or key goes in.
        """
        env = {
            k: v
            for k, v in os.environ.items()
            if k in PASSED_ENV or k.startswith(PASSED_ENV_PREFIXES)
        }
        env.update({
            "VIBE_HOME": str(home),
            "PERF_FAKE_API_KEY": "perf",
            "LOG_LEVEL": "WARNING",
            "PYTHONUNBUFFERED": "1",
            "VIBE_TEST_DISABLE_KEYRING": "1",
        })
        env.update(RUNTIMES[self.variant.runtime])
        paths = (
            [self.pythonpath.format(vibe=self.vibe_dir, tree=self.tree)]
            if self.pythonpath
            else []
        )
        if probe_dir is not None and probe_path is not None:
            paths.insert(0, str(probe_path))
            env["VIBE_PERF_PROBE_DIR"] = str(probe_dir)
        if paths:
            env["PYTHONPATH"] = os.pathsep.join(paths)
        env.update(extra or {})
        return env
