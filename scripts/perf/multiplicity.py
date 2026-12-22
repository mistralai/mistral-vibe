"""Multiplicity guard for the shared-resources benchmark.

The app server shares what is process-wide (config cache, MCP pools, HTTP transports, plugin
store, target runtime host) and builds per session only what is per session. The benchmark
counts live instances of those classes after opening N sessions; this module says how many
each must be, and names the class and the count when one is off.

Used by ``python -m scripts.perf shared run --check`` and by
``tests/scripts/perf/test_multiplicity_guard.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from scripts.perf import shared

SINGLETONS: dict[str, str] = {
    "ProcessServices": "the process-wide services were built more than once",
    "SessionConfigCache": "every channel or session builds its own config cache",
    "MCPAuthenticationService": "every channel builds its own MCP authentication",
    "MCPStdioPoolService": "every channel builds its own stdio MCP pool service",
    "SharedHttpTransportPool": "every channel builds its own HTTP transport pool",
    "WorkspaceAssetsCache": "every session scans and caches workspace assets alone",
    "PluginPackageStores": "plugin package stores are no longer shared per process",
}
LAZY_SINGLETONS: dict[str, str] = {
    "HttpTransportPool": "an HTTP transport pool is built per session or per turn",
    "CoreHttpTransportPool": "an HTTP transport pool is built per session or per turn",
    "PluginPackageStore": "a plugin package store is built per session (one per root)",
    "MCPStdioPool": "stdio MCP servers are pooled per session instead of per process",
    "SharedReadStores": "a Host builds its own read-store cache instead of the root's",
}
TARGET_LAZY_SINGLETONS: dict[str, str] = {
    "target:HttpTransportPool": "a target runtime HTTP transport pool is built per session or per turn",
    "target:CoreHttpTransportPool": "a target runtime HTTP transport pool is built per session or per turn",
}
LOCAL_ONLY: dict[str, str] = {}
TARGET_ONLY: dict[str, str] = {
    "TargetRuntimeHost": "the target runtime host is built per channel or session",
    "TargetSessionStore": "the target session store is built per channel or session",
    "LocalSessionManager": "the target session manager is built per channel or session",
}
TARGET_OPTIONAL = ("PluginPackageStore", "MCPStdioPool", "SharedReadStores")
LOCAL_HOST = "UnifiedHarnessSessionBackendHost"
PER_SESSION = shared.PER_SESSION
PER_AGENT = shared.PER_AGENT
LEAKABLE = (*PER_SESSION, *PER_AGENT, LOCAL_HOST, "LocalSessionRecord")


@dataclass(frozen=True)
class Expectation:
    cls: str
    low: int
    high: int
    why: str

    def violation(self, count: int, where: str) -> str | None:
        if self.low <= count <= self.high:
            return None
        wanted = str(self.low) if self.low == self.high else f"{self.low}..{self.high}"
        if count == 0:
            return (
                f"{where}: {self.cls} has 0 live instance(s), expected {wanted} "
                "(not found: renamed, or missing from shared_probe.TRACKED_CLASSES?)"
            )
        return f"{where}: {self.cls} has {count} live instance(s), expected {wanted} ({self.why})"


def expectations(
    runtime: str, sessions: int, subagents: int = 0, *, open_sessions: bool = True
) -> list[Expectation]:
    """What the live class counts must be with ``sessions`` open sessions (none after close)."""
    target = runtime == "target"
    wanted = [Expectation(cls, 1, 1, why) for cls, why in SINGLETONS.items()]
    if not open_sessions:
        wanted += [Expectation(cls, 0, 1, why) for cls, why in LAZY_SINGLETONS.items()]
        wanted += [
            Expectation(cls, 0, int(target), why)
            for cls, why in TARGET_LAZY_SINGLETONS.items()
        ]
        wanted += [
            Expectation(cls, 0, 0, "a closed session's state is still held")
            for cls in LEAKABLE
        ]
        return wanted
    for cls, why in LAZY_SINGLETONS.items():
        optional = target and cls in TARGET_OPTIONAL
        wanted.append(Expectation(cls, 0 if optional else 1, 1, why))
    for cls, why in {**TARGET_ONLY, **TARGET_LAZY_SINGLETONS}.items():
        wanted.append(Expectation(cls, int(target), int(target), why))
    for cls, why in LOCAL_ONLY.items():
        wanted.append(Expectation(cls, int(not target), int(not target), why))
    hosts = 0 if target else sessions
    wanted.append(
        Expectation(
            LOCAL_HOST, int(not target), hosts, "at most one local host per channel"
        )
    )
    wanted += [
        Expectation(cls, sessions, sessions, "one per session") for cls in PER_SESSION
    ]
    agents = sessions * (1 + subagents)
    wanted += [
        Expectation(cls, sessions, agents, "one per root plus at most one per subagent")
        for cls in PER_AGENT
    ]
    return wanted


def check_snapshot(
    snapshot: dict[str, Any],
    *,
    runtime: str,
    sessions: int,
    subagents: int = 0,
    where: str,
    open_sessions: bool = True,
) -> list[str]:
    counts: dict[str, int] = snapshot.get("class_counts", {})
    found = (
        e.violation(counts.get(e.cls, 0), where)
        for e in expectations(runtime, sessions, subagents, open_sessions=open_sessions)
    )
    return [message for message in found if message is not None]


def check_mcp_processes(
    snapshot: dict[str, Any], servers: int, where: str
) -> list[str]:
    """One stdio process per distinct server config, however many sessions use it."""
    by_server: dict[str, int] = snapshot.get("os_tree", {}).get("mcp_processes", {})
    problems = [
        f"{where}: {name} runs {by_server.get(name, 0)} stdio process(es), expected 1 "
        "(sessions with the same MCP config must share one process)"
        for name in (f"fake_mcp_{i}" for i in range(1, servers + 1))
        if by_server.get(name, 0) != 1
    ]
    if extra := sorted(
        set(by_server) - {f"fake_mcp_{i}" for i in range(1, servers + 1)}
    ):
        problems.append(f"{where}: unexpected stdio process(es) for {extra}")
    return problems


def check_report(report: dict[str, Any]) -> list[str]:
    """Every violation of every ok scenario of one ``shared.run_variant`` report."""
    runtime = report.get("runtime", "local")
    problems: list[str] = []
    for name, scenario in report.get("scenarios", {}).items():
        if scenario.get("status") != "ok" or name in shared.OPT_IN_SCENARIOS:
            continue
        subagents = int(scenario.get("subagents", 0))
        servers = int(scenario.get("mcp_servers", 0)) if name == "stdio_mcp" else 0
        for sessions in scenario["counts"]:
            where = f"[{runtime}/{name}/{sessions}_sessions]"
            snapshot = scenario["snapshots"][f"{sessions}_sessions"]
            problems += check_snapshot(
                snapshot,
                runtime=runtime,
                sessions=sessions,
                subagents=subagents,
                where=where,
            )
            if servers:
                problems += check_mcp_processes(snapshot, servers, where)
        closed = scenario["snapshots"]["after_close"]
        where = f"[{runtime}/{name}/after_close]"
        problems += check_snapshot(
            closed, runtime=runtime, sessions=0, where=where, open_sessions=False
        )
        leftover = closed.get("os_tree", {}).get("mcp_processes", {})
        if servers:
            problems += [
                f"{where}: {server} still runs {count} stdio process(es) after every "
                "session closed"
                for server, count in leftover.items()
            ]
    return problems
