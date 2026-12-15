# App-server performance budgets

Counts the work a real app server does for a fixed, Desktop-shaped workload and
fails when a count goes over its budget in [`budgets.toml`](budgets.toml).
It counts deterministic things, not wall time, so it gates PRs on shared CI agents.

```sh
cd vibe
uv run python -m scripts.perf.budget run            # ~20 s; exit 1 on a violation
uv run python -m scripts.perf.budget run --runtime local --runtime target   # side by side
uv run python -m scripts.perf.budget run --runs 5 --update   # experiments only: do not commit
uv run python -m scripts.perf.budget check report.json...    # re-check saved reports
```

The committed limits come from CI reports (see [Budgets](#budgets) for how to
recalibrate). A local `--update` is for experiments, not for committing: macOS counts
differ, and `--update` refuses to drop an `outside:bytes_written` limit that a run
without `/proc` could not measure.

`--runtime` picks what sessions run on: `local` (the local runtime through the Session
API, the default), `local-direct` (`experimental_local_runtime_session_api = false`) or
`target` (`experimental_target_runtime = true`).

In CI (Buildkite `dashboard-prs`, `tools/buildkite-pipeline/steps/units/vibe_ci.py`), these
steps run in parallel on the PRs that touch what each one measures:

| step | runs | on failure |
|---|---|---|
| `vibe-app-server-budgets` (`vibe/**`, `agents/harness/harness/**`) | `run --runtime local --out perf-budget/local.json --summary perf-budget/local.md` (workload ~30 s, lane ~1.5 min on 2 CPU / 8 GB) | retried once on exit 1 (a budget violation or a run that stopped early; a malformed `budgets.toml` or report, exit 2, is not retried), then blocks the PR; the summary becomes an error annotation, which a passing retry removes |
| `vibe-app-server-budgets-target` | the same with `--runtime target` (`perf-budget/target.json`, `target.md`), on this tree's target runtime: the Unified Harness wheel replaces Vibe's locked `mistralai-vibe-harness`, so a change to that runtime's Python or Core is measured too, and a bump of the pin does not move the limits. It runs on PRs that touch `vibe/**`, Core, the target runtime (`agents/harness/runtimes/python/**`) or the local runtime's Python, not their tests (workload ~45 s, lane ~1 min on 2 CPU / 8 GB, as the local lane) | as `vibe-app-server-budgets` |
| `vibe-perf-bench-smoke` | `VIBE_PERF_SMOKE=1 uv run pytest tests/scripts/perf/test_perf_smoke.py tests/scripts/perf/test_multiplicity_guard.py -n 0 --timeout 900` (the bench's end-to-end check, then the [shared-resources guard](../README.md#multiplicity-guard-and-shared-budgets); uploads `perf-budget/shared-*.json`) | blocks the PR |

The report is a build artifact, and the lane's log says how long the workload took.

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
| `turns` | 4 sessions × 2 turns: `read_file`, `bash` (git), `write_file`/`edit`, a subagent through `run_typescript`; then, on the target runtime only, 2.5 s for it to settle each saved Session's record (`cold_history.SETTLE_NS`, 2 s). Desktop lists Sessions right after a turn, inside that window, and reads every subagent's `session.summary.json` again on each listing; no phase counts those reads |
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
| `probe:<name>` | `sys.audit("vibe.perf.count", name, amount)` plus `probe:http_client_created` (`httpx`/`httpx2` `AsyncClient` and `Client` instantiations) |
| `local:store_read:<kind>:<request>` / `local:store_read_bytes:<kind>` | local runtime only: its store's `Session store read … kind= bytes= caller=` DEBUG line |
| `loop:<counter>` | the same event, when it ran on an event-loop thread |
| `memory:gc_objects_per_session` / `memory:traced_kib_per_session` | gc objects and tracemalloc growth across `resume`, per held session |
| `unsupported:<method>` / `error:<method>:<code>` | requests a runtime refused (`target_runtime_unsupported`) or failed; the run goes on, and the check fails unless the refusal is a known gap |
| `client:notifications:<method>` / `client:notification_bytes` | what the server sent the client during the phase, counted by the driver |
| `outside:bytes_written`, `outside:rchar`, `outside:syscr`, `outside:syscw`, `outside:rss_kib`, `outside:open_fds`, `outside:live_children`, `outside:cpu_ms` | measured from outside/OS: `/proc/<pid>/io` (Linux only), `/proc/<pid>/fd` or `/dev/fd` (open FDs), `ps` RSS and live descendant children, and bracketed `RUSAGE_SELF` CPU ms |

`outside:bytes_written` is gated on its run total once a limit exists for it (`--update` gives
it at least 16 KiB); the others are reported as the OS counts them (`rchar` and the syscall counts include pipes and sockets, and how many syscalls a message takes depends on scheduling). If the subtraction ever goes below zero (a child process wrote to the driver or the model), the difference shows as `outside:unaccounted_bytes`. `outside:bytes_written` is the process's `wchar` minus what the workload knows it sent elsewhere: its stdout to the driver (RPC answers and notifications), the counters snapshots, and the requests the fake model received. What is left is mostly file writes (journals, store files, logs). It is counted for the whole process, not per file: which file grew shows in the per-path opens, replaces and their callers, so a change that makes each journal append bigger without adding appends shows only in this total. macOS has no such count, so runs there gate written bytes only through `bytes_replaced:`.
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

Counters are budgeted at two levels. Work a request does is budgeted per phase, so a
regression shows in the phase that does it. Work on timers or in the background (the
session index rewrite, left-turn lock refreshes, store and journal compaction, the
worktree sweep 45 s after a server starts, the bytes the process writes) lands in whichever phase is running, and moves between phases from
one run to the next: it is budgeted on its total over the whole run. Which counters are
run-level is a hand-written list of globs; everything else is per phase.

- `[[run.counters]]`: hand-written groups of globs, each with the `reason` its counters
  run on timers or in the background. A counter they match is checked on its run total
  (the sum of its per-phase counts), never per phase. Failed and refused requests and
  memory stay per phase.
- `[runtimes.<runtime>.run.limits]`, `[runtimes.<runtime>.phases.<phase>.limits]`: one
  number per counter (the run total, or the phase's count), written by `--update` from
  at least 3 comparable runs (calibrate on the machine type that checks). A phase is
  comparable when it settled, had no failed request and saw what its runtime expects
  (`[runtimes.<runtime>.expects]`); a run, when every budgeted phase is there and every
  phase is comparable. A count that was the same in every run keeps that
  number (+10 % from 10 up, for scheduling under load; a run total gets at most + 4, one
  more timer batch, since requests do most of these counts too); one that varied gets
  its worst + 25 %; bytes and memory get + 50 %, and `outside:bytes_written` at least
  16 KiB. A run total of bytes gets + 10 %: those totals agree within 0.4 % between
  runs, and + 50 % of the ~2 MB a run writes would let every journal append grow by half
  unnoticed. Only `outside:bytes_written`, the whole process's writes, gets at least
  + 64 KiB (a few timer batches' writes); on one file's few KB that much would let each
  rewrite grow several times over. Limits with
  fewer comparable runs stay as they are, and `--update` says so. A counter with no limit and no
  rule at its level fails as *unbudgeted*, so new work always shows up as a diff of this
  file.
- `[runtimes.<runtime>.gaps]`: requests a runtime is known to refuse, with why. Any
  other refusal, any failed request, a phase that never settled and a budgeted phase
  missing from the report always fail.
- `[runtimes.<runtime>.expects]`: work a phase waits for before it ends (e.g.
  `left-turns-claim` in `start` and `relaunch`), with why. A phase that gave up
  waiting fails as `expected:<name>` on the runtimes that list it, and calibrates
  nothing. A name `check.py` does not know (`EXPECTED_NAMES`, which the workload's
  `Expected` must use too) is a budgets.toml of the wrong shape.
- `[run.rules]`: hand-written globs that bound the run total of the counters they match
  that have no run limit of their own (timer work whose count follows the clock). Their
  keys are run-level too, without a `[[run.counters]]` glob. `[rules]` and `[runtimes.<runtime>.phases.<phase>.rules]` do the same per
  phase.
- `[why]`: what a counter costs, printed with each violation.

The summary puts the runtimes side by side per phase, in runtime-agnostic families
(file opens, replaces, bytes written, fsyncs, spawns, work on the loop, syscalls, RSS,
memory per session, refusals), then in a `run` row the run totals of the run-level
counters, and marks 🔺 where a runtime does over 10 % more than the first one.

A violation names the runtime and phase (or `run`), the counter, its budget, the actual
value and the top callers (innermost three `vibe`/harness frames). For `run`, it also
says which phases the count came from, and the callers are summed over them:

```text
[local/views] local:store_read:full:session/read: 4, no budget (unbudgeted counter)
    why: A full store load reads and parses a session's whole history (…)
         4  vibe/app_server/_unified_harness_backend_adapter.py:9120 _read_session < …
[local/run] open_read:home:config.toml: 104, budget 96
    by phase: start 2, turns 20, listings 4, views 16, relaunch 12, cold-views 16, resume 34
```

When the extra work is intended, raise the number in the same PR (or recalibrate from
the PR head's CI reports, below) so reviewers see the cost. When a PR removes work, lower it.

The limits are calibrated on the Linux CI image, which gates. macOS counts differ in a
few places (for example how often a chunk file is rewritten after a restart, and no
`outside:` counts at all), so a local macOS run can report a counter over its Linux
limit. To recalibrate, download `perf-budget/local.json` (or `target.json`) from at least 3 CI runs of the
budget lane, across at least 2 builds (retry the failed jobs; a passed job can only be
rerun with the whole build), then run
`check <reports> --update` from `vibe/`. Some counts (notifications after a restart, the
number of history entries a turn adds) vary between runs; runs from one build can agree by
chance and leave such a counter with no slack. Older runs of the same app-server code
still count: drop the counters a change made non-comparable (for example their
`outside` section) before adding them.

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
