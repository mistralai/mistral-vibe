from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import subprocess
import sys
import textwrap
import time

import pytest

from scripts.perf import counters

ROOTS = counters.root_prefixes({
    "home": Path("/vibe-home"),
    "project": Path("/project"),
})


@pytest.mark.parametrize(
    ("path", "pattern"),
    [
        (
            "/vibe-home/logs/session/unified/10ae7dbe-0956-0992-ba3e-a1c6868f3449/journal/000012.jsonl",
            "home:logs/session/unified/{id}/journal/{id}.jsonl",
        ),
        (
            "/vibe-home/logs/session/unified/child-ab12cd34ef56/meta.json",
            "home:logs/session/unified/child-{id}/meta.json",
        ),
        (
            "/vibe-home/s/generations/.staging-0000000000000040-9023fa257d6e3007",
            "home:s/generations/.staging-{id}",
        ),
        (
            "/vibe-home/s/listing-summary.json.ab12cdXY.tmp",
            "home:s/listing-summary.json.{tmp}",
        ),
        ("/vibe-home/s/.vibe-0123456789abcdef.tmp", "home:s/{tmp}"),
        (
            "/vibe-home/.trusted_folders.toml._urajkag",
            "home:.trusted_folders.toml.{tmp}",
        ),
        ("/vibe-home/plugins/blobs/ed/0f12aa", "home:plugins/blobs/{id}/{id}"),
        ("/project/src/module_3.py", "project:src/module_{id}.py"),
        ("/project/v2/README.md", "project:v2/README.md"),
        ("/elsewhere/file", "external"),
    ],
)
def test_paths_become_patterns_without_ids_or_temp_names(
    path: str, pattern: str
) -> None:
    assert counters.path_pattern(path, ROOTS) == pattern


@pytest.mark.parametrize(
    ("args", "program"),
    [
        (["git", "-C", "/repo", "-c", "core.x=1", "status", "--short"], "git status"),
        (["/usr/bin/git", "--no-pager", "log"], "git log"),
        (["/bin/zsh", "-c", "git status"], "{shell}"),
        ("git rev-parse HEAD", "git rev-parse"),
        (["/usr/bin/python3.12", "-m", "worker"], "python"),
        (["python3"], "python"),
    ],
)
def test_spawns_are_named_by_program_and_git_subcommand(
    args: list[str] | str, program: str
) -> None:
    assert counters.program_of(args) == program


_PROBED = """
import asyncio, json, logging, os, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, {perf!r})
import counters
home, control = Path({home!r}), Path({control!r})
probe = counters.Counters({{"home": home}}, source_roots=(Path({source!r}),))
probe.install()
counters.serve_snapshots(probe, control)

def work():
    (home / "logs").mkdir(exist_ok=True)
    (home / "logs" / "a-1234567.json.tmp").write_text("x" * 10)
    os.replace(home / "logs" / "a-1234567.json.tmp", home / "logs" / "a-1234567.json")
    (home / "logs" / "a-1234567.json").read_text()
    (home / "logs" / "state-1234567.json").write_text("y" * 7)
    (home / "logs" / "state-1234567.json").write_text("y" * 5)
    (home / "logs" / "state-1234567.json").write_text("y" * 3)
    os.close(os.open(home / "logs" / "raw-1234567.lock", os.O_WRONLY | os.O_CREAT, 0o600))
    many = home / "logs" / "many-1234567.json"
    many.write_text("m")
    many.read_text()
    many.read_text()
    many.read_text()
    many.read_text()
    many.read_text()
    many.read_text()
    (home / "logs" / "staging-1234567").mkdir(exist_ok=True)
    (home / "logs" / "staging-1234567" / "state").write_text("z")
    os.replace(home / "logs" / "staging-1234567", home / "logs" / "gen-1234567")
    os.rename(home / "logs" / "gen-1234567", home / "logs" / "staging-1234567")
    subprocess.run(["git", "--version"], capture_output=True, check=True)
    sys.audit(counters.PROBE_EVENT, "session_loads", 3)
    logging.getLogger(counters.STORE_LOGGER).debug(
        "Session store read session=s1 kind=full bytes=%d caller=session/resume", 2048
    )

async def on_loop():
    work()

work()
asyncio.run(on_loop())
(control / "request-1.json").write_text("{{}}")
while not (control / "snapshot-1.json").exists():
    time.sleep(0.01)
print((control / "snapshot-1.json").read_text())
"""


@pytest.mark.timeout(60)
def test_counts_file_work_spawns_and_store_reads_on_and_off_the_event_loop(
    tmp_path: Path,
) -> None:
    home, control = tmp_path / "home", tmp_path / "control"
    home.mkdir()
    control.mkdir()
    script = tmp_path / "probed.py"
    script.write_text(
        textwrap.dedent(_PROBED).format(
            perf=str(Path(counters.__file__).parent),
            home=str(home),
            control=str(control),
            source=str(tmp_path),
        )
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    snapshot = json.loads(result.stdout)
    counts = snapshot["counts"]
    assert counts["replace:home:logs/a-{id}.json"] == 2
    assert counts["loop:replace:home:logs/a-{id}.json"] == 1
    assert counts["bytes_replaced:home:logs/a-{id}.json"] == 20
    assert counts["open_read:home:logs/a-{id}.json"] == 2
    assert counts["open_write:home:logs/state-{id}.json"] == 6
    assert counts["open_write:home:logs/raw-{id}.lock"] == 2
    assert counts["replace:home:logs/gen-{id}"] == 2
    assert counts["bytes_replaced:home:logs/gen-{id}"] == 0
    assert counts["spawn:git"] == 2
    assert len(snapshot["callers"]["open_read:home:logs/many-{id}.json"]) == 12
    assert counts["loop:spawn:git"] == 1
    assert counts["local:store_read:full:session/resume"] == 2
    assert counts["local:store_read_bytes:full"] == 4096
    assert counts["probe:session_loads"] == 6
    [(caller, calls)] = snapshot["callers"][
        "loop:replace:home:logs/a-{id}.json"
    ].items()
    assert calls == 1
    assert re.fullmatch(
        r"\S*probed\.py:\d+ work < \S*probed\.py:\d+ on_loop < .*", caller
    )


_SPAWNS = """
import json, os, shutil, subprocess, sys
from pathlib import Path
sys.path.insert(0, {perf!r})
import counters
probe = counters.Counters({{"home": Path({home!r})}}, source_roots=(Path({source!r}),))
probe.install()
posix_spawns = []
sys.addaudithook(
    lambda event, args: posix_spawns.append(event) if event == "os.posix_spawn" else None
)
subprocess.run([shutil.which("true")], close_fds=False, check=True)
false = shutil.which("false")
os.waitpid(os.posix_spawn(false, [false], dict(os.environ)), 0)
print(json.dumps({{"counts": probe.snapshot()["counts"], "posix_spawns": len(posix_spawns)}}))
"""


@pytest.mark.timeout(60)
def test_one_launch_through_posix_spawn_counts_one_spawn(tmp_path: Path) -> None:
    if not subprocess._USE_POSIX_SPAWN:
        pytest.skip("subprocess never takes its posix_spawn path on this platform")
    script = tmp_path / "spawns.py"
    script.write_text(
        textwrap.dedent(_SPAWNS).format(
            perf=str(Path(counters.__file__).parent),
            home=str(tmp_path),
            source=str(tmp_path),
        )
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    output = json.loads(result.stdout)
    assert output["posix_spawns"] == 2, "subprocess did not take its posix_spawn path"
    spawns = {k: v for k, v in output["counts"].items() if k.startswith("spawn:")}
    assert spawns == {"spawn:true": 1, "spawn:false": 1}


_OPENER = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, {perf!r})
import counters
home = Path({home!r})
probe = counters.Counters({{"home": home}}, source_roots=(Path({source!r}),))
probe.install()
with open(home / "private.json", "xb", opener=lambda p, f: os.open(p, f, 0o600)):
    pass
with open(home / "plain.json", "wb"):
    pass
os.close(os.open(home / "raw.lock", os.O_WRONLY | os.O_CREAT))
os.close(os.open(home / "raw.lock", os.O_WRONLY | os.O_CREAT))
print(json.dumps(probe.snapshot()["counts"]))
"""


@pytest.mark.timeout(60)
def test_an_open_through_an_opener_counts_one_opening(tmp_path: Path) -> None:
    # The opener's os.open raises its own "open" event for the same path.
    script = tmp_path / "opener.py"
    script.write_text(
        textwrap.dedent(_OPENER).format(
            perf=str(Path(counters.__file__).parent),
            home=str(tmp_path),
            source=str(tmp_path),
        )
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    counts = json.loads(result.stdout)
    assert counts["open_write:home:private.json"] == 1
    assert counts["open_write:home:plain.json"] == 1
    assert counts["open_write:home:raw.lock"] == 2


def test_a_symlinked_root_matches_paths_through_the_link_and_the_target(
    tmp_path: Path,
) -> None:
    target = tmp_path / "real-home"
    (target / "logs").mkdir(parents=True)
    link = tmp_path / "home-link"
    link.symlink_to(target)
    probe = counters.Counters({"home": link}, source_roots=(tmp_path,))

    assert probe.pattern(str(link / "logs" / "a.json")) == "home:logs/a.json"
    assert probe.pattern(str(target / "logs" / "a.json")) == "home:logs/a.json"


def test_a_blocked_loop_is_one_stall_as_long_as_the_block(tmp_path: Path) -> None:
    probe = counters.Counters({"home": tmp_path}, stall_threshold_s=0.03)
    loop = asyncio.new_event_loop()

    async def block() -> None:
        await asyncio.sleep(0.02)
        time.sleep(0.12)
        await asyncio.sleep(0.02)

    try:
        probe.watch_loop(loop)
        loop.run_until_complete(block())
    finally:
        loop.close()

    stalls = probe.snapshot()["stalls"]
    assert max(stall["seconds"] for stall in stalls) >= 0.08


def test_time_the_loop_spends_stopped_is_no_stall(tmp_path: Path) -> None:
    probe = counters.Counters({"home": tmp_path}, stall_threshold_s=0.5)
    loop = asyncio.new_event_loop()
    try:
        probe.watch_loop(loop)
        loop.run_until_complete(asyncio.sleep(0.02))
        time.sleep(0.8)
        probe.watch_loop(loop)
        loop.run_until_complete(asyncio.sleep(0.05))
    finally:
        loop.close()

    assert probe.snapshot()["stalls"] == []


def test_a_snapshot_request_is_answered_once_it_is_complete_json(
    tmp_path: Path,
) -> None:
    probe = counters.Counters({"home": tmp_path})
    answered: set[str] = set()
    (tmp_path / "request-1.json").write_text('{"tracemalloc": ')
    (tmp_path / "request-2.json").write_text("[]")

    counters.answer_requests(probe, tmp_path, answered)
    assert not (tmp_path / "snapshot-1.json").exists()
    assert json.loads((tmp_path / "snapshot-2.json").read_text()) == {
        "error": "a request must be a JSON object"
    }

    (tmp_path / "request-1.json").write_text('{"tracemalloc": null}')
    counters.answer_requests(probe, tmp_path, answered)
    assert json.loads((tmp_path / "snapshot-1.json").read_text())["counts"] == {}


def test_a_snapshot_that_fails_is_answered_with_its_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = counters.Counters({"home": tmp_path})

    def broken() -> dict[str, object]:
        raise RuntimeError("boom")

    monkeypatch.setattr(probe, "snapshot", broken)
    (tmp_path / "request-1.json").write_text("{}")

    counters.answer_requests(probe, tmp_path, set())

    assert json.loads((tmp_path / "snapshot-1.json").read_text()) == {
        "error": "snapshot failed: RuntimeError: boom"
    }


_HTTP_PROBED = """
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, {perf!r})
import counters
probe = counters.Counters({{"home": Path({home!r})}}, source_roots=(Path({source!r}),))
probe.install()
before_imports = ("httpx" in sys.modules, "httpx2" in sys.modules)
import httpx
import httpx2

async def run():
    async with httpx.AsyncClient():
        pass
    async with httpx2.AsyncClient():
        pass

with httpx.Client():
    pass
asyncio.run(run())
snap = probe.snapshot()
print(json.dumps({{
    "before_imports": list(before_imports),
    "counts": snap["counts"],
    "cpu_ms": snap.get("cpu_ms"),
    "open_fds": snap.get("open_fds"),
}}))
"""


@pytest.mark.timeout(60)
def test_http_client_creations_and_snapshot_os_fields_are_counted_lazily(
    tmp_path: Path,
) -> None:
    script = tmp_path / "http_probed.py"
    script.write_text(
        textwrap.dedent(_HTTP_PROBED).format(
            perf=str(Path(counters.__file__).parent),
            home=str(tmp_path),
            source=str(tmp_path),
        )
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    output = json.loads(result.stdout)
    assert output["before_imports"] == [False, False]
    assert output["counts"].get("probe:http_client_created") == 3
    assert "loop:probe:http_client_created" not in output["counts"]
    assert isinstance(output["cpu_ms"], int) and output["cpu_ms"] >= 0
    assert isinstance(output["open_fds"], int) and output["open_fds"] >= 3


_HTTP_FAILED_INIT = """
import json, sys
from pathlib import Path
sys.path.insert(0, {perf!r})
import counters

class BrokenWatcher:
    def _on_http_client_created(self, _label: str) -> None:
        raise RuntimeError("watcher exploded")

probe = counters.Counters({{"home": Path({home!r})}}, source_roots=(Path({source!r}),))
probe.install()
broken = BrokenWatcher()
counters._probe_hooks.register_http_watcher(broken)
import httpx

try:
    httpx.Client(not_a_real_kwarg=True)
except TypeError:
    pass

with httpx.Client():
    pass

print(json.dumps({{
    "count": probe.snapshot()["counts"].get("probe:http_client_created", 0),
    "kept": broken is not None,
}}))
"""


@pytest.mark.timeout(60)
def test_http_hook_ignores_failed_inits_and_swallows_watcher_errors(
    tmp_path: Path,
) -> None:
    script = tmp_path / "http_failed_init.py"
    script.write_text(
        textwrap.dedent(_HTTP_FAILED_INIT).format(
            perf=str(Path(counters.__file__).parent),
            home=str(tmp_path),
            source=str(tmp_path),
        )
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    assert json.loads(result.stdout)["count"] == 1
