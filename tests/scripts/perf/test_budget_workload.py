from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from typing import Any

import pytest

from scripts.perf.budget import __main__ as cli, check, workload
from scripts.perf.budget.fake_model import FakeModel
from scripts.perf.budget.workload import (
    VIBE_ROOT,
    ProbedServer,
    Workload,
    WorkloadStopped,
    check_vibe_source,
    driver_counts,
    fresh_folder,
    outside_file_counts,
    parse_proc_io,
    session_id_of,
    wait_until,
)
from scripts.perf.client import CATALOGUE_CHANNEL, AppServer, NoAnswer, RpcError


def test_the_app_server_must_import_vibe_from_the_measured_tree() -> None:
    check_vibe_source({"vibe": str(VIBE_ROOT / "vibe" / "__init__.py")})

    sibling = VIBE_ROOT.parent / f"{VIBE_ROOT.name}-old" / "vibe" / "__init__.py"
    for sources in ({"vibe": str(sibling)}, {}):
        with pytest.raises(RuntimeError, match="imported vibe from"):
            check_vibe_source(sources)


def test_keep_gives_each_run_its_own_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept: list[Path | None] = []

    def fake_run(**kwargs: object) -> dict[str, object]:
        kept.append(kwargs["keep"])  # type: ignore[arg-type]
        return {"runtime": kwargs["runtime"], "phases": {}}

    monkeypatch.setattr(cli, "run_workload", fake_run)

    cli.main([
        "run",
        "--runs",
        "2",
        "--keep",
        str(tmp_path),
        "--budgets",
        str(tmp_path / "none.toml"),
    ])

    assert kept == [tmp_path / "local-0", tmp_path / "local-1"]


def test_the_app_server_writes_no_bytecode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PYTHONDONTWRITEBYTECODE", raising=False)
    workload = Workload(root=tmp_path, python="python", pythonpath=None)

    env = workload.server_env(tmp_path / "control")

    assert env["PYTHONDONTWRITEBYTECODE"] == "1"


def test_a_refused_session_start_stops_the_workload_with_its_own_reason() -> None:
    assert session_id_of({"state": {"session": {"id": "s1"}}}, None) == "s1"
    with pytest.raises(
        WorkloadStopped, match="session/start failed with internal_error: boom"
    ):
        session_id_of({}, "failed with internal_error: boom")


def test_update_fails_when_a_phase_could_not_be_recalibrated(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({
            "runtime": "local",
            "phases": {
                "start": {
                    "before": None,
                    "after": {"counts": {"fsync:a": 1}, "callers": {}, "stalls": []},
                }
            },
        })
    )

    code = cli.main([
        "check",
        str(report),
        str(report),
        "--update",
        "--budgets",
        str(tmp_path / "b.toml"),
    ])

    assert code == 1
    assert "Not updated: local/start (2 comparable runs)" in capsys.readouterr().err


def test_update_refuses_to_drop_the_written_bytes_limits_a_run_could_not_measure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    snapshot = {"counts": {"fsync:a": 1}, "callers": {}, "stalls": []}
    report.write_text(
        json.dumps({
            "runtime": "local",
            "phases": {"start": {"before": None, "after": snapshot}},
        })
    )
    budgets = tmp_path / "b.toml"
    budgets.write_text(
        '[runtimes.local.phases.start.limits]\n"outside:bytes_written" = 1000\n'
    )
    before = budgets.read_text()

    code = cli.main([
        "check",
        str(report),
        str(report),
        str(report),
        "--update",
        "--budgets",
        str(budgets),
    ])

    assert code == 2
    assert budgets.read_text() == before
    assert (
        "Not updated: local/start has an outside:bytes_written limit"
        in capsys.readouterr().err
    )


def test_update_refuses_to_drop_a_run_written_bytes_limit_a_run_could_not_measure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    snapshot = {"counts": {"fsync:a": 1}, "callers": {}, "stalls": []}
    report.write_text(
        json.dumps({
            "runtime": "local",
            "phases": {"start": {"before": None, "after": snapshot}},
        })
    )
    budgets = tmp_path / "b.toml"
    budgets.write_text(
        '[[run.counters]]\nreason = "whole process"\nglobs = ["outside:bytes_written"]\n'
        '[runtimes.local.run.limits]\n"outside:bytes_written" = 5000\n'
        '[runtimes.local.phases.start.limits]\n"outside:bytes_written" = 1000\n'
    )
    before = budgets.read_text()

    code = cli.main([
        "check",
        str(report),
        str(report),
        str(report),
        "--update",
        "--budgets",
        str(budgets),
    ])

    err = capsys.readouterr().err
    assert code == 2
    assert budgets.read_text() == before
    assert "Not updated: local/run has an outside:bytes_written limit" in err
    assert "local/start" not in err


def test_a_kept_folder_from_an_earlier_run_is_not_reused(tmp_path: Path) -> None:
    assert fresh_folder(tmp_path / "local-0") == tmp_path / "local-0"
    (tmp_path / "local-0").mkdir()
    (tmp_path / "local-0" / "home").mkdir()
    (tmp_path / "local-0-2").mkdir()

    assert fresh_folder(tmp_path / "local-0") == tmp_path / "local-0-3"


def test_a_wait_that_never_ends_stops_the_workload_with_its_reason() -> None:
    async def wait() -> None:
        await wait_until(
            asyncio.Event(),
            "turn on s1 to complete",
            timeout=0.01,
            why=lambda: "callback/result failed: boom",
        )

    with pytest.raises(
        WorkloadStopped,
        match=r"turn on s1 to complete: nothing after 0.01 s \(callback/result failed: boom\)",
    ):
        asyncio.run(wait())


def test_the_os_counts_of_written_and_read_bytes_come_from_proc_io() -> None:
    text = "rchar: 120\nwchar: 4096\nsyscr: 7\nsyscw: 3\nread_bytes: 0\nwrite_bytes: 8192\nbad\nsyscw: x\n"

    assert parse_proc_io(text) == {
        "rchar": 120,
        "bytes_written": 4096,
        "syscr": 7,
        "syscw": 3,
    }


def test_written_bytes_leave_out_what_the_driver_and_the_model_received() -> None:
    outside = {"bytes_written": 10_000, "syscw": 40, "rss_kib": 5}

    assert outside_file_counts(outside, sent_to_driver=6_000, probe_writes=3) == {
        "bytes_written": 4_000,
        "syscw": 37,
        "rss_kib": 5,
    }
    assert outside_file_counts(
        {"rss_kib": 5}, sent_to_driver=6_000, probe_writes=3
    ) == {"rss_kib": 5}
    assert outside_file_counts(
        {"bytes_written": 100}, sent_to_driver=250, probe_writes=0
    ) == {"bytes_written": 0, "unaccounted_bytes": 150}


def test_the_fake_model_counts_the_request_bytes_it_received() -> None:
    async def send() -> int:
        model = FakeModel()
        await model.start()
        request = b"POST /v1/models HTTP/1.1\r\nHost: x\r\nContent-Length: 2\r\n\r\n{}"
        reader, writer = await asyncio.open_connection("127.0.0.1", model.port)
        writer.write(request)
        await writer.drain()
        await reader.readuntil(b"\r\n\r\n")
        writer.close()
        await model.stop()
        return model.received_bytes - len(request)

    assert asyncio.run(send()) == 0


def _probed(tmp_path: Path, model: FakeModel) -> ProbedServer:
    app = AppServer(
        tag="t", command=[], env={}, cwd=tmp_path, stderr_path=tmp_path / "err"
    )
    return ProbedServer(app, tmp_path, model, 0)


def test_a_server_error_is_recorded_and_no_answer_stops_the_workload(
    tmp_path: Path,
) -> None:
    workload = Workload(tmp_path, "python", None)
    server = _probed(tmp_path, workload.model)
    raised: list[RpcError] = [
        RpcError("session/list", {"code": "client_gone", "message": "boom"}),
        NoAnswer("session/list", {"code": "client_TimeoutError", "message": ""}),
    ]

    async def request(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise raised.pop(0)

    server.app.request = request  # type: ignore[method-assign]

    async def scenario() -> dict[str, Any]:
        answer = await workload.rpc(server, CATALOGUE_CHANNEL, "session/list", {})
        with pytest.raises(NoAnswer):
            await workload.rpc(server, CATALOGUE_CHANNEL, "session/list", {})
        return answer

    assert asyncio.run(scenario()) == {}
    assert workload.errors == {"session/list:client_gone": 1}
    assert workload.last_failure == {"session/list": "failed with client_gone: boom"}


def test_a_snapshot_of_a_server_that_exited_is_no_answer(tmp_path: Path) -> None:
    server = _probed(tmp_path, FakeModel())
    server.app.pid = 1
    server.app.process = type("Process", (), {"returncode": 1})()  # type: ignore[assignment]

    with pytest.raises(NoAnswer, match="counters snapshot") as raised:
        asyncio.run(server.snapshot())
    assert raised.value.code == "client_ConnectionError"


def test_the_driver_counts_the_notifications_it_received_and_their_bytes(
    tmp_path: Path,
) -> None:
    def frame(channel: str, message: dict[str, Any]) -> bytes:
        return (json.dumps({"channelId": channel, "message": message}) + "\n").encode()

    completed = frame("2", {"jsonrpc": "2.0", "method": "turn/completed"})
    updated = frame("1", {"jsonrpc": "2.0", "method": "session/updated"})
    lines = [
        completed,
        updated,
        frame("1", {"jsonrpc": "2.0", "id": 4, "result": {}}),
        completed,
        b"not json\n",
    ]
    app = AppServer(
        tag="t", command=[], env={}, cwd=tmp_path, stderr_path=tmp_path / "err"
    )
    assert driver_counts(app) == {}

    async def read() -> None:
        stdout = asyncio.StreamReader()
        stdout.feed_data(b"".join(lines))
        stdout.feed_eof()
        app.process = type("Process", (), {"stdout": stdout})()  # type: ignore[assignment]
        await app._read()

    asyncio.run(read())

    assert driver_counts(app) == {
        "client:notifications:turn/completed": 2,
        "client:notifications:session/updated": 1,
        "client:notification_bytes": 2 * len(completed) + len(updated),
    }


CLAIM = "replace:home:logs/session/active/left-turns/{id}.lock.json"


def _scripted(
    server: ProbedServer, claim_at: float | None
) -> list[tuple[float, dict[str, int]]]:
    """Snapshots that stay still, and show the claim from ``claim_at`` on."""
    taken: list[tuple[float, dict[str, int]]] = []

    async def snapshot(**_kwargs: Any) -> dict[str, Any]:
        now = time.monotonic()
        counts = {"open_read:home:config.toml": 3}
        if claim_at is not None and now >= claim_at:
            counts[CLAIM] = 2
        taken.append((now, counts))
        return {"counts": dict(counts)}

    server.snapshot = snapshot  # type: ignore[method-assign]
    return taken


def test_a_settle_waits_for_the_work_it_expects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workload, "SETTLE_QUIET_SECONDS", 0.01)
    server = _probed(tmp_path, FakeModel())
    _scripted(server, claim_at=time.monotonic() + 0.15)

    settled = asyncio.run(server.settled(expect=workload.LEFT_TURNS_CLAIM))

    assert settled["counts"][CLAIM] == 2
    assert "unsettled" not in settled
    assert "expected_missing" not in settled


def test_a_settle_gives_up_on_work_a_runtime_never_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workload, "SETTLE_QUIET_SECONDS", 0.01)
    monkeypatch.setattr(workload, "EXPECTED_WORK_SECONDS", 0.1)
    server = _probed(tmp_path, FakeModel())
    taken = _scripted(server, claim_at=None)
    started = time.monotonic()

    settled = asyncio.run(server.settled(expect=workload.LEFT_TURNS_CLAIM))

    assert settled["counts"] == {"open_read:home:config.toml": 3}
    assert "unsettled" not in settled
    assert settled["expected_missing"] == ["left-turns-claim"]
    assert taken[-1][0] - started >= 0.1
    assert time.monotonic() - started < workload.SETTLE_LIMIT_SECONDS


@pytest.mark.parametrize(
    ("counts", "claimed"),
    [
        ({CLAIM: 1}, True),
        ({"open_write:home:logs/session/active/left-turns/{id}.lock": 1}, True),
        ({"open_read:home:logs/session/active/left-turns/{id}.lock.json": 1}, False),
        ({"replace:home:logs/session/unified/.session-index.json": 1}, False),
    ],
)
def test_the_left_turns_claim_shows_as_a_write_under_left_turns(
    counts: dict[str, int], claimed: bool
) -> None:
    assert workload.left_turns_claimed(counts) is claimed


def test_update_keeps_a_written_bytes_limit_for_a_phase_that_wrote_nothing(
    tmp_path: Path,
) -> None:
    report = tmp_path / "report.json"
    before = {
        "counts": {},
        "callers": {},
        "stalls": [],
        "outside": {"bytes_written": 7},
    }
    after = {
        "counts": {"fsync:a": 1},
        "callers": {},
        "stalls": [],
        "outside": {"bytes_written": 7},
    }
    report.write_text(
        json.dumps({
            "runtime": "local",
            "phases": {"start": {"before": before, "after": after}},
        })
    )
    budgets = tmp_path / "b.toml"
    budgets.write_text(
        '[runtimes.local.phases.start.limits]\n"outside:bytes_written" = 1000\n'
    )

    code = cli.main([
        "check",
        str(report),
        str(report),
        str(report),
        "--update",
        "--budgets",
        str(budgets),
    ])

    assert code == 0
    assert '"outside:bytes_written" = 16384' in budgets.read_text()


def test_a_report_that_does_not_load_exits_2_not_like_a_violation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    report.write_text('{"runtime": "local", "phases": {')

    code = cli.main(["check", str(report), "--budgets", str(tmp_path / "none.toml")])

    assert code == 2
    assert f"cannot read {report}" in capsys.readouterr().err


def test_a_report_with_the_wrong_shape_exits_2_not_like_a_violation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.json"
    report.write_text('{"runtime": "local", "phases": {"start": {"before": null}}}')

    code = cli.main(["check", str(report), "--budgets", str(tmp_path / "none.toml")])

    assert code == 2
    assert f"cannot read {report}" in capsys.readouterr().err


_GROUP = '[[run.counters]]\nreason = "timers"\nglobs = ["replace:*"]\n'


@pytest.mark.parametrize(
    ("budgets", "problem"),
    [
        ('[[run.counters]]\nreason = "timers"\n', "run.counters[0]: globs must be"),
        (
            '[[run.counters]]\nglobs = ["replace:*"]\n',
            "run.counters[0]: reason must be",
        ),
        (
            _GROUP + '[[run.counters]]\nreason = "x"\nglobs = []\n',
            "run.counters[1]: globs must be a non-empty list of strings",
        ),
        (
            '[[run.counters]]\nreason = "x"\nglobs = ["a", 1]\n',
            "run.counters[0]: globs must be a non-empty list of strings",
        ),
        ('[run]\ncounters = "replace:*"\n', "run.counters must be a list of tables"),
        (_GROUP + '[run.rules]\n"replace:*" = { why = "x" }\n', "run.rules.replace:*"),
        (_GROUP + '[run.rules]\n"replace:*" = 3\n', "run.rules.replace:*"),
        ('[rules]\n"replace:*" = { max = "3" }\n', "rules.replace:*"),
        (
            '[runtimes.local]\nexpects = ["left-turns-claim"]\n',
            "runtimes.local.expects must be a table",
        ),
        (
            '[runtimes.local.gaps]\n"session/read" = 1\n',
            "runtimes.local.gaps must be a table",
        ),
        (
            '[runtimes.local.expects]\n"left-turn-claim" = "typo"\n',
            "runtimes.local.expects.left-turn-claim: unknown expected work",
        ),
        ("[run\n", "budgets.toml"),
    ],
)
def test_budgets_of_the_wrong_shape_exit_2_naming_the_problem(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], budgets: str, problem: str
) -> None:
    report = tmp_path / "report.json"
    snapshot = {"counts": {"fsync:a": 1}, "callers": {}, "stalls": []}
    report.write_text(
        json.dumps({
            "runtime": "local",
            "phases": {"start": {"before": None, "after": snapshot}},
        })
    )
    path = tmp_path / "budgets.toml"
    path.write_text(budgets)

    code = cli.main(["check", str(report), "--budgets", str(path)])

    err = capsys.readouterr().err
    assert code == 2
    assert f"cannot read {path}: " in err
    assert problem in err


def test_the_workload_expects_only_work_the_budgets_know_by_name() -> None:
    assert workload.LEFT_TURNS_CLAIM.name in check.EXPECTED_NAMES
    with pytest.raises(ValueError, match="left-turn-claim"):
        workload.Expected("left-turn-claim", workload.left_turns_claimed)


def test_update_says_a_phase_that_missed_what_its_runtime_expects_does_not_calibrate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    after = {
        "counts": {"fsync:a": 1},
        "callers": {},
        "stalls": [],
        "expected_missing": ["left-turns-claim"],
    }
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({
            "runtime": "local",
            "phases": {"start": {"before": None, "after": after}},
        })
    )
    budgets = tmp_path / "b.toml"
    budgets.write_text(
        '[runtimes.local.expects]\n"left-turns-claim" = "why"\n\n'
        '[runtimes.local.phases.start.limits]\n"fsync:a" = 1\n'
    )

    code = cli.main([
        "check",
        *[str(report)] * 3,
        "--update",
        "--budgets",
        str(budgets),
    ])

    assert code == 1
    assert (
        "Not updated: local/start (0 comparable runs); it needs 3 runs that settled,"
        " had no failed request and saw what their runtime expects"
    ) in " ".join(capsys.readouterr().err.split())


def test_an_initialize_with_no_answer_stops_the_workload_early_and_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stopped: list[str] = []

    async def start(self: AppServer) -> None:
        self.stderr_path.write_text("Traceback (most recent call last):\nboom\n")

    async def initialize(self: AppServer, *_args: Any, **_kwargs: Any) -> None:
        raise NoAnswer.of("initialize", TimeoutError("nothing in 30 s"))

    async def stop(self: AppServer, *_args: Any, **_kwargs: Any) -> None:
        stopped.append(self.tag)

    monkeypatch.setattr(AppServer, "start", start)
    monkeypatch.setattr(AppServer, "initialize", initialize)
    monkeypatch.setattr(AppServer, "stop", stop)

    report = workload.run_workload(python="python", keep=tmp_path / "run")

    assert report["stopped"] == (
        "first server: initialize: client_TimeoutError: nothing in 30 s"
    )
    assert report["phases"] == {}
    assert stopped == ["first"]
    assert "--- server-first.stderr ---\nTraceback (most recent call last):\nboom" in (
        capsys.readouterr().err
    )


def test_a_server_that_stops_answering_mid_run_stops_the_workload_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stopped: list[str] = []

    async def nothing(self: AppServer, *_args: Any, **_kwargs: Any) -> Any:
        return {}

    async def stop(self: AppServer, *_args: Any, **_kwargs: Any) -> None:
        stopped.append(self.tag)

    async def snapshot(self: ProbedServer, **_kwargs: Any) -> dict[str, Any]:
        raise NoAnswer.of("counters snapshot", ConnectionError("app server exited"))

    for name in ("start", "initialize", "request"):
        monkeypatch.setattr(AppServer, name, nothing)
    monkeypatch.setattr(AppServer, "stop", stop)
    monkeypatch.setattr(ProbedServer, "snapshot", snapshot)

    report = asyncio.run(Workload(tmp_path, "python", None).run())

    assert report["stopped"] == (
        "counters snapshot: client_ConnectionError: app server exited"
    )
    assert stopped == ["first"]


def test_check_of_a_run_that_stopped_early_says_so_instead_of_raise_the_budget(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    after = {"counts": {"fsync:a": 1}, "callers": {}, "stalls": []}
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({
            "runtime": "local",
            "stopped": "first server: initialize: client_TimeoutError: nothing",
            "phases": {"start": {"before": None, "after": after}},
        })
    )
    budgets = tmp_path / "b.toml"
    budgets.write_text(
        '[runtimes.local.phases.start.limits]\n"fsync:a" = 1\n\n'
        '[runtimes.local.phases.turns.limits]\n"fsync:a" = 1\n'
    )

    code = cli.main(["check", str(report), "--budgets", str(budgets)])

    err = capsys.readouterr().err
    assert code == 1
    assert (
        "The workload stopped early (first server: initialize: client_TimeoutError:"
        " nothing): no budget was compared for the phases after it."
    ) in err
    assert "raise the number" not in err


def test_check_points_a_violation_at_recalibrating_from_ci_not_a_local_update(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    after = {"counts": {"fsync:a": 2}, "callers": {}, "stalls": []}
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({
            "runtime": "local",
            "phases": {"start": {"before": None, "after": after}},
        })
    )
    budgets = tmp_path / "b.toml"
    budgets.write_text('[runtimes.local.phases.start.limits]\n"fsync:a" = 1\n')

    code = cli.main(["check", str(report), "--budgets", str(budgets)])

    err = " ".join(capsys.readouterr().err.split())
    assert code == 1
    assert (
        f"1 budget(s) exceeded. If the extra work is intended, raise the number in"
        f" {budgets} (or recalibrate from the CI lanes' reports, see the README) so"
        " reviewers see it."
    ) in err
    assert "--update" not in err


def test_parse_ps_tree_extracts_root_rss_and_nested_descendants() -> None:
    ps_output = (
        "  100     1  12000\n"
        "  200   100   4096\n"
        "  201   100   2048\n"
        "  300   200   1024\n"
        "  400     1   8192\n"
    )

    assert workload.parse_ps_tree(ps_output, 100) == (12000, 3)
    assert workload.parse_ps_tree(ps_output, 400) == (8192, 0)
    assert workload.parse_ps_tree(ps_output, 999) == (None, None)
