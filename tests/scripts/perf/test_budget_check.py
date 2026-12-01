from __future__ import annotations

import tomllib
from typing import Any

from scripts.perf.budget.check import (
    check,
    render,
    summary,
    updated_limits as _updated_limits,
)


def _snapshot(
    counts: dict[str, int],
    callers: dict[str, dict[str, int]] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "counts": counts,
        "callers": callers or {},
        "stalls": [],
        "gc_objects": 0,
        "traced_bytes": None,
        **extra,
    }


def _report(
    runtime: str = "local", **phases: tuple[dict[str, Any] | None, dict[str, Any]]
) -> dict[str, Any]:
    return {
        "runtime": runtime,
        "phases": {
            name: {"before": before, "after": after}
            for name, (before, after) in phases.items()
        },
    }


def updated_limits(
    runs: list[dict[str, Any]], budgets: dict[str, Any]
) -> dict[str, dict[str, dict[str, int]]]:
    limits, _ = _updated_limits(runs, budgets)
    return limits


def _limits(runtime: str = "local", **phases: dict[str, int]) -> dict[str, Any]:
    return {
        "runtimes": {
            runtime: {
                "phases": {name: {"limits": limits} for name, limits in phases.items()}
            }
        }
    }


def test_a_counter_over_its_limit_names_the_budget_the_actual_value_and_the_top_callers() -> (
    None
):
    before = _snapshot(
        {"store_read:full:session/read": 1},
        {"store_read:full:session/read": {"a.py:1 old": 1}},
    )
    after = _snapshot(
        {"store_read:full:session/read": 5},
        {
            "store_read:full:session/read": {
                "a.py:1 old": 1,
                "server.py:9 read": 3,
                "view.py:2 show": 1,
            }
        },
    )
    budgets = {
        "why": {"store_read:full:*": "a full load reads the whole history"},
        **_limits(views={"store_read:full:session/read": 2}),
    }

    [violation] = check(_report(views=(before, after)), budgets)

    assert (violation.phase, violation.counter, violation.budget, violation.actual) == (
        "local/views",
        "store_read:full:session/read",
        2,
        4,
    )
    assert violation.callers == {"server.py:9 read": 3, "view.py:2 show": 1}
    assert violation.describe().splitlines() == [
        "[local/views] store_read:full:session/read: 4, budget 2",
        "    why: a full load reads the whole history",
        "         3  server.py:9 read",
        "         1  view.py:2 show",
    ]


def test_a_counter_nothing_bounds_fails_as_unbudgeted() -> None:
    report = _report(
        start=(None, _snapshot({"spawn:git status": 1, "spawn:git log": 1}))
    )

    [violation] = check(report, _limits(start={"spawn:git log": 1}))

    assert (violation.counter, violation.budget, violation.actual) == (
        "spawn:git status",
        None,
        1,
    )
    assert "no budget (unbudgeted counter)" in violation.describe()


def test_a_counter_within_its_limit_passes() -> None:
    report = _report(start=(None, _snapshot({"spawn:git log": 2})))

    assert check(report, _limits(start={"spawn:git log": 2})) == []


def test_a_rule_bounds_the_sum_of_the_counters_without_a_limit_of_their_own() -> None:
    counts = {
        "replace:home:a/left-turns/{id}.json": 2,
        "replace:home:b/left-turns/{id}.json": 2,
        "replace:home:c": 9,
    }
    budgets = {
        "rules": {"replace:*left-turns*": {"max": 3, "why": "timer-driven"}},
        **_limits(idle={"replace:home:c": 9}),
    }

    [violation] = check(_report(idle=(None, _snapshot(counts))), budgets)

    assert (violation.counter, violation.budget, violation.actual, violation.why) == (
        "replace:*left-turns*",
        3,
        4,
        "timer-driven",
    )


def test_memory_is_counted_per_held_session() -> None:
    report = {
        "phases": {
            "resume": {
                "before": _snapshot({}, gc_objects=1000, traced_bytes=0),
                "after": _snapshot({}, gc_objects=5000, traced_bytes=8 * 1024 * 1024),
                "held_sessions": 4,
            }
        }
    }
    budgets = _limits(
        resume={
            "memory:gc_objects_per_session": 900,
            "memory:traced_kib_per_session": 2048,
        }
    )

    [violation] = check(report, budgets)

    assert (violation.counter, violation.budget, violation.actual) == (
        "memory:gc_objects_per_session",
        900,
        1000,
    )


def test_update_takes_the_worst_run_adds_headroom_and_keeps_the_hand_written_tables() -> (
    None
):
    runs = [
        _report(
            turns=(
                None,
                _snapshot({
                    "replace:x": 8,
                    "bytes_replaced:x": 100,
                    "replace:y/left-turns/a": 1,
                }),
            )
        ),
        _report(
            turns=(
                None,
                _snapshot({"replace:x": 10, "bytes_replaced:x": 80, "fork": 1}),
            )
        ),
    ]
    runs.append(runs[0])
    budgets = {
        "why": {"fork": "forks copy the whole process"},
        "rules": {"*left-turns*": {"max": 4, "why": "timer-driven"}},
    }

    rendered = tomllib.loads(render(budgets, updated_limits(runs, budgets)))

    assert rendered["runtimes"]["local"]["phases"]["turns"]["limits"] == {
        "bytes_replaced:x": 150,
        "fork": 2,
        "replace:x": 13,
    }
    assert rendered["why"] == budgets["why"]
    assert rendered["rules"] == budgets["rules"]
    assert check(runs[0], rendered) == []
    assert check(runs[1], rendered) == []


def test_each_runtime_is_checked_against_its_own_limits_and_update_keeps_the_others() -> (
    None
):
    target = _report("target", turns=(None, _snapshot({"replace:y": 4})))
    budgets = _limits(turns={"replace:x": 3})

    [violation] = check(target, budgets)
    updated = tomllib.loads(render(budgets, updated_limits([target] * 3, budgets)))

    assert (violation.phase, violation.counter, violation.budget) == (
        "target/turns",
        "replace:y",
        None,
    )
    assert updated["runtimes"] == {
        "local": {"phases": {"turns": {"limits": {"replace:x": 3}}}},
        "target": {"phases": {"turns": {"limits": {"replace:y": 4}}}},
    }
    assert check(target, updated) == []


def test_a_refusal_passes_only_as_a_known_gap_and_a_failed_request_always_fails() -> (
    None
):
    report = _report("target", views=(None, _snapshot({})))
    report["phases"]["views"]["unsupported"] = {"session/read": 2, "session/fork": 1}
    report["phases"]["views"]["errors"] = {"session/resume:invalid_params": 1}
    budgets = _limits("target", views={"error:session/resume:invalid_params": 5})
    budgets["runtimes"]["target"]["gaps"] = {"session/read": "closed reads"}

    violations = check(report, budgets)

    assert [(v.counter, v.actual) for v in violations] == [
        ("error:session/resume:invalid_params", 1),
        ("unsupported:session/fork", 1),
        ("unsupported:session/read", 2),
    ]
    del report["phases"]["views"]["errors"]
    assert updated_limits([report] * 3, budgets)["target"]["views"] == {
        "unsupported:session/fork": 1,
        "unsupported:session/read": 2,
    }
    assert (
        "error:session/resume:invalid_params"
        not in updated_limits([report] * 3, budgets)["target"]["views"]
    )


def test_a_phase_that_never_settled_or_is_missing_fails() -> None:
    report = _report(start=(None, _snapshot({}, unsettled=True)))

    violations = check(report, _limits(start={}, views={}))

    assert [(v.phase, v.counter) for v in violations] == [
        ("local/views", "phase missing from the report"),
        ("local/start", "phase never settled"),
    ]


def test_update_keeps_exact_counts_exact_and_adds_headroom_only_to_varying_ones() -> (
    None
):
    runs = [
        _report(turns=(None, _snapshot({"fsync:a": 1, "replace:b": 8}))),
        _report(turns=(None, _snapshot({"fsync:a": 1, "replace:b": 9}))),
        _report(turns=(None, _snapshot({"fsync:a": 1, "replace:b": 9}))),
    ]

    assert updated_limits(runs, {})["local"]["turns"] == {"fsync:a": 1, "replace:b": 12}


def test_update_always_adds_headroom_to_bytes_and_memory() -> None:
    runs = [_report(turns=(None, _snapshot({"bytes_replaced:x": 1000})))] * 3

    assert updated_limits(runs, {})["local"]["turns"] == {"bytes_replaced:x": 1500}


def test_update_of_some_phases_keeps_the_limits_of_the_others() -> None:
    budgets = _limits(start={"fsync:a": 2}, turns={"fsync:a": 3})
    run = _report(turns=(None, _snapshot({"fsync:a": 1})))

    rendered = tomllib.loads(render(budgets, updated_limits([run] * 3, budgets)))

    assert rendered["runtimes"]["local"]["phases"] == {
        "start": {"limits": {"fsync:a": 2}},
        "turns": {"limits": {"fsync:a": 1}},
    }


def test_the_summary_puts_runtimes_side_by_side_and_marks_where_one_does_more() -> None:
    local = _report(turns=(None, _snapshot({"replace:a": 10, "spawn:git log": 2})))
    target = _report(
        "target", turns=(None, _snapshot({"replace:b": 20, "spawn:git log": 2}))
    )

    rows = [
        line
        for line in summary([local, target], []).splitlines()
        if line.startswith("| turns")
    ]

    assert [row.split(" | ")[1:6] for row in rows] == [
        ["local", "0", "10", "–", "0"],
        ["target", "0", "20 🔺", "–", "0"],
    ]


def test_update_leaves_out_phases_that_never_settled_or_lost_work_to_a_failure() -> (
    None
):
    budgets = _limits(start={"fsync:a": 2}, turns={"fsync:a": 3})
    run = _report(
        start=(None, _snapshot({"fsync:a": 9}, unsettled=True)),
        turns=(None, _snapshot({"fsync:a": 9})),
    )
    run["phases"]["turns"]["errors"] = {"turn/start:conflict": 1}

    assert _updated_limits([run] * 3, budgets) == (
        {},
        ["local/start (0 comparable runs)", "local/turns (0 comparable runs)"],
    )


def test_update_keeps_the_limits_of_a_phase_with_fewer_than_three_comparable_runs() -> (
    None
):
    good = _report(turns=(None, _snapshot({"fsync:a": 1})))
    bad = _report(turns=(None, _snapshot({"fsync:a": 9}, unsettled=True)))

    assert _updated_limits([good, good, bad], {}) == (
        {},
        ["local/turns (2 comparable runs)"],
    )


def test_a_stopped_run_reports_why_its_phases_are_missing() -> None:
    report = {**_report(start=(None, _snapshot({}))), "stopped": "session/start failed"}

    [violation] = check(report, _limits(start={}, turns={}))

    assert (violation.phase, violation.counter, violation.why) == (
        "local/turns",
        "phase missing from the report",
        "session/start failed",
    )


def test_update_lists_budgeted_phases_a_stopped_run_never_reached() -> None:
    budgets = _limits(start={"fsync:a": 1}, resume={"fsync:a": 2})
    run = {
        **_report(start=(None, _snapshot({"fsync:a": 1}))),
        "stopped": "session/start failed",
    }

    assert _updated_limits([run] * 3, budgets) == (
        {"local": {"start": {"fsync:a": 1}}},
        ["local/resume (0 comparable runs)"],
    )


def test_bytes_the_os_counted_as_written_gate_once_they_have_a_limit() -> None:
    before = _snapshot({}, outside={"bytes_written": 1000})
    after = _snapshot({}, outside={"bytes_written": 9000})
    report = _report(turns=(before, after))

    assert check(report, {}) == []
    [violation] = check(report, _limits(turns={"outside:bytes_written": 5000}))

    assert (violation.counter, violation.budget, violation.actual) == (
        "outside:bytes_written",
        5000,
        8000,
    )


def test_write_syscalls_are_reported_not_gated() -> None:
    before = _snapshot({}, outside={"syscw": 10})
    after = _snapshot({}, outside={"syscw": 900})

    assert (
        check(_report(turns=(before, after)), _limits(turns={"outside:syscw": 50}))
        == []
    )


def test_work_a_runtime_expects_fails_a_phase_that_missed_it_on_that_runtime_only() -> (
    None
):
    missed = _snapshot({}, expected_missing=["left-turns-claim"])
    why = "Without the claim, the left turns are listed in a later phase."
    budgets = _limits(start={})
    budgets["runtimes"]["local"]["expects"] = {"left-turns-claim": why}

    [violation] = check(_report(start=(None, missed)), budgets)

    assert (violation.phase, violation.counter, violation.why) == (
        "local/start",
        "expected:left-turns-claim",
        why,
    )
    assert violation.describe().startswith(
        "[local/start] expected:left-turns-claim: 0, expected but never seen"
    )
    assert (
        check(_report("target", start=(None, missed)), _limits("target", start={}))
        == []
    )


def test_update_skips_a_phase_that_missed_what_its_runtime_expects() -> None:
    budgets = _limits(start={"replace:x": 1})
    budgets["runtimes"]["local"]["expects"] = {"left-turns-claim": "why"}
    missed = _report(
        start=(None, _snapshot({"replace:x": 2}, expected_missing=["left-turns-claim"]))
    )
    seen = _report(start=(None, _snapshot({"replace:x": 1})))

    limits, kept = _updated_limits([missed, seen, seen], budgets)

    assert limits == {}
    assert kept == ["local/start (2 comparable runs)"]
    rendered = tomllib.loads(render(budgets, limits))
    assert rendered["runtimes"]["local"]["expects"] == {"left-turns-claim": "why"}
    assert rendered["runtimes"]["local"]["phases"]["start"]["limits"] == {
        "replace:x": 1
    }
