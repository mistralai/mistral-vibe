"""What the bench's sessions do: roles, their user messages and the tool plan the fake model plays.

Every user message the driver sends carries a marker ``PERF:<role>:<sid8>:<turn>``, where ``sid8``
is the first 8 characters of the session id (or of a per-actor id when the id is not known yet;
8 characters of ``[0-9A-Za-z_-]`` either way) and ``turn`` counts the actor's turns from 1. The fake
model reads the marker of the turn's user message, counts the assistant tool-call messages after it
(the round) and plays round ``round`` of ``plan(role, sid8, turn, tools)``: one tool call per
round, then the final answer.

Roles of busy sessions:

- ``reader``: reads files and greps the project;
- ``shell_quick``: short git and ls commands;
- ``shell_test``: a ~30 s test run (``python3 qa_test.py 30``), then ``git status``;
- ``shell_long``: one 75 s command;
- ``editor``: writes a file, edits it, checks it parses;
- ``spawner``: starts a subagent (role ``child_reader``), then ``git status``;
- ``bigout``: tool outputs as big as the tools allow (a 6 MB command output, a grep of the whole
  project), for the per-phase memory guard.

``loop`` is what a scheduled loop's unmarked prompt plays; ``idle`` sessions are only opened and
read; ``bulk`` (store generation) writes one ``BULK_BYTES`` file under ``data/`` per turn: the
content travels in the tool call's arguments, so it lands in the session's history and the session
grows on disk.

Plans only reference paths that ``project.make_project`` creates.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
import random
import re
from typing import Any

MARKER = re.compile(r"PERF:([a-z_]+):([0-9A-Za-z_-]{8}):(\d+)")

README = "README.md"
TEST_SCRIPT = "qa_test.py"
TEST_SECONDS = 30
LONG_SECONDS = 75
BIG_FILES_DIR = "data"
BULK_BYTES = 250_000
BIGOUT_COMMAND = "python3 -c \"import sys; sys.stdout.write(('perf big output line ' * 8 + '\\\\n') * 40000)\""
BULK_WORDS = (
    "alpha beta gamma delta epsilon record cache index buffer queue token event "
    "frame packet entry span batch cursor window segment table column ledger"
).split()
EDITS_DIR = "perf-edits"
# Files make_project always creates, so plans can name them.
ANCHOR_FILES = (
    "alpha/engine.py",
    "beta/store.py",
    "gamma/render.py",
    "delta/protocol.py",
)

ToolPlan = list[tuple[str, dict[str, Any]]]


@dataclass(frozen=True)
class Role:
    name: str
    think_s: tuple[float, float]
    plan_len: int
    busy: bool = True


ROLES: dict[str, Role] = {
    role.name: role
    for role in (
        Role("reader", (10.0, 40.0), 4),
        Role("shell_quick", (10.0, 40.0), 3),
        Role("shell_test", (20.0, 60.0), 2),
        Role("shell_long", (20.0, 60.0), 1),
        Role("editor", (10.0, 40.0), 4),
        Role("spawner", (30.0, 90.0), 2),
        Role("child_reader", (0.0, 0.0), 2, busy=False),
        Role("loop", (0.0, 0.0), 1, busy=False),
        Role("idle", (0.0, 0.0), 0, busy=False),
        Role("bulk", (0.0, 0.0), 1, busy=False),
    )
}

# The mix of busy sessions, cycled: mostly readers and quick shells, one of each long runner.
MIX = (
    "reader",
    "reader",
    "shell_quick",
    "shell_quick",
    "shell_test",
    "shell_long",
    "editor",
    "editor",
    "spawner",
    "reader",
)


def marker(role: str, sid8: str, turn: int) -> str:
    text = f"PERF:{role}:{sid8[:8]}:{turn}"
    if MARKER.fullmatch(text) is None:
        raise ValueError(
            f"not a valid marker: {text!r} (sid8 needs 8 of [0-9A-Za-z_-])"
        )
    return text


def user_message(role: str, sid8: str, turn: int) -> str:
    asks = {
        "reader": "read the README and the main modules, then tell me how they fit together",
        "child_reader": "read the README and grep the code, then report briefly",
        "shell_quick": "check the git status and what changed lately",
        "shell_test": "run the tests and tell me if they pass",
        "shell_long": "run the long job and tell me when it is done",
        "editor": "add a small helper module and check it parses",
        "spawner": "start a sub-session that reads the code and reports",
        "bulk": "write the next data file",
        "bigout": "dump the project's files and history, all of it",
    }
    return f"{marker(role, sid8, turn)} {asks.get(role, 'please carry on')}"


def role_mix(n: int, seed: int) -> list[str]:
    """Roles for ``n`` busy sessions: ``MIX`` cycled from a seeded offset."""
    offset = random.Random(f"mix|{seed}").randrange(len(MIX))
    return [MIX[(offset + i) % len(MIX)] for i in range(n)]


def think_time(role: str, rng: random.Random) -> float:
    low, high = ROLES[role].think_s
    return rng.uniform(low, high)


def parse_marker(text: str) -> tuple[str, str, int] | None:
    found = MARKER.search(text)
    if found is None:
        return None
    return found.group(1), found.group(2), int(found.group(3))


def bulk_text(key: str, size: int) -> str:
    """``size`` bytes of seeded text, numbered lines so no two files share content."""
    rng = random.Random(f"bulk|{key}")
    words = [rng.choice(BULK_WORDS) for _ in range(997)]
    lines: list[str] = []
    total = 0
    number = 0
    while total < size:
        start = number * 7 % len(words)
        line = f"{key}:{number:07d} " + " ".join(words[start : start + 14]) + "\n"
        lines.append(line)
        total += len(line)
        number += 1
    return "".join(lines)


def _pick(tools: Mapping[str, Any], *names: str) -> str | None:
    return next((name for name in names if name in tools), None)


def plan(role: str, sid8: str, turn: int, tools: Mapping[str, Any]) -> ToolPlan:
    """The tool calls of one turn, in order; calls whose tool the server does not offer are dropped."""
    bash = _pick(tools, "bash", "shell")
    read = _pick(tools, "read_file", "read")
    write = _pick(tools, "write_file", "write")
    edit = _pick(tools, "search_replace", "edit")
    spawn = _pick(tools, "task", "run_typescript", "start_session")
    steps: list[tuple[str | None, dict[str, Any]]] = []
    anchor = ANCHOR_FILES[turn % len(ANCHOR_FILES)]
    if role in {"reader", "child_reader"}:
        steps = [
            (read, {"path": README}),
            (bash, {"command": "git grep -n 'def ' -- '*.py' | head -400"}),
            (read, {"path": anchor}),
            (bash, {"command": "git log --oneline -80"}),
        ]
        if role == "child_reader":
            steps = steps[:2]
    elif role == "shell_quick":
        steps = [
            (bash, {"command": "git status"}),
            (bash, {"command": "ls -la && git diff --stat HEAD~3"}),
            (bash, {"command": "git status --short | head -50"}),
        ]
    elif role == "shell_test":
        steps = [
            (
                bash,
                {"command": f"python3 {TEST_SCRIPT} {TEST_SECONDS}", "timeout": 120},
            ),
            (bash, {"command": "git status --short"}),
        ]
    elif role == "shell_long":
        steps = [
            (bash, {"command": f"sleep {LONG_SECONDS} && echo done", "timeout": 180})
        ]
    elif role == "editor":
        path = f"{EDITS_DIR}/{sid8}_{turn}.py"
        body = "".join(
            f"def helper_{i}(x):\n    return x * {i}  # perf edit\n\n"
            for i in range(60)
        )
        steps = [
            (read, {"path": README}),
            (write, {"path": path, "content": body, "overwrite": True}),
            (
                edit,
                {
                    "file_path": path,
                    "old_string": "return x * 7  # perf edit",
                    "new_string": "return x * 70  # perf edit",
                },
            ),
            (
                bash,
                {
                    "command": "git status --short && python3 -c 'import ast,sys; "
                    f"ast.parse(open(sys.argv[1]).read())' {path}"
                },
            ),
        ]
    elif role == "spawner":
        steps = [
            (spawn, _spawn_args(spawn, tools, sid8, turn)),
            (bash, {"command": "git status --short"}),
        ]
    elif role == "loop":
        steps = [(bash, {"command": "git status --short && git log --oneline -5"})]
    elif role == "bigout":
        steps = [
            (bash, {"command": BIGOUT_COMMAND}),
            (read, {"path": README}),
            (bash, {"command": "git grep -n '' | head -c 3000000"}),
        ]
    elif role == "bulk":
        steps = [
            (
                write,
                {
                    "path": f"{BIG_FILES_DIR}/out_{sid8}_{turn:04d}.txt",
                    "content": bulk_text(f"turn{turn}", BULK_BYTES),
                },
            )
        ]
    return [(name, fit(tools, name, args)) for name, args in steps if name]


def _spawn_args(
    tool: str | None, tools: Mapping[str, Any], sid8: str, turn: int
) -> dict[str, Any]:
    task = user_message("child_reader", sid8, turn)
    if tool == "start_session":
        return {"prompt": task, "placement": "current_checkout", "link": "attached"}
    if tool == "run_typescript":
        spawn = json.dumps({
            "name": f"perf-child-{sid8}-{turn}",
            "message": task,
            "instructions": "You read code and report briefly.",
        })
        return {
            "code": f"async function main() {{\n  return await tools.agents.spawn({spawn});\n}}"
        }
    props = (tools.get(tool or "") or {}).get("properties") or {}
    args: dict[str, Any] = {"task": task}
    if "agent" in props:
        args["agent"] = "explore"
    return args


def fit(tools: Mapping[str, Any], name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Keep the args the tool's schema knows; map ``path``/``file_path``/``timeout`` to its names."""
    props = (tools.get(name) or {}).get("properties") or {}
    if not props:
        return args
    aliases = {
        "path": ("path", "file_path", "filename"),
        "file_path": ("file_path", "path", "filename"),
        "timeout": ("timeout", "timeout_seconds"),
    }
    out: dict[str, Any] = {}
    for key, value in args.items():
        target = next((alt for alt in aliases.get(key, (key,)) if alt in props), None)
        if target is not None:
            out[target] = value
    return out
