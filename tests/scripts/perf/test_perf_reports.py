from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import tomllib

import pytest

from scripts.perf import (
    __main__ as perf_main,
    client,
    home,
    launch,
    machine,
    progress,
    report,
    store_gen,
)
from scripts.perf.launch import RUNTIMES, Launcher, Variant


def test_variant_parses_a_ref_and_a_runtime() -> None:
    assert Variant.parse("origin/main") == Variant("origin/main", "local")
    assert Variant.parse("HEAD@target") == Variant("HEAD", "target")
    assert Variant.parse("HEAD@local-direct").label == "HEAD@local-direct"
    assert set(RUNTIMES) == {"local", "local-direct", "target"}
    with pytest.raises(ValueError, match="unknown runtime"):
        Variant.parse("HEAD@elsewhere")


def test_compare_table_calls_a_change_only_beyond_the_noise() -> None:
    before = [
        {"send_model_p95_ms": 200, "lag_p95_ms": 100},
        {"send_model_p95_ms": 220, "lag_p95_ms": 104},
    ]
    after = [
        {"send_model_p95_ms": 80, "lag_p95_ms": 98},
        {"send_model_p95_ms": 90, "lag_p95_ms": 103},
    ]

    table = report.compare_table("main", before, "branch", after)

    rows = {line.split(" | ")[0].strip("| "): line for line in table.splitlines()}
    assert "✅" in rows["send → model p95"]
    assert "-60%" in rows["send → model p95"]
    assert "≈" in rows["loop lag p95"]
    assert "210 ms [200–220]" in rows["send → model p95"]


def test_a_regression_beyond_a_wide_spread_is_flagged() -> None:
    before = [{"disk_mb_min": 100}]
    after = [{"disk_mb_min": 150}]

    table = report.compare_table("a", before, "b", after)

    assert "🔺" in next(line for line in table.splitlines() if "disk written" in line)


def test_progress_rows_compare_with_the_baseline(tmp_path: Path) -> None:
    progress.add_row(
        tmp_path, "main", "a" * 40, [{"send_model_p95_ms": 200, "load": 5}]
    )
    progress.add_row(
        tmp_path, "#123", "b" * 40, [{"send_model_p95_ms": 100, "load": 20}]
    )

    text = progress.render(tmp_path)

    rows = [line for line in text.splitlines() if line.startswith("| ")][1:]
    assert rows[0].startswith("| **main** `aaaaaaaaaaaa`")
    assert "100 ms (-50% ✅)" in rows[1]
    assert "20 ⚠" in rows[1]
    assert (
        json.loads((tmp_path / "results.jsonl").read_text().splitlines()[1])["name"]
        == "#123"
    )


def test_progress_renders_into_a_directory_that_does_not_exist_yet(
    tmp_path: Path,
) -> None:
    text = progress.render(tmp_path / "fresh")

    assert text.startswith("# Progress")
    assert (tmp_path / "fresh" / "PROGRESS.md").exists()


def test_a_store_without_a_manifest_has_no_loops_to_make_due(tmp_path: Path) -> None:
    assert store_gen.make_loops_due(tmp_path, seed=1) == {}


def test_smoke_flags_override_the_smoke_defaults() -> None:
    parser = perf_main.build_parser()

    defaults = parser.parse_args(["smoke"])
    tuned = parser.parse_args(["smoke", "--busy", "120", "--max-load", "8"])

    assert (defaults.busy, defaults.idle) == (80.0, 2)
    assert (tuned.busy, tuned.max_load, tuned.idle) == (120.0, 8.0, 2)


class FakeBench:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def run_one(
        self, variant: Variant, placement: str, label: str
    ) -> dict[str, object]:
        self.calls.append(label)
        side_b = label.startswith("cmp-b-")
        return {
            "sha": "b" * 12 if side_b else "a" * 12,
            "send_model_p95_ms": 100 if side_b else 200,
        }


def test_compare_of_a_build_with_itself_keeps_the_two_sides_apart(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bench = FakeBench()
    args = perf_main.build_parser().parse_args([
        "compare",
        "HEAD",
        "HEAD",
        "--runs",
        "2",
        "--root",
        str(tmp_path),
        "--lock",
        str(tmp_path / "lock"),
    ])
    (tmp_path / "runs").mkdir()

    asyncio.run(perf_main.cmd_compare(bench, args))  # pyright: ignore[reportArgumentType]

    header = next(
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("| metric")
    )
    assert "HEAD aaaaaaaa (A) (n=2)" in header
    assert "HEAD bbbbbbbb (B) (n=2)" in header
    assert [c.split("-")[1] for c in bench.calls] == ["a", "b", "b", "a"]


def test_a_working_tree_is_labelled_by_its_directory(tmp_path: Path) -> None:
    tree = tmp_path / "my-branch"
    tree.mkdir()

    assert Variant.parse(str(tree)).label == "my-branch"
    assert Variant.parse(f"{tree}@target").label == "my-branch@target"


def test_a_copied_real_store_is_pointed_at_the_fake_model(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text(
        'active_model = "real-model"\n[[providers]]\nname = "real"\napi_base = "http://127.0.0.1:9/v1"\n'
    )

    home.set_port(tmp_path, 4242)
    home.set_port(tmp_path, 4343)

    config = tomllib.loads((tmp_path / "config.toml").read_text())
    assert config["active_model"] == "perf-model"
    assert [(p["name"], p["api_base"]) for p in config["providers"]] == [
        ("real", "http://127.0.0.1:9/v1"),
        ("perf-fake", "http://127.0.0.1:4343/v1"),
    ]


def test_a_checkout_path_with_spaces_stays_one_argument(tmp_path: Path) -> None:
    tree = tmp_path / "my checkout"
    launcher = Launcher(
        Variant(str(tree)), tree, "a" * 40, python="{tree}/bin/python -X utf8"
    )

    command = launcher.command()

    assert command[:3] == [f"{tree}/bin/python", "-X", "utf8"]


def test_a_lock_held_by_a_dead_or_reused_pid_is_taken_over(tmp_path: Path) -> None:
    lock = tmp_path / "lock"
    lock.mkdir()
    (lock / "pid").write_text(f"{os.getpid()} Thu Jan  1 00:00:00 1970")

    with machine.bench_lock("test", lock, poll=0.01):
        assert (lock / "label").read_text() == "test"
    assert not lock.exists()


def test_a_uv_run_interpreter_is_resolved_to_the_python_it_runs(tmp_path: Path) -> None:
    fake_uv = tmp_path / "uv"
    fake_uv.write_text(f'#!/bin/sh\nexec {sys.executable} "$@"\n')
    fake_uv.chmod(0o755)

    assert launch.interpreter((str(fake_uv),)) == (sys.executable,)
    assert launch.interpreter(("/usr/bin/python3",)) == ("/usr/bin/python3",)


def test_the_server_gets_no_secret_from_the_bench_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("LC_ALL", "C")
    launcher = Launcher(Variant("HEAD"), tmp_path, "a" * 40)

    env = launcher.env(tmp_path / "home")

    assert "GH_TOKEN" not in env
    assert "AWS_SECRET_ACCESS_KEY" not in env
    assert env["LC_ALL"] == "C"
    assert env["VIBE_HOME"] == str(tmp_path / "home")


def test_a_copied_real_store_loses_its_secrets(tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("MISTRAL_API_KEY=secret\n")
    (tmp_path / "auth_mechanism.json").write_text("{}")
    (tmp_path / "config.toml").write_text(
        'active_model = "m"\n[[mcp_servers]]\nname = "x"\n[mcp_servers.headers]\n'
        'Authorization = "Bearer secret"\n[tools.bash]\npermission = "always"\n'
    )

    removed = home.scrub(tmp_path)

    assert not (tmp_path / ".env").exists()
    assert not (tmp_path / "auth_mechanism.json").exists()
    config = tomllib.loads((tmp_path / "config.toml").read_text())
    assert "mcp_servers" not in config
    assert config["tools"]["bash"]["permission"] == "always"
    assert config["active_model"] == "perf-model"
    assert "config.toml" in removed


def test_a_busy_phase_too_short_to_measure_is_refused_before_running() -> None:
    with pytest.raises(SystemExit):
        perf_main.main(["run", "HEAD", "--busy", "80"])


def test_the_short_profile_is_the_default_and_flags_override_it() -> None:
    parser = perf_main.build_parser()

    short = parser.parse_args(["run", "HEAD"])
    perf_main.apply_profile(short)
    long = parser.parse_args(["run", "HEAD", "--profile", "long", "--quiet", "60"])
    perf_main.apply_profile(long)

    assert (short.busy, short.busy_skip, short.after, short.quiet) == (
        185.0,
        60.0,
        0.0,
        0.0,
    )
    assert (long.busy, long.after, long.quiet) == (420.0, 150.0, 60.0)


def test_a_latency_change_under_30_percent_is_noise_but_cpu_is_not() -> None:
    before = [
        {"send_model_p95_ms": 100, "cpu_per_active_min": 2.0},
        {"send_model_p95_ms": 102, "cpu_per_active_min": 2.0},
    ]
    after = [
        {"send_model_p95_ms": 80, "cpu_per_active_min": 1.7},
        {"send_model_p95_ms": 82, "cpu_per_active_min": 1.7},
    ]

    table = report.compare_table("a", before, "b", after)

    rows = {line.split(" | ")[0].strip("| "): line for line in table.splitlines()}
    assert rows["send → model p95"].endswith("≈ |")
    assert rows["CPU s / active session·min"].endswith("✅ |")


def test_a_quiet_phase_without_a_restart_is_refused() -> None:
    with pytest.raises(SystemExit):
        perf_main.main(["run", "HEAD", "--quiet", "300"])


def test_runs_of_another_profile_than_the_baseline_make_no_row(tmp_path: Path) -> None:
    progress.add_row(tmp_path, "main", "a" * 40, [{"profile": "short", "load": 5}])

    with pytest.raises(
        ValueError, match="baseline was measured with the short profile"
    ):
        progress.add_row(tmp_path, "#1", "b" * 40, [{"profile": "long", "load": 5}])


def test_a_store_is_copied_when_an_apfs_clone_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "store"
    (source / "sessions").mkdir(parents=True)
    (source / "sessions" / "a.json").write_text("{}")
    monkeypatch.setattr(sys, "platform", "darwin")

    def refuse(argv: list[str], **_kwargs: object) -> None:
        raise home.subprocess.CalledProcessError(1, argv)

    monkeypatch.setattr(home.subprocess, "run", refuse)
    home.clone_tree(source, tmp_path / "copy")
    assert (tmp_path / "copy" / "sessions" / "a.json").read_text() == "{}"


def test_answers_to_server_calls_are_held_until_they_finish(tmp_path: Path) -> None:
    async def scenario() -> None:
        server = client.AppServer(
            tag="t", command=[], env={}, cwd=tmp_path, stderr_path=tmp_path / "err"
        )
        release = asyncio.Event()

        async def answer(_channel: str, _message: object) -> None:
            await release.wait()

        server._answer = answer  # type: ignore[method-assign]
        stdout = asyncio.StreamReader()
        frame = {"channelId": "2", "message": {"id": 1, "method": "callback/call"}}
        stdout.feed_data((json.dumps(frame) + "\n").encode())
        stdout.feed_eof()
        server.process = type("Process", (), {"stdout": stdout})()  # type: ignore[assignment]
        await server._read()
        assert len(server._answers) == 1
        release.set()
        await asyncio.gather(*server._answers)
        await asyncio.sleep(0)
        assert not server._answers

    asyncio.run(scenario())


def test_metrics_compute_exposes_kids_n_peak_and_report_renders_it(
    tmp_path: Path,
) -> None:
    from scripts.perf import metrics

    (tmp_path / "meta.jsonl").write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {"event": "catalogue_ready", "tag": "A", "t": 0.0},
                {"event": "quit", "t": 150.0},
            ]
        )
        + "\n"
    )
    (tmp_path / "actors.jsonl").write_text("")
    (tmp_path / "model.jsonl").write_text("")
    (tmp_path / "user.jsonl").write_text("")
    (tmp_path / "ps.jsonl").write_text(
        "\n".join(
            json.dumps(r)
            for r in [
                {
                    "phase": "A",
                    "t": 100.0,
                    "pid": 1,
                    "cputime": "0:01.00",
                    "load": 2.0,
                    "kids_n": 2,
                },
                {
                    "phase": "A",
                    "t": 110.0,
                    "pid": 1,
                    "cputime": "0:02.00",
                    "load": 2.0,
                    "kids_n": 7,
                },
                {
                    "phase": "A",
                    "t": 120.0,
                    "pid": 1,
                    "cputime": "0:03.00",
                    "load": 2.0,
                    "kids_n": 3,
                },
            ]
        )
        + "\n"
    )

    computed = metrics.compute(tmp_path)

    assert computed["kids_n_peak"] == 7
    table = report.compare_table("a", [{"kids_n_peak": 30}], "b", [{"kids_n_peak": 3}])
    assert "peak child processes" in table
    assert "-90%" in table


def _jsonl(path: Path, records: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records))


def _two_process_run(tmp_path: Path) -> float:
    """A run of the catalogue process A and the pool process A1, spawned 40 s after A was ready:
    ``ps`` every 2 s and the probe every second on each. Returns the time A was ready.
    """
    t0 = 1_765_380_000.0
    _jsonl(
        tmp_path / "meta.jsonl",
        [
            {
                "event": "server_spawned",
                "tag": "A",
                "pid": 101,
                "t": t0 - 3,
                "phase": "A",
            },
            {"event": "catalogue_ready", "tag": "A", "ms": 2900, "t": t0, "phase": "A"},
            {
                "event": "server_spawned",
                "tag": "A1",
                "pid": 202,
                "t": t0 + 40,
                "phase": "A",
            },
            {"event": "quit", "t": t0 + 150, "phase": "quit"},
        ],
    )
    for stream in ("actors", "model", "user"):
        (tmp_path / f"{stream}.jsonl").write_text("")

    def rss_a(dt: int) -> int:
        return 60 if dt < 0 else 300 if dt == 20 else 100 if dt < 100 else 140

    def rss_a1(dt: int) -> int:
        return 50 if dt < 60 else 200 if dt == 120 else 80

    def ps(dt: int, tag: str, pid: int, rss: int, skew: float) -> dict[str, object]:
        return {
            "server": tag,
            "pid": pid,
            "cpu": 12.0,
            "rss_mb": rss,
            "cputime": f"0:{dt // 4 + 10:02d}.00",
            "kids_cpu": 0.0,
            "kids_n": 1,
            "sessions": 1,
            "load": 3.1,
            "t": round(t0 + dt + skew, 4),
            "phase": "A",
        }

    # One ps tick logs the processes one after the other, a few ms apart.
    ticks = range(-2, 150, 2)
    _jsonl(
        tmp_path / "ps.jsonl",
        [ps(dt, "A", 101, rss_a(dt), 0.0) for dt in ticks]
        + [ps(dt, "A1", 202, rss_a1(dt), 0.003) for dt in ticks if dt >= 40],
    )

    def probe(dt: int, pid: int, footprint: float) -> dict[str, object]:
        return {
            "t": round(t0 + dt + 0.4 * (pid == 202), 3),
            "dt": 1.0,
            "pid": pid,
            "process": {
                "cpu_s": 1.5,
                "cpu_interval_s": 0.1,
                "rss_mb": footprint + 20,
                "footprint_mb": footprint,
                "footprint_peak_mb": footprint,
                "disk_read_bytes": 0,
                "disk_write_bytes": 1000,
                "py_threads": 9,
            },
        }

    _jsonl(
        tmp_path / "probe-A" / "metrics-101.jsonl",
        [probe(dt, 101, 70.0 if dt < 0 else 90.0) for dt in range(-2, 150)]
        + [{"t": t0 + 30.5, "pid": 101, "error": "RuntimeError()"}],
    )
    _jsonl(
        tmp_path / "probe-A1" / "metrics-202.jsonl",
        [probe(dt, 202, 40.0 if dt < 60 else 60.0) for dt in range(41, 150)],
    )
    return t0


def test_memory_is_summed_over_the_placements_processes_at_each_time(
    tmp_path: Path,
) -> None:
    from scripts.perf import metrics

    _two_process_run(tmp_path)

    computed = metrics.compute(tmp_path)

    # A peaks (300) before A1 starts, and A1 (200) when A is at 140.
    assert {k: v for k, v in computed.items() if "_sum_" in k} == {
        "rss_sum_startup_mb": 150,
        "rss_sum_busy_p50_mb": 220,
        "rss_sum_peak_mb": 340,
        "footprint_sum_startup_mb": 130,
        "footprint_sum_busy_p50_mb": 150,
        "footprint_sum_peak_mb": 150,
    }
    table = report.compare_table(
        "local", [computed], "target", [{**computed, "rss_sum_busy_p50_mb": 330}]
    )
    row = next(
        line for line in table.splitlines() if "RSS, all processes, busy p50" in line
    )
    assert row == "| RSS, all processes, busy p50 | 220 MB | 330 MB | +50% | 🔺 |"


@pytest.mark.parametrize("probe_a1", ["missing", "failing"])
def test_footprint_sums_are_none_when_a_process_has_no_footprint(
    tmp_path: Path, probe_a1: str
) -> None:
    from scripts.perf import metrics

    t0 = _two_process_run(tmp_path)
    metrics_a1 = tmp_path / "probe-A1" / "metrics-202.jsonl"
    if probe_a1 == "missing":
        shutil.rmtree(metrics_a1.parent)
    else:
        _jsonl(
            metrics_a1,
            [
                {
                    "t": round(t0 + dt + 0.4, 3),
                    "dt": 1.0,
                    "pid": 202,
                    "process": {
                        "error": "PermissionError(1, 'Operation not permitted')"
                    },
                }
                for dt in range(41, 150)
            ],
        )

    computed = metrics.compute(tmp_path)

    assert {k: v for k, v in computed.items() if "_sum_" in k} == {
        "rss_sum_startup_mb": 150,
        "rss_sum_busy_p50_mb": 220,
        "rss_sum_peak_mb": 340,
        "footprint_sum_startup_mb": None,
        "footprint_sum_busy_p50_mb": None,
        "footprint_sum_peak_mb": None,
    }
