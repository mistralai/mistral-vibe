from __future__ import annotations

import asyncio
import copy
import json
import subprocess
from typing import Any

import pytest

from scripts.perf import multiplicity, shared, shared_budget

SINGLETON_COUNTS = {
    "ProcessServices": 1,
    "SessionConfigCache": 1,
    "MCPAuthenticationService": 1,
    "MCPStdioPoolService": 1,
    "SharedHttpTransportPool": 1,
    "WorkspaceAssetsCache": 1,
    "PluginPackageStores": 1,
    "HttpTransportPool": 1,
    "CoreHttpTransportPool": 1,
    "PluginPackageStore": 1,
    "MCPStdioPool": 1,
}
LOCAL_COUNTS = {**SINGLETON_COUNTS, "SharedReadStores": 1}
TARGET_COUNTS = {
    **SINGLETON_COUNTS,
    "TargetRuntimeHost": 1,
    "TargetSessionStore": 1,
    "LocalSessionManager": 1,
    "target:HttpTransportPool": 1,
    "target:CoreHttpTransportPool": 1,
}


def _snapshot(
    counts: dict[str, int], sessions: int, subagents: int = 0, *, local: bool = True
) -> dict[str, Any]:
    per_session = {
        "UnifiedSessionContext": sessions,
        "SessionApiFeed": sessions,
        "ApiHistoryProjection": sessions * (1 + subagents),
    }
    hosts = {multiplicity.LOCAL_HOST: sessions} if local else {}
    return {"class_counts": {**counts, **per_session, **hosts}, "os_tree": {}}


def _report(runtime: str = "local", subagents: int = 0) -> dict[str, Any]:
    local = runtime != "target"
    counts = LOCAL_COUNTS if local else TARGET_COUNTS
    closed = {k: v for k, v in counts.items() if k not in multiplicity.TARGET_ONLY}
    return {
        "runtime": runtime,
        "scenarios": {
            "empty": {
                "status": "ok",
                "counts": [1, 3],
                "subagents": subagents,
                "snapshots": {
                    "1_sessions": _snapshot(counts, 1, subagents, local=local),
                    "3_sessions": _snapshot(counts, 3, subagents, local=local),
                    "after_close": {"class_counts": closed, "os_tree": {}},
                },
            }
        },
    }


@pytest.mark.parametrize("runtime", ["local", "target"])
@pytest.mark.parametrize("subagents", [0, 2])
def test_a_report_with_the_expected_counts_has_no_violation(
    runtime: str, subagents: int
) -> None:
    assert multiplicity.check_report(_report(runtime, subagents)) == []


@pytest.mark.parametrize("cls", sorted(multiplicity.SINGLETONS))
def test_a_duplicated_singleton_is_named_with_its_count(cls: str) -> None:
    report = _report()
    report["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][cls] = 3

    assert multiplicity.check_report(report) == [
        f"[local/empty/3_sessions]: {cls} has 3 live instance(s), expected 1 "
        f"({multiplicity.SINGLETONS[cls]})"
    ]


def test_hosts_of_one_root_share_one_read_store_pool() -> None:
    report = _report()
    counts = report["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"]
    counts["SharedReadStores"] = 3

    [problem] = multiplicity.check_report(report)

    assert problem == (
        "[local/empty/3_sessions]: SharedReadStores has 3 live instance(s), "
        f"expected 1 ({multiplicity.LAZY_SINGLETONS['SharedReadStores']})"
    )


def test_a_subagent_load_scenario_has_no_session_counts_to_check() -> None:
    report = _report()
    report["scenarios"]["subagent_memory"] = {"status": "ok", "counts": [1, 5]}
    report["scenarios"]["subagent_busy"] = {"status": "ok", "counts": [1, 5]}

    assert multiplicity.check_report(report) == []


def test_a_per_session_class_must_match_the_number_of_sessions() -> None:
    report = _report()
    counts = report["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"]
    counts["UnifiedSessionContext"] = 1

    [problem] = multiplicity.check_report(report)

    assert "UnifiedSessionContext has 1 live instance(s), expected 3" in problem


def test_each_subagent_adds_at_most_one_history_projection() -> None:
    report = _report(subagents=2)
    counts = report["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"]
    counts["ApiHistoryProjection"] = 3
    assert multiplicity.check_report(report) == []

    counts["ApiHistoryProjection"] = 10
    [too_many] = multiplicity.check_report(report)
    assert "ApiHistoryProjection has 10 live instance(s), expected 3..9" in too_many

    counts["ApiHistoryProjection"] = 2
    [too_few] = multiplicity.check_report(report)
    assert "ApiHistoryProjection has 2 live instance(s), expected 3..9" in too_few


def test_a_closed_session_must_not_keep_its_state() -> None:
    report = _report()
    closed = report["scenarios"]["empty"]["snapshots"]["after_close"]["class_counts"]
    closed["ApiHistoryProjection"] = 2

    [problem] = multiplicity.check_report(report)

    assert problem.startswith("[local/empty/after_close]: ApiHistoryProjection has 2")


def test_the_target_runtime_builds_no_local_host_and_the_local_one_no_target_host() -> (
    None
):
    target = _report("target")
    target["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][
        multiplicity.LOCAL_HOST
    ] = 3
    local = _report()
    local["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][
        "TargetRuntimeHost"
    ] = 3

    assert multiplicity.LOCAL_HOST in multiplicity.check_report(target)[0]
    assert "TargetRuntimeHost has 3" in multiplicity.check_report(local)[0]


@pytest.mark.parametrize("cls", sorted(multiplicity.TARGET_LAZY_SINGLETONS))
def test_each_runtime_builds_its_own_http_pool_once(cls: str) -> None:
    target = _report("target")
    target["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][cls] = 2
    local = _report()
    local["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][cls] = 1

    assert multiplicity.check_report(target) == [
        f"[target/empty/3_sessions]: {cls} has 2 live instance(s), expected 1 "
        f"({multiplicity.TARGET_LAZY_SINGLETONS[cls]})"
    ]
    assert (
        f"{cls} has 1 live instance(s), expected 0"
        in multiplicity.check_report(local)[0]
    )


def test_the_target_runtime_http_pools_are_counted_apart_from_the_local_ones() -> None:
    from mistralai.vibe.harness.runtime import http_pool as target_pool

    from mistralai_vibe_local_harness import vibe as local_pool
    from scripts.perf import shared_probe

    assert shared_probe.tracked_name(target_pool.HttpTransportPool) == (
        "target:HttpTransportPool"
    )
    assert (
        shared_probe.tracked_name(local_pool.HttpTransportPool) == "HttpTransportPool"
    )


def test_sessions_sharing_an_mcp_config_share_one_stdio_process() -> None:
    snapshot = {"os_tree": {"mcp_processes": {"fake_mcp_1": 3, "fake_mcp_2": 1}}}

    assert multiplicity.check_mcp_processes(snapshot, 2, "[local/stdio_mcp/3]") == [
        "[local/stdio_mcp/3]: fake_mcp_1 runs 3 stdio process(es), expected 1 "
        "(sessions with the same MCP config must share one process)"
    ]
    assert multiplicity.check_mcp_processes(snapshot, 1, "w") == [
        "w: fake_mcp_1 runs 3 stdio process(es), expected 1 "
        "(sessions with the same MCP config must share one process)",
        "w: unexpected stdio process(es) for ['fake_mcp_2']",
    ]


def test_a_missing_mcp_process_is_a_violation_too() -> None:
    [problem] = multiplicity.check_mcp_processes({"os_tree": {}}, 1, "w")

    assert "fake_mcp_1 runs 0 stdio process(es)" in problem


def test_parse_ps_mcp_processes_counts_descendants_running_each_server() -> None:
    script = shared.FAKE_MCP_PATH
    ps_out = (
        f"  100     1 /usr/bin/python3 -c main\n"
        f"  200   100 /usr/bin/python3 {script} fake_mcp_1\n"
        f"  201   100 /usr/bin/python3 {script} fake_mcp_2\n"
        f"  202   201 /usr/bin/python3 {script} fake_mcp_2\n"
        f"  300     1 /usr/bin/python3 {script} fake_mcp_1\n"
    )

    assert shared.parse_ps_mcp_processes(ps_out, 100) == {
        "fake_mcp_1": 1,
        "fake_mcp_2": 2,
    }


def _budgeted(report: dict[str, Any], **summary: float) -> dict[str, Any]:
    out = copy.deepcopy(report)
    out["scenarios"]["empty"]["summary"] = summary
    return out


def test_a_summary_over_its_budget_names_the_scenario_and_the_metric() -> None:
    budgets = {
        "why": {"total_http_clients": "pooled"},
        "runtimes": {
            "local": {
                "empty": {"counts": [1, 3], "subagents": 0, "total_http_clients": 1}
            }
        },
    }

    problems = shared_budget.check(_budgeted(_report(), total_http_clients=3), budgets)

    assert problems == ["[local/empty] total_http_clients: 3, budget 1 (pooled)"]
    assert (
        shared_budget.check(_budgeted(_report(), total_http_clients=1), budgets) == []
    )


def test_a_scenario_without_a_budget_fails_as_unbudgeted() -> None:
    problems = shared_budget.check(_budgeted(_report()), {"runtimes": {"local": {}}})

    assert problems == ["[local/empty]: no budget (unbudgeted scenario)"]


def test_update_writes_the_worst_value_with_its_headroom() -> None:
    reports = [
        _budgeted(_report(), total_http_clients=1, steady_gc_objects_per_session=4000),
        _budgeted(_report(), total_http_clients=1, steady_gc_objects_per_session=4400),
    ]

    assert shared_budget.updated(reports) == {
        "local": {
            "empty": {
                "counts": [1, 3],
                "subagents": 0,
                "total_http_clients": 1,
                "steady_gc_objects_per_session": 5500,
            }
        }
    }


def test_a_missing_singleton_says_it_was_not_found_rather_than_duplicated() -> None:
    report = _report()
    del report["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][
        "SharedHttpTransportPool"
    ]

    [problem] = multiplicity.check_report(report)

    assert problem == (
        "[local/empty/3_sessions]: SharedHttpTransportPool has 0 live instance(s), "
        "expected 1 (not found: renamed, or missing from shared_probe.TRACKED_CLASSES?)"
    )


def test_target_mcp_stdio_pool_is_optional_but_still_capped_at_one() -> None:
    target = _report("target")
    counts = target["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"]
    del counts["MCPStdioPool"]
    assert multiplicity.check_report(target) == []

    counts["MCPStdioPool"] = 2
    [problem] = multiplicity.check_report(target)
    assert problem == (
        "[target/empty/3_sessions]: MCPStdioPool has 2 live instance(s), "
        f"expected 0..1 ({multiplicity.LAZY_SINGLETONS['MCPStdioPool']})"
    )

    local = _report("local")
    del local["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][
        "MCPStdioPool"
    ]
    [local_problem] = multiplicity.check_report(local)
    assert "MCPStdioPool has 0 live instance(s), expected 1" in local_problem


def test_a_local_runtime_with_sessions_open_has_a_local_host() -> None:
    report = _report()
    del report["scenarios"]["empty"]["snapshots"]["3_sessions"]["class_counts"][
        multiplicity.LOCAL_HOST
    ]

    [problem] = multiplicity.check_report(report)

    assert multiplicity.LOCAL_HOST in problem


def test_a_report_run_with_other_counts_is_not_checked_against_the_budget() -> None:
    budgets = {
        "runtimes": {
            "local": {
                "empty": {
                    "counts": [1, 10, 20],
                    "subagents": 0,
                    "total_http_clients": 1,
                }
            }
        }
    }

    problems = shared_budget.check(_budgeted(_report(), total_http_clients=9), budgets)

    assert problems == [
        "[local/empty]: budgeted for {'counts': [1, 10, 20], 'subagents': 0}, the "
        "report ran {'counts': [1, 3], 'subagents': 0} "
        "(rerun with the budget's session and subagent counts)"
    ]


def test_a_stdio_process_must_not_outlive_the_closed_sessions() -> None:
    report = _report()
    scenario = report["scenarios"]["empty"]
    scenario["mcp_servers"] = 1
    report["scenarios"] = {"stdio_mcp": scenario}
    for sessions in (1, 3):
        scenario["snapshots"][f"{sessions}_sessions"]["os_tree"] = {
            "mcp_processes": {"fake_mcp_1": 1}
        }
    scenario["snapshots"]["after_close"]["os_tree"] = {
        "mcp_processes": {"fake_mcp_1": 1}
    }

    assert multiplicity.check_report(report) == [
        "[local/stdio_mcp/after_close]: fake_mcp_1 still runs 1 stdio process(es) "
        "after every session closed"
    ]


def test_the_mcp_process_sample_asks_ps_for_untruncated_arguments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(shared.subprocess, "run", fake_run)

    shared.sample_os_tree(1)

    [args_call] = [c for c in calls if "pid=,ppid=,args=" in c]
    assert "-ww" in args_call


def test_update_keeps_a_floor_of_two_children_after_close() -> None:
    reports = [_budgeted(_report(), post_close_live_children=0)]

    assert (
        shared_budget.updated(reports)["local"]["empty"]["post_close_live_children"]
        == 2
    )


def test_update_skips_a_report_run_with_other_counts_than_the_first() -> None:
    other = _budgeted(_report(), steady_gc_objects_per_session=99000)
    other["scenarios"]["empty"]["counts"] = [1, 10, 20]
    reports = [_budgeted(_report(), steady_gc_objects_per_session=4000), other]

    limits = shared_budget.updated(reports)["local"]["empty"]

    assert limits["counts"] == [1, 3]
    assert limits["steady_gc_objects_per_session"] == 5000


async def _post_and_drop(port: int, body: dict[str, Any]) -> None:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    payload = json.dumps(body).encode()
    writer.write(
        b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: " + str(len(payload)).encode() + b"\r\n\r\n" + payload
    )
    await writer.drain()
    writer.close()
    del reader


def test_a_dropped_connection_does_not_leave_a_request_in_flight() -> None:
    async def scenario() -> int:
        model = shared.SharedFakeModel()
        port = await model.start()
        try:
            await _post_and_drop(port, {"stream": True, "messages": []})
            await asyncio.sleep(0.5)
            return model.in_flight
        finally:
            await model.close()

    assert asyncio.run(scenario()) == 0


def test_the_resident_budget_fails_once_the_cap_stops_releasing() -> None:
    budgets = {
        "why": {"resident_sessions_after_release": "the cap releases"},
        "runtimes": {
            "local": {
                "resident": {
                    "counts": [4],
                    "resident_cap": 2,
                    "resident_sessions": 4,
                    "resident_sessions_after_release": 2,
                }
            }
        },
    }

    def report(after_release: int) -> dict[str, Any]:
        return {
            "runtime": "local",
            "scenarios": {
                "resident": {
                    "status": "ok",
                    "counts": [4],
                    "resident_cap": 2,
                    "resident_sessions": 4,
                    "summary": {"resident_sessions_after_release": after_release},
                }
            },
        }

    assert shared_budget.check(report(2), budgets) == []
    assert shared_budget.check(report(4), budgets) == [
        "[local/resident] resident_sessions_after_release: 4, budget 2 (the cap releases)"
    ]
