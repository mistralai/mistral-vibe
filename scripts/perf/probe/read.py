"""Read a probe output directory back.

``load(out_dir)`` -> ``{"metrics": [...], "slow": [...], "spans": [...]}``: the records of every
``<kind>-<pid>.jsonl`` file, each with ``pid`` set from the file name, sorted by ``t``. Lines that
do not parse (a partial last line of a process that was killed) are skipped.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

_NAME = re.compile(r"^(?P<kind>[a-z_]+)-(?P<pid>\d+)\.jsonl$")


def read_jsonl(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out


def load(
    out_dir: Path, *, pids: set[int] | None = None
) -> dict[str, list[dict[str, Any]]]:
    """Every probe record in ``out_dir`` by kind; only these processes when ``pids`` is given."""
    out: dict[str, list[dict[str, Any]]] = {}
    for path in sorted(Path(out_dir).glob("*.jsonl")):
        match = _NAME.match(path.name)
        if match is None:
            continue
        pid = int(match["pid"])
        if pids is not None and pid not in pids:
            continue
        records = read_jsonl(path)
        for record in records:
            record.setdefault("pid", pid)
        out.setdefault(match["kind"], []).extend(records)
    for records in out.values():
        records.sort(key=lambda r: r.get("t") or 0.0)
    return out
