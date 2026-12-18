# 0013 Queue Selection and Edit Mode for Queued Prompts

## Decision

When the app-server prompt queue is non-empty and either an agent turn is
active or the server holds the queue paused (after an interrupted or failed
turn), pressing Up enters queue selection mode. The newest queued prompt is
highlighted while the input remains focused and locked.

In selection mode:

- Up and Down move between queued prompts.
- Backspace or Ctrl+C removes the selected prompt through
  `session/turn/queue/remove`.
- Enter loads the selected prompt into the input for editing and acquires a
  server-side edit hold via `session/turn/queue/edit/start`, preventing the
  server from promoting or wait-steering the item while the user edits it.
- Escape exits queue mode and restores the original draft.

Submitting an edit calls `session/turn/queue/edit/save` when an edit hold is
active (falling back to `session/turn/queue/replace` when the backend does not
support edit holds or the item had no server id yet). The server keeps the
prompt's queue ID and FIFO position, releases the hold, and drains the queue if
the previous turn already finished. Saving the edit also
exits queue selection mode entirely: the highlight, edit state, and
consumed-edit state are cleared and the pre-queue draft is restored,
so the normal bindings resume — a later empty Enter steers the running
turn and Escape interrupts it. Escape while editing discards
the edit, releases the hold via `session/turn/queue/edit/cancel`, and returns
to selection with its controls hint. Switching sessions abandons any active
hold via `session/turn/queue/edit/abandon`. Shell
commands and slash commands are never present because the app-server
queue accepts user turns only.

When the agent is busy and the queue is empty, Up falls back to normal history
navigation.

## Paused queue

An interrupt or a failed turn leaves the queue paused, and the user most
often wants to revise those prompts before releasing them. Queue mode stays
available there, and the paused queue header names Up next to Enter until
queue mode opens, where both keys act on the selection. Edits and
removals keep the queue paused, and an emptied edit never releases it. An empty
Enter outside queue mode resumes the queue, and so does a new prompt or skill
typed at the composer, which joins the queue and sends it along.

Up therefore no longer recalls input history while a paused queue holds
prompts. This is the same precedence as during a turn and only lasts while the
queue holds prompts, since the server never keeps an empty queue paused. The
history entries Up would recall first are those queued prompts, and editing a
recalled copy would enqueue a duplicate. Ctrl+R still searches the whole
history.

## Delivery

Each prompt queued while busy is its own app-server queue item, enqueued with
`session/turn/enqueue`. The server promotes them one at a
time, so the agent receives each queued prompt as its own turn, like in the
desktop app. Edit and remove act on the selected prompt's item only.

The CLI sends the next prompt only once the previous enqueue answered, so the
server queues prompts in the order the CLI shows them. Each send first runs
`workspace/prompt/prepare`, whose duration depends on the prompt's mentions and
images, then `session/turn/enqueue`: sent together, a plain prompt could reach
the server before a slower one typed earlier. A prompt still waiting
its turn is unsent: removing it is local, and a session handoff carries it to
the new session like any unsent prompt. A prompt removed before its enqueue answer
lands is never restored from a queue update, and is removed with
`session/turn/queue/remove` once the server accepts it. If the server already
promoted it by then, the removal fails and the prompt runs.

## Steering the queue

While an active turn is running, empty Enter or Ctrl+Enter sends the oldest
queued prompt into that turn as steering. Empty Enter on a paused queue resumes
normal queue delivery instead.

For Unified Harness sessions, `QueueController` calls
`session/turn/queue/steer` with only the queue item ID and expected active turn
ID. The server uses the content already stored in the queue. The client does
not remove the item, call ordinary `turn/steer`, or rebuild the item after an
error.

The queued entries remain pending and keep their positions while the request
is in flight. A matching user `history/entryAdded` event with
`source = turn_steer` marks them sent in place. Because the event stream is
processed sequentially, output accepted before that history entry stays above
the steered message and later output stays below it, including while subagents
are running.

Only one atomic queued steer may be in flight. Later submissions wait for it to
settle, and edit or remove actions cannot overtake it. If the connection drops,
the next authoritative session snapshot resolves whether the message entered
history, remained queued, or started through normal promotion. The client never
re-enqueues an uncertain request.

## Server-owned queue and busy state

Every `turn/queueUpdated` and session snapshot is authoritative: a prompt the
server no longer holds leaves the local queue and the transcript. The one
exception is the head a `turn/queueUpdated` takes off an unpaused queue to
start it while no turn runs: it stays shown until `turn/started` or
`turn/completed` names it, and any other turn start means it was removed. A
snapshot is the whole picture, so it never leaves a prompt being promoted: its
`turns[].queueItemId` tells a prompt that ran during a disconnect from a
removed one, and both leave the queue.

Resuming a held queue shows the loader at once, since the server starts its
head next; a refused `session/turn/queue/resume` holds the queue again and
says why.

The loader runs while a turn runs or while the server will start a queued
prompt on its own: one is being promoted, or the sent head waits on no pause,
edit hold, or interrupt. A completed turn followed by a queued one therefore
never flickers idle, and its completion notice waits until the client lands
idle.

Escape before the server started the work interrupts exactly that work's
turn, named by its queue item ID (or `/retry`'s pending start), whenever it
starts; another turn starting settles the interrupt without touching it.

## State ownership

`QueueController` (`vibe/cli-rust/src/message_queue.rs`) owns the queued
prompts and the selection and edit state machine: the highlighted prompt, the
edit and consumed-edit state, and the draft saved when queue mode opened. It maps
app-server queue IDs to pending transcript entries and performs replace,
remove, and Unified queued-steer requests. The chat input and transcript only
render that state. None of them owns turn scheduling or reconstructs
server-owned queue content.

## Input locking

Selection mode locks the chat input read-only, hides the caret, and intercepts
the navigation, edit, remove, and escape keys before any editing key handles
them. Edit mode unlocks the input and loads the selected prompt.

While queue mode is active, the queue key handler runs before the app-level
Escape binding, so Escape cancels the selection or edit instead of
interrupting the turn.

## Key hints

While queue selection or editing is active and the composer receives keys, its
controls replace the loading line's turn hints (interrupt, steer, cancel last
queued message) for exactly as long as the mode lasts. Hints
are derived from the same state the keys dispatch on at render time, never shown
on a timer: a turn hint is offered only when its key would perform that action
(for example, Enter to steer only on an empty, steerable input).

## Promotion races

The app server can promote the oldest queued prompt while the user is selecting
or editing it. Numeric queue indices then shift, so the UI tracks the selected
prompt by its transcript entry ID.

- If a selected prompt starts, the next navigation re-reads the queue and moves
  selection to the nearest surviving prompt.
- If an edited prompt starts while the user is typing, the UI keeps the text and
  asks whether to submit it as a new prompt or discard it.
- Saving an edit resolves the selected entry ID again before sending. If the
  prompt has started by then, it uses the same copy-on-write path.

## Rationale

Selection before editing avoids changing queued text accidentally and lets the
user delete a prompt without loading it into the input. Entry identity avoids
editing or deleting the wrong prompt when FIFO promotion changes numeric
indices.

Keeping the UI state separate from the input history also avoids mixing
persistent input history with temporary app-server queue entries.

## Agent Guidance

- Queue selection applies only to app-server-backed prompts.
- Re-prepare edited prompts so file mentions and images match the new text.
- Resolve edits and removals by transcript entry ID immediately before sending
  the app-server request.
- Apply every queue snapshot as authoritative; derive busy and idle from the
  server's turns and queue, never from a timer or a guess.
- Keep queued entries pinned until the matching steering history entry arrives;
  do not infer steering from assistant output or subagent completion.
- Reconcile an uncertain queued-steer request from the session snapshot; never
  re-enqueue it from client state.
- Keep queue selection and edit state in `QueueController`; the chat input and
  transcript only render it.
- Derive key hints from the predicates their key handlers use; do not show
  queue-mode hints through timed notices.

## Flag To User When

- Shell commands or slash commands are added to queue selection.
- An edit bypasses `queue/replace` or a removal bypasses `queue/remove`.
- Unified queued steering is split into client-side remove and steer requests.
- A delivery heuristic depends on assistant messages or subagent completion.
- A cached numeric index is used after the queue may have changed without
  re-resolving the selected entry.
