from __future__ import annotations

import tomllib
from typing import Any

import pytest

from scripts.perf.budget.__main__ import BUDGETS
from scripts.perf.budget.check import (
    Update,
    calibrates,
    check,
    load_budgets,
    render,
    run_globs,
    run_level,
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
    return _updated_limits(runs, budgets).phases


def _limits(runtime: str = "local", **phases: dict[str, int]) -> dict[str, Any]:
    return {
        "runtimes": {
            runtime: {
                "phases": {name: {"limits": limits} for name, limits in phases.items()}
            }
        }
    }


def _with_run(
    budgets: dict[str, Any], *globs: str, **run_limits: dict[str, int]
) -> dict[str, Any]:
    budgets["run"] = {"counters": [{"reason": "timers", "globs": list(globs)}]}
    for runtime, limits in run_limits.items():
        table = budgets.setdefault("runtimes", {}).setdefault(runtime, {})
        table["run"] = {"limits": limits}
    return budgets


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

    rendered = tomllib.loads(render(budgets, _updated_limits(runs, budgets)))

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
    updated = tomllib.loads(render(budgets, _updated_limits([target] * 3, budgets)))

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

    rendered = tomllib.loads(render(budgets, _updated_limits([run] * 3, budgets)))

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

    update = _updated_limits([run] * 3, budgets)

    assert (update.phases, update.kept) == (
        {},
        ["local/start (0 comparable runs)", "local/turns (0 comparable runs)"],
    )


def test_update_keeps_the_limits_of_a_phase_with_fewer_than_three_comparable_runs() -> (
    None
):
    good = _report(turns=(None, _snapshot({"fsync:a": 1})))
    bad = _report(turns=(None, _snapshot({"fsync:a": 9}, unsettled=True)))

    update = _updated_limits([good, good, bad], {})

    assert (update.phases, update.kept) == ({}, ["local/turns (2 comparable runs)"])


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

    update = _updated_limits([run] * 3, budgets)

    assert (update.phases, update.kept) == (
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

    update = _updated_limits([missed, seen, seen], budgets)

    assert update.phases == {}
    assert update.kept == ["local/start (2 comparable runs)"]
    rendered = tomllib.loads(render(budgets, update))
    assert rendered["runtimes"]["local"]["expects"] == {"left-turns-claim": "why"}
    assert rendered["runtimes"]["local"]["phases"]["start"]["limits"] == {
        "replace:x": 1
    }


def test_update_leaves_out_of_the_run_totals_a_run_that_missed_what_its_runtime_expects() -> (
    None
):
    budgets = _with_run(_limits(start={}), "replace:*", local={"replace:x": 1})
    budgets["runtimes"]["local"]["expects"] = {"left-turns-claim": "why"}
    missed = _report(
        start=(None, _snapshot({"replace:x": 2}, expected_missing=["left-turns-claim"]))
    )
    seen = _report(start=(None, _snapshot({"replace:x": 1})))

    update = _updated_limits([missed, seen, seen], budgets)

    assert update.run == {}
    assert "local/run (2 comparable runs)" in update.kept
    assert _updated_limits([seen] * 3, budgets).run == {"local": {"replace:x": 1}}


def test_a_run_level_counter_is_gated_on_its_total_over_all_phases() -> None:
    key = "fsync:home:s/journal"
    report = _report(
        turns=(None, _snapshot({key: 2}, {key: {"compact.py:1 run": 2}})),
        resume=(
            None,
            _snapshot({key: 2}, {key: {"compact.py:1 run": 1, "open.py:3 resume": 1}}),
        ),
    )
    budgets = _with_run(
        _limits(turns={key: 9}, resume={}), "fsync:*/journal", local={key: 3}
    )

    [violation] = check(report, budgets)

    assert violation.describe().splitlines() == [
        "[local/run] fsync:home:s/journal: 4, budget 3",
        "    by phase: turns 2, resume 2",
        "         3  compact.py:1 run",
        "         1  open.py:3 resume",
    ]


def test_a_run_level_counter_may_move_between_phases() -> None:
    key = "replace:home:s/CURRENT"
    budgets = _with_run(
        _limits(relaunch={}, resume={}), "replace:*/CURRENT", local={key: 1}
    )
    in_relaunch = _report(
        relaunch=(None, _snapshot({key: 1})), resume=(None, _snapshot({}))
    )
    in_resume = _report(
        relaunch=(None, _snapshot({})), resume=(None, _snapshot({key: 1}))
    )

    assert check(in_relaunch, budgets) == []
    assert check(in_resume, budgets) == []


def test_a_run_level_counter_with_no_run_limit_or_rule_fails_as_unbudgeted() -> None:
    key = "replace:home:s/CURRENT"
    budgets = _with_run(_limits(turns={key: 5}), "replace:*/CURRENT")

    [violation] = check(_report(turns=(None, _snapshot({key: 1}))), budgets)

    assert (violation.phase, violation.counter, violation.budget) == (
        "local/run",
        key,
        None,
    )


def test_run_rules_bound_the_run_totals() -> None:
    counts = {"replace:home:a/left-turns/{id}.json": 2}
    budgets = _with_run({}, "replace:*left-turns*")
    budgets["run"]["rules"] = {
        "replace:*left-turns*": {"max": 3, "why": "timer-driven"}
    }
    report = _report(
        turns=(None, _snapshot(counts)), listings=(None, _snapshot(counts))
    )

    [violation] = check(report, budgets)

    assert (
        violation.phase,
        violation.counter,
        violation.budget,
        violation.actual,
        violation.why,
    ) == ("local/run", "replace:*left-turns*", 3, 4, "timer-driven")


def test_failed_and_refused_requests_stay_in_their_phase_whatever_the_run_globs() -> (
    None
):
    report = _report("target", views=(None, _snapshot({})))
    report["phases"]["views"]["unsupported"] = {"session/fork": 1}
    report["phases"]["views"]["errors"] = {"session/resume:invalid_params": 1}

    violations = check(report, _with_run(_limits("target", views={}), "*"))

    assert [(v.phase, v.counter) for v in violations] == [
        ("target/views", "error:session/resume:invalid_params"),
        ("target/views", "unsupported:session/fork"),
    ]


def test_update_writes_run_limits_from_run_totals_and_phase_limits_for_the_rest() -> (
    None
):
    moving = "replace:home:s/CURRENT"
    runs = [
        _report(
            relaunch=(
                None,
                _snapshot({
                    moving: 1,
                    "spawn:git log": 1,
                    "replace:home:a/left-turns/{id}.json": 1,
                }),
            ),
            resume=(None, _snapshot({"open_read:m": 2})),
        ),
        _report(
            relaunch=(None, _snapshot({"spawn:git log": 1})),
            resume=(None, _snapshot({moving: 1, "open_read:m": 2})),
        ),
    ]
    runs.append(runs[0])
    budgets = _with_run(
        _limits(relaunch={moving: 4}), "replace:*/CURRENT", "replace:*left-turns*"
    )
    budgets["run"]["rules"] = {
        "replace:*left-turns*": {"max": 4, "why": "timer-driven"}
    }

    rendered = tomllib.loads(render(budgets, _updated_limits(runs, budgets)))

    assert rendered["runtimes"]["local"] == {
        "run": {"limits": {moving: 1}},
        "phases": {
            "relaunch": {"limits": {"spawn:git log": 1}},
            "resume": {"limits": {"open_read:m": 2}},
        },
    }
    assert rendered["run"] == budgets["run"]
    assert [check(run, rendered) for run in runs] == [[], [], []]


def test_render_drops_the_phase_limits_of_run_level_counters() -> None:
    budgets = _with_run(
        _limits(resume={"replace:home:s/CURRENT": 3, "fsync:a": 1}),
        "replace:*/CURRENT",
        local={"replace:home:s/CURRENT": 3},
    )

    rendered = tomllib.loads(render(budgets, _updated_limits([], budgets)))

    assert rendered["runtimes"]["local"] == {
        "run": {"limits": {"replace:home:s/CURRENT": 3}},
        "phases": {"resume": {"limits": {"fsync:a": 1}}},
    }


def test_a_failed_phase_keeps_the_run_limits_and_the_comparable_phases_update() -> None:
    key = "replace:home:s/CURRENT"
    budgets = _with_run(
        _limits("target", turns={"fsync:a": 9}, resume={"fsync:a": 9}),
        "replace:*/CURRENT",
        target={key: 7},
    )
    run = _report(
        "target",
        turns=(None, _snapshot({"fsync:a": 1, key: 1})),
        resume=(None, _snapshot({"fsync:a": 1, key: 1})),
    )
    run["phases"]["resume"]["errors"] = {"session/resume:invalid_params": 1}

    update = _updated_limits([run] * 3, budgets)
    rendered = tomllib.loads(render(budgets, update))

    assert (update.phases, update.run, update.kept) == (
        {"target": {"turns": {"fsync:a": 1}}},
        {},
        ["target/resume (0 comparable runs)", "target/run (0 comparable runs)"],
    )
    assert rendered["runtimes"]["target"]["run"] == {"limits": {key: 7}}


def test_update_gives_run_byte_totals_10_percent_and_written_bytes_at_least_64_kib() -> (
    None
):
    before = _snapshot({}, outside={"bytes_written": 100})
    big = _snapshot(
        {"bytes_replaced:s/chunks/c.json": 1_000_000},
        outside={"bytes_written": 2_000_100},
    )
    small = _snapshot(
        {"bytes_replaced:s/chunks/c.json": 1_000}, outside={"bytes_written": 2_100}
    )
    budgets = _with_run({}, "outside:bytes_written", "bytes_replaced:*/chunks/*")

    assert _updated_limits([_report(turns=(before, big))] * 3, budgets).run == {
        "local": {
            "bytes_replaced:s/chunks/c.json": 1_100_000,
            "outside:bytes_written": 2_200_000,
        }
    }
    assert _updated_limits([_report(turns=(before, small))] * 3, budgets).run == {
        "local": {
            "bytes_replaced:s/chunks/c.json": 1_100,
            "outside:bytes_written": 2_000 + 65_536,
        }
    }


def test_update_leaves_the_run_written_bytes_out_when_only_some_phases_measured_them() -> (
    None
):
    before = _snapshot({"fsync:a": 1}, outside={"bytes_written": 100})
    after = _snapshot({"fsync:a": 1}, outside={"bytes_written": 2100})
    budgets = _with_run({}, "outside:bytes_written", "fsync:*")
    partly = _report(turns=(before, after), idle=(None, _snapshot({"fsync:a": 1})))

    assert _updated_limits([partly] * 3, budgets).run == {"local": {"fsync:a": 1}}


def test_the_summary_adds_the_run_totals_of_run_level_counters_side_by_side() -> None:
    moving = "replace:home:s/CURRENT"
    local = _report(
        turns=(None, _snapshot({moving: 2, "replace:x": 1})),
        resume=(None, _snapshot({moving: 1})),
    )
    target = _report("target", turns=(None, _snapshot({moving: 6})))

    rows = [
        line.split(" | ")[:4]
        for line in summary([local, target], [], ["replace:*/CURRENT"]).splitlines()
        if line.startswith(("| turns", "| run"))
    ]

    assert rows == [
        ["| turns", "local", "0", "3"],
        ["| turns", "target", "0", "6 🔺"],
        ["| run", "local", "0", "3"],
        ["| run", "target", "0", "6 🔺"],
    ]


def test_a_run_level_violation_says_which_phases_its_rule_total_came_from() -> None:
    budgets = _with_run({}, "replace:*left-turns*")
    budgets["run"]["rules"] = {"replace:*left-turns*": {"max": 3, "why": "timers"}}
    report = _report(
        turns=(None, _snapshot({"replace:a/left-turns/x": 2})),
        listings=(None, _snapshot({})),
        resume=(
            None,
            _snapshot({"replace:a/left-turns/x": 1, "replace:b/left-turns/y": 1}),
        ),
    )

    [violation] = check(report, budgets)

    assert violation.describe().splitlines()[:3] == [
        "[local/run] replace:*left-turns*: 4, budget 3",
        "    why: timers",
        "    by phase: turns 2, resume 2",
    ]


def test_a_run_rule_key_is_run_level_without_a_matching_glob() -> None:
    key = "replace:home:a/left-turns/{id}.json"
    budgets = _with_run(_limits(turns={}, listings={}), "outside:bytes_written")
    budgets["run"]["rules"] = {"replace:*left-turns*": {"max": 3, "why": "timers"}}
    report = _report(
        turns=(None, _snapshot({key: 1})), listings=(None, _snapshot({key: 1}))
    )

    assert run_globs(budgets) == ["outside:bytes_written", "replace:*left-turns*"]
    assert check(report, budgets) == []


def test_update_gives_a_steady_run_total_a_small_fixed_slack_not_10_percent() -> None:
    runs = [
        _report(
            turns=(None, _snapshot({"open_read:c": 60, "open_read:p": 60})),
            resume=(None, _snapshot({"open_read:c": 32})),
        )
    ] * 3
    budgets = _with_run({}, "open_read:c")

    update = _updated_limits(runs, budgets)

    assert update.run == {"local": {"open_read:c": 96}}
    assert update.phases["local"]["turns"] == {"open_read:p": 66}


def test_update_leaves_out_the_run_totals_of_a_report_missing_a_budgeted_phase() -> (
    None
):
    budgets = _with_run(
        _limits(turns={"fsync:a": 9}, resume={"fsync:a": 9}),
        "replace:*/CURRENT",
        local={"replace:s/CURRENT": 7},
    )
    stopped = {
        **_report(turns=(None, _snapshot({"fsync:a": 1, "replace:s/CURRENT": 1}))),
        "stopped": "session/resume failed",
    }

    update = _updated_limits([stopped] * 3, budgets)

    assert (update.phases, update.run, update.kept) == (
        {"local": {"turns": {"fsync:a": 1}}},
        {},
        ["local/resume (0 comparable runs)", "local/run (0 comparable runs)"],
    )


def test_the_committed_budgets_are_what_render_writes() -> None:
    assert render(load_budgets(BUDGETS), Update({}, {}, [])) == BUDGETS.read_text()


def test_the_deferred_worktree_sweep_is_budgeted_per_run() -> None:
    globs = run_globs(load_budgets(BUDGETS))

    for key in ("listdir:home:worktrees/.claims", "listdir:home:worktrees/.trash"):
        assert run_level(key, globs)


def test_no_run_counters_glob_repeats_a_run_rule_key() -> None:
    """A run rule's key is run-level on its own, and update skips the counters
    a rule bounds: a [[run.counters]] glob that repeats it does nothing.
    """
    run = load_budgets(BUDGETS)["run"]
    globs = {glob for group in run["counters"] for glob in group["globs"]}

    assert globs.isdisjoint(run["rules"])


@pytest.mark.parametrize(
    ("phase", "calibrated"),
    [
        ({"after": _snapshot({})}, True),
        ({"after": _snapshot({}, unsettled=True)}, False),
        ({"after": _snapshot({}), "errors": {"session/list:boom": 1}}, False),
        ({"after": _snapshot({}, expected_missing=["left-turns-claim"])}, False),
    ],
)
def test_a_phase_calibrates_when_it_settled_had_no_failed_request_and_saw_what_was_expected(
    phase: dict[str, Any], calibrated: bool
) -> None:
    table = {"expects": {"left-turns-claim": "why"}}

    assert calibrates(phase, table) is calibrated
    assert calibrates(phase, {}) is (calibrated or "expected_missing" in phase["after"])


@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("name", ["start", "relaunch"])
def test_the_committed_budgets_fail_a_phase_that_missed_the_left_turns_claim(
    runtime: str, name: str
) -> None:
    missed = _snapshot({}, expected_missing=["left-turns-claim"])

    violations = check(
        _report(runtime, **{name: (None, missed)}), load_budgets(BUDGETS)
    )

    assert (f"{runtime}/{name}", "expected:left-turns-claim") in {
        (violation.phase, violation.counter) for violation in violations
    }


def test_open_fds_and_live_children_are_absolute_while_cpu_ms_is_bracketed() -> None:
    before = _snapshot(
        {}, outside={"open_fds": 12, "live_children": 1, "cpu_ms": 500, "rss_kib": 1024}
    )
    after = _snapshot(
        {}, outside={"open_fds": 18, "live_children": 3, "cpu_ms": 850, "rss_kib": 2048}
    )
    report = _report(turns=(before, after))
    budgets = {
        "rules": {"outside:live_children": {"max": 2, "why": "no leaked children"}},
        **_limits(turns={}),
    }

    [violation] = check(report, budgets)

    assert (violation.counter, violation.budget, violation.actual) == (
        "outside:live_children",
        2,
        3,
    )
    table = summary([report], [])
    assert "CPU ms" in table
    assert "FDs" in table
    assert "children" in table
    assert "HTTP clients" in table
    turns_row = next(
        line for line in table.splitlines() if line.startswith("| turns |")
    )
    assert "| 350 |" in turns_row
    assert "| 18 |" in turns_row
    assert "| 3 |" in turns_row


def test_open_fds_limit_does_not_receive_written_bytes_floor() -> None:
    runs = [_report(turns=(None, _snapshot({}, outside={"open_fds": 20})))] * 3

    limits = updated_limits(runs, {})["local"]["turns"]

    assert limits["outside:open_fds"] == 30
