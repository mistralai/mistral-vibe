"""The target-memory guard's work pass: counting, probe targets, no real app server."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

from scripts.perf import shared_target_work as work

SESSION = "home:logs/session/unified/{id}/target/session.json"
RECORD = "home:logs/session/unified/{id}/target/session.record.json"
SUMMARY = "home:logs/session/unified/{id}/target/session.summary.json"
MIB = 1 << 20


def test_work_counts_only_the_saved_session_files() -> None:
    counts = {
        f"bytes_opened_read:{SESSION}": 4 * MIB,
        f"bytes_opened_read:{RECORD}": 2 * MIB,
        "bytes_opened_read:home:config.toml": 9 * MIB,
        f"open_read:{SESSION}": 2,
        f"open_read:{RECORD}": 1,
        f"bytes_replaced:{SESSION}": 8 * MIB,
        f"bytes_replaced:{SUMMARY}": 3 * MIB,
        f"replace:{SESSION}": 2,
        "fsync:home:logs/session/unified/{id}/target/.session.json.{tmp}": 2,
        "fsync:home:logs/session/unified/{id}/{tmp}": 1,
        "spawn:{shell}": 2,
        "probe:json_dumps": 5,
        "probe:json_dump_chars": 3 * MIB,
        "probe:core_restores": 2,
        "probe:worker_restores": 1,
    }

    assert work.work_of(counts) == {
        "store_read_mib": 6.0,
        "store_reads": 3,
        "store_written_mib": 8.0,
        "store_writes": 2,
        "fsyncs": 3,
        "spawns": 2,
        "json_dumps": 5,
        "json_dump_kib": 3072,
        "json_loads": 0,
        "core_restores": 2,
        "worker_restores": 1,
    }


def test_a_phase_with_no_work_counts_zero_everywhere() -> None:
    assert set(work.work_of({}).values()) == {0}
    assert set(work.METRICS) <= set(work.work_of({}))


def test_delta_keeps_what_changed_between_two_snapshots() -> None:
    before = {"a": 3, "b": 5, "c": 1}
    after = {"a": 3, "b": 9, "d": 2}

    assert work.delta(before, after) == {"b": 4, "c": -1, "d": 2}


def test_a_missing_probe_target_fails_the_pass_by_name() -> None:
    work.check_probes({"probe:core_restores": 1})
    with pytest.raises(work.WorkProbeMissing, match="core_restores, json"):
        work.check_probes({
            "probe:work_probe_missing:json": 1,
            "probe:work_probe_missing:core_restores": 1,
        })


def test_the_probe_counts_json_restores_and_reports_what_it_cannot_patch() -> None:
    code = textwrap.dedent(
        """
        import json, sys, types
        seen = []
        sys.addaudithook(lambda e, a: seen.append(a) if e == "vibe.perf.count" else None)
        from scripts.perf import work_probe

        pkg = "mistralai.vibe.harness.runtime.session.transaction"
        module = types.ModuleType(pkg)
        class Core:
            @staticmethod
            def restore(x):
                return x + 1
        module.HarnessSession = Core
        sys.modules[pkg] = module
        work_probe.install()
        assert module.HarnessSession.restore(1) == 2
        json.loads(json.dumps({"a": 1}))
        print(json.dumps(seen))
        """
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout
    seen = [tuple(item) for item in json.loads(out.splitlines()[-1])]

    assert ("core_restores", 1) in seen
    assert ("json_dumps", 1) in seen
    assert ("json_loads", 1) in seen
    assert ("json_dump_chars", len('{"a": 1}')) in seen
    assert ("work_probe_missing:worker_restores", 1) in seen
    assert not any("work_probe_missing:core_restores" in str(item) for item in seen)


def test_a_core_without_restore_is_reported_not_counted_as_zero_restores() -> None:
    code = textwrap.dedent(
        """
        import sys, types
        seen = []
        sys.addaudithook(lambda e, a: seen.append(a) if e == "vibe.perf.count" else None)
        from scripts.perf import work_probe

        pkg = "mistralai.vibe.harness.runtime.session.transaction"
        module = types.ModuleType(pkg)
        class Core:
            @staticmethod
            def resume(x):
                return x
        module.HarnessSession = Core
        sys.modules[pkg] = module
        work_probe.install()
        assert module.HarnessSession.resume(1) == 1
        print(seen)
        """
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout

    assert "('work_probe_missing:core_restores', 1)" in out


def test_only_the_saved_session_files_count_not_their_neighbours() -> None:
    counts = {
        f"bytes_opened_read:{SESSION}.bak": 9 * MIB,
        f"bytes_replaced:{SESSION}.lock": 9 * MIB,
        f"bytes_replaced:{RECORD}": 100,
    }

    figures = work.work_of(counts)

    assert figures["store_read_mib"] == 0
    assert figures["store_written_mib"] == 0.1  # a few bytes still break a zero limit


def test_an_attach_that_counted_nothing_fails_the_pass_by_name() -> None:
    counted = {metric: 1 for metric in work.ATTACH_MUST_COUNT}
    work.check_counted(counted)
    # An attach that no longer writes or syncs is the goal of the memory PRs, not a blind probe.
    work.check_counted({**counted, "store_written_mib": 0, "fsyncs": 0})

    with pytest.raises(work.WorkProbeMissing, match="core_restores, worker_restores"):
        work.check_counted({**counted, "core_restores": 0, "worker_restores": 0})


class _FakeApp:
    def __init__(self, alive: bool = True) -> None:
        self.alive = alive


def _answer(control: Path, n: int, counts: dict[str, int]) -> None:
    (control / f"snapshot-{n:04d}.json").write_text(json.dumps({"counts": counts}))


def test_a_snapshot_of_a_dead_server_or_with_an_error_fails_instead_of_counting_zero(
    tmp_path: Path,
) -> None:
    dead = work._Snapshots(tmp_path, _FakeApp(alive=False))  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="exited"):
        asyncio.run(dead.counts())

    (tmp_path / "snapshot-0001.json").write_text(json.dumps({"error": "boom"}))
    broken = work._Snapshots(tmp_path, _FakeApp())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="boom"):
        asyncio.run(broken.counts())


def test_quiet_counts_wait_until_two_snapshots_in_a_row_agree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(work, "QUIET_GAP_S", 0.0)
    _answer(tmp_path, 1, {"fsync:a": 1})
    _answer(tmp_path, 2, {"fsync:a": 2})
    _answer(tmp_path, 3, {"fsync:a": 2})
    snapshots = work._Snapshots(tmp_path, _FakeApp())  # type: ignore[arg-type]

    assert asyncio.run(snapshots.quiet_counts()) == {"fsync:a": 2}


def test_the_json_probe_keeps_keyword_calls_working() -> None:
    code = textwrap.dedent(
        """
        import json
        from scripts.perf import work_probe
        work_probe._count_json()
        assert json.loads(s='{"a": 1}') == {"a": 1}
        assert json.dumps(obj={"a": 1}) == '{"a": 1}'
        print("ok")
        """
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    ).stdout

    assert out.strip() == "ok"


def test_a_server_that_never_settles_fails_the_phase_instead_of_cutting_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(work, "QUIET_GAP_S", 0.0)
    monkeypatch.setattr(work, "QUIET_TRIES", 2)
    for n in range(1, 5):
        _answer(tmp_path, n, {"fsync:a": n})
    snapshots = work._Snapshots(tmp_path, _FakeApp())  # type: ignore[arg-type]

    with pytest.raises(work.WorkNotQuiet, match="kept changing"):
        asyncio.run(snapshots.quiet_counts())


def test_the_work_pass_listens_where_the_generated_session_saved_its_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = tmp_path / "store"
    (store / "home").mkdir(parents=True)
    (store / "home" / "manifest.json").write_text(
        json.dumps({"big": "sid", "project": str(tmp_path)})
    )
    monkeypatch.setattr(work.store_gen, "MANIFEST", "manifest.json")
    ports: list[int] = []

    async def serve(_host: str, port: int, *_: object, **__: object) -> object:
        ports.append(port)
        raise RuntimeError("stop here")

    monkeypatch.setattr(work.fake_model, "serve", serve)

    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(
            work.measure(
                None,  # type: ignore[arg-type]
                work.shared.TargetMemorySpec(),
                store,
                tmp_path / "run",
                drive=None,  # type: ignore[arg-type]
                warm_up=None,  # type: ignore[arg-type]
                seed=7,
                settle_s=0.0,
                port=41873,
            )
        )

    assert ports == [41873]


def test_json_is_counted_in_kib_so_a_few_kib_in_a_close_show() -> None:
    figures = work.work_of({"probe:json_dump_chars": 3_000})

    assert figures["json_dump_kib"] == 3


def test_only_the_counts_a_row_is_made_of_decide_when_a_phase_is_quiet() -> None:
    noisy = {"listdir:home:x": 1, "open_read:home:config.toml": 2, "spawn:{shell}": 1}
    row = {
        f"bytes_replaced:{SESSION}": 10,
        "fsync:home:a": 1,
        "probe:core_restores": 2,
        "probe:json_dumps": 5,
    }

    assert work.tracked({**row, **noisy}) == work.tracked({**row, "listdir:home:x": 9})
    assert work.tracked(row) != work.tracked({**row, "fsync:home:a": 2})
    assert "probe:json_dumps" not in work.tracked(row)
