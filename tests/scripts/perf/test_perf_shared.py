from __future__ import annotations

import asyncio
import json
from pathlib import Path
import stat
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from typing import Any

import pytest

from scripts.perf import __main__ as perf_main, shared, shared_budget, shared_probe
from scripts.perf.client import AppServer
from scripts.perf.launch import Launcher, Variant


def test_parse_ps_tree_with_comm_sums_root_and_descendants() -> None:
    ps_out = (
        "  100     1 102400 /usr/bin/python3\n"
        "  200   100  20480 /usr/bin/python3\n"
        "  201   100  10240 /bin/vibe-background\n"
        "  300   200   5120 /usr/bin/node\n"
        "  999     1  50000 /usr/bin/other\n"
    )

    tree = shared.parse_ps_tree_with_comm(ps_out, 100)

    assert tree["root_rss_mib"] == 100.0
    assert tree["descendant_rss_mib"] == 35.0
    assert tree["tree_rss_mib"] == 135.0
    assert tree["live_children"] == 3
    assert tree["descendants_by_comm"] == {
        "python3": 1,
        "vibe-background": 1,
        "node": 1,
    }


def test_failed_or_missing_ps_tree_reports_unknown_instead_of_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing = shared.parse_ps_tree_with_comm("  200 100 4096 /bin/child\n", 100)
    assert missing["root_rss_mib"] is None
    assert missing["descendant_rss_mib"] is None
    assert missing["tree_rss_mib"] is None
    assert missing["live_children"] is None

    def fail_run(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("ps failed")

    monkeypatch.setattr(shared.subprocess, "run", fail_run)
    failed = shared.sample_os_tree(100)
    assert failed["live_children"] is None
    assert failed["descendant_rss_mib"] is None

    snap = _make_snap(fp=100.0, rss=110.0)
    snap["os_tree"] = failed
    sc = shared.finalize_scenario(
        name="empty",
        counts=(1,),
        snapshots={"0_sessions": snap, "1_sessions": snap, "after_close": snap},
        step_walls={"1_sessions": 0.1},
    )
    assert sc["summary"]["peak_live_children"] is None
    assert sc["summary"]["post_close_live_children"] is None
    md = shared.render_run_markdown({
        "variant": "test",
        "sha": "a" * 40,
        "traced": False,
        "scenarios": {"empty": sc},
    })
    row = next(line for line in md.splitlines() if line.startswith("| `after_close`"))
    assert row.split(" | ")[4] == "–"


def test_parse_lsof_fds_counts_only_numeric_fds_by_type() -> None:
    lsof_out = (
        "p123\n"
        "fcwd\ntDIR\n"
        "ftxt\ntREG\n"
        "f0\ntCHR\n"
        "f1\ntPIPE\n"
        "f2\ntPIPE\n"
        "f5\ntREG\n"
        "f6\ntIPv4\n"
    )

    total, by_type = shared.parse_lsof_fds(lsof_out)

    assert total == 5
    assert by_type == {"CHR": 1, "PIPE": 2, "REG": 1, "IPv4": 1}


def test_parse_lsof_fds_leaves_out_the_named_file() -> None:
    lsof_out = (
        "p123\nf3\ntREG\nn/tmp/a\nf4\ntFIFO\nn/tmp/probe/doorbell\nf5\ntPIPE\nn->0x1\n"
    )

    total, by_type = shared.parse_lsof_fds(lsof_out, leave_out="/tmp/probe/doorbell")

    assert total == 2
    assert by_type == {"PIPE": 1, "REG": 1}


@pytest.mark.parametrize(
    ("target", "kind"),
    [
        ("pipe:[12345]", "PIPE"),
        ("socket:[999]", "SOCKET"),
        ("anon_inode:[eventpoll]", "ANON"),
        ("/tmp/session.lock", "REG"),
        ("something-else", "OTHER"),
    ],
)
def test_classify_linux_fd_target(target: str, kind: str) -> None:
    assert shared.classify_linux_fd_target(target) == kind


@pytest.mark.timeout(30)
def test_fake_mcp_stdio_round_trip() -> None:
    mcp_script = Path(shared.__file__).with_name("fake_mcp.py")
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "demo_echo", "arguments": {"text": "hello"}},
        },
        {"jsonrpc": "2.0", "id": 4, "method": "ping", "params": {}},
    ]
    proc = subprocess.run(
        [sys.executable, str(mcp_script), "demo"],
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )

    responses = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    assert [r["id"] for r in responses] == [1, 2, 3, 4]
    assert responses[0]["result"]["serverInfo"]["name"] == "demo"
    assert responses[1]["result"]["tools"][0]["name"] == "demo_echo"
    assert responses[2]["result"]["content"] == [{"type": "text", "text": "hello"}]
    assert responses[3]["result"] == {}


_PROBE_SCRIPT = """
import asyncio, json, sys
from pathlib import Path
sys.path.insert(0, {perf!r})
import shared_probe

class HarnessProcess:
    pass

probe = shared_probe.SharedProbe(traced={traced!r})
probe.install()
before_imports = ("httpx" in sys.modules, "httpx2" in sys.modules)
s1 = probe.take_snapshot()
kept = [HarnessProcess() for _ in range(3)]
import httpx
with httpx.Client():
    pass
s2 = probe.take_snapshot()
print(json.dumps({{
    "before_imports": list(before_imports),
    "s1": s1,
    "s2": s2,
    "kept": len(kept),
}}))
"""


@pytest.mark.parametrize("traced", [False, True])
@pytest.mark.timeout(60)
def test_shared_probe_collects_light_and_traced_snapshots(
    tmp_path: Path, traced: bool
) -> None:
    script = tmp_path / f"probe_{traced}.py"
    script.write_text(
        textwrap.dedent(_PROBE_SCRIPT).format(
            perf=str(Path(shared_probe.__file__).parent), traced=traced
        )
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    data = json.loads(result.stdout)
    assert data["before_imports"] == [False, False]
    s1, s2 = data["s1"], data["s2"]
    assert s2["class_counts"].get("HarnessProcess", 0) >= 3
    assert s2["http_client_creations"].get("httpx.Client") == 1
    assert s2["gc_objects"] > 0
    assert s2["cpu_total_s"] >= s1["cpu_total_s"]
    if traced:
        assert s1["traced_mib"] == 0.0
        assert s2["traced_mib"] > 0.0
        assert isinstance(s2["top_traced_diff_prev"], list)
    else:
        assert s1["traced_mib"] is None
        assert s2["traced_mib"] is None
        assert s2["top_traced_diff_prev"] == []


_READ_STORES_PROBE_SCRIPT = """
import json, sys
sys.path.insert(0, {perf!r})
import shared_probe

class SharedReadStores:
    def __init__(self, count, size):
        self.count, self.size = count, size
    def __len__(self):
        return self.count
    def retained_bytes(self):
        return self.size

probe = shared_probe.SharedProbe()
none = probe.take_snapshot()
kept = [SharedReadStores(2, 300), SharedReadStores(1, 40)]
print(json.dumps({{"none": none, "some": probe.take_snapshot(), "kept": len(kept)}}))
"""


@pytest.mark.timeout(60)
def test_shared_probe_reports_what_the_read_store_pools_hold(tmp_path: Path) -> None:
    script = tmp_path / "probe_read_stores.py"
    script.write_text(
        _READ_STORES_PROBE_SCRIPT.format(perf=str(Path(shared_probe.__file__).parent))
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    data = json.loads(result.stdout)
    assert data["none"]["read_stores"] == {"count": 0, "bytes": 0}
    assert data["some"]["read_stores"] == {"count": 3, "bytes": 340}


def _make_snap(
    *,
    fp: float,
    rss: float,
    desc_rss: float = 0.0,
    children: int = 0,
    threads: int = 10,
    fds: int = 14,
    gc_objects: int = 30000,
    gc_ms: float = 10.0,
    cpu_s: float = 1.0,
    http: dict[str, int] | None = None,
    classes: dict[str, int] | None = None,
    traced_mib: float | None = None,
    top_diff: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "phys_footprint_mib": fp,
        "resident_mib": rss,
        "gc_objects": gc_objects,
        "gc_collect_ms": gc_ms,
        "cpu_total_s": cpu_s,
        "threads": threads,
        "open_fds": fds,
        "open_fd_types": {"REG": fds},
        "http_client_creations": http or {},
        "class_counts": classes or {},
        "traced_mib": traced_mib,
        "traced_peak_mib": traced_mib,
        "top_traced_diff_prev": top_diff or [],
        "top_traced_diff_base": top_diff or [],
        "os_tree": {
            "root_rss_mib": rss,
            "descendant_rss_mib": desc_rss,
            "tree_rss_mib": round(rss + desc_rss, 2),
            "live_children": children,
            "descendants_by_comm": {"python": children} if children else {},
        },
    }


def _sample_report(
    label: str, *, fp20: float, http20: int, children10: int = 30, traced: bool = False
) -> dict[str, Any]:
    s0 = _make_snap(fp=100.0, rss=110.0, cpu_s=1.0, traced_mib=0.0 if traced else None)
    s1 = _make_snap(
        fp=120.0,
        rss=130.0,
        threads=12,
        fds=16,
        gc_objects=40000,
        cpu_s=1.5,
        http={"httpx2.AsyncClient": 1},
        classes={"HarnessProcess": 2, "SessionConfigCache": 4},
        traced_mib=10.0 if traced else None,
    )
    s10 = _make_snap(
        fp=150.0,
        rss=160.0,
        threads=21,
        fds=25,
        gc_objects=90000,
        cpu_s=2.5,
        http={"httpx2.AsyncClient": 10},
        classes={"HarnessProcess": 11, "SessionConfigCache": 22},
        traced_mib=25.0 if traced else None,
    )
    s20 = _make_snap(
        fp=fp20,
        rss=fp20 + 10.0,
        threads=31,
        fds=35,
        gc_objects=150000,
        gc_ms=45.0,
        cpu_s=3.5,
        http={"httpx2.AsyncClient": http20},
        classes={"HarnessProcess": 21, "SessionConfigCache": 42},
        traced_mib=45.0 if traced else None,
        top_diff=[{"loc": "foo.py:10", "size_diff_kib": 123.4, "count_diff": 50}]
        if traced
        else [],
    )
    post = _make_snap(
        fp=fp20 - 10.0,
        rss=fp20,
        threads=10,
        fds=14,
        gc_objects=45000,
        cpu_s=3.6,
        http={"httpx2.AsyncClient": http20},
        traced_mib=5.0 if traced else None,
    )
    empty_sc = shared.finalize_scenario(
        name="empty",
        counts=(1, 10, 20),
        snapshots={
            "0_sessions": s0,
            "1_sessions": s1,
            "10_sessions": s10,
            "20_sessions": s20,
            "after_close": post,
        },
        step_walls={"1_sessions": 0.4, "10_sessions": 1.8, "20_sessions": 2.0},
    )
    mcp_sc = shared.finalize_scenario(
        name="stdio_mcp",
        counts=(1, 10),
        snapshots={
            "0_sessions": s0,
            "1_sessions": _make_snap(fp=130.0, rss=140.0, desc_rss=60.0, children=3),
            "10_sessions": _make_snap(
                fp=180.0,
                rss=190.0,
                desc_rss=children10 * 20.0,
                children=children10,
                fds=20 + children10 * 3,
                http={"httpx2.AsyncClient": http20},
                classes={"MCPStdioPool": 10},
            ),
            "after_close": _make_snap(fp=150.0, rss=160.0, children=0, fds=14),
        },
        step_walls={"1_sessions": 0.5, "10_sessions": 3.0},
    )
    return {
        "variant": label,
        "runtime": "local",
        "sha": "a" * 40,
        "traced": traced,
        "scenarios": {"empty": empty_sc, "stdio_mcp": mcp_sc},
    }


def test_finalize_scenario_computes_steady_state_deltas() -> None:
    report = _sample_report("base@local", fp20=180.0, http20=20, traced=True)
    summary = report["scenarios"]["empty"]["summary"]

    assert summary["peak_sessions"] == 20
    assert summary["peak_phys_footprint_mib"] == 180.0
    assert summary["steady_phys_footprint_mib_per_session"] == 3.0
    assert summary["steady_cpu_ms_per_session"] == 100.0
    assert summary["steady_wall_ms_per_session"] == 200.0
    assert summary["total_http_clients"] == 20
    assert summary["steady_traced_kib_per_session"] == 2048.0


def test_finalize_scenario_reports_the_bytes_each_session_keeps() -> None:
    def snap(bytes_total: int) -> dict[str, Any]:
        return {
            **_make_snap(fp=100.0, rss=110.0),
            "bytes_total": bytes_total,
            "chunk_body_pool_bytes": bytes_total // 10,
        }

    scenario = shared.finalize_scenario(
        name="history",
        counts=(1, 3),
        snapshots={
            "0_sessions": snap(1_000_000),
            "1_sessions": snap(1_500_000),
            "3_sessions": snap(2_700_000),
            "after_close": snap(1_100_000),
        },
        step_walls={"1_sessions": 0.1, "3_sessions": 0.2},
    )

    assert scenario["summary"]["steady_bytes_per_session"] == 600_000
    assert scenario["summary"]["post_close_bytes"] == 100_000
    assert scenario["summary"]["post_close_chunk_body_bytes"] == 110_000


_BYTES_PROBE_SCRIPT = """
import json, sys
sys.path.insert(0, {perf!r})
import shared_probe

probe = shared_probe.SharedProbe(count_bytes=True)
before = probe.take_snapshot()
class Slotted:
    __slots__ = ("payload",)
    def __init__(self):
        self.payload = bytes(11_000)

kept = [
    {{"body": bytes(50_000)}},
    (bytes(7_000), "x"),
    [bytes(3_000)],
    Slotted(),
    {{"outer": {{"inner": bytes(9_000)}}}},
]
after = probe.take_snapshot()
print(json.dumps({{"before": before, "after": after, "kept": len(kept)}}))
"""


@pytest.mark.timeout(60)
def test_shared_probe_counts_the_bytes_objects_the_process_holds(
    tmp_path: Path,
) -> None:
    script = tmp_path / "probe_bytes.py"
    script.write_text(
        _BYTES_PROBE_SCRIPT.format(perf=str(Path(shared_probe.__file__).parent))
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    data = json.loads(result.stdout)
    assert data["after"]["bytes_total"] - data["before"]["bytes_total"] == 80_000


_POOL_PROBE_SCRIPT = """
import gc, json, sys, types
sys.path.insert(0, {perf!r})
import shared_probe
from collections import OrderedDict

class Pool:
    def __init__(self):
        self._bodies = OrderedDict()
    @property
    def size(self):
        return sum(len(body) for body in self._bodies.values())

storage = types.ModuleType("mistralai_vibe_local_harness.vibe._storage")
storage._CHUNK_BODIES = Pool()
sys.modules[storage.__name__] = storage
if {freeze!r}:
    gc.freeze()

probe = shared_probe.SharedProbe(count_bytes=True)
before = probe.take_snapshot()
storage._CHUNK_BODIES._bodies[(1, "a")] = bytes(1_000_000)
after = probe.take_snapshot()
print(json.dumps({{"before": before, "after": after}}))
"""


@pytest.mark.timeout(60)
@pytest.mark.parametrize("freeze", [True, False])
def test_shared_probe_counts_the_chunk_body_pool_once_even_after_gc_freeze(
    tmp_path: Path, freeze: bool
) -> None:
    script = tmp_path / "probe_pool.py"
    script.write_text(
        _POOL_PROBE_SCRIPT.format(
            perf=str(Path(shared_probe.__file__).parent), freeze=freeze
        )
    )

    result = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    data = json.loads(result.stdout)
    assert data["after"]["bytes_total"] - data["before"]["bytes_total"] == 1_000_000
    assert data["after"]["chunk_body_pool_bytes"] == 1_000_000
    assert data["before"]["chunk_body_pool_bytes"] == 0


def test_render_run_and_compare_markdown_show_deltas_and_retainers() -> None:
    base = _sample_report("base@local", fp20=200.0, http20=20, children10=30)
    head = _sample_report("head@local", fp20=160.0, http20=2, children10=3)
    traced = _sample_report("traced@local", fp20=200.0, http20=20, traced=True)
    traced["scenarios"]["stdio_mcp"] = {
        "status": "skipped",
        "skip_reason": "target runtime does not support stdio MCP servers yet",
    }

    run_md = shared.render_run_markdown(traced)
    assert "### Scenario: `empty`" in run_md
    assert "foo.py:10" in run_md
    assert "SessionConfigCache" in run_md
    assert "Skipped: target runtime does not support stdio MCP servers yet" in run_md

    cmp_md = shared.render_compare_markdown(base, head)
    assert "## Compare: `base@local` vs `head@local`" in cmp_md
    assert "-90%" in cmp_md
    assert "✅" in cmp_md
    assert "peak live children" in cmp_md


def test_cli_parser_accepts_shared_run_and_compare() -> None:
    parser = perf_main.build_parser()

    run_args = parser.parse_args([
        "shared",
        "run",
        ".@target",
        "--scenarios",
        "empty,history",
        "--turns",
        "5",
        "--counts",
        "1,2",
        "--traced",
    ])
    assert run_args.command == "shared"
    assert run_args.shared_command == "run"
    assert run_args.variant == ".@target"
    assert run_args.scenarios == "empty,history"
    assert run_args.turns == 5
    assert run_args.counts == "1,2"
    assert run_args.traced is True

    cmp_args = parser.parse_args([
        "shared",
        "compare",
        "origin/main@local",
        ".@local",
        "--scenarios",
        "empty",
    ])
    assert cmp_args.command == "shared"
    assert cmp_args.shared_command == "compare"
    assert cmp_args.a == "origin/main@local"
    assert cmp_args.b == ".@local"


def test_run_variant_skips_stdio_mcp_on_target_and_cleans_readonly_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_homes: list[Path] = []

    async def fake_empty(
        launcher: Launcher,
        workdir: Path,
        spec: shared.SharedSpec,
        *,
        scratch_root: Path,
    ) -> dict[str, Any]:
        ro_dir = scratch_root / "vibe_home" / "plugins" / "ro"
        ro_dir.mkdir(parents=True)
        ro_file = ro_dir / "manifest.json"
        ro_file.write_text("{}")
        ro_file.chmod(stat.S_IRUSR)
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR)
        seen_homes.append(scratch_root)
        return _sample_report(launcher.variant.label, fp20=180.0, http20=2)[
            "scenarios"
        ]["empty"]

    monkeypatch.setattr(shared, "run_scenario_empty", fake_empty)
    launcher = Launcher(Variant.parse(".@target"), tmp_path, "b" * 40)
    spec = shared.SharedSpec(
        scenarios=("empty", "stdio_mcp"), counts=(1, 2), mcp_counts=(1, 2), turns=2
    )

    result = asyncio.run(shared.run_variant(launcher, spec))

    assert result["runtime"] == "target"
    assert result["scenarios"]["empty"]["status"] == "ok"
    assert result["scenarios"]["stdio_mcp"]["status"] == "skipped"
    assert seen_homes and not seen_homes[0].exists()


def test_shared_fake_model_streams_text_and_mcp_tool_calls() -> None:
    async def exercise() -> tuple[str, str]:
        model = shared.SharedFakeModel(mcp_tool_calls=("fake_mcp_1", "fake_mcp_2"))
        port = await model.start()
        try:

            async def post(text: str) -> str:
                body = json.dumps({
                    "messages": [{"role": "user", "content": text}],
                    "stream": True,
                }).encode()
                req = (
                    b"POST /v1/chat/completions HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    + f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + body
                )
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.write(req)
                await writer.drain()
                raw = await reader.readuntil(b"0\r\n\r\n")
                writer.close()
                await writer.wait_closed()
                return raw.decode("utf-8", errors="replace")

            normal = await post("Hello session 1")
            mcp = await post("CALL_MCPS session 1")
            return normal, mcp
        finally:
            await model.close()

    normal, mcp = asyncio.run(exercise())
    assert "Turn response #1." in normal
    assert "data: [DONE]" in normal
    assert "run_typescript" in mcp
    assert "tools.mcp_fake_mcp_1.fake_mcp_1_echo" in mcp
    assert "tools.mcp_fake_mcp_2.fake_mcp_2_echo" in mcp


def test_scenario_history_orchestration_with_stub_driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "SETTLE_DELAY_S", 0.0)
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)

    class StubApp:
        def __init__(self) -> None:
            self._ch = 1
            self.requests: list[tuple[str, str, dict[str, Any]]] = []
            self.closed_channels: list[str] = []
            self.stopped = False
            self.reads_held = 0

        def new_channel(self) -> str:
            self._ch += 1
            return str(self._ch)

        async def request(
            self, channel: str, method: str, params: dict[str, Any], **_kw: Any
        ) -> dict[str, Any]:
            self.requests.append((channel, method, params))
            if method == "session/read":
                self.reads_held = 2
            elif method == "session/resume":
                self.reads_held = 0
            if method == "session/start":
                return {"state": {"session": {"id": f"sess-{channel}"}}}
            return {}

        async def stop(self, **_kw: Any) -> None:
            self.stopped = True

    class StubDriver:
        def __init__(self, *, probed: bool) -> None:
            self.app = StubApp()
            self.probed = probed
            self.turns: list[tuple[str, str]] = []
            self.snap_calls = 0

        async def init_channel(self, channel: str) -> None:
            pass

        async def close_channel(self, channel: str) -> None:
            self.app.closed_channels.append(channel)

        async def run_turn(self, channel: str, session_id: str, text: str) -> None:
            self.turns.append((session_id, text))

        async def snapshot(self) -> dict[str, Any]:
            self.snap_calls += 1
            snap = _make_snap(
                fp=100.0 + self.snap_calls * 10.0,
                rss=110.0 + self.snap_calls * 10.0,
                cpu_s=float(self.snap_calls),
            )
            snap["read_stores"] = {
                "count": self.app.reads_held,
                "bytes": 2048 * self.app.reads_held,
            }
            return snap

    drivers: list[StubDriver] = []

    async def fake_spawn(
        _launcher: Launcher,
        _home: Path,
        _workdir: Path,
        _stderr: Path,
        *,
        control_dir: Path | None,
        traced: bool,
        count_bytes: bool = False,
    ) -> StubDriver:
        drv = StubDriver(probed=control_dir is not None)
        drivers.append(drv)
        return drv

    monkeypatch.setattr(shared, "_spawn_driver", fake_spawn)
    launcher = Launcher(Variant.parse(".@local"), tmp_path, "c" * 40)
    spec = shared.SharedSpec(scenarios=("history",), counts=(1, 2), turns=2)
    workdir = tmp_path / "repo"
    workdir.mkdir()

    res = asyncio.run(
        shared.run_scenario_history(
            launcher, workdir, spec, scratch_root=tmp_path / "run_hist"
        )
    )

    assert len(drivers) == 2
    assert not drivers[0].probed and drivers[1].probed
    assert len(drivers[0].turns) == 4
    resumed_ids = [
        params["sessionId"]
        for _, method, params in drivers[1].app.requests
        if method == "session/resume"
    ]
    viewed_ids = [
        params["sessionId"]
        for _, method, params in drivers[1].app.requests
        if method == "session/read"
    ]
    assert viewed_ids == ["sess-2", "sess-3"]
    assert resumed_ids == ["sess-2", "sess-3", "sess-2", "sess-3"]
    assert res["status"] == "ok"
    assert res["turns"] == 2
    assert set(res["snapshots"]) == {
        "0_sessions",
        "1_sessions",
        "2_sessions",
        "after_close",
        "after_views",
        "after_views_closed",
    }
    assert res["snapshots"]["after_views"]["read_stores"]["count"] == 2
    assert res["summary"]["post_close_read_store_bytes"] == 0
    assert drivers[0].app.stopped and drivers[1].app.stopped


def test_the_target_history_scenario_views_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "SETTLE_DELAY_S", 0.0)
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)
    requests: list[str] = []

    class StubApp:
        def __init__(self) -> None:
            self._ch = 1

        def new_channel(self) -> str:
            self._ch += 1
            return str(self._ch)

        async def request(
            self, channel: str, method: str, params: dict[str, Any], **_kw: Any
        ) -> dict[str, Any]:
            requests.append(method)
            if method == "session/start":
                return {"state": {"session": {"id": f"sess-{channel}"}}}
            return {}

        async def stop(self, **_kw: Any) -> None:
            pass

    class StubDriver:
        def __init__(self) -> None:
            self.app = StubApp()
            self.snap_calls = 0

        async def init_channel(self, channel: str) -> None:
            pass

        async def close_channel(self, channel: str) -> None:
            pass

        async def run_turn(self, channel: str, session_id: str, text: str) -> None:
            pass

        async def snapshot(self) -> dict[str, Any]:
            self.snap_calls += 1
            return _make_snap(fp=100.0, rss=110.0, cpu_s=float(self.snap_calls))

    async def fake_spawn(*_args: Any, **_kwargs: Any) -> StubDriver:
        return StubDriver()

    monkeypatch.setattr(shared, "_spawn_driver", fake_spawn)
    launcher = Launcher(Variant.parse(".@target"), tmp_path, "c" * 40)
    spec = shared.SharedSpec(scenarios=("history",), counts=(1, 2), turns=2)
    workdir = tmp_path / "repo"
    workdir.mkdir()

    res = asyncio.run(
        shared.run_scenario_history(
            launcher, workdir, spec, scratch_root=tmp_path / "run_hist"
        )
    )

    assert "session/read" not in requests
    assert set(res["snapshots"]) == {
        "0_sessions",
        "1_sessions",
        "2_sessions",
        "after_close",
    }
    assert "post_close_read_store_bytes" not in res["summary"]


def test_the_first_send_scenario_sends_a_turn_to_each_session_it_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared, "SETTLE_DELAY_S", 0.0)
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)
    events: list[tuple[str, str]] = []

    class StubApp:
        def __init__(self) -> None:
            self._ch = 1

        def new_channel(self) -> str:
            self._ch += 1
            return str(self._ch)

        async def request(
            self, channel: str, method: str, params: dict[str, Any], **_kw: Any
        ) -> dict[str, Any]:
            events.append((method, str(params.get("sessionId", ""))))
            if method == "session/start":
                return {"state": {"session": {"id": f"sess-{channel}"}}}
            return {}

        async def stop(self, **_kw: Any) -> None:
            pass

    class StubDriver:
        def __init__(self) -> None:
            self.app = StubApp()
            self.snap_calls = 0

        async def init_channel(self, channel: str) -> None:
            pass

        async def close_channel(self, channel: str) -> None:
            pass

        async def run_turn(self, channel: str, session_id: str, text: str) -> None:
            events.append(("turn", session_id))

        async def snapshot(self) -> dict[str, Any]:
            self.snap_calls += 1
            return _make_snap(fp=100.0, rss=110.0, cpu_s=float(self.snap_calls))

    probed_with_bytes: list[bool] = []

    async def fake_spawn(*_args: Any, **kwargs: Any) -> StubDriver:
        if kwargs["control_dir"] is not None:
            probed_with_bytes.append(kwargs.get("count_bytes", False))
        return StubDriver()

    monkeypatch.setattr(shared, "_spawn_driver", fake_spawn)
    launcher = Launcher(Variant.parse(".@local"), tmp_path, "c" * 40)
    spec = shared.SharedSpec(scenarios=("first_send",), counts=(1, 2), turns=1)
    workdir = tmp_path / "repo"
    workdir.mkdir()

    res = asyncio.run(
        shared.run_scenario_first_send(
            launcher, workdir, spec, scratch_root=tmp_path / "run_first_send"
        )
    )

    after_populate = events[events.index(("session/resume", "sess-2")) :]
    assert [e for e in after_populate if e[0] in {"session/resume", "turn"}] == [
        ("session/resume", "sess-2"),
        ("turn", "sess-2"),
        ("session/resume", "sess-3"),
        ("turn", "sess-3"),
    ]
    assert probed_with_bytes == [True]
    assert res["name"] == "first_send"
    assert res["status"] == "ok"
    assert "session/read" not in {method for method, _ in events}
    assert set(res["snapshots"]) == {
        "0_sessions",
        "1_sessions",
        "2_sessions",
        "after_close",
    }
    assert "post_close_read_store_bytes" not in res["summary"]


def test_run_variant_skips_the_local_only_first_send_scenario_on_target(
    tmp_path: Path,
) -> None:
    launcher = Launcher(Variant.parse(".@target"), tmp_path, "b" * 40)
    spec = shared.SharedSpec(scenarios=("first_send",), counts=(1, 2), turns=2)

    result = asyncio.run(shared.run_variant(launcher, spec))

    assert result["scenarios"]["first_send"]["status"] == "skipped"


def test_only_the_scenarios_that_guard_the_bytes_a_session_keeps_get_that_budget() -> (
    None
):
    first_send = _sample_report("a@local", fp20=180.0, http20=1)
    for name in ("empty", "first_send"):
        first_send["scenarios"][name] = {
            **first_send["scenarios"]["empty"],
            "summary": {
                "steady_bytes_per_session": 5,
                "post_close_chunk_body_bytes": 0,
                "total_http_clients": 1,
            },
            "counts": [1, 3],
        }

    limits = shared_budget.updated([first_send])["local"]

    assert limits["first_send"]["steady_bytes_per_session"] == 1 << 20
    assert limits["first_send"]["post_close_chunk_body_bytes"] == 0
    assert "steady_bytes_per_session" not in limits["empty"]
    assert "post_close_chunk_body_bytes" not in limits["empty"]


def test_a_padded_history_turn_carries_a_distinct_padding_of_the_promised_size() -> (
    None
):
    plain = shared.history_prompt(1, 1)
    first = shared.history_prompt(1, 1, padded=True)
    other = shared.history_prompt(1, 2, padded=True)

    assert plain == "Session 1 turn 1: summarize shared resource pooling."
    assert first.startswith(plain)
    assert len(first) >= shared.HISTORY_TURN_PADDING_BYTES
    assert first == shared.history_prompt(1, 1, padded=True)
    assert first[len(plain) :] != other[len(plain) :]


def test_the_first_send_history_is_big_enough_for_its_bytes_budget_to_catch_a_twin() -> (
    None
):
    budget = shared_budget.load()["runtimes"]["local"]["first_send"][
        "steady_bytes_per_session"
    ]
    turns = shared_budget.load()["runtimes"]["local"]["first_send"]["turns"]

    # The history is held twice by a store that keeps its encoded chunks: as the
    # checkpoint's messages and as the projection's entries.
    twin = 2 * shared.HISTORY_TURN_PADDING_BYTES * turns

    assert twin >= 1.5 * budget


def test_delta_cell_handles_zero_to_negative_as_improvement() -> None:
    assert shared._delta_cell(0, 0, 0.05) == ("0%", "≈")
    assert shared._delta_cell(0, -1.5, 0.05) == ("-∞", "✅")
    assert shared._delta_cell(0, 1.5, 0.05) == ("+∞", "🔺")


def test_shared_spec_rejects_non_positive_turns_or_mcp_servers() -> None:
    with pytest.raises(ValueError, match="turns"):
        shared.SharedSpec(turns=0)
    with pytest.raises(ValueError, match="mcp_servers"):
        shared.SharedSpec(mcp_servers=0)


@pytest.mark.parametrize(("sessions", "cap"), [(2, 2), (2, 3), (4, 0)])
def test_shared_spec_rejects_a_resident_cap_that_releases_nothing(
    sessions: int, cap: int
) -> None:
    with pytest.raises(ValueError, match="resident_cap"):
        shared.SharedSpec(resident_sessions=sessions, resident_cap=cap)


def test_shared_fake_model_reuses_keepalive_connection_and_supports_non_streaming() -> (
    None
):
    async def exercise() -> tuple[str, str]:
        model = shared.SharedFakeModel()
        port = await model.start()
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                # Request 1: omitted stream defaults to non-streaming JSON on keep-alive
                b1 = json.dumps({
                    "messages": [{"role": "user", "content": "hi"}]
                }).encode()
                writer.write(
                    b"POST /v1/chat/completions HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    + f"Content-Length: {len(b1)}\r\n\r\n".encode()
                    + b1
                )
                await writer.drain()
                h1 = await reader.readuntil(b"\r\n\r\n")
                cl = next(
                    int(line.split(b":", 1)[1].strip())
                    for line in h1.splitlines()
                    if line.lower().startswith(b"content-length:")
                )
                resp1 = (await reader.readexactly(cl)).decode()

                # Request 2 on the SAME TCP connection (keep-alive): streaming SSE
                b2 = json.dumps({
                    "messages": [{"role": "user", "content": "hi again"}],
                    "stream": True,
                }).encode()
                writer.write(
                    b"POST /v1/chat/completions HTTP/1.1\r\n"
                    b"Host: 127.0.0.1\r\n"
                    + f"Content-Length: {len(b2)}\r\n\r\n".encode()
                    + b2
                )
                await writer.drain()
                await reader.readuntil(b"\r\n\r\n")
                resp2 = (await reader.readuntil(b"0\r\n\r\n")).decode()
                return resp1, resp2
            finally:
                writer.close()
                await writer.wait_closed()
        finally:
            await model.close()

    resp1, resp2 = asyncio.run(exercise())
    assert json.loads(resp1)["choices"][0]["message"]["content"].startswith(
        "Turn response #1."
    )
    assert "Turn response #2." in resp2
    assert "data: [DONE]" in resp2


def _run_isolated_probe(script: Path, body: str) -> None:
    perf_dir = str(Path(shared_probe.__file__).resolve().parent)
    script.write_text(
        f"import sys\nsys.path.insert(0, {perf_dir!r})\nimport shared_probe\n"
        + textwrap.dedent(body),
        encoding="utf-8",
    )
    # Isolate the heap; the child timeout allows cleanup before pytest's guard.
    subprocess.run([sys.executable, "-I", str(script)], check=True, timeout=45)


@pytest.mark.timeout(60)
def test_shared_probe_excludes_self_cpu_and_does_not_retain_raw_snapshots(
    tmp_path: Path,
) -> None:
    _run_isolated_probe(
        tmp_path / "probe_snapshot_retention.py",
        """
        probe = shared_probe.SharedProbe(traced=True)
        s1 = probe.take_snapshot()
        kept = ["x" * 1024 for _ in range(200)]
        s2 = probe.take_snapshot()
        s3 = probe.take_snapshot()
        assert len(kept) == 200
        assert probe._probe_user_s >= 0.0
        assert s2["cpu_total_s"] >= s1["cpu_total_s"]
        assert s3["cpu_total_s"] >= s2["cpu_total_s"]
        assert s3["gc_objects"] - s2["gc_objects"] < 50_000
        assert isinstance(probe._base_stats, dict)
        for item in (*s2["top_traced_diff_prev"], *s3["top_traced_diff_prev"]):
            assert "shared_probe.py" not in item["loc"]
            assert "tracemalloc.py" not in item["loc"]
        """,
    )


@pytest.mark.timeout(60)
def test_the_probe_answers_only_when_its_doorbell_rings(tmp_path: Path) -> None:
    # A probe that polled its folder would spend CPU in the measured server while it idles.
    _run_isolated_probe(
        tmp_path / "probe_doorbell.py",
        """
        import time
        from pathlib import Path

        control = Path(CONTROL)
        control.mkdir()
        (control / "request-1.json").write_text("{}")
        shared_probe.serve_snapshots(shared_probe.SharedProbe(), control)

        def answered(name, within_s):
            deadline = time.monotonic() + within_s
            while time.monotonic() < deadline:
                if (control / name).exists():
                    return True
                time.sleep(0.01)
            return False

        assert answered("snapshot-1.json", 10.0)  # written before the probe started
        (control / "request-2.json").write_text("{}")
        assert not answered("snapshot-2.json", 0.5)
        shared_probe.ring(control)
        assert answered("snapshot-2.json", 10.0)
        """.replace("CONTROL", repr(str(tmp_path / "control"))),
    )


@pytest.mark.timeout(60)
def test_a_collect_only_request_reports_the_garbage_it_freed_and_walks_nothing(
    tmp_path: Path,
) -> None:
    _run_isolated_probe(
        tmp_path / "probe_collect_only.py",
        """
        import gc, json, time
        from pathlib import Path

        control = Path(CONTROL)
        control.mkdir()
        shared_probe.serve_snapshots(shared_probe.SharedProbe(), control)
        gc.disable()
        for _ in range(1000):
            node = []
            node.append(node)  # a cycle only a collection frees
        del node
        (control / "request-1.json").write_text(json.dumps({"collect_only": True}))
        shared_probe.ring(control)
        answer = control / "snapshot-1.json"
        deadline = time.monotonic() + 10
        while not answer.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        payload = json.loads(answer.read_text())

        assert payload["gc_unreachable"] >= 1000
        assert payload["gc_objects"] > 0
        assert "class_counts" not in payload
        assert isinstance(payload["heap_trimmed"], bool)
        """.replace("CONTROL", repr(str(tmp_path / "control"))),
    )


def test_the_free_heap_goes_back_through_malloc_trim_where_the_c_library_has_it() -> (
    None
):
    pads: list[int] = []
    glibc = SimpleNamespace(malloc_trim=pads.append)

    released = shared_probe.release_free_heap(lambda: glibc)

    assert released is True
    assert pads == [0]


def test_giving_the_free_heap_back_is_a_no_op_where_the_c_library_cannot() -> None:
    def no_glibc() -> Any:
        raise OSError("libc.so.6: cannot open shared object file")

    no_trim = SimpleNamespace()  # a C library with no malloc_trim (musl, macOS)

    assert shared_probe.release_free_heap(no_glibc) is False
    assert shared_probe.release_free_heap(lambda: no_trim) is False


@pytest.mark.timeout(60)
def test_the_probe_does_not_count_its_own_pipe_among_the_open_fds(
    tmp_path: Path,
) -> None:
    _run_isolated_probe(
        tmp_path / "probe_own_fds.py",
        """
        import time
        from pathlib import Path

        control = Path(CONTROL)
        control.mkdir()
        probe = shared_probe.SharedProbe()
        before = probe.take_snapshot()["open_fds"]
        shared_probe.serve_snapshots(probe, control)

        # The probe's first scan of its folder holds a directory fd for a moment.
        deadline = time.monotonic() + 5
        while (after := probe.take_snapshot()["open_fds"]) != before:
            assert time.monotonic() < deadline, (after, before)
            time.sleep(0.05)
        """.replace("CONTROL", repr(str(tmp_path / "control"))),
    )


@pytest.mark.timeout(60)
def test_a_driver_snapshot_wakes_the_probe(tmp_path: Path) -> None:
    # In a process of its own: a pytest worker opens and closes fds of its own meanwhile.
    vibe_dir = Path(shared.__file__).resolve().parents[2]
    script = tmp_path / "driver_snapshot.py"
    script.write_text(
        textwrap
        .dedent(
            """
            import asyncio, os, sys
            from pathlib import Path
            from types import SimpleNamespace

            sys.path.insert(0, VIBE)
            from scripts.perf import _probe_hooks, shared, shared_probe
            from scripts.perf.client import AppServer

            # Through a link, as a scratch folder under /tmp or mkdtemp's is on macOS.
            tmp = Path(TMP)
            (tmp / "real").mkdir()
            (tmp / "link").symlink_to(tmp / "real")
            control = tmp / "link" / "control"
            control.mkdir()
            app = AppServer(tag="t", command=[], env={}, cwd=tmp, stderr_path=tmp / "err")
            app.process = SimpleNamespace(returncode=None)
            app.pid = os.getpid()
            driver = shared._SharedDriver(app, control_dir=control)

            async def main():
                # What the driver reads without a probe: the OS's list, else the process's count.
                before = shared.sample_open_fds(os.getpid())[0] or _probe_hooks.open_fd_count()
                shared_probe.serve_snapshots(shared_probe.SharedProbe(), control)
                snapshot = await asyncio.wait_for(driver.snapshot(), timeout=10.0)
                assert snapshot["gc_objects"] > 0
                # The probe's scan of its folder after each answer holds a directory fd a moment.
                for _ in range(20):
                    if snapshot["open_fds"] == before:
                        return
                    snapshot = await asyncio.wait_for(driver.snapshot(), timeout=10.0)
                raise AssertionError((snapshot["open_fds"], before))

            asyncio.run(main())
            """
        )
        .replace("VIBE", repr(str(vibe_dir)))
        .replace("TMP", repr(str(tmp_path))),
        encoding="utf-8",
    )

    subprocess.run([sys.executable, "-I", str(script)], check=True, timeout=45)


@pytest.mark.parametrize(("flag", "counted"), [("1", True), ("0", False)])
@pytest.mark.timeout(60)
def test_the_probe_counts_bytes_only_when_the_environment_asks(
    tmp_path: Path, flag: str, counted: bool
) -> None:
    _run_isolated_probe(
        tmp_path / "probe_bytes_from_env.py",
        f"""
        import os

        # Exercise the environment flag without running the snapshot server.
        shared_probe.serve_snapshots = lambda *_args: None
        os.environ["VIBE_SHARED_PROBE_DIR"] = {str(tmp_path)!r}
        os.environ["VIBE_SHARED_PROBE_BYTES"] = {flag!r}
        os.environ.pop("VIBE_SHARED_PROBE_TRACED", None)
        os.environ.pop("VIBE_SHARED_PROBE_SUBAGENT_IDLE_UNLOAD_S", None)

        probe = shared_probe.install_from_env()

        assert probe is not None
        assert (probe.take_snapshot()["bytes_total"] is not None) is {counted!r}
        """,
    )


@pytest.mark.timeout(60)
def test_the_resident_minimum_idle_time_is_shortened_only_with_the_probe(
    tmp_path: Path,
) -> None:
    _run_isolated_probe(
        tmp_path / "probe_resident_min_idle_without_dir.py",
        """
        import os

        from vibe.app_server import _resident_sessions

        before = _resident_sessions.RESIDENT_MIN_IDLE_S
        os.environ.pop("VIBE_SHARED_PROBE_DIR", None)
        os.environ["VIBE_SHARED_PROBE_RESIDENT_MIN_IDLE_S"] = "0.5"

        assert shared_probe.install_from_env() is None
        assert _resident_sessions.RESIDENT_MIN_IDLE_S == before
        """,
    )


def test_shared_compare_disambiguates_colliding_variant_labels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    calls = 0

    async def fake_run(launcher: Launcher, _spec: shared.SharedSpec) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        rep = _sample_report(launcher.variant.label, fp20=200.0 - calls * 20, http20=2)
        rep["sha"] = ("a" if calls == 1 else "b") * 40
        return rep

    class FakeBench:
        def launcher(self, variant: Variant) -> Launcher:
            return Launcher(variant, tmp_path, "a" * 40)

    monkeypatch.setattr(shared, "run_variant", fake_run)
    args = perf_main.build_parser().parse_args([
        "shared",
        "compare",
        "HEAD",
        "HEAD",
        "--scenarios",
        "empty",
        "--lock",
        str(tmp_path / "lock"),
    ])

    asyncio.run(perf_main.cmd_shared(FakeBench(), args))  # pyright: ignore[reportArgumentType]

    out = capsys.readouterr().out
    assert "HEAD aaaaaaaa (A)" in out
    assert "HEAD bbbbbbbb (B)" in out


def test_post_import_loader_delegates_optional_loader_attributes(
    tmp_path: Path,
) -> None:
    script = tmp_path / "loader_attr.py"
    script.write_text(
        textwrap.dedent(
            """
            import sys
            sys.path.insert(0, {perf!r})
            import counters
            probe = counters.Counters({{"home": __import__("pathlib").Path({home!r})}})
            probe.install()
            import httpx
            assert hasattr(httpx.__loader__, "get_data")
            print("OK")
            """
        ).format(perf=str(Path(shared.__file__).parent), home=str(tmp_path))
    )
    res = subprocess.run(
        [sys.executable, str(script)],
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    assert res.stdout.strip() == "OK"


def test_shared_driver_close_channel_fails_fast_when_process_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:

    monkeypatch.setattr(shared, "CLOSE_TIMEOUT_S", 30.0)

    class DeadProcess:
        returncode = 1
        stdin = None

        async def wait(self) -> int:
            return 1

    app = AppServer(
        tag="t", command=[], env={}, cwd=tmp_path, stderr_path=tmp_path / "err"
    )
    app.process = DeadProcess()  # type: ignore[assignment]
    app._closed["2"] = asyncio.Event()
    driver = shared._SharedDriver(app, control_dir=None)

    with pytest.raises(RuntimeError, match="app server exited"):
        asyncio.run(asyncio.wait_for(driver.close_channel("2"), timeout=2.0))


def _closed_snapshot(live: int) -> dict[str, Any]:
    counts = dict.fromkeys(
        (*shared.PER_SESSION, *shared.PER_AGENT, "ConfigOrchestrator"), 0
    )
    counts["ConfigOrchestrator"] = 1
    counts[shared.PER_SESSION[0]] = live
    return {"class_counts": counts}


def test_the_after_close_snapshot_waits_for_the_closed_sessions_to_be_collected() -> (
    None
):
    polls = 0

    async def snapshot() -> dict[str, Any]:
        nonlocal polls
        polls += 1
        return _closed_snapshot(live=3 if polls < 3 else 0)

    taken = asyncio.run(
        shared.snapshot_once_closed(snapshot, timeout_s=5.0, poll_s=0.01)
    )

    assert polls == 3
    assert taken["class_counts"][shared.PER_SESSION[0]] == 0


def test_the_after_close_snapshot_gives_up_when_a_closed_session_stays() -> None:
    async def snapshot() -> dict[str, Any]:
        return _closed_snapshot(live=1)

    with pytest.raises(TimeoutError, match="'UnifiedSessionContext': 1"):
        asyncio.run(shared.snapshot_once_closed(snapshot, timeout_s=0.05, poll_s=0.01))


class _ResidentStubApp:
    def __init__(self) -> None:
        self.channels: list[str] = []

    def new_channel(self) -> str:
        channel = str(len(self.channels) + 2)
        self.channels.append(channel)
        return channel

    async def request(
        self, channel: str, method: str, params: dict[str, Any], **_kw: Any
    ) -> dict[str, Any]:
        return {"state": {"session": {"id": f"sess-{channel}"}}}

    async def stop(self, **_kw: Any) -> None:
        pass


class _ResidentStubDriver:
    def __init__(
        self, released: list[str], *, delayed: list[str], on_close: list[str]
    ) -> None:
        self.app = _ResidentStubApp()
        self.released = list(released)
        self._delayed = delayed
        self._on_close = on_close

    def start(self) -> None:
        loop = asyncio.get_running_loop()
        for channel in self._delayed:
            loop.call_later(0.05, self.released.append, channel)

    async def init_channel(self, channel: str, **_kw: Any) -> None:
        pass

    async def close_channel(self, channel: str) -> None:
        self.released.extend(self._on_close)
        self._on_close = []

    async def run_turn(self, channel: str, session_id: str, text: str) -> None:
        pass

    async def snapshot(self) -> dict[str, Any]:
        return _make_snap(fp=100.0, rss=110.0, cpu_s=1.0)


def _run_resident_scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    released: list[str],
    *,
    timeout_s: float = 0.0,
    delayed: list[str] | None = None,
    on_close: list[str] | None = None,
) -> dict[str, Any]:
    monkeypatch.setattr(shared, "SETTLE_DELAY_S", 0.0)
    monkeypatch.setattr(shared, "POST_CLOSE_DELAY_S", 0.0)
    monkeypatch.setattr(shared, "RESIDENT_QUIET_S", 0.0)
    monkeypatch.setattr(shared, "RESIDENT_RELEASE_TIMEOUT_S", timeout_s)
    driver = _ResidentStubDriver(
        released, delayed=delayed or [], on_close=on_close or []
    )

    async def fake_spawn(*_args: Any, **_kwargs: Any) -> _ResidentStubDriver:
        driver.start()
        return driver

    monkeypatch.setattr(shared, "_spawn_driver", fake_spawn)
    launcher = Launcher(Variant.parse(".@local"), tmp_path, "c" * 40)
    spec = shared.SharedSpec(
        scenarios=("resident",), resident_sessions=4, resident_cap=2
    )
    workdir = tmp_path / "repo"
    workdir.mkdir()
    return asyncio.run(
        shared.run_scenario_resident(
            launcher, workdir, spec, scratch_root=tmp_path / "run"
        )
    )


@pytest.mark.parametrize("released", [["2", "3"], ["2"], []])
def test_the_resident_scenario_leaves_the_sessions_over_the_cap_to_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released: list[str]
) -> None:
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

    res = _run_resident_scenario(tmp_path, monkeypatch, released)

    assert res["status"] == "ok"
    assert res["released_sessions"] == len(released)
    lines = shared._render_scenario_section("resident", res, traced=False)
    assert "| `after_release`" in [line.split(" | ")[0] for line in lines]
    assert (
        f"Released {len(released)} of 2 sessions over the cap; {4 - len(released)} still resident."
        in lines
    )
    assert res["summary"]["resident_sessions_after_release"] == 4 - len(released)
    failures = shared_budget.check(
        {"runtime": "local", "scenarios": {"resident": res}}, budgets
    )
    if len(released) == 2:
        assert failures == []
    else:
        assert failures == [
            "[local/resident] resident_sessions_after_release: "
            f"{4 - len(released)}, budget 2 (the cap releases)"
        ]


def test_the_resident_scenario_counts_a_release_that_comes_during_its_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = _run_resident_scenario(
        tmp_path, monkeypatch, [], timeout_s=0.5, delayed=["2", "3"]
    )

    assert res["status"] == "ok"
    assert res["released_sessions"] == 2
    assert res["summary"]["resident_sessions_after_release"] == 2


@pytest.mark.parametrize("released", [["3", "2"], ["2", "3", "4"]])
def test_the_resident_scenario_fails_on_a_wrong_order_or_too_many_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, released: list[str]
) -> None:
    with pytest.raises(RuntimeError, match="were released over a cap of 2"):
        _run_resident_scenario(tmp_path, monkeypatch, released)


def test_the_resident_scenario_names_a_release_that_comes_after_its_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(RuntimeError, match=r"\['3'\] were released after 0.0s"):
        _run_resident_scenario(tmp_path, monkeypatch, ["2"], on_close=["3"])
