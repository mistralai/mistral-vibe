"""The bench's ``VIBE_HOME``: a fake local model, tools allowed, nothing sent anywhere."""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys

CONFIG = """\
active_model = "perf-model"
include_project_context = false
auto_worktree = false

[session_logging]
generate_titles = false

[telemetry]
enable = false

[experiments]
enable = false

[[providers]]
name = "perf-fake"
api_base = "http://127.0.0.1:{port}/v1"
api_key_env_var = "PERF_FAKE_API_KEY"
api_style = "openai"
backend = "generic"

[[models]]
name = "perf-model"
alias = "perf-model"
provider = "perf-fake"
thinking = "off"
max_context_length = 1000000
auto_compact_threshold = 800000

[tools.bash]
permission = "always"

[tools.read_file]
permission = "always"

[tools.write_file]
permission = "always"

[tools.edit]
permission = "always"

[tools.search_replace]
permission = "always"
"""


def write_config(home: Path, port: int, extra: str = "") -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(CONFIG.format(port=port) + extra)


PERF_MODEL = """
# The perf bench's fake model.
[[providers]]
name = "perf-fake"
api_base = "http://127.0.0.1:{port}/v1"
api_key_env_var = "PERF_FAKE_API_KEY"
api_style = "openai"
backend = "generic"

[[models]]
name = "perf-model"
alias = "perf-model"
provider = "perf-fake"
thinking = "off"
max_context_length = 1000000
auto_compact_threshold = 800000
"""


def set_port(home: Path, port: int) -> None:
    """Point a home (generated, or a copy of a real store) at this run's fake model.

    A home without the bench's provider gets it, and its active model becomes the fake one.
    """
    config = home / "config.toml"
    text = config.read_text() if config.exists() else CONFIG.format(port=port)
    if 'name = "perf-fake"' not in text:
        text = _with_active_model(text) + PERF_MODEL.format(port=port)
    lines, provider = [], None
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            provider = None
        elif stripped.startswith("name = "):
            provider = stripped
        if provider == 'name = "perf-fake"' and stripped.startswith("api_base = "):
            line = f'api_base = "http://127.0.0.1:{port}/v1"'
        lines.append(line)
    config.write_text("\n".join(lines) + "\n")


def _with_active_model(text: str) -> str:
    lines = text.splitlines()
    first_table = next(
        (i for i, line in enumerate(lines) if line.lstrip().startswith("[")), len(lines)
    )
    top = [
        line
        for line in lines[:first_table]
        if not line.strip().startswith("active_model")
    ]
    return "\n".join(['active_model = "perf-model"', *top, *lines[first_table:]]) + "\n"


SECRET_FILES = (
    ".env",
    "auth_mechanism.json",
    "connector_bootstrap_cache.json",
    "managed_config_cache.json",
)


def scrub(home: Path) -> list[str]:
    """Remove what a copied real store holds for its owner's accounts; returns what went.

    A compared ref runs code nobody reviewed here: it gets no API key (``.env``), no sign-in state,
    and none of the owner's config (MCP servers and providers can carry tokens); the bench's own
    config replaces it.
    """
    removed = []
    for name in (*SECRET_FILES, "config.toml"):
        path = home / name
        if path.exists():
            path.unlink()
            removed.append(name)
    write_config(home, 0)
    return removed


def clone_tree(source: Path, target: Path) -> None:
    """Copy a store; on macOS an APFS clone (``cp -c``), which costs no space and takes seconds."""
    if target.exists():
        remove_tree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        try:
            subprocess.run(["cp", "-cR", str(source), str(target)], check=True)
            return
        except subprocess.CalledProcessError:
            remove_tree(target)
    shutil.copytree(source, target, symlinks=True)


def generated_home(store: Path) -> Path:
    """``store``'s home, back as it was generated, at the path it was generated at.

    A session saves absolute paths under its home (its plugin skills'), and a
    resume in another home rewrites them: one config write more than a resume
    does. The first call keeps a copy of the home; each later one restores it.
    """
    home = store / "home"
    generated = store / "home.generated"
    if generated.exists():
        clone_tree(generated, home)
    else:
        clone_tree(home, generated)
    return home


def remove_tree(path: Path) -> None:
    """Remove a home or project; Vibe marks some plugin files read-only."""
    if not path.exists():
        return
    subprocess.run(["chmod", "-R", "u+w", str(path)], check=False)
    shutil.rmtree(path, ignore_errors=True)
