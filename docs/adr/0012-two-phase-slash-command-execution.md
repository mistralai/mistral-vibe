# 0012 Slash Commands While Busy

## Decision

The accepted prompt queue contains structured user turns only. The app server
owns it on the Session API path; on the direct path the local runtime still
does, until that path moves to the app server's queue. App-server modules enforce product command policy.
The terminal client does not keep a second queue for slash commands, shell
commands or deferred settings writes.

Slash commands have two execution policies:

- Commands marked `side_channel` may run immediately while an agent turn or
  shell command is active. Only one such command runs at a time.
- All other slash commands require an idle session. If the user submits one
  while busy, the client keeps the text in the input and shows a warning.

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

`/compact` is the only command that can be queued behind a running turn: the
client holds it as a queued row and starts it once the session is idle with no
accepted prompt ahead of it. Prompts typed after it stay unsent client-side
until that compaction ends. An interrupt, a failed turn or a running goal drops
it and sends those prompts; the client says why unless the user pressed Esc.
The command never enters the prompt queue, so it and the prompts held behind it
exist only in that client: unlike accepted prompts, they are lost if the client
quits and other clients of the session never see them.

Shell commands also require an idle session. They are rejected while an agent
turn, another shell command, or accepted queued prompt is active.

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
command policy through its session capabilities. A second client-side queue for
commands and shell work duplicates scheduling rules and forces the UI to keep a
drain task, command barriers, discard callbacks, and picker coordination.

Rejecting non-side-channel commands while busy makes the behavior explicit and
keeps the client small. It also avoids ordering ambiguities such as whether a
queued `/clear` should discard prompts that the app server has already
accepted.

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
  on the idle-only path; only `/compact` may be queued behind a running turn.
- Keep settings commands that a turn reads on the idle-only path and write
  config directly after the user confirms the picker. Model and thinking picks
  are the exception: send them through `config/model/write`, never
  `config/write`, so a running turn parks them.
- Do not add command, shell, callback, or barrier variants to the prompt queue.
  New queued work belongs in an explicit app-server API.
- Preserve the submitted input when rejecting a busy command so the user can
  retry it after the active work finishes.

## Flag To User When

- A proposed side-channel command mutates state that the active turn can read.
- A change introduces a client-side deferred queue or local ordering barrier.
- A delivery surface needs a new kind of queued work that the app-server
  protocol does not support.
