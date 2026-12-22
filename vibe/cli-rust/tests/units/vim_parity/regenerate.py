"""Fill the expected results of `cases.jsonl` by replaying every case in Vim.

Run from anywhere with `uv run --no-project python regenerate.py` (Vim 9.1+ on PATH).
Each case is typed in a fresh `vim -Nu NONE` so no state leaks between cases.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import tempfile

CASES = Path(__file__).with_name("cases.jsonl")

# Glyphs the Rust test maps to keys, in Vim key notation.
KEYS = {
    "⎋": r"\<Esc>",
    "⌫": r"\<BS>",
    "␈": r"\<C-h>",
    "←": r"\<Left>",
    "→": r"\<Right>",
    "↑": r"\<Up>",
    "↓": r"\<Down>",
    "⇥": r"\<Tab>",
}

# The composer draws tabs every 4 columns (`ui/tab_cells.rs`), which `j` and `k` aim by.
SCRIPT = """\
set tabstop=4
call cursor({line}, {col})
call feedkeys("{keys}\\<Esc>", 'xt')
let s:out = {{'text': join(getline(1, '$'), "\\n"), 'line': line('.'), 'col': col('.')}}
let s:out.reg = getreg('"')
let s:out.lines = getregtype('"') ==# 'V'
let s:out.err = v:errmsg
call writefile([json_encode(s:out)], '{out}')
qa!
"""


def vim_keys(keys: str) -> str:
    """Return `keys` as the body of a double-quoted Vim string."""
    return "".join(
        KEYS.get(c) or c.replace("\\", "\\\\").replace('"', '\\"') for c in keys
    )


def line_col(text: str, at: int) -> tuple[int, int]:
    """Return the 1-based line and byte column of byte offset `at` in `text`."""
    before = text.encode()[:at].decode()
    line = before.count("\n") + 1
    col = len(before.rsplit("\n", 1)[-1].encode()) + 1
    return line, col


def offset(text: str, line: int, col: int) -> int:
    """Return the byte offset of the 1-based `line` and byte `col` in `text`."""
    lines = text.split("\n")[: line - 1]
    return sum(len(row.encode()) + 1 for row in lines) + col - 1


def replay(case: dict, tmp: Path) -> dict:
    """Type the case's keys in Vim and return the case with Vim's result."""
    text, keys = case["text"], case["keys"]
    if "\n" in keys or "\r" in keys:
        raise SystemExit(f"Line breaks in keys are not supported: {case}")
    (tmp / "draft").write_text(f"{text}\n", encoding="utf-8", newline="\n")
    try:
        line, col = line_col(text, case["at"])
    except UnicodeDecodeError:
        raise SystemExit(f"`at` splits a character in {case}") from None
    out = tmp / "out.json"
    out.unlink(missing_ok=True)
    script = SCRIPT.format(line=line, col=col, keys=vim_keys(keys), out=out)
    (tmp / "case.vim").write_text(script, encoding="utf-8")
    command = ["vim", "-Nu", "NONE", "-i", "NONE", "-n", "-es"]
    command += ["--cmd", "set encoding=utf-8 fileformats=unix"]
    command += [str(tmp / "draft"), "-S", str(tmp / "case.vim")]
    try:
        run = subprocess.run(command, check=False, capture_output=True, timeout=10)
    except subprocess.TimeoutExpired:
        raise SystemExit(f"Vim timed out on {case}") from None
    if not out.exists():
        raise SystemExit(f"Vim wrote no result for {case}: {run.stderr!r}")
    got = json.loads(out.read_text(encoding="utf-8"))
    # A command error can drop the keys after it, so the recorded result would not be trustworthy.
    if run.returncode != 0:
        error = got["err"] or run.stderr
        raise SystemExit(f"Vim reported {error!r} on {case}: unsupported case")
    want = got["text"]
    return {
        "text": text,
        "at": case["at"],
        "keys": keys,
        "want": want,
        "caret": offset(want, got["line"], got["col"]),
        "reg": got["reg"],
        "lines": bool(got["lines"]),
    }


def main() -> None:
    """Rewrite `cases.jsonl` with Vim's result for every case."""
    version = subprocess.run(
        ["vim", "--version"], check=True, capture_output=True, text=True
    ).stdout
    found = re.match(r"VIM - Vi IMproved (\d+)\.(\d+)", version)
    if not found or tuple(map(int, found.groups())) < (9, 1):
        raise SystemExit(f"Vim 9.1+ required, found: {version.splitlines()[:1]}")
    lines = CASES.read_text(encoding="utf-8").split("\n")
    cases = [json.loads(line) for line in lines if line.strip()]
    seen = set()
    for case in cases:
        key = (case["text"], case["at"], case["keys"])
        if key in seen:
            raise SystemExit(f"Duplicate case: {case}")
        seen.add(key)
    with tempfile.TemporaryDirectory() as tmp:
        replayed = [replay(case, Path(tmp)) for case in cases]
    body = "".join(json.dumps(case, ensure_ascii=False) + "\n" for case in replayed)
    CASES.write_text(body, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
