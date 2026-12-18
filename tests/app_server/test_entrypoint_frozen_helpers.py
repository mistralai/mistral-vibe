from __future__ import annotations

import contextlib
import os
from pathlib import Path
import stat
import sys

from mistralai.vibe.harness.sandbox_helpers import processes as process_helpers
import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _write_frozen_entrypoint_stub(path: Path, entrypoint_rel: str) -> Path:
    entrypoint_path = _PROJECT_ROOT / entrypoint_rel
    lines = [
        f"#!{sys.executable}",
        "import runpy, sys",
        f"sys.path.insert(0, {str(_PROJECT_ROOT)!r})",
        "sys.frozen, sys.executable = True, __file__",
        'if any(arg in {"-I", "-S", "-c"} for arg in sys.argv[1:4]):',
        r'    sys.stderr.write("unrecognized arguments\n")',
        "    raise SystemExit(2)",
        f"runpy.run_path({str(entrypoint_path)!r}, run_name='__main__')",
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable shebang stub")
@pytest.mark.timeout(60)
@pytest.mark.parametrize(
    "entrypoint_rel", ["vibe/app_server/entrypoint.py", "vibe/acp/entrypoint.py"]
)
def test_frozen_entrypoint_dispatches_process_helpers(
    entrypoint_rel: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _write_frozen_entrypoint_stub(tmp_path / "frozen-vibe", entrypoint_rel)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(stub))
    base: dict[str, object] = {
        "session_id": "frozen-vibe-e2e",
        "limit": 4,
        "state_root": tmp_path / "state",
    }
    try:
        started = process_helpers.execute(
            "process_start",
            {
                **base,
                "action_id": "s1",
                "call_id": "s1",
                "command": "printf 'hello-frozen\n'",
                "command_environment": "unix",
                "cwd": str(tmp_path),
            },
        )
        started_result = started.get("result")
        assert started.get("ok") is True and isinstance(started_result, dict), started
        out = process_helpers.execute(
            "process_output",
            {**base, "process_id": str(started_result["processId"]), "wait_ms": 2000},
        )
        out_result = out.get("result")
        assert out.get("ok") is True and isinstance(out_result, dict), out
        assert "hello-frozen" in str(out_result["output"])
    finally:
        with contextlib.suppress(Exception):
            process_helpers.execute("process_dispose", {**base, "targets": {}})
