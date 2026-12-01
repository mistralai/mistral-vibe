# App-server performance budgets

Counts the work a real app server does for a fixed, Desktop-shaped workload and
fails when a count goes over its budget in [`budgets.toml`](budgets.toml).
It counts deterministic things, not wall time, so it gates PRs on shared CI agents.

```sh
cd vibe
uv run python -m scripts.perf.budget run            # ~20 s; exit 1 on a violation
uv run python -m scripts.perf.budget run --runtime local --runtime target   # side by side
uv run python -m scripts.perf.budget run --runs 5 --update   # recalibrate from 5 runs
uv run python -m scripts.perf.budget check report.json...    # re-check saved reports
```

`--runtime` picks what sessions run on: `local` (the local runtime through the Session
API, the default), `local-direct` (`experimental_local_runtime_session_api = false`) or
`target` (`experimental_target_runtime = true`).

`--python` and `--pythonpath` run the app server from another interpreter or tree
(e.g. a harness copy with a native build).

## What runs

[`workload.py`](workload.py) starts `vibe-app-server --multiplex` in a temporary
`VIBE_HOME` and git project, with a scripted model that answers instantly
([`fake_model.py`](fake_model.py)), and plays Desktop: a catalogue channel with
`resumeLeftTurns`, one channel per session, approvals granted. Each phase waits for
its answers and for the counters to hold still before it ends, so counts do not
depend on machine speed.

| phase | what Desktop does |
|---|---|
| `start` | launch, catalogue `initialize`, `projects/list`, owed-replies `session/list`, a sidebar `session/list`, which lets the server take the left-turns claim at once (settles once it has) |
| `turns` | 4 sessions × 2 turns: `read_file`, `bash` (git), `write_file`/`edit`, a subagent through `run_typescript` |
| `listings` | 5 × sidebar `session/list` and `projects/list` |
| `views` | each session viewed twice (`session/read`, `session/list` by id, `config/read`, `artifacts/list`, `markAsSeen`) |
| `idle` | 6 × `session/turnsInFlight/read` and `session/leftTurns/read` over 5 s |
| `relaunch` | quit with a turn in flight, relaunch, resume the left turn, then a sidebar `session/list`: the server takes the left-turns claim and lists the turns left (settles once it has) |
| `cold-views` | view each stored session twice before anything holds it again |
| `resume` | open each session again (`session/read`, `session/resume`), one more turn; memory per held session |

## What it counts

The workload talks to the app server only through its JSON-RPC protocol, and every
gated counter except `local:` ones is runtime-agnostic, so the same scenario and budget
file measure the local and the target runtime.

[`../counters.py`](../counters.py) runs inside the app server (a library: other probes
import it with `counters.start(roots, control_dir)` and `counters.snapshot()`). It hooks
Python's audit events and `os.fsync`, not runtime code. Paths are relative to
`VIBE_HOME` (`home:`) or the project (`project:`), with ids and temp names folded to
`{id}` and `{tmp}`.

| counter | from |
|---|---|
| `open_read:` / `open_write:` / `open_dir:` `<path>` | `open` audit events |
| `replace:` / `bytes_replaced:` `<path>` | `os.replace`/`os.rename`, with the bytes moved into place |
| `bytes_opened_read:<path>` | size of files opened to read |
| `fsync:` / `remove:` / `listdir:` `<path>` | `os.fsync`, `os.remove`, `os.listdir`/`os.scandir` |
| `spawn:<program>` / `fork` | `subprocess.Popen`, `os.posix_spawn`, `os.system`, `os.fork` (git by subcommand) |
| `probe:<name>` | `sys.audit("vibe.perf.count", name, amount)`: the one hook a runtime calls to report work only it can see (a no-op without a listener) |
| `local:store_read:<kind>:<request>` / `local:store_read_bytes:<kind>` | local runtime only: its store's `Session store read … kind= bytes= caller=` DEBUG line |
| `loop:<counter>` | the same event, when it ran on an event-loop thread |
| `memory:gc_objects_per_session` / `memory:traced_kib_per_session` | gc objects and tracemalloc growth across `resume`, per held session |
| `unsupported:<method>` / `error:<method>:<code>` | requests a runtime refused (`target_runtime_unsupported`) or failed; the run goes on, and the check fails unless the refusal is a known gap |
| `client:notifications:<method>` / `client:notification_bytes` | what the server sent the client during the phase, counted by the driver |
| `outside:bytes_written`, `outside:rchar`, `outside:syscr`, `outside:syscw`, `outside:rss_kib` | measured from outside the process: `/proc/<pid>/io` (Linux only) and `ps` RSS |

`outside:bytes_written` is gated once a limit exists for it; the others are reported as the OS counts them (`rchar` and the syscall counts include pipes and sockets, and how many syscalls a message takes depends on scheduling). If the subtraction ever goes below zero (a child process wrote to the driver or the model), the difference shows as `outside:unaccounted_bytes`. `outside:bytes_written` is the process's `wchar` minus what the workload knows it sent elsewhere: its stdout to the driver (RPC answers and notifications), the counters snapshots, and the requests the fake model received. What is left is mostly file writes (journals, store files, logs). It is counted for the whole process, not per file: which file grew shows in the per-path opens, replaces and their callers, so a change that makes each journal append bigger without adding appends shows only in this total. macOS has no such count, so runs there gate written bytes only through `bytes_replaced:`.
Desktop's own request pattern (how many `session/read` per view) is client behaviour,
budgeted by agent-local-runner's tests; here the requests per action are fixed and the
server's answers (notifications) are counted.

`bytes_opened_read:` and reads in the project are reported but not gated: a file's
size when a racing load opens it varies from run to run.

Loop stalls over 100 ms are reported in the summary (count and longest) but not
gated: they are wall time. Each loop runs a 10 ms timer from the probe; a tick that
wakes up 100 ms late or more is one stall that long, counted when it ends. They say
when and how long, not what blocked; the `loop:` counters say what ran on the loop.

## Budgets

- `[runtimes.<runtime>.phases.<phase>.limits]`: one number per counter, written by
  `--update` from at least 3 runs per phase that settled with no failed request
  (calibrate on the machine type that checks). A count that was the same in every run
  keeps that number (+10 % from 10 up, for scheduling under load); one that varied
  gets its worst + 25 %; bytes and memory get + 50 %. Phases with fewer comparable
  runs keep their limits, and `--update` says so. A counter with no limit and no rule
  fails as *unbudgeted*, so new work always shows up as a diff of this file.
- `[runtimes.<runtime>.gaps]`: requests a runtime is known to refuse, with why. Any
  other refusal, any failed request, a phase that never settled and a budgeted phase
  missing from the report always fail.
- `[runtimes.<runtime>.expects]`: work a phase waits for before it ends (e.g.
  `left-turns-claim` in `start` and `relaunch`), with why. A phase that gave up
  waiting fails as `expected:<name>` on the runtimes that list it, and calibrates
  nothing.
- `[rules]`, `[runtimes.<runtime>.phases.<phase>.rules]`: hand-written globs that bound the sum of
  counters without a limit of their own, for work that follows a timer and lands in
  whichever phase is running.
- `[why]`: what a counter costs, printed with each violation.

The summary puts the runtimes side by side per phase, in runtime-agnostic families
(file opens, replaces, bytes written, fsyncs, spawns, work on the loop, syscalls, RSS,
memory per session, refusals), and marks 🔺 where a runtime does over 10 % more than the
first one.

A violation names the runtime and phase, the counter, its budget, the actual value and the top
callers (innermost three `vibe`/harness frames):

```text
[local/views] local:store_read:full:session/read: 4, no budget (unbudgeted counter)
    why: A full store load reads and parses a session's whole history (…)
         4  vibe/app_server/_unified_harness_backend_adapter.py:9120 _read_session < …
```

When the extra work is intended, raise the number in the same PR (or run `--update`
on the PR head) so reviewers see the cost. When a PR removes work, lower it.

## Related unit-level budgets

These pin one path precisely and stay where they are; the workload covers what they
do not (turnsInFlight polls, work on the loop, idle timers, bytes, memory).

| test | counter here |
|---|---|
| harness `tests/test_vibe_host_read_cache.py` (store loads per read, resume, listing) | `store_read:*` in `views`, `resume`, `listings` |
| harness `tests/test_vibe_session_catalog.py` (listing budgets, #86119, #88001) | `store_read:*` and `*listing-summary.json*` in `listings` |
| harness `tests/test_vibe_subagents.py` (child store loads on resume) | `store_read:*` in `resume` |
| vibe `tests/app_server/test_catalogue_view_reads.py` (#87952) | `store_read:*:session/read` in `views` |
| vibe `test_unified_harness_backend_adapter.py` git-on-open and sidecar rereads (#87950) | `spawn:git *` and `*meta.json` in `resume` |
| agent-local-runner `session-listing-budget.test.ts` | `listdir:*`, `store_read:*` in `listings` |
