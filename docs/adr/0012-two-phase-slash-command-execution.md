# 0012 Slash Commands While Busy

## Decision

The accepted prompt queue contains structured user turns only. The app server
owns it on the Session API path; on the direct path the local runtime still
does, until that path moves to the app server's queue. App-server modules enforce product command policy.
The terminal client never puts slash commands, shell commands or settings
writes into that queue. What cannot run yet waits client-side in one ordered
waiting list, in the order the user typed it, until one gate lets it run:
slash commands, a `!` command typed while the session starts, and a queued
`/compact`. The list is bounded; past its bound a submission is refused and
stays in the input.

The client tracks at most one session operation in flight (`/compact`,
`/clear`, `/retry`, a rewind summary): its kind, the session it targets and a
ticket. The gate holds waiting actions behind it, and its reply applies only
while that ticket is still in flight, so a session switch in between drops it.
Every such reply reaches the client, waiting for room in the bounded channel
rather than being dropped. A request past its deadline is overdue, not
failed: the server may still be working, so other actions run again while
`/clear`, `/compact`, `/retry`, `/rewind` and `!` commands keep waiting, and its reply still
applies when it lands. `/retry` stays in flight until the turn its
`turn/start` answer names starts, so Escape in between interrupts that turn and
spares any other one.

Slash commands have two execution policies:

- Commands marked `side_channel` may run immediately while an agent turn or
  shell command is active. Only one such command runs at a time.
- All other slash commands require an idle session. If the user submits one
  while busy, it joins the waiting list and runs once the session is idle and
  everything typed before it ran. Esc cancels it; Tab interrupts the turn and
  runs it at once, unless it would drop the prompts queued behind that turn.

A paused queue (after an interrupted or failed turn) waits for the user, so the
session counts as idle for slash commands. Only commands that replace the
session or its history (`/clear`, `/compact`, `/rewind`, `/resume`) wait
until the user resumes or empties the queue: all but `/compact` drop the queue,
and `/compact` does too when it hands off to a new session.
`/retry` starts its injected turn ahead of the held prompts. The local runtime
admits an injected `turn/start` past a paused queue, refuses any other direct
start while the queue holds turns, and resumes the queue once the injected turn
completes; a failed or interrupted retry leaves it paused. The user may still
resume the queue while the retry runs: a later failure keeps that release, and
an interrupt, the user's latest stop, pauses the queue again. App-server callers
that inject turns on their own, such as goal continuations, keep checking for a
paused queue first. The target runtime must match this before injected starts
move to the Session API.

`/compact` typed behind a running turn waits in the list as a queued row and
starts once the session is idle and every prompt typed before it was sent and
has run. Prompts typed after it stay unsent client-side until that compaction
ends. An interrupt, a failed turn or a running goal drops
it and sends those prompts; the client says why unless the user pressed Esc.
The interrupts the user sends to run something now keep it: an empty Enter,
once it heads the queue, interrupts the turn to compact, and Tab interrupts it
to run a waiting command. The `/compact` waits for the server to report that
turn ended, since the runtime refuses a compaction while a turn is active, then
runs once nothing accepted is ahead of it. A cut stream ending that turn is not
retried automatically, and any turn end releases the `/compact`, so it never
outlives the turns. Neither key interrupts a turn not started yet, which may
never end.
Waiting actions never enter the prompt queue, so they and the prompts held
behind a queued `/compact` exist only in that client: unlike accepted prompts, they are lost if the client
quits and other clients of the session never see them. The same holds for a
prompt waiting for the previous enqueue answer before it is sent (ADR 0013).

Shell commands also require an idle session. They are rejected while an agent
turn, another shell command, or accepted queued prompt is active; one typed
while the session starts waits in the list.

Settings a turn reads open their picker only while idle; settings no turn reads
may be side-channel commands. The exception is the model and its thinking level
(`/model`, `/thinking`, and clicks on them in the composer and navigation mode):
their pickers open while a turn runs, since the Core binds them at turn start.
A pick goes through `config/model/write`, session-only ones included, which
saves it at once and parks it until the turn ends; the running turn keeps its
model. Once the user confirms a choice, the client sends the app-server request
directly, and the app server decides whether a running turn blocks that write.
There is no deferred client-side persistence queue.

## Rationale

One queue owns accepted turn ordering for a Session; the app server enforces
command policy through its session capabilities. Client-side waiting stays one
ordered list with one gate and one flush, so ordering is the user's and no
hook decides it; separate one-slot stores each flushed by its own hook lost
commands and ran them out of order. A command that drops the queue, such as
`/clear`, waits for the prompts the app server accepted instead of discarding
them.

Settings writes that a turn reads require the session to be idle because they
can rebuild model, tool, skill, and prompt state. Since their commands cannot
open while busy, their handlers can persist directly without retry or deferral
logic.

## Side-channel rules

A side-channel command must be safe to run alongside active work. Suitable
commands display information, copy data, exit, write settings no turn reads, or
fork a detached copy of the session. They must not mutate session history or
configuration the active turn reads.

`/branch` forks while a turn runs: the Harness cuts the copy before that turn,
whose history is not committed yet. The fork holds the source's turn-start lock
while it copies, so queued prompts wait for it. A turn an automatic compaction
merged into its summary refuses the fork until it ends.

Left and `/sessions` open the Sessions page as a side-channel command. While
busy, the page only lists and reads sessions, lists projects, renames any
session, and archives or marks as seen a session other than the busy one. It
refuses to switch to another session until the turn ends. `/resume` opens the
same page but stays idle-only, since it attaches another session.

MCP, connector, and plugin changes stay idle-only: the Harness refuses them
while a turn runs.

`/skills` is side-channel: its reads never touch the turn, and a skill change
made during a turn is persisted at once and parked until the turn ends, like
`config/model/write` and the skill folder watch. The answer says `pending`, and
the running turn keeps the skills it bound at its start.

If one side-channel command is already running, a second one is rejected with a
warning. Side-channel commands are not queue items and do not appear in the
queued-message UI.

## Agent Guidance

- Mark a command `side_channel` only when it is safe during an active turn or
  shell command, and make sure every app-server and Harness call behind it
  accepts a running turn, with a backend contract test against the real
  adapter.
- Add a config path to `config/write`'s turn-independent allowlist only when no
  turn, tool, or prompt reads it.
- Mark a side-channel command `.after_jobs()` when its server write conflicts
  with a compaction, project request, or agent install.
- Keep lifecycle commands such as `/clear`, `/rewind`, `/resume`, and `/retry`
  on the idle-only path; only `/compact` holds the prompts typed after it.
- Decide whether an action can run in the one gate, and make it wait in the
  one waiting list; do not add another deferred slot or flush hook.
- Start a command that replaces or rewrites the session as the operation in
  flight, and deliver its reply stamped with that operation.
- Keep settings commands that a turn reads on the idle-only path and write
  config directly after the user confirms the picker. Model and thinking picks
  are the exception: send them through `config/model/write`, never
  `config/write`, so a running turn parks them.
- Do not add command, shell, callback, or barrier variants to the prompt queue.
  New queued work the server must see belongs in an explicit app-server API.
- Preserve the submitted input when rejecting a busy command so the user can
  retry it after the active work finishes.

## Flag To User When

- A proposed side-channel command mutates state that the active turn can read.
- A change adds a client-side deferred store beside the waiting list, or a
  second record of the operation in flight.
- A delivery surface needs a new kind of queued work that the app-server
  protocol does not support.
