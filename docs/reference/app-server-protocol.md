# App-server protocol and lifecycle reference

This page records the client-facing protocol mechanics. Architecture decisions
live in [0009](../adr/0009-app-server-boundary.md), with Runtime ownership in
[0002](../adr/0002-core-engine-and-delivery-surfaces.md) and feature ownership in
[0018](../adr/0018-modular-app-server-capabilities.md). Those module boundaries
guide new work; the current dispatcher and adapters still contain coupling.

## Public contracts and transports

The authoritative method catalogue and parameter/result models are in
[`vibe.app_server.protocol`](../../vibe/app_server/protocol.py).
[`models`](../../vibe/app_server/models.py) owns public session, history,
callback, effect and resource values; focused modules own redacted views.
`ProtocolModel` provides strict camel-case serialization and unknown-field
rejection. Server-only adapters translate private values into these models.

The public Python facades are `AppServerHost`, `AppServerSession`,
`ClientToolHandler` and `SessionExitSummary`. Attached clients receive values,
not Runtime/Core objects or registries. Launch and setup code may perform
pre-session bootstrap without owning a live session.

Serialized in-process queues, newline-delimited stdio and the
[shared app server](#shared-app-server)'s local socket or named pipe share
JSON-RPC 2.0 models and handlers. In-process calls do not bypass
serialization. Transport queues are bounded; the stdio writer preserves order
and applies backpressure.
Stdout carries JSON-RPC only; human logs use stderr or the configured log file.

The client's reader-to-`incoming()` handoff is intentionally unbounded. The
reader resolves request futures, while an event consumer can issue a snapshot
request during gap recovery. Bounding that handoff can block the reader behind
notifications while the consumer waits for a response, deadlocking both.
Transport backpressure must preserve this request/response progress guarantee.

## Initialization and attachment

Each connection follows this order:

1. Send `initialize` with client identity and advertised capabilities, and
   optionally `account` (`{organizationId, workspaceId, userId}` or `null`):
   opaque strings naming the account the client is signed in to.
2. Receive server identity (`serverInfo`), wire protocol version
   (`protocolVersion`, currently `1`), process identity (`processId`),
   credential acknowledgement (`platformCredentials`) and, on CLI connections,
   the bound auth mechanism (`cliAuthMechanism`). `protocolVersion` is
   response-only so older servers whose `InitializeParams` rejects unknown
   fields never reject newer clients. Older servers omit `protocolVersion`
   (`None`/`undefined`), and their `events/read` is an empty stub that never
   returns `stale_cursor`, so clients must use `session/read` for recovery when
   `protocolVersion` is absent.
3. Send `initialized`.
4. Use passive host operations, or open a session through `session/start`,
   `session/resume` or `session/continue`.
5. Adopt the returned snapshot and consume the attached live event stream.

Ordinary requests require initialization, which occurs once per connection.
Server construction does not eagerly open a session. `AppServerHost` provides
passive catalogue, history, config-schema and workspace-trust operations.
`setup/status`, `setup/store-credential`, `setup/load-credential` and
`setup/submit-choices` operate without an attached session; the server owns
credential persistence. `setup/store-credential` stores a provider's key in the
system keyring, else `~/.vibe/.env`; its optional `cwd` names the directory whose
config (organization config included) defines the provider. A `completed`
response carries `sameAsProcessEnv: true` when the session's environment (the
client's on a shared server, else the parent's) exports the very key it stored
(omitted otherwise): the shell's copy then shadows nothing, and the setup wizard
skips its "set in your shell environment" exit warning. `setup/load-credential`
stores nothing: it makes a key another process already stored usable in this one.
Each model in a config view carries `missingApiKey` (`provider`, `envVar`) when its
provider's key cannot be found, and `costBudgetAvailable`: whether the model has
configured rates, so a goal on it can take a cost budget (`goal/set` refuses one
otherwise). Older servers omit it and have no cost budget: read absent as `false`.
Opening a session transfers the connection to `AppServerSession`.

The `initialize` response's `shellCommandSyntax` names how the shell running
`session/shellCommand` reads quotes: `posix` (any `$SHELL` on macOS and Linux,
read as POSIX sh even for fish, nu or pwsh; Git Bash on Windows) or `cmd`
(cmd.exe, when Windows has no Git Bash). The CLI quotes the paths it inserts into
a `!` command for it; older servers omit the field. Clients must ignore values
they don't know, so later values stay compatible.

Known gap: under `cmd` a double-quoted path does not reach cmd.exe intact yet,
since the spawn escapes its quotes (VIBE-7011).

A client that shows each turn's todo list inside the turn sends
`initialize.capabilities.todoPlan: true`. Sessions it opens then carry a
"Plans" section in their system instructions: write a todo list before
multi-step work, send it in a response of its own, and write it again at the
start of every reply that continues an unfinished plan. A headless session, a
session started with `agentConfig.todoPlan: false`, or one without the `todo`
tool, gets no such section. The app server turns `todoPlan` off for the
sessions a Vibebot thread starts, since no one watches their turns. Subagents
never get it either: a declared agent without a prompt of its own runs its
parent's instructions without the section. Other clients (the CLI) send nothing
and get no section.

One `AppServer` instance currently owns one attached root and its child-session
registry. The protocol does not promise multiple simultaneous attached
observers of one Runtime.

Clients send typed action/resource requests. Servers send typed state/resource
notifications and participation requests (`callback/call`, advertised
`clientTool/*` operations and advertised `session/spawn`). Queue editing and queued steering commit independently
of response delivery: their state updates may precede the response, and a lost
response does not undo acceptance. The running checkpoint for `session/compact`,
and the updates the session made before it, can also precede the reply. Other
accepted responses precede notifications caused by that action. Attachment
establishes the snapshot, watermark and live route atomically so there is no
read/subscribe gap.

## Session operations and turns

`session/start` creates an attached session. It can also carry the session's
agent (`agentConfig.agent`), approval policy (`agentConfig.approvalPolicy`),
title, model, reasoning effort and first turn,
applied and pinned as the matching mid-session changes are: like
`config/model/write`, the model and level also become the user's default unless
`sessionOnly` is set. If a choice or the first turn fails, the server deletes
the session it opened and fails the start. `project` (`{kind: "local" |
"cloud", id}`) stamps the session's metadata with its project once; forks,
rewinds and `/clear` replacements inherit their source's stamp. Without it, as
from the CLI and `vibe-acp`, the server stamps the local project a listing would
match on the `cwd` (see the `PublicSession` project stamp below), or leaves the
session unstamped when none matches or the projects cannot be read. Clients see
the stamp once the session is first saved, at the end of its first turn.
`{kind: "none"}` starts a
projectless session, which takes no worktree. Without a `cwd`, the server runs
it in a new folder under `~/.vibe/scratch/`. No trust decision ever applies
inside `~/.vibe/scratch/`. Resume loads saved state;
continue selects the latest eligible session. List, stored read and history
are passive operations. Fork creates an independent session from a supported
boundary; `session/stop` flushes and shuts down the attached session, leaving
a running turn to resume (see [Reconnect, shutdown and
security](#reconnect-shutdown-and-security)).

Turn input uses structured entries and content. App-server preparation and
Runtime execution determine model-visible input; clients do not construct
private messages or maintain a second prompt renderer.

A session has at most one active turn:

- `turn/start` requires idle state and starts work immediately.
- `turn/steer` adds input to the expected active turn, without queueing a future turn.
- `turn/interrupt` targets the expected active turn of the attached root
  session or of one of its subagents (by that subagent's `sessionId`). If the
  targeted session is running a different turn, it answers `stale_turn` (with
  `activeTurnId`); if it has no active turn, it answers `conflict` (`No active
  turn`); an unknown session id answers `not_found`.
- `turn/retry` re-runs the expected turn when it is still the latest one and it
  failed with a retryable error or was interrupted, by starting an injected turn
  that asks the model to finish the pending request; `instructions` adds user
  guidance. It requires idle state, and refuses with `conflict` and
  `data.reason: "nothing_to_retry"` otherwise.
  Every `PublicTurn` carries `retryable` from the same status and error-code
  rule, so clients offer retry without keeping their own list of error codes.
  Only the latest turn's value means it can be retried now: older turns keep
  theirs, and `turn/retry` refuses them.
  Once the retry's response is sent, the retried turn's id joins the session's
  `retriedTurnIds`, published before the retry's turn starts and kept across
  reopening the session. A retry whose response is abandoned never runs, and
  records nothing. The id is written to disk after the retry started: if that
  write fails, it is logged, and only a reopened session shows the turn's
  error again. Clients drop a recorded turn's error once a later turn exists,
  since the retry answers it.
- `session/turn/enqueue` accepts context entries followed by at most one user
  entry as a separate future turn, without changing the active turn.

Expected turn IDs reject stale control requests. If enqueue finds an idle,
unpaused session, exactly one item is promoted after the enqueue response.
This handles busy-submit races without changing `turn/start` semantics.

### Runtime generation fencing and delivery receipts

Each time a live session runtime attaches (`session/start`, `session/resume`,
`session/continue`, or `session/fork` with `attach: true`), the server generates
a fresh opaque, non-empty string token `runtimeGeneration` in memory for that
attachment. Every stop/reopen, reattach, or process restart produces a new
token. Live responses to `session/start`, `session/resume`, `session/continue`,
attached `session/fork`, `session/read` (for an attached root session; omitted
for closed or child reads), `turn/start`, and `turn/steer` include
`runtimeGeneration`.

- `turn/start` and `turn/steer` accept optional `expectedRuntimeGeneration`
  (non-empty string). When provided and mismatched against the attached
  session's active runtime generation (or when nothing is attached, the backend
  has no active generation, or attachment teardown is in progress), the server
  fails closed with wire string error code `"stale_runtime_generation"` and
  `data: {sessionId, expectedRuntimeGeneration, activeRuntimeGeneration}`
  (where `activeRuntimeGeneration` is `null` when no live generation is active)
  without starting or steering a turn. This error is not retryable as-is:
  clients must call `session/read` or `session/resume` to obtain the new
  `runtimeGeneration`. Only `turn/start` and `turn/steer` accept
  `expectedRuntimeGeneration`; `session/turn/enqueue`, `turn/retry`,
  `turn/interrupt`, and queue mutations are out of scope for runtime-generation
  fencing.
- `turn/start` and `turn/steer` accept optional `deliveryId` (non-empty string)
  for admission correlation. When `deliveryId` is set without `idempotencyKey`,
  it acts as `idempotencyKey`; passing both with different values fails with
  `invalid_params`.
- For non-injected user prompts, `turn/start` populates `turn.inputEntryId`
  (preserving caller-supplied `clientUserMessageId` or minting a deterministic
  message entry ID matching the actual history entry) and echoes `deliveryId`
  and `runtimeGeneration`. `turn/steer` returns `{accepted: true, lastEventId,
  turnId, messageEntryId, deliveryId?, runtimeGeneration}` where
  `messageEntryId` matches the actual `turn_steer` user history entry.
- Within a live attachment, the server keeps a bounded in-memory LRU window
  (the most recent 256 receipts, ambiguous steers, and entry claims) so
  retrying recent `turn/start` or `turn/steer` calls with the same `deliveryId`
  / `idempotencyKey` returns the original admitted receipt without re-running
  or double-steering, and reusing a key across a different method or
  `expectedTurnId` fails with `conflict`. For older completed turns evicted
  from the in-memory window, or across a crash or reconnect, clients reconcile
  delivery against persisted session history and event replay (`session/read` /
  `events/read`) using the returned or deterministic `messageEntryId` (no
  separate on-disk receipt journal is written).
- On the local direct runtime path, when the client opts in via
  `initialize.capabilities.turnSteered: true` (default `false`), the server
  emits a sequenced `turn/steered` notification (`{eventId, sessionId,
  emittedAt, turnId, messageEntryId, deliveryId?}`) through the normal event
  stream and `events/read` replay buffer once the runtime confirms that a
  steered message was delivered to the model. Clients that do not declare
  `turnSteered: true` do not receive `turn/steered` notifications (either live
  or via `events/read`) and observe a contiguous `eventId` stream with no gaps.
  Initial `turn/start` delivery already emits `turn/started` with populated
  `turn.inputEntryId`. (Session API and target runtime `turn/steered`
  projection is tracked as a follow-up once the runtime exposes
  `TurnSteeredObservation` over the Session API.)

`turn/start` takes an optional `injected` flag (default `false`); `turn/steer`
does not, and rejects it as an unknown field. Injected input reaches the model like any other input but creates no
public user entry: no `history/entryAdded` user message, no bubble to render.
The server uses it for its own notes and goal continuations; a client sending
user input leaves it unset.

A client mentions a plugin by adding `{type: "vibe.plugin_mention", name}` to
the input's `userDisplayContent` (`turn/start`, `turn/steer`, or the user
entry's annotations on `session/turn/enqueue`), `name` being the plugin's
identity. The marker decides, not the text: a client may also write `@` and the
plugin's name or display name in the text, and while the input carries a
marker, the server reads no `@` word matching a mentioned plugin's name, its
display name, or the display name's first word (case ignored) as a file to inline. A client offers a mention only for
the `plugin_catalog/read` entries marked `mentionable` (the rule the server
applies), labelled with `displayName`, or `name` when it has none.
For each mentioned plugin that is on, the server adds a note for that request
naming the plugin's skills and tools (at most 30 skills, and 20 tools per
server or connector); a plugin with exactly one skill the user
may invoke also gets that skill loaded, as `/plugin:skill` would. A plugin that
is off or gone, or that has no skill or tool to list, adds nothing. Public history, the queue and the session preview
show the text and keep the marker, so a client renders the mention again after
a reload; a loaded skill shows as a settled `skill` effect.

A completed turn may carry `finalAnswer`: the text of the answer that ended
it, never a draft a hook sent back for a retry. When it is absent, a client
reads the turn's last assistant message from history. A turn a hook skipped or
rejected carries `skipReason` or `rejectReason` instead.

A turn that fails carries a `PublicError` whose `code` names the cause.
`usage_limit` means billing refused the request (HTTP 402): a Vibe plan's
included usage is used up, a spending limit is reached, or an API-key account
has no credit left. Its `message` carries billing's sentence when there is one.
Retrying does not help until the usage resets, pay-as-you-go is enabled, the
limit is raised, or credit is added.

## Accepted turn queue

The app server owns queue state for Sessions on the Session API path; on the
direct path the local runtime still does. Either way the queue is kept while
the session is open: queued items, pause state, edit holds, idempotency and
completion receipts. Reconnecting to the same live session recovers public
queue state; closing the session or stopping the process discards it. Durable
execution recovery does not imply persisted future prompts.

On the Session API path, the app server starts the next queued prompt itself
when the Session follower reports a completed turn, through the same path as a
client `turn/start`, with the queue item's user entry ID as its message entry
ID. While the queue holds items, paused or not, every other turn start is
refused with `turn_queue_pending`: a client `turn/start`, a scheduled loop, a
goal continuation, and a message from another session that would start a
turn. One exception: a client's injected `turn/start` (`/retry`, `turn/retry`)
runs ahead of a paused queue. The queue resumes once that turn completes and
stays paused when it fails or is interrupted; a `session/turn/queue/resume`
sent while it runs outlives its failure, not an interrupt. A session whose
channel closes while its queue holds a prompt that can
run stays open with no channel and runs it; it stops once the queue is empty
or paused. A queued prompt whose start is refused, because a compaction or a
move holds the session, is tried again with backoff; the queue pauses after
repeated refusals.

The `session/turn/queue/*` family provides read, remove, replace, edit/start,
edit/save, edit/cancel, edit/abandon, steer and resume. Queue rules are:

- Stable item IDs and FIFO order; adjacent prompts remain separate turns.
- Replace uses structured entries and preserves ID, creation time and position.
  A removed or already-started target returns `not_found`.
- Completed turns promote at most one next item. Failed or interrupted turns
  retain the remaining items and pause automatic draining.
- Remove and resume are idempotent. Enqueue and replace accept idempotency keys;
  keys remain reserved for the live session and conflicting reuse fails.
- A fixed size limit rejects overflow without modifying the queue.
- Shell/slash commands, scheduled loops and other unsolicited work are not
  prompt-queue items; unsolicited work cannot overtake accepted user turns.

Promotion removes the item before `turn/started`; the public turn retains its
queue item ID. Queued input enters public history only when accepted into
execution. Notification order is `turn/completed`, the queue update, then the
next `turn/started`.

Backends that support queued editing provide an exclusive edit identified by
the queue item ID and a client-generated `editId`. Start holds that item so it
cannot run; older queued items may continue. Save atomically replaces its
content and releases the hold. Cancel releases the hold with the original
content unchanged. Both allow draining unless the queue is paused. Edits have
no timeout or renewal request. Abandon clears the matching unfinished edit,
preserves the original item and pauses the queue. An accepted Save or Cancel
survives a lost response and takes precedence over later abandonment.

Queued steering takes session ID, queue item ID and expected active turn ID,
without resending content. The queue's owner submits the prepared content and
retires that exact queue item once the Runtime accepted it. A successful
retry for the same expected turn returns its receipt without steering twice;
reuse with another turn conflicts. Stale turns, missing items and unsupported
queued context fail without queue mutation. The current implementation accepts
user-only queued steering and rejects items with context entries.

The adapter flushes projected events through the steering watermark. The Rust
CLI keeps queued entries pending until the matching `history/entryAdded` user
entry with `source = turn_steer` and the message entry ID arrives, preserving
output order. While steering is unresolved, later submissions, edits and removals
cannot overtake it. After disconnect, reconcile the snapshot: a matching
history entry means steering succeeded, an unchanged item means it did not,
and a turn carrying its item ID means normal promotion occurred. Do not
re-enqueue the message speculatively.

Busy-command policy is in [0012](../adr/0012-two-phase-slash-command-execution.md).
Clients do not schedule accepted turns or deferred settings independently.

## Public state and event reduction

`PublicSessionState` is a lossy renderable projection: format, session metadata,
event watermark, a history page, open callbacks, current/terminal turn, queued
turns and pause state, and the current model retry. It cannot restore execution.
Only Runtime reads its private execution store.

History entries are message, reasoning, effect, callback, checkpoint, notice
or agent result variants. An agent result records how one Turn of a subagent
ended (completed, failed or cancelled), as its parent's model received it. IDs are stable. In-progress entries accept typed patches; completed
entries are immutable during normal event reduction. One effect spans call,
output, approval, result, duration and terminal state. Tool names are data;
bounded semantic categories select rich rendering with a generic fallback.

Manual compaction preserves session identity. When the engine starts summarizing,
`history/entryAdded` announces an `in_progress` compaction checkpoint. A client
reattaching to the live session can read that same entry in history. A refusal
before the engine starts produces no running checkpoint. The `session/compact`
reply still returns the new state on success or an error on failure; the terminal
history update settles the same entry after the reply. If the requesting
connection is lost, there is no reply to wait for. The live session keeps
compacting. A reconnecting client adopts a fresh snapshot and follows updates
from that point; it does not need to issue `session/compact` again. Requests
to replace or delete the attached session return `conflict` until compaction
settles, and `session/compact` returns `conflict` until such a replacement or
delete finishes. A delete finishes even if its request is cancelled.

Rewind can
explicitly truncate in place or create a fork. Running background processes
refuse `session/rewind` with a `CONFLICT` whose data `reason` is
`background_processes_running` and whose `details.processes` gives each one's
`command`, unless its `stopBackgroundProcesses` is set: they are then stopped
first. `session/rewind/summarize`
replaces one side of a user message with a summary, in place, guided by
optional `extraInstructions` as for `session/compact`. Its required `scope`
says which side: `"from_here"` truncates at the message like an in-place
rewind and ends the history with a `summary` checkpoint, unless a carried
child result (below) adds its own entry after it; `"up_to_here"` drops
the turns before the message and starts the history with that checkpoint. The
app server writes the summary with the compaction model before it cuts
anything. The checkpoint's `details` always hold `entryId`, `summary` and
`scope`; the model reads the summary in place of the dropped turns. It restores
no files and refuses the cut (`CONFLICT`) if the conversation changed while
the summary was written. Running background processes refuse it the same way,
before the summary is written, unless its `stopBackgroundProcesses` is set:
they are then stopped right before the cut, and the model hears of each stop.
A turn that starts while either cuts refuses it with `CONFLICT`. Input for the
agent that arrives meanwhile, such as a subagent's result, refuses a rewind the
same way; a summary carries it into the new context instead, keeps its public
entry in history after the checkpoint, and wakes the agent afterwards as it
would have. The carried entry is part of the same `session/rewind/summarize`
response, not something a later read adds. Retrying a rewind that already landed
returns `CONFLICT` with the message "The conversation was already rewound to
this message." If the session is deleted or shut down while a rewind or
summary cuts, it fails with `CONFLICT`, `data.harnessCode` `session_busy` and
`data.reason` `closed_during_cut`.
Clear/context replacement may
return a new session. Every such mutation returns authoritative replacement
state. Handoffs contain old identity, replacement state, watermark and log
summary; clients adopt them atomically before later events. Root replacement
is serialized and closes staged resources if adoption fails.

Projection events carry positive monotonic IDs within their session: a
connection carries the root's sequence and, for a client that asks for them,
one sequence per child (see below). Session events the server announces itself
(`artifacts/created`, `artifacts/updated`, `artifacts/dismissed`, the `session/updated` that announces
a folder or worktree change, and the `history/entryAdded` of a worktree
failure) take the next ID of the same session sequence. The snapshot's
`eventId` is its watermark.
Reducers, per session:

1. Ignore IDs at or below the watermark.
2. Accept the next ID.
3. Treat a larger ID as a gap.
4. Recover through `session/read` or a fresh atomic subscription, replacing
   the projection and reconciling public events.

Subscriptions do not promise historical replay across connections or processes.
After restore, adopt the new snapshot's watermark rather than assuming the
previous live event sequence is reusable as a durable log.

### Bounded event replay (`events/read`)

Each connection keeps a bounded in-memory ring buffer of the post-projection
sequenced notifications (`eventId >= 1`, including host-announced events) it
has emitted per session (up to 512 events per session across at most 32
sessions, capped at 8 MiB retained per connection and 1 MiB per single event,
LRU-evicted, and cleared when a session is replaced, deleted, stopped, the
connection detaches, or the server closes). Unnumbered notifications
(`eventId == 0`) and non-session notifications are not buffered. Oversized
single events (for example large inline images) still deliver live as usual,
but advance the session's replay watermark so replay across that omission fails
closed with `event_gap`.

`events/read` accepts `{afterEventId?, filters?, batchSize?}` where `filters`
has `{sessionIds, rootSessionIds, parentSessionIds, eventTypes}`, `batchSize`
defaults to `100` (`1..512`, also bounded to 2 MiB per reply), and the response
is an `EventBatch`: `{type: "events", events: [{eventId, sessionId, method,
params}], oldestEventId, hasMore}`:

- Clients must check `initialize.protocolVersion >= 1` before relying on
  `events/read` for catch-up; when `protocolVersion` is absent, fall back to
  `session/read` directly because older servers return an empty `EventBatch`
  stub instead of `stale_cursor`.
- With empty `filters`, `events/read` scopes strictly to the connection's
  attached root session (never child or other sessions), returning an empty
  batch when no session is attached. To replay a child session, pass its ID in
  `filters.sessionIds: [childId]`.
- `events/read` is strictly single-session because `eventId` is per-session:
  passing `filters.rootSessionIds`, `filters.parentSessionIds`, or more than
  one entry in `filters.sessionIds` fails with `invalid_params`, as does
  passing `afterEventId` when no session is attached and `filters.sessionIds`
  is empty.
- When `afterEventId` is given and falls outside the retained contiguous window
  (`afterEventId + 1 < oldestEventId`, `afterEventId` exceeds the latest
  retained ID or exact attach baseline, or the connection has no retained
  window covering `afterEventId`, including after eviction, oversized-event
  omission, restart, or on a different connection), the server fails closed
  with `stale_cursor` and `data: {reason: "event_gap", sessionId, afterEventId,
  oldestEventId}`. Clients recover from `event_gap` by falling back to
  `session/read`.
- `events/read` complements `connection/resync`: after a short drop or
  slow-client backpressure on the same connection, a client may call
  `events/read` from its last applied `eventId` to replay missed events
  without a full `session/read`, falling back to `session/read` on `event_gap`
  (and still re-subscribing global feeds as `connection/resync` requires).

Notifications include session snapshots/handoffs/updates, history additions
and patches, queue updates, turn start/steer-delivery/completion and session
statistics. Warnings, errors and resource notifications remain typed.

`PublicSessionState.retrying` is present only while the live turn waits for a
model retry. It clears before resumed output, terminal state, interruption,
shutdown or replacement. Numbered snapshots carry retry changes. Reducers keep
an already-loaded contiguous history prefix when a same-session live snapshot
overlaps it; explicit resync and handoff replace state. The unnumbered
`turn/retrying` compatibility notification remains for existing ACP/VS Code
clients. New reducers derive retry presentation from canonical state.

## Callbacks and client tools

The callback lifecycle records an open public entry and blocked effect, sends
`callback/call` to an advertised responder, receives delivery acknowledgement,
then accepts the semantic answer through **`callback/result`**. Runtime validates
correlation and resolves the pending execution request once. Identical semantic
retries are no-ops; conflicting second responses fail. Still-open callbacks
remain in `activeCallbacks` and are redelivered on live reconnect. When
`session/resume` or `session/continue` attaches a session whose turn is still
running, such as a turn recovered after a restart, the server first sends that
turn's `turn/started` again, so the client can follow and interrupt it. Its open
callbacks follow as `callback/call`, after the resume response and after that
`turn/started`; if the event stream does not deliver `turn/started` within five
seconds, they are sent anyway.

A client never loses its connection over a callback. One whose kind the client
did not advertise in `callbackKinds` is not sent: it is rejected, as is one the
client refuses (an error response, `accepted: false`, or a malformed
acknowledgement). A rejected question fails the question's tool call, and the
model goes on (with the local runtime called directly, the Turn fails instead).
A `callback/result` for a question whose `output` is not a
`user_input` answer fails with `invalid_params`, and the question stays open
for another answer.

`session/pendingCallbacks/read` `{status?: "open" | "settled", cursor?, limit?}`
lists, in one place, the open (default) or recently settled approvals and
questions of the connection's owner, so a client can show them outside each
session's pane: each entry's `sessionId`, `title` (its title, else its
preview, or `null`), `cwd`, `project` when the session has one, `openedAt`,
`closedAt` (when settled) and `callback`, the `PublicCallbackEntry`
`callback/call` delivers (an approval's `choices`, a question's `request`, and
its terminal `state` when settled, with large tool payloads stripped). Open
entries are oldest `openedAt` first; like `session/turnsInFlight/read`, a
multiplexed process answers for the other multiplexed processes of its Vibe
home and names those that did not answer in `unanswered` (`cursor` is rejected
with `invalid_params` and `limit` is ignored). Settled entries are persisted
per owner under `$VIBE_HOME/pending-callbacks` (up to 200 entries / 30 days,
shared across processes), returned newest `closedAt` first with keyset
pagination (`limit` `1..100`, default `50`; `nextCursor` is omitted on the last
page and on open reads so older `extra="forbid"` peers stay compatible; a
malformed `cursor` or out-of-range `limit` fails with `invalid_params`).
Deleting a session scrubs its settled entries across every owner's file and
archiving hides them dynamically; settled reads overlay live `title`, `cwd`,
and `project` from the session store, and both archive and delete emit
`session/states/changed`. Only a root
session's own `approval` and `user_input` callbacks are listed: not a
subagent's, not those of an archived session or of one a session host started,
and no other callback kind. Servers older than `status`/`cursor`/`limit` reject
those fields with `invalid_params` (`extra="forbid"`), so clients omit `status`
for default open reads.

`session/pendingCallback/answer` `{sessionId, callbackId, kind, output}`
answers a listed callback as `callback/result` would, after the same checks
as the list, and answers `{answered: true}`. The pane's prompt then closes as
for any answer: the first answer wins. A refusal answers `{answered: false,
reason}`: `not_open` (answered already, or its turn ended), `not_listed` (the
list leaves it out), `kind_mismatch` (`kind` is not the callback's),
`invalid_output` (`output` is not of `kind`, an approval's decision is not one
of its `choices`, or the Runtime refused it), or `session_not_here` (neither
this process nor any other multiplexed process of its Vibe home that answered
holds such a session of the owner). Like the list, a multiplexed process
passes the answer to the process that holds the session, over loopback; when
none that answered holds it and one did not answer, the request fails with
`internal_error`, its `data` the processes that did not answer.

A client that declares `capabilities.sessionStates: true` is sent
`session/states/changed` `{sessionId}`, whenever the status or the set of
open callbacks of one of its owner's root sessions changes: a turn starts or
ends (including when a left turn resumes on restart), an approval or a
question opens or closes. Messages a turn streams change neither and send
nothing. Each process compares a session's state with the last one it saw, and
tells its own listening connections; a multiplexed process also tells the
other multiplexed processes of its Vibe home, so a client connected to one of
them hears the changes of all. The client reads again what it shows for that
session (such as `session/list` with `sessionIds` or
`session/pendingCallbacks/read`).

The notice carries `settledChanged: true` when that session's settled
callbacks changed too: an ask was filed (answered from the list or in its
pane), or the session was archived or deleted. Those are the only changes
that move what `session/pendingCallbacks/read` returns with `status:
"settled"`, so a client that pages through that history reads it again on
such a notice, and when its stream starts, and on no other change; every
notice still moves the open list.

The list, the answer and this notice cover the other processes only through
the multiplexed processes' loopback link (`--multiplex`, as Desktop starts
them by default). A process that serves one channel has no such link: it
lists, answers and tells only what it runs itself.

An `approval` callback's `detail` names what the client may answer and what a
remembered answer would cover:

- `choices`: the answers offered (`approve`, `approve_for_session`,
  `approve_permanently`, `deny`, `cancel_turn`). Offer only these.
- `gate`: what asked: `classify` (smart approve's classifier), `guard` (smart
  approve's guard, for a call no rule or classifier may clear: a protected write,
  a risky push, a whole secret file; an answer to it is remembered as that exact
  call, for the session only), `ask` (the permission gate) or `hook`; `null`
  from a Runtime that predates it, and `unknown` for a gate this server does
  not know, whose prompt offers no remembering answer.
- `reason`: why it asks (smart approve's risk reason), or `null`.
- `grantScopes`: for each remembering answer offered, the list of
  `{kind, subject}` it would cover. The client words them, joined with `, `:

  | `kind` | `subject` | Wording |
  | --- | --- | --- |
  | `reads_under` | folder, e.g. `~/notes` | reading files under ~/notes |
  | `paths_under` | folder, e.g. `~/notes` | files under ~/notes |
  | `path` | file, e.g. `~/notes/todo.md` | ~/notes/todo.md |
  | `command_prefix` | e.g. `grep` | commands starting with "grep" |
  | `exact_command` | the command, or `null` | this exact command |
  | `exact_call` | file the call changes, e.g. `~/proj/.vibe/skills/x/SKILL.md` | this exact change to ~/proj/.vibe/skills/x/SKILL.md |
  | `workspace_edits` | none | edits inside this workspace |
  | `tool` | display name, e.g. `Create issue` | every Create issue call |
  | `permission` | a label | the label |

  A list holds at most one `exact_command`: when several commands of a call
  are remembered exactly, its subject is the whole call's command.
  An unknown `kind` shows its `subject`, or nothing without one. The server
  escapes control and bidi characters in subjects; render them as plain text.
  A remembering answer missing from `grantScopes`, or with an empty list, gets
  its plain label. Session and permanent answers can cover different things,
  e.g. reading files under `~/notes` for the session but only `~/notes/a.md`
  permanently.
- `outsideDefaultScope`: present and `true` only when a target-runtime file
  tool targets a path outside the session's default workspace and temporary
  roots (omitted on in-scope approvals). Outside-scope prompts offer only
  non-remembering choices (`approve`, `deny`, `cancel_turn`), empty
  `pathScopeChoices`, and empty `grantScopes`, and are denied in headless mode.
- `resolvedPath`: the canonical resolved path the tool would access; present
  only when `outsideDefaultScope` is `true` (omitted on in-scope approvals).

To allow a single outside-default-scope file call, the client sends
`allowOutsideDefaultScope: true` inside `callback/result` `output.decision`
alongside `type: "approve"` (omitted on in-scope approvals and denials). An
`approve` answer without `allowOutsideDefaultScope: true` fails closed, and the
approval is never remembered for later calls.

Client-hosted filesystem/terminal operations require advertised capability.
The server routes them through its tool-I/O contract, validates responses and
preserves Runtime permission enforcement and result ownership. Unsupported
operations fail explicitly.

Tool implementations share the Harness `ProvidedToolExecutor` contract:

| Execution target | Executor | Implementation |
| --- | --- | --- |
| `client` | `ClientToolExecutor` | Connected client, over the existing JSON-RPC connection |
| `mcpServer` | `McpToolExecutor` | Independent MCP server, over stdio or HTTP |

Both reach the same provided-tool discovery, approval, hooks and history path.
A local MCP subprocess is still an `mcpServer`, not a `client` tool.

Desktop advertises `capabilities.clientTools: ["tools/call", "tools/resolvePermission"]`,
`capabilities.agentPlugins: [{name, root}]` and
`capabilities.clientToolDefinitions: [{namespace, name, description, inputSchema, outputSchema, defaultPermission?, permissionScope?, permissionGroup?}]`.
`defaultPermission` is `"always"` (default when omitted, so the tool runs on the
client's own authority without prompting) or `"ask"` (routes through Vibe's
session approval gate — prompts under Ask, honors Auto Approve and per-tool
session/permanent grants, and consults Smart Approve on the target runtime and
local direct path; on the local Session API path, where declared tools share
`declared_tool_mode="ask"`, `"ask"` tools prompt directly). `permissionScope` is `"tool"` (default) or `"origin"` (requires
`defaultPermission: "ask"`, pins the tool to `"ask"` so Smart Approve never
auto-allows opaque arguments across origins while Auto Approve still honors
bypass, scopes session and permanent grants to the verified `http(s)` origin
resolved via `tools/resolvePermission`, and never grants globally when an origin
cannot be resolved). `permissionGroup` (requires `permissionScope: "origin"`)
optionally names a shared grant key within the same namespace (for example
`"browser.read"` or `"browser.action"`). The client
supplies the tool definitions and implementation. Its bundled Plugins
supply portable guidance and determine which tools belong to a pinned session;
they do not declare client tools as MCP servers or carry a `tools.json` proxy.

Client execution sends **`tools/call`** `{callId, name, input, toolCallId, caller}`.
The client returns `{output?, annotations?, error?}`; `error` has
`{message, code?, details?}`. Cancellation sends **`tools/cancel`** `{callId}`.
When a client advertises `"tools/resolvePermission"` and declares a tool with
`permissionScope: "origin"`, Vibe sends **`tools/resolvePermission`**
`{name, input, caller}` before prompting and expects `{origin?, target?}`
(factual origin and optional short target description; failures or non-HTTP(S)
origins fail closed to an unscoped one-time prompt).
The server allows a call only when its namespace names a Plugin declared by
the client at initialization and that Plugin is enabled with built-in scope in
the caller's live, pinned session. The advertised `root` remains required by the
initialization contract and is checked for uniqueness; it is not compared with
the session's installed root, checkout or data root and grants no permission.
Disabling or releasing the Plugin revokes pending calls. Desktop dispatches on
the `caller` sent with the call.
Model arguments never select the caller or Code session.
No HTTP listener, bridge token, MCP marker or capability file is used.

#### Client-callback lifecycle hooks (`hooks/invoke`)

A client connected to a dedicated app server can register out-of-process
lifecycle hooks at `initialize` by advertising
`capabilities.clientHooks: ["hooks/invoke"]` and
`capabilities.clientHookDefinitions: [{id, type, name?, match?, timeoutSeconds?, onError?}]`:

- `id`: unique hook identifier across the connection (`1-128` chars from
  `[A-Za-z0-9._/-]`). Compiled into an internal `client:<id>:<fingerprint>`
  Core binding scoped to its id, type, matcher, and error policy.
- `type`: one of `"pre_tool"`, `"post_tool"`, `"pre_agent"`, `"post_agent"`,
  `"pre_llm"`, or `"post_llm"`.
- `name`: optional display label for notices (defaults to `id`).
- `match`: optional call-time matcher using the same dialect as `hooks.toml`
  (`*`, case-insensitive `fnmatch` glob, or `re:<regex>`), applied against tool
  names for `pre_tool`/`post_tool` and agent names (plus `main` for main
  sessions) for `pre_agent`/`post_agent`/`pre_llm`/`post_llm`.
- `timeoutSeconds`: optional positive finite timeout capped at `300` seconds
  (defaults to `60`).
- `onError`: `"allow"` (default, fail-open with a warning notice) or `"block"`
  (fail-closed with an error notice; valid only for strict hook types:
  `pre_tool`, `post_tool`, `pre_agent`, `pre_llm`, `post_llm`).

Registration fails with `invalid_params` when `clientHookDefinitions` is
non-empty without `"hooks/invoke"` in `capabilities.clientHooks`, when hook IDs
are not unique, when any definition is invalid, when sessions are already
active, when `VIBE_DISABLE_CLIENT_HOOKS=1` (`true`/`yes`, a per-process
environment switch set by whoever launches the app server, not a fleet-wide or
org-admin kill switch) disables client hooks on the server, or when connected
to a shared or multi-channel app server (client hooks require a dedicated client
session host). On success, `InitializeResponse` acknowledges the registered IDs
in `registeredClientHooks`; clients requiring hook enforcement should verify
`registeredClientHooks` before calling `session/start` or `session/resume`
(older servers omit the field because unknown capabilities are ignored).
Resuming an interrupted session whose saved bindings cannot be rebound cleanly
fails with `conflict`: on target runtime sessions without saved subagents,
interrupting the left turn (`interruptLeftTurn: true`, or an exhausted turn with
`interruptUnrecoverableLeftTurn: true`) allows rebinding, whereas target runtime
sessions that already have saved subagents still fail with `conflict` even with
`interruptLeftTurn: true` because existing subagent configs cannot be rewritten;
on local runtime sessions with a non-empty recovery journal,
`interruptLeftTurn: true` (or `interruptUnrecoverableLeftTurn: true` when the
left turn is exhausted) allows a hookless client to recover, while registering
different client hooks still fails with `conflict`. Forking a closed session
(`session/fork`) that still has unfinished work under saved client hooks also
fails with `conflict` even if the forking client registered the same hook
definitions, because the closed source is not open on the connection; resume or
interrupt the source session before forking it.

When a matching hook point fires (on either the local harness or target
runtime), the server sends **`hooks/invoke`**
`{hookId, hookType, sessionId, turnId?, parentSessionId?, cwd, agentName?, input}`
where `input` matches the point's payload:

- `pre_tool`: `{toolName, toolCallId, toolInput}`
- `post_tool`: `{toolName, toolCallId, toolInput, toolStatus, toolOutput?, toolOutputText, toolError?, durationMs?}`
- `pre_agent`: `{inputKind, prompt, context?}`
- `post_agent`: `{responseText}`
- `pre_llm`: `{model?}`
- `post_llm`: `{responseText, toolCalls, finishReason?, usage?}`

The client answers with `{decision?, reason?, systemMessage?, toolInput?, additionalContext?, prompt?, hideMessage?}`
(unknown keys and any explicitly supplied field inapplicable to `hookType`,
including `null` or `false`, are rejected as invalid responses). `decision`
defaults to `"allow"`; `"deny"` skips/blocks (`pre_tool`,
`pre_agent`, `pre_llm`), replaces the tool result (`post_tool`), or requests a
model retry with `reason` as feedback (`post_llm`, `post_agent`). Point-specific
modifications mirror `hooks.toml` semantics: `toolInput` rewrites `pre_tool`
arguments, `additionalContext` appends to `post_tool` results or `pre_agent`
turns, `prompt` rewrites `pre_agent` user prompts, and `hideMessage: true` with
`decision: "deny"` hides a local `pre_agent` user message. On target runtime
sessions, `hideMessage: true` is silently downgraded to a plain `pre_agent` deny
with an error notice (matching `hooks.toml` behavior on target sessions).

Runtime semantics:

- **Ordering**: Client hooks run after `hooks.toml` and plugin hooks in their
  declared order. On `pre_tool`, `pre_agent`, `pre_llm`, `post_llm`, and
  `post_agent`, an earlier hook that denies short-circuits later hooks; on
  `post_tool`, a denial replaces the tool result and subsequent `post_tool`
  hooks still run with the replaced result (matching `hooks.toml` semantics). A
  `pre_tool` client hook sees arguments already rewritten by earlier hooks.
- **Subagents**: Client hooks fire for subagent turns as well, with
  `parentSessionId` set to the parent session ID. On `pre_agent`, `post_agent`,
  `pre_llm`, and `post_llm`, `match` selects on the subagent's agent name
  (main sessions also answer to the `main` alias). On target runtime sessions
  that already have saved subagents, resuming with different ordered
  `clientHookDefinitions` bindings is rejected with `CONFLICT` before modifying
  the root session config, because existing subagent configs cannot be
  rewritten through the Harness Session API.
- **Concurrency**: Parallel tool calls may send concurrent `hooks/invoke`
  requests over the same connection; clients must correlate replies by JSON-RPC
  request `id`.
- **Timeouts and errors**: On timeout, client disconnect, JSON-RPC error, or
  malformed response, the server stops waiting immediately and applies the
  hook's `onError` policy (`allow` = fail-open, `block` = fail-closed: skip for
  `pre_tool`/`pre_agent`/`pre_llm`, clear tool result and sanitize failure
  errors for `post_tool`, reject for `post_llm`). The server does not send a
  cancel notification on timeout: the client handler may keep running and any
  late response is dropped.
- **Reconnect**: Sessions already open on the dedicated host keep their
  compiled hook bindings across reconnects. On reconnectable transports
  (`in_process`), registering `capabilities.clientHookDefinitions` while
  sessions are still open is rejected (matching `clientToolDefinitions`: close
  open sessions first before re-registering client hooks). If a reconnecting
  client omits a hook ID from `capabilities.clientHookDefinitions` (or omits
  `"hooks/invoke"`), the server does not send `hooks/invoke` for that hook and
  applies its `onError` policy immediately (so a strict `onError: "block"`
  `pre_tool` hook denies all matching tool calls until the session is closed and
  reopened with matching hooks). On local runtime sessions with a non-empty
  recovery journal, `interruptLeftTurn: true` (or
  `interruptUnrecoverableLeftTurn: true` when the left turn is exhausted) lets
  a hookless client recover the session, while registering different client
  hooks still refuses with `CONFLICT` so a newly registered strict hook cannot
  be silently skipped. On target runtime sessions, if a restored session ever
  invokes a persisted `client:*` binding that is absent from the active
  connection (for example, bypassing the normal idle `config/write` rebind or
  running under `tolerate_unbound`), the server honors the `onError` policy
  encoded in the binding ID: `onError: "allow"` fails open (continuing or
  accepting unchanged), `onError: "block"` (and any unparseable or unknown
  `client:*` binding ID) fails closed on every strict-capable hook point
  (`pre_tool`, `post_tool`, `pre_agent`, `pre_llm`, `post_llm`), and
  `post_agent` (which is non-strict in Core) accepts. In every case the server
  logs a warning naming the binding ID, hook point, and effective policy, and
  records an `error` outcome on the session's `vibe.hook.triggered` telemetry
  sink when reachable.

A client that advertises `capabilities.sessionSpawn` in `initialize` hosts
sessions the model starts: its sessions are offered Vibe's `start_session`
tool, permission-gated like other Vibe tools (`ask` by default). The tool takes
`prompt`, an optional `title`, a `placement`, a `link`, and an optional `model`
and `reasoning_effort` its description lists from the host's models; the server
checks both. A call sends **`session/spawn`** `{parentSessionId, prompt,
title?, checkout, idempotencyKey, model, reasoningEffort?, approvalPolicy,
agent?, attached?}` to that client. `attached` is `false` when the model chose `link:
"detached"`: the client starts an ordinary top-level session and leaves its
`startedBySessionId` unset, so it is not archived with the caller and its final
message does not go back to it. It is left out when true, and a missing value
means attached: the client starts the session with `startedBySessionId` set to
`parentSessionId`.
`parentSessionId` names the caller either way. `checkout` is where
the session runs, resolved from the parent's live directory:
`{kind: "new_worktree"}`, the parent's Vibe-managed worktree
`{kind: "managed_worktree", path}`, or the parent's own directory
`{kind: "directory", path}`. `approvalPolicy` is always the parent's, and so
is `agent`, left out on the default agent; `model`
and `reasoningEffort` are too unless the tool call names them. Another model
without a level gets that model's default level.

The client passes `parentSessionId` back as `spawnedBySessionId` on the
`session/start`, attached or detached; it is separate from
`startedBySessionId`, which only links a child that reports back. The server
then runs the session on the policy its starter runs when that `session/start`
is processed, read live when this process holds the starter open and from its
saved pin otherwise, so a policy the user tightened meanwhile holds; the client
never chooses it. The start is refused (`invalid_params`, with `data.reason`)
when it asks for another policy, through `agentConfig.approvalPolicy` or a
policy name in `agentConfig.agent` (`policy_must_match_starter`), when it sets
`agentConfig.autoApprove` (`auto_approve_on_spawned_start`), or when the server
cannot read the starter (`starter_unknown`). A start that names only
`startedBySessionId`, as older clients send it, is held to the same rules when
the server can read the starter.
A session no client is attached to, such as one running a scheduled loop's
turn or a turn resumed after its client left, sends `session/spawn` to another
initialized connection in the same process that has the same owner and
advertises `capabilities.sessionSpawnAnyParent`. That connection answers for any
session of its owner and finds the caller from `parentSessionId`. With no such
connection the tool fails and tells the model to do the task itself.
`idempotencyKey` is stable for one tool call, so a client can recognize a call
it already served. The client creates and runs the session its own way and
answers `{sessionId, title?, url?}`; a JSON-RPC error or a malformed answer is
a tool error the model reads. A disconnect, or 120 seconds without an answer,
reports the outcome as unknown, and an answer arriving later is logged and
dropped. Clients that do not advertise the capability never see the
tool.

A client that advertises `capabilities.sessionPeers` hosts the other sessions
of a session's project: its sessions are offered `list_sessions`,
`read_session`, `send_to_session` and `archive_sessions`, and also
`restore_sessions` when it advertises `capabilities.sessionPeerRestore`,
`rename_session` when it advertises `capabilities.sessionPeerRename`,
`mark_sessions_seen` when it advertises `capabilities.sessionPeerMarkSeen`, and
`pin_sessions` when it advertises `capabilities.sessionPeerPin`.
The capabilities only offer the tools: the server answers every call itself,
for a session no client holds too (a turn it resumed after a restart, or a
session it keeps open for its loops), and sends the client no request.
Listing, reading, marking seen, renaming and pinning are allowed by default; sending,
archiving and restoring ask, like `start_session`. Explicit per-tool permissions
still override these defaults: an `ask` setting asks and a `never` setting denies.
Tool filters and capability gating still determine which tools are offered.
Only listing and reading are callable from programs, so a model filters sessions
on any field in code; renaming remains a direct-only tool.
The peers are the caller's project's other sessions, as `session/list` places
them, or the sessions in no project for a caller in none. Each call reaches a
peer where it is held: the channel of the process that holds it answers as its
client asking would be answered, so a client showing that session sees the
change as usual; another multiplexed process holding it is asked over the
processes' loopback registry (`$VIBE_HOME/active/app-servers`); a peer no
process holds is read or changed in the store. A peer another process holds
that cannot be asked fails the call with `details: {reason: "session_busy",
process_id}`. Only `session/read`, `session/history/list`,
`session/turn/enqueue`, `session/archive`, `session/rename`, `session/pin` and
`session/markAsSeen` are ever asked of the holding process, which runs nothing
else from that registry. A holder that
took the request but did not answer within 150 seconds fails the call as
possibly applied, so the model reads the session before trying again. A
message to a peer another process is still opening is retried once a second
until that process holds it; other requests answer busy after one retry a
second later.

- `list_sessions` lists the peers most recently active first, or the given
  ones in that order, with the status of each where it is held: `working`,
  `waiting_for_user` (with why), `failed`, `idle` or `archived`; a peer no
  process holds is `idle` or `archived`, and one whose holder is still
  opening it after 3 seconds is `working` ("Opening"). Each also carries `title`,
  `updatedAt`, `cwd`, `startedBySessionId`, `queuedMessages`, `isUnseen`,
  `pinnedAt` and its pull requests, a field left out when it says nothing.
- `read_session` reads a page of a peer's user and assistant messages, oldest
  first, from its holder or its store, and with `include_tool_calls` a line per
  tool call naming what it ran or touched. It runs nothing on the target.
  Pages come newest first: `next_cursor` reads the page before, through
  `session/history/list`. When that history cursor no longer reads (the holder
  let the session go, or answers only `session/read`), the read finds its place
  again in the store's history. A message over 4,000 characters is cut and
  carries `id` and `next_offset`; `message_id` with `offset` reads that one
  message from there, in cuts of the same size, finding its page as a cursor
  does. A session an older Vibe saved without message IDs, read from the
  store, gives its messages new IDs on each read, so its cut messages cannot be
  read further.
- `send_to_session` queues the message on the peer as `session/turn/enqueue`
  does, with the sender, `delivery`, hops and reply flags. A peer no process
  holds is opened on a channel of the server's own, under the process's resume
  claim, as a loop reopen opens one, and that channel closes once the message
  is in: a turn the message started runs on there, parked, and a client that
  opens the session attaches to it. An archived session is refused before it
  is opened. The call waits for a slow open instead of dropping the message,
  and after 10 seconds, counted from the call, while the session is still
  being opened it answers `{sessionId, queued: true, targetOpening: true}`:
  the message is taken and goes on being delivered in the background, and the
  turn it starts starts once the session is open. Only an open that is still
  running answers that way: a session a process holds answers as before, after
  at most 180 seconds. A resend of the same text to a session still being
  opened waits for that delivery and does not send the message twice. Once it
  has landed, the same text is a new message, unless an earlier resend was
  told to wait for it: the next send of that text then gets that delivery's
  answer. Only the tool answers with `targetOpening`: a reply or a notice the
  server sends for a session keeps the full wait. A
  delivery that fails after such an answer is logged as a warning naming the
  sender and the session, and so is a message the failed open kept as described
  next; the sender is not told in either case.

  A message is refused only for a peer that is archived (`details: {reason:
  "session_archived"}`) or that no session has the id of (`details: {reason:
  "session_not_found"}`). When opening a peer fails for any other reason, the
  message is kept with it and the result carries `stored: true` along with
  `queued: true` and `open_error` (why it could not be opened); no turn was
  started. The `session/turn/enqueue` request is appended to
  the peer's `inbox.json`, beside its `meta.json` and read only by the open
  and by the senders (under the session's lease), at most 50 and 2 MB,
  deduplicated by its idempotency key (a full inbox, or a peer another process
  holds, refuses the message). A reply, or an answer a session waits for, is not
  kept: its sender keeps it owed and sends it again until the peer opens. A
  permanent refusal by the peer's runtime (`NOT_IMPLEMENTED`) is not kept
  either. The next open of the peer queues each kept message as `delivery:
  "queue"` through the same path as a live message (sender role, paused queue),
  in the background after its response (or at the first enqueue, should the
  response never have gone out); the first message enqueued meanwhile waits for
  them, up to 10 seconds. One that invokes a skill is sent as its sender sent
  it once the open has restored the session's skills, which may start a turn.
  A paused, archived or busy refusal at that point leaves the message kept; any
  other failure is retried at the next opens and the message dropped after the
  third, with a note to the model. A message this build cannot read stays in
  `inbox.json`, and an unreadable `inbox.json` is never overwritten.
- `archive_sessions`, `restore_sessions`, `rename_session`,
  `mark_sessions_seen` and `pin_sessions` apply `session/archive` (with
  `requireIdle`), `session/rename`, `session/markAsSeen` and `session/pin` to
  each peer where it is held. One that is not a peer, is the caller where the
  tool refuses it, or is refused fails alone. Titles follow ECMAScript
  `String.trim()` and Desktop's 255 UTF-16 code unit limit; `rename_session`
  and `pin_sessions` target the caller when the model names none. Like a send,
  `read_session` and these wait up to 180 seconds for a peer still opening.

In the peer tools, an id from before a `/clear` names the conversation the
clear started, and the one after it through each later clear: `/clear` writes
`cleared_into` into the stored session it left, so this holds open or closed,
in any process. The tools answer with the id of the session they reached, so
every id and link a result carries names the live conversation;
`list_sessions` leaves out a conversation a clear continued, and a session
named by two of its ids is acted on once. A conversation stays its own when it ran again after its
clear, or when the one the clear started is not in the caller's project. A
session cleared before `cleared_into` existed is followed this way only while
a process holds it open. Only the peer tools follow `cleared_into`:
`session/list`, `session/read` and clients still show both conversations.

Each of these writes, and each message delivered, is announced to the
process's connections that called `session/stored/subscribe` with
`session/stored/updated` (`{"sessionId": …, "earlierSessionIds": […]}`), so a
client that lists the session without holding it re-reads it.
`earlierSessionIds` are the ids it had before a `/clear`: a client still
naming it by one of them re-reads that one too. Only the process that made the change
announces it: a client with connections to several processes subscribes on
each.

A session whose client advertises `capabilities.sessionPeers` gets replies: when a
turn another session started ends (a handed task, or a `start_turn`
message from that session), the server sends that session one
message, as `send_to_session` does, with `reply: true`, `delivery:
"start_turn"`, one hop more than the turn, and the turn's final assistant message, cut to the message
limit. A turn that did not simply finish puts its outcome first (failed with
its error, stopped by the user, or cut at a limit), as does one that ended
without a reply. It goes out once the session no
longer runs that turn's work, so an archive right after it is not refused as
busy. A turn the user, a `queue` message or a reply started sends none, so two
sessions never keep replying to each other. The reply owed is saved with the
session before the turn runs and cleared once the target takes it or the
target is archived or gone; `session/list` with `owesReply: true` lists the
sessions still owing one, each with `owesReply`, and the client resumes them
when it starts so a reply a restart interrupted still goes out, once. It leaves
out the sessions stamped with another owner (see below); a session with no
stamp is listed.

`session/list` with `interrupted: true` lists the root sessions an app server
that stopped or died left with a turn still running, in the session or in one
of its subagents, and no process holding the session. A subagent left mid-turn
lists its root, since resuming the root carries the subagent on; subagents are
never listed themselves, and neither are legacy sessions. A client resumes
them when it starts. A turn whose recovery was started twice without the turn
settling (the process died again each time) is no longer listed, so a turn
that crashes the app server is not resumed on every launch; `session/resume`
by id still continues it. An older app server rejects `interrupted` as invalid
params; the client then resumes nothing and goes on.

A connection that sent an `account` in `initialize` has an owner: its
`clientInfo.entrypoint` and that account. One without an account (`null` or
absent) has none: it stamps nothing and lists nothing under
`interrupted: true`. The server stamps a root session with the owner of the
connection that drives it, replacing any earlier stamp: on `session/start`, a
fork, a rewind fork or a history clear (the new session), and on every
`turn/start` and `turn/enqueue`. Opening an existing session
(`session/resume`, `session/continue`) does not stamp it, unless it has no
stamp yet. A session never
stored yet is stamped when its first turn stores it. `session/list` with
`interrupted: true` lists only sessions whose stamp equals the listing
connection's owner exactly, entrypoint and account both. A session with no
stamp, written by an older server or a connection without an account, is never
listed until a connection with an owner opens it. So a client never resumes the turns of another client or another
account; they stay on disk until their owner lists them.

A request naming a session that is not stored fails with `not_found` and
`harnessCode: session_not_found`; the server's own resume of a session after a
restart reads it as the session having been deleted meanwhile, and ends quietly.

`session/resume` or `session/continue` of a session stamped with another owner,
whose tree a stopped process left with a turn running, opens it without
carrying that turn on: nothing is sent or run, the turn stays as it was, and
`turn/start`, `turn/steer` and `turn/enqueue` on it fail with `conflict`
(`harnessCode: turn_conflict`). `turn/interrupt` ends it as interrupted, still
without running anything, after which the connection may start turns there.
While that connection holds the session in the same app server, the session
stays listed under `interrupted: true` for its owner, whose own resume carries
the turn on. Held by another app server, it is not listed for its owner until
that server lets it go. A session with no stamp, or a connection with no
owner, carries the turn on as before.

`session/resume` with `interruptLeftTurn: true` ends a turn a stopped process
left running in the session, and the turns it left its subagents running, as
interrupted instead of carrying them on, whoever opens it: no model call is
sent again, no tool runs, and no question or approval is asked again (the ones
left open are closed). A client uses it to stop a session it listed under
`interrupted: true` without running it. An older server rejects the field as
invalid params.

`session/resume` with `interruptUnrecoverableLeftTurn: true` lets the server
decide as it opens the session from its store: a left turn is carried on,
unless a turn left in the session or its subagents was already recovered too
often for `interrupted: true` to list it, in which case they all end as
interrupted. In a session already open in that server, a left turn it holds
for its owner is judged the same way; one it already carries on is left
running. With `interruptLeftTurn: true` too,
`interruptLeftTurn` applies. An older server rejects the field as invalid
params.

An older server rejects `account` as an unknown field; the client then
initializes again without it.

Session ids are the server's. The model may name a
session by its id, a unique prefix of at least 8 characters of it, or its
title (case ignored); the server resolves each name against its peers. A name that matches nothing, or
more than one session, fails the tool call (one entry of `failed` for
`archive_sessions`, `restore_sessions` and `mark_sessions_seen`) with the
closest sessions' ids and titles, so the model can call again;
`list_sessions` lists it in `not_found`. `list_sessions` with
`started_by_me: true` lists only the sessions the caller started, attached or
detached, under any id `/clear` gave it before (`meta.json`
`earlier_session_ids`), including one another process runs and has not saved
yet (the caller saves the client id each `session/spawn` answers with, in
`started_session_ids`): the server finds them in its own store and asks the client for them
by `sessionIds`, with every status but `archived` unless `statuses` names some,
and leaves the ones the client does not list out of `not_found`; a session
`session_ids` names that the caller did not start is listed in
`not_started_by_you`. Every listed session that the caller started carries
`relation: "started_by_you"`, and the one that started the caller
`relation: "started_you"`; others have none. Only the listed page is looked up
in the server's store, never the whole store, unless `started_by_me` asks for it.
`send_to_session` without `session_id` goes to the session that started the
caller, attached or detached. `status` is
`working`, `idle`, `waiting_for_user` (an approval or question blocks it;
`statusDetail` says which), `failed` or `archived`; a session another process
holds (its lease, as `session/archive` with `requireIdle` sees it) is
`working`, and one no process holds is `idle`. The client refuses a send to the calling session
itself, and queues the message's own text on `session/turn/enqueue` with the
request's `sender: {sessionId, title?}`: the calling session, named by the
server, its id mapped to the client's. A server that names no sender predates
`sender` here too and refuses it, so the client sends `sentBySession: true`
instead, read as a message from an unnamed session. A repeated delivery with the same `idempotencyKey` is
answered from the first one and never runs twice. The model reads the text as
it was sent, after a `<session_message from_session_id="…" from_title="…"/>`
block naming its sender; the server records
`{type: "vibe.session_message", sessionId, title?}` as the message's
`userDisplayContent`; public history, the queue and the session preview show
the text alone, so a client renders the message as one the session received
rather than one the user typed. Such a message never enters the queue the user
edits: while a turn runs, it joins that turn as a steer does, waking a turn that
waits for input; otherwise, with `delivery: "start_turn"` (the default) it
starts a turn, and with `delivery: "queue"` it enters the model's context and
public history without starting one, so the session's next turn reads it
(`waits: true`). The server counts `hops`, the messages and starts between
sessions in a row since a user wrote: each send and `session/spawn` carries one
more than the turn sending it, a turn the user starts, queues or steers resets
the count, and so does a scheduled loop firing, whoever set it up, while a
message joining a turn raises it. A loop fires at most every 30 s, so the count
does not build up across its firings; sessions waking each other in between
still reach the limit. A goal continuing keeps the count, since a goal without
a budget runs until it ends. At `MAX_SESSION_HOPS` (32) the server no longer
refuses `send_to_session` or `start_session`: it paces them. A new send or start
from a turn at the cap waits until `HOP_PACE_SECONDS` (30 s) after the message
or task that started the turn arrived, so time spent working counts toward the
wait, siblings sent at once share one wait, and what it sends carries the cap,
not one more. The wait comes last: the target, an owed reply, the turn's start
limit and a pending delivery of the same message (which a resend joins at once)
are settled first, and a send holds its turn slot while it waits. A capped
message joining the running turn does not move the deadline. The arrival time
lives in memory only (a restart forgets it, so the first send after one is not
delayed); a turn the user starts or a loop firing clears it and releases the
sends waiting. A detached session keeps the hops of its first turn
too, so detached starts stay paced.
It also refuses `start_session` from a subagent, and from a session attached to the one that
started it (that starter is read from what the session saved, so it holds across restarts), and
past `MAX_TURN_STARTED_SESSIONS` (32) sessions started in one turn. Each refusal is a tool error whose `details.reason` is
`session_depth`, `started_sessions` or `reply_pending` (`session_hops`, from
older servers, no longer occurs). A turn a
session's message or an attached `start_session` started owes that session one reply: its
final message, sent with `reply: true` when it ends. A reply owes nothing back,
and while the turn runs the server refuses its `send_to_session` to that session
(`reply_pending`), so a report never arrives twice nor starts a turn that
replies back. A Vibebot session's messages to its bot are exempt. To ask that
session something it must answer first, the turn calls `request_answer`: its
reply then goes with `awaitingAnswer: true`, the question first, and the
receiving model reads `awaiting_answer="true"` in the sender block; the answer
comes back as a new message, which starts the next turn. Until the asked
session writes back, however its message is delivered, or the user writes, the
asking session is listed with `awaitingAnswer: true` (patched as
`/awaitingAnswer`), so clients show it waiting; a question that never reached
it waits for nothing. The asked session's answer starts a turn even when sent
with `delivery: "queue"`. A turn the user stopped, or that failed, sends its
reply without its question and waits for nothing. A turn a bot thread started
asks it with `send_to_session`, not `request_answer`. A subagent cannot ask:
its turn owes no reply of its own.
A message an attached session sends the session that started it, outside a
turn that owes it a reply, goes with `report: true`: the turn it
starts there owes nothing back, so an orchestrator's final message, written for
its user, is never sent to the sessions reporting to it; its model reads
`report="true"` in the sender block. The display marker's `kind` says which
message a client shows: `reply`, `question` (a reply waiting for an answer) or
`report`; a plain message has none.
A detached session's messages to the session that started it are reports too:
the server saves that starter in the session's `meta.json`
(`spawned_by_session_id`), though the session still owes it no reply and is
not attached to it. The task a
session hands with `start_session` tells the model its final message is that
reply, in a block public history leaves out, so the starter learns the outcome
without reading the session over and over. A refusal or a
malformed answer is a tool error the model reads; a disconnect during a send
reports the outcome as unknown.

The server, which holds each session's turns and queue, decides what a client
could only race, and says why with `data.refusal` on a `conflict`.
`session/turn/enqueue` from another session refuses `"archived"` once the
session is archived (read from its saved metadata, so an archive by another
process counts), `"paused"` while its queue is paused and no turn runs to join,
and `"busy"` when no turn can be joined or started after a few seconds of
retrying. `session/archive` with
`requireIdle: true` first waits up to 10 seconds for the session to settle (a
started session reports back from inside a turn that is about to end), then
refuses `"busy"` while the session is still working: a turn runs,
is reserved or waits in the queue, or work a turn started (a background
process, a title) still runs. On a session this server has open, each check
and its change are one step, and a scheduled loop does not fire on an archived
session. For a session no process of this server has open, an archive holds
the session's lease while it saves, so no process opens it from the metadata
before it; a process that already holds the lease runs the session, which
`requireIdle` refuses as `"busy"` and a plain archive saves over as before (the
holder can then save its own metadata over the archive). A saved session no
process holds has an empty queue: a queue lives only in the process that runs
it. `session/archive` and `session/rename` also succeed on legacy sessions
without taking the closed-session lease, and legacy session rows carry
`archivedAt`.

`session/archive` with `archived: true` and `includeStartedSessions: true`
also archives the sessions the session started, and those they started in
turn. Each is archived as with `requireIdle`, through whichever channel of this
process has it open, so its own save does not undo the archive. A started
session stays unarchived, with the sessions it started, when it is pinned
(`"pinned"`), stamped with another project than the starter's
(`"other_project"`), still working (`"busy"`), or its archive fails
(`"failed"`). The answer adds `startedSessions: {archived: [sessionId],
skipped: [{sessionId, reason}]}`; an answer that did not ask for it is
unchanged. Unarchiving ignores the flag.

A client that advertises `capabilities.agentWorktrees` lets its local
sessions move into git worktrees of their own: those sessions are offered
`enter_worktree`, and, when they start in the user's checkout, their system
prompt carries a "## Worktrees" section telling the agent where to edit. The
`auto_worktree` setting picks it: off (the default) the agent edits the
checkout in place and calls `enter_worktree` only when the user asks to work
in a worktree; on it calls `enter_worktree` before the first edit, unless the
user asks to work in their checkout. Either way, a request about work already
in progress in the checkout (fixing, finishing or testing it) is edited in
place, no mode has the agent ask, and an explicit user request always wins. A
session started in a managed worktree gets the tool but no section: the
choice was already made. Other clients never see the tool.

The worktree settings persist in the user config through the host methods
`workspace/git/worktrees/limit/update` (retention: `{limit: int}` answered
with `{limit, failures}`) and `workspace/git/worktrees/auto/update`
(placement: `{auto: bool}` answered with `{auto, failures}`), which the
config view reports as `worktreeLimit` and `autoWorktree`. `failures` lists
the config layers that could not be saved; an empty list means the setting
persisted.

`initialize` ignores client capabilities the server does not know, so a client
may declare one ahead of the servers that act on it. The rest of the handshake
stays strict. Servers released before this rule reject unknown capabilities.

A client lending `oidc_id_token` credentials for an issuer that has no
registration built in to the server (a Desktop build signed in to a
non-production environment) may declare that registration as
`capabilities.platformCredentialsRegistration`:
`{issuer, audience, webOrigins, regionalApiOrigins}`. The server then asks for
the `audience` token on those origins too, and sends it there only when its
`iss` is `issuer`. A declaration for a built-in issuer, with a URL that is not
HTTPS, an audience or origin that is not a bare origin (a path, a trailing-dot
host), or naming an origin of a built-in registration is ignored. A malformed
declaration (wrong shape or types) fails `initialize` with `invalid_params`.
Servers that predate the declaration ignore it like any unknown capability.

`session/list` takes two optional params: `sessionIds` lists only those
sessions, reading no other, and `include: ["pullRequests"]` adds
`pullRequests: {[sessionId]: [artifact]}` for the page's sessions beside
`items`. An answer that did not ask for them is unchanged.

A client that shows one page at a time asks `session/list` for exactly that
page. `projects: [{kind, id}]` keeps the sessions whose listed project (their
stamp, else the local project whose folder holds them) is one of those.
`projectless: true` keeps the sessions no local project claims: in none,
unstamped outside every project's folders, or stamped with a project gone from
this machine. With `account` (the signed-in account), a cloud backing another
account made claims no session either. `hasCwd: true` keeps the sessions that
run in a folder, `unseen: true` the sessions the user has not seen, and
`excludeSessionIds` leaves out sessions the client lists from its own live
copies. `startedBy: [ids]` keeps the sessions one of those sessions started,
and `usingFolders: [paths]` the sessions whose folder is one of those or inside
one, with links resolved on both sides. `includeStartedSessions: true` paginates
by top-level root session (`limit` roots per page, ranked by each group's most
recent member under `order`) and returns each root together with all of its
non-archived started descendants (`startedBySessionId`) on the same page.
Archived sessions stay standalone roots (neither attached as children nor
carrying descendants). `unseen` and `startedBy` filter roots while keeping each
matched root's non-archived descendants intact. With `pinned: true`, each
non-archived pinned root carries its unpinned non-archived descendants
(stopping at pinned descendants); `pinned: false` keeps unpinned descendants
(grouped under their unpinned ancestor or as top-level roots when their starter
is pinned) so clients that do not nest pinned trees still list them.
Filters combine with AND. An app server
that does not know a filter refuses the request with `invalid_params` rather
than ignore it, so a client never takes a wider listing for an answer. `order`
sorts newest first by `updated` (the default), `bumped` (the last user turn,
then creation) or `pinned` (the pin). A cursor holds its order (and grouping)
and the previous page's last sort key, which places the next page in any
selection, so a selection that changed between pages goes on where it was. A
cursor reused with another order or grouping gets `invalid_params` with
`data.reason: "cursor_mismatch"`; one the server cannot read gets
`"cursor_invalid"`. `include: ["total"]` adds
`total`, how many sessions match over every page. With `excludeSessionIds`,
`excludedSessionProjects` gives the listed project of each of those sessions
the listing holds, so the client places its copies as the listing would. It is
also how a client looks up the listed projects of many sessions in one request,
whatever the page holds: asking by `sessionIds` would return each row in full,
500 to a request. Requests asked at once share one merge, unless a change to a
listed session finished on the server since it began; later pages read the
latest merge, and the cursor keeps the walk in order.

```json
{"method": "session/list", "params": {"projects": [{"kind": "local", "id": "p1"}], "pinned": false, "order": "bumped", "limit": 20, "include": ["total"]}}
{"result": {"items": ["…20 sessions…"], "nextCursor": "WzE3NjQwNzI…", "total": 214}}
```

Each `session/list` row carries `repositoryRoot`, the main checkout of the git
repository holding its `cwd`, so a client groups a repository's checkouts under
one root: a linked worktree, or a managed worktree Vibe retained, reports its
main checkout; a submodule reports itself. A session records the repository of
its folder when the folder is set, so a row whose folder is gone from disk still
reports the repository it was in. It is left out for a folder outside a
repository, for an older session whose folder is gone, and by older app servers.
Beside it, `checkoutRoot` names the checkout holding `cwd`: `repositoryRoot`
itself, or the linked worktree; it is recorded and kept the same way. A row
whose `cwd` is gone from disk, such as a removed worktree, carries
`cwdMissing: true`; the field is left out otherwise.

A session a newer Vibe keeps as an append-only log carries
`readOnlyReason: "store_requires_newer_writer"` on `session/list` and
`session/read`: this app server lists, reads and forks it, but
`session/resume`, a rename, a delete and every request that would run a turn
fail with a `CONFLICT` whose `data.harnessCode` is
`store_requires_newer_writer`. A client shows it read-only from
`session/read`, without resuming it, and can continue it in a fork. The
field is left out otherwise.

A session whose pinned plugin environment cannot be rebuilt fails
`session/resume`, `session/continue`, a `session/start` whose plugins the
provider did not hand over (a pin mismatch), and a plugin re-pin with a
`CONFLICT` whose `data.harnessCode` is `plugin_restore_failed` and whose
`data.details.diagnostics[*].code` lists why, per plugin:
`plugin_snapshot_unavailable`, `plugin_package_unavailable`,
`plugin_package_corrupt`, `plugin_lock_invalid` or `plugin_pin_mismatch`. A
missing snapshot or package is the user's to fix; a pin mismatch or an invalid
lock can be a plugin or a Vibe version to update, or a Vibe or provider fault,
so the app server logs a warning for it. Older
app servers sent the same `harnessCode` with `internal_error`: a client matches
on `harnessCode`, not on the code or the message.

`session/start`, `session/resume`, `session/read` and `session/updated` states
carry `capabilities` on their `PublicSession`: what the session supports, as
booleans named like Desktop's session-host flags (`supportsSessionFork`,
`supportsQueuedMessageSteering`, `supportsChangingModelsInSession`,
`supportsSmartApprove`, ...). The server decides them from the host that runs
the session, and a client only maps them to its UI: local and target sessions
support everything the flags name. A flag the server does not send reads as
unsupported. A state without the block (a listing row, an older server) tells a
client nothing, so it gates nothing and lets the server refuse.

The flags, and what each says the session can do (a flag marked * has no counterpart in Desktop's session-host flags):

| Flag | The session supports |
| --- | --- |
| `supportsWorktrees` | Starting a session in a git worktree. |
| `supportsHostSkills` | Skills the host provides. |
| `supportsHostPlugins` | Plugins the host provides. |
| `supportsUserHooks`* | The user's hooks run. |
| `supportsLocalMcpServers`* | MCP servers run on this machine. |
| `supportsQueuedMessageSteering` | Steering a running turn with a queued message. |
| `supportsQueuedMessageEditing` | Editing a queued message. |
| `supportsChangingModelsInSession` | Changing the model and the thinking level. |
| `supportsChangingApprovalPolicyInSession` | Changing the approval policy. |
| `supportsSmartApprove`* | Choosing Smart Approve among the policies. |
| `supportsChangingAgentInSession`* | Switching agents. |
| `supportsSessionFork` | Forking the session. |
| `supportsSessionRewind` | Rewinding the session in place. |
| `supportsSessionRewindFork`* | Rewinding into a new session that leaves this one whole. |
| `supportsSessionSummarize` | Summarizing from a rewind point. |
| `supportsSessionCompact` | Compacting the context. |
| `supportsSessionClear`* | Starting a new conversation in the same session (`/clear`). |
| `supportsSessionRelocate`* | Moving the session to another folder (`/cd`). |
| `supportsTurnRetry` | Retrying a turn. |
| `supportsGoals` | Goals. |
| `supportsScheduledLoops` | Scheduled loops. |
| `supportsBackgroundProcesses`* | Background processes. |
| `supportsStoppingSubagents` | Stopping a subagent. |
| `supportsFileUpload` | Attachments sent as inline data. |
| `supportsPullRequestAutoFix` | Pull request subscriptions and actions, as in Desktop. The CLI reads it for `/pr`, which lists the session's pull requests; the server reports it true for local and target sessions whether or not the experimental auto-fix setting is on. |
| `supportsLocalFolder`* | The session runs in a folder on this machine: its cwd, trust gate, `@` file index and file previews. |
| `supportsShellCommands`* | Manual `!` shell commands. |
| `supportsPromptQueue`* | A prompt typed while a turn runs waits in a queue. |

Every `PublicSession` carries its `project` stamp (`{kind, id}`), null while
unstamped. A listing gives an
unstamped session, or one stamped with a removed local project, the local
project whose folder is the session's working folder or contains it, and saves
that stamp. The deepest project folder wins. A session in a managed worktree
matches only a project on exactly its folder. When several projects share the
folder, it picks a single-folder project, then one whose primary folder it is,
then the oldest, then the lowest id. A session another process holds gets the match in
the answer only, and a later listing saves it; a legacy session is matched on
every listing. A `session/start` without a `project` takes the same match when
it starts.

`projects/remove` deletes a local project and the folder links that would
import it back; its folders, sessions and worktrees stay. Its sessions then
join the project on their folder, or no project. A listing purges the projects
an older app server only hid.

`session/move` puts a root session in another project:
`{sessionId, project: {kind: "local", id} | {kind: "none"}}`. It answers
`{state}`. The session is
stamped with the project and moved to its primary folder, as `session/relocate`
moves it. A session that leaves a managed
worktree releases it; the worktree stays on disk. With `kind: "none"` the
session moves to a new folder under `~/.vibe/scratch/`, or keeps the scratch
folder it already runs in. A working session, or one another connection or
process holds, is refused as a `conflict` before anything moves; an unknown
project is `not_found`. A session only the
legacy store has is refused as `invalid_params` until it is opened.
An open session that leaves a folder no local project claims keeps it as a
workspace root, unless that folder is the home folder or contains the
target. A move of an open session patches `/project` on its
`session/updated` stream.

A client that advertises `capabilities.agentProjects` follows that patch,
so its local root sessions are offered `list_projects` and
`move_to_project`. `list_projects` answers each local project's `id`,
`name`, primary `folder`, whether that folder is `trusted` in
`trusted_folders.toml`, and whether the session is `current`ly in it.
`move_to_project {project_id}` only records the move: it lands once the turn
completes, as `session/move` would, so the project's AGENTS.md, config, MCP
servers and hooks apply from the next turn. A turn that is interrupted or
fails drops the move, and so does a call naming the current project or no
project. A turn started while the move lands waits for it. A move a queued
turn beats is retried when that turn ends; a move that fails, as when a
background process runs, posts a notice. The call asks for approval unless the
target folder is trusted or it cancels; an approval releases that move only. A `permission` set in
`[tools.move_to_project]` overrides the trust check.

`archive_sessions` without `session_ids`, or naming the caller, likewise
only records that the session archives itself: once the turn completes and
its trailing work settles, the server archives the caller with the sessions
it started (`session/archive` with `requireIdle` and `includeStartedSessions`),
with no client asked. An interrupted turn drops the request silently. A failed turn drops it
too, and so does a queued message, a paused queue, an open approval or
question, a turn already started, or a question the session asked with
`request_answer`: the session stays and the server posts a notice. A subagent
cannot archive itself; a session another one started can. An archived
session's scheduled loops stop firing.

`session/relocate` moves a root session to another directory,
`{sessionId, cwd}`, and answers `{state}`; the session keeps its id. A
directory that is not one is `invalid_params`. A checkout of the session's own
repository (a linked worktree, or the main checkout from one) gets the
session's trust; any other directory gets none, so a client asks for it with
`workspace/trust/status` and `workspace/trust/decision` before the move. A
sandboxed session moves only between checkouts of its repository. A session
with a conversation is told of the move: the model reads, before its next
message, that the working directory changed and that earlier paths name the
previous one. A session no process holds keeps the note in `meta.json` until
its next turn.

`session/start` takes an optional `sessionId`, a hyphenated UUID in any case that
the caller picks to resume the session by later; the server keeps it lowercase.
Without it the server mints one. A start under the ID of a session either
runtime saved fails with `conflict` (`harnessCode` `session_exists`), and one
under the ID of a session open anywhere with `conflict` (`session_busy`). A
session folder left without a save, such as by an interrupted delete, counts as
saved here, though `session/resume` cannot open it.
`session/resume` reads a full UUID in any case as its lowercase form.

`session/start` takes an optional `startedBySessionId`: the session that started
this one to hand it `firstTurn`, and `hops`, the `session/spawn` request's, which
`firstTurn` carries with or without a starter. The session keeps the starter, `/clear` included, and
every `PublicSession` of it (listed, read, or updated) returns it as
`startedBySessionId`; a session nobody started leaves it out. App servers before
it accept the param but do not save it, so they report no starter. A session a
`session/spawn` started, attached or detached, also returns that session as
`spawnedBySessionId`; sessions started before it was saved leave it out.

## Session goal

A root session holds at most one durable goal: an objective Vibe keeps working
on between turns until it ends. The server owns it entirely: storage, the
continuation turns, accounting and every stop. Clients render
`PublicSession.goal` and send `goal/*` requests; they schedule nothing.

### `PublicSession.goal`

`PublicSession.goal` is absent while the session has no goal. `session/read`
and `session/snapshot` carry it, and `session/updated` patches it live with
JSON Patch operations, as for any other `PublicSession` field:
`{op: "add", path: "/goal", value: PublicGoal}` sets it, `{op: "remove",
path: "/goal"}` clears it, and a change to the current goal usually arrives as
`add`, `replace` or `remove` operations on its fields, such as
`{op: "replace", path: "/goal/status"}`,
`/goal/tokensUsed`, `/goal/timeUsedSeconds` or `/goal/cost` while a goal turn runs, or
`/goal/goalId` and the other fields when a goal replaces it. Apply every
operation whose path starts with `/goal`, not only `add` and `remove`.

| Field | Type | Meaning |
| --- | --- | --- |
| `goalId` | string | Identity; a replaced goal gets a new one. |
| `revision` | int | Bumped on every change, for compare-and-swap. |
| `objectiveRevision` | int | Bumped only when the objective text changes. |
| `objective` | string | At most 4,000 characters. |
| `status` | `active`, `paused`, `blocked`, `complete`, `budget_limited`, `usage_limited` | See below. |
| `statusReason` | `null`, `user`, `interrupted`, `suspended`, `model`, `no_progress`, `tool_failures`, `turn_failed` | Why the goal left `active`; `null` while active and for budget and usage limits. |
| `tokenBudget` | int or `null` | `null` means no budget; under `max_goal_token_budget` a goal always has one. |
| `costBudgetUsd` | number or absent | Spend budget in US dollars, checked against `cost.amountUsd`; absent means none. |
| `reachedBudget` | `token`, `cost` or absent | On a `budget_limited` goal: the budget that stopped it, `token` when both were reached. Absent otherwise. |
| `tokensUsed` | int | Billable tokens of the turns bound to the goal, subagents included; live while a goal turn runs. |
| `timeUsedSeconds` | int | Time those turns ran, without the time spent waiting for the user; live while a goal turn runs. |
| `cost` | `GoalCost` or absent | Estimated cost of those turns; live while a goal turn runs. Absent until a model with configured rates is used, so an unpriced goal never shows $0; under a cost budget, unpriced usage alone reads as a partial `0`, so the budget's gap shows. |
| `createdAt`, `updatedAt` | int | Milliseconds since the epoch. |

`GoalCost` is estimated from the configured rates of each model
(`input_price`, `output_price`, `cached_input_price`), at the time its tokens
were spent: the root session's usage at the session's model, a subagent's at
its own model when it called exactly one configured model, else at the root's.
A model whose input and output rates are 0 and that has no cached input rate
is unpriced. As for `--max-price` and `/status`, cached input tokens on a model
without a cached input rate cost its input rate.

| Field | Type | Meaning |
| --- | --- | --- |
| `amountUsd` | number | The estimate, in US dollars. |
| `isPartial` | bool | Some model the goal used is unpriced: its usage is not counted. |
| `models` | `GoalModelCost[]` | Every model the goal used, in first-used order: `model` (its display name, else its alias; a display name two models share is followed by the alias, as in `Devstral 2 (devstral-local)`) and `amountUsd` (`null` when unpriced). |

Status transitions:

- `paused`: the user paused it (`user`), interrupted a goal turn
  (`interrupted`), or reopened the session while it was active (`suspended`);
  or the model paused it at the user's request (`model`).
- `blocked`: the model reported a blocker (`model`), three continuations in a
  row ended with no answer text and no tool call (`no_progress`), three
  continuations in a row had only failed tool calls (`tool_failures`), or a
  goal turn failed (`turn_failed`).
  `turn_failed` also covers a goal whose next turn cannot run: its model
  requires a plan upgrade, the continuation failed to start, or the session
  was archived. The goal stops instead of waiting active with nothing to say
  it stopped, and its `blocked` notice says why.
- `budget_limited`: `tokensUsed` reached `tokenBudget`, or `cost.amountUsd`
  reached `costBudgetUsd`; `reachedBudget` records which, so clients name
  the same budget as the notice. The limit is soft: the running turn is not
  interrupted, and no new continuation starts. A budget reached mid-turn
  sends that turn a hidden note asking it to wrap up: summarize the progress,
  name what remains, and give the user a next step. If the turn ends before
  the note lands, the model reads it at the next turn's first call, where the
  note tells it to ignore the request if the user has since moved on. Usage of an unpriced model
  adds nothing to `cost`, so a goal that switches to one keeps running past
  its cost budget until its token budget, if any, stops it. Clients warn
  about it when `cost.isPartial` is set on a goal with a cost budget.
- `usage_limited`: a goal turn failed with the `usage_limit` turn error.
- `complete`: the model marked the goal complete. Once the turn that
  completed it ends, the server records the `completed` notice and clears the
  goal: `PublicSession.goal` is removed and `goal.json` deleted.

### `goal/*` methods

- **`goal/get`** `{sessionId}` returns `{goal: PublicGoal | null}`. It and the
  `goal/set` response count the goal's running turns, as `PublicSession.goal`
  does.
- **`goal/set`** `{sessionId, idempotencyKey?, expectedGoalId?,
  expectedRevision?, replace?, objective?, status?, tokenBudget?,
  costBudgetUsd?}` returns
  `{goal}`. Without a current goal, or with `replace: true`, it creates a new
  goal and needs `objective`; `status: "paused"` creates it paused. Otherwise
  it edits the current goal: a new `objective`, a `status` of `active`
  (resume) or `paused`, `tokenBudget` and `costBudgetUsd`. An omitted
  `tokenBudget` keeps the budget; an explicit `null` removes it, or sets it to
  `max_goal_token_budget` when that is set. An omitted `costBudgetUsd` keeps
  the cost budget and an explicit `null` removes it. Setting a cost budget
  fails while the session's model has no configured rates, as nothing would
  count against it; that model's `costBudgetAvailable` is then `false`. Raising or removing the budget that stopped a
  `budget_limited` goal makes it active again, unless the other budget is
  also reached; resuming it without that fails. A request that changes nothing returns the goal unchanged; pausing a
  goal that is already `paused`, whatever its `statusReason`, changes nothing.
- **`goal/clear`** `{sessionId, idempotencyKey?, expectedGoalId}` returns
  `{cleared}`, `false` when there was no goal.

`expectedGoalId` and `expectedRevision` guard against concurrent changes: the
model, the server and other clients also move the goal. Every new goal starts
at revision 1, so an edit or a clear of a goal the client read sends its
`expectedGoalId` too: a goal replaced meanwhile then fails with `conflict`
instead of taking the edit. An edit (`replace` false) that names either one
while the session has no goal also fails with `conflict` rather than creating
a goal; `replace: true` creates one whatever it expected. Every mutation is
persisted before it returns, and a retried request with the same
`idempotencyKey` returns the recorded answer without changing the goal twice.
The requests work while a turn runs; the model learns of the change through a
hidden note before its next turn, so a running turn finishes on what it had.
A new objective is the exception: when the running turn works on the active
goal, its note reaches that turn at the model's next call and asks it to end.
If the turn ends first, the next turn reads the note at its first call and
works on the new objective instead. A loop or auto-fix turn, or a turn the
goal does not own (one started while the goal was paused), reads it before its
next turn. A turn that started on an older objective cannot complete the goal:
`update_goal` with `complete` fails with `conflict` for the rest of that turn,
quoting the new objective. The next continuation is bound to the new objective
and can complete it; the goal is still charged for the refused turn.

| Error | When | Client action |
| --- | --- | --- |
| `conflict` | `expectedGoalId` or `expectedRevision` is stale, or names a goal that no longer exists. | Reload the goal, then retry or tell the user. |
| `invalid_params` | Empty or over-4,000-character objective; budget `<= 0` or above `max_goal_token_budget`; cost budget `<= 0`, or set while the session's model has no configured rates; a new goal without an objective; resuming a `budget_limited` goal; editing a `complete` goal. | Show the message. |
| `not_implemented` | The session cannot hold a goal (headless, or closed). | Hide or disable goal controls. |
| `method_not_found` | The app server predates goals. | Treat goals as unavailable. |

### Continuations and life cycle

While the goal is `active` and the session is idle, the server starts the next
continuation turn: after every queued user turn, and after any due scheduled
loop. A paused queue or an open callback holds it back (an archived session,
or a model the plan cannot run, blocks the goal instead), and so does a session no client is subscribed to: the server charges goal
turns from its event stream, so it starts none it could not charge. When a
client subscribes again, the server settles the goal turns that ended in
between.
A continuation is an injected turn (see [Session operations and
turns](#session-operations-and-turns)): it creates no user history entry, and
its `turn/started` and `turn/completed` are otherwise ordinary.

The model sees three tools on the root session only, never in subagents:
`get_goal`, `create_goal` (only when the user asks for a goal; it fails while
an unfinished goal exists) and `update_goal` (`complete`, `blocked`, or
`paused` at the user's request; only an `active` goal moves). They never ask
for approval. Their results count the goal's running turns, as
`PublicSession.goal` does. `update_goal` with `complete` fails with a
conflict when the calling turn started before the user's last objective edit:
the error quotes the new objective and asks the model to end the turn, so the
next continuation checks it before completing.

Interrupting a goal turn (`turn/interrupt`, or an approval answered with
"cancel turn") pauses the goal on the server; the client sends nothing else.
A disconnect or restart does not count as a user interrupt.

The goal is stored in `goal.json` beside the session. When the session is
reopened, an active goal comes back `paused` with `statusReason: "suspended"`,
so no work starts until the user resumes it. `session/history/clear` and
`session/fork` start without a goal; `session/rewind` hands the goal and its
counters to the rewound session when the goal was set before the rewound
message. A goal set at or after it is not part of the rewound conversation: an
in-place rewind clears it, and a rewind into a new session leaves it with the
source session.

`session/rewind` also takes the id of a goal's `set` notice once one of the
goal's `continued` notices has `startsGoal`: it goes back to the first turn
after that notice (a user message, or the goal's first continuation), clears
the goal, and returns `/goal <objective>` as `message`. Only a goal the user set
gets `startsGoal`. To undo a goal the model created, rewind to the user message
of the turn that created it: the goal was set after that message, so the
rewind clears it.

A rewind into a new session keeps the goal notices in the source session: the
fork's copied entries carry no turn ids and share the fork's time, so the
notices could not be placed among them. Headless sessions (`vibe -p`,
`vibe-acp`) have no goal.

### History cursors

`historyBeforeCursor` (in a session state) and `nextCursor` (in a
`session/history/list` response) point at the history before what the client
holds. A cursor is an opaque string: a client keeps it as it got it, sends it
back as `page.cursor`, and never reads inside it or builds one. A session that
is open answers from the cursor: a page holds about `page.limit` entries of
the runtime's history (the app server's own notices and rows come on top) and
about 256 KiB of text, and at least one entry, so a page can be shorter than
`limit`. A page keeps a tool result with its call: when parallel calls put the
page edge among them, the page reads on past `limit` and past the 256 KiB to the
call, so a page can be larger than the cap by one group of parallel calls. Only a
call that is further than a few reads from its result stays apart from it; the
result then shows nothing, as it did before. A cursor reads backwards, without a
`turnId` filter (`invalid_params` otherwise); `previousCursor` is `null` for it.

A page can end with entries the client already holds, equal to its copies (a page
lists its entries oldest first, so they sit next to the client's oldest ones): a
page that starts inside an entry the app server shows as several (a message and
its skill effect) brings the entry whole, and a goal notice that spans a page
edge shows on both pages. A client keeps one entry per ID. Clients differ on
a copy that is not equal: the TUI and the Desktop runner keep the entry they hold,
and the Python client (`prepend_history_page`) raises, adding none of the page's entries and
leaving its cursor where it was. A page that holds only entries a client already shows still has
a `nextCursor`: the TUI goes on with it, and stops when a page names the cursor it answers.
The TUI reads the session again from its latest history when a page is refused as `stale_cursor`.

A window or a page can start inside a turn. Its entries still name the input they
answer (`inputEntryId`): the last user message of their turn before them, even
when that message is on an older page. The app server looks back at most about
2 MiB into the turn for it; entries of a longer turn name no input until a page
reaches the message.

A cursor is bound to a session and to the history it was made from. One the
server can no longer read (another session, another version, or history a
rewind removed) is refused with `stale_cursor` and
`data: {reason: "cursor_stale", anchorCursor}`; `anchorCursor` reads the
latest history again, and is `null` when the session is not open or has no
history. A cursor made by an earlier attach of the session is stale too. The
client shows its own text for the reason, and never an empty page for it.

For one release the server still reads an entry ID as a cursor, as earlier
clients send one: it reads the history before that entry. A cursor is only the
answer of a Session that is open: a session that is not, and a
`session/history/list` without a cursor, still answer with the ID of an entry.

### Goal notices in the transcript

The server adds a `notice` history entry for each step a reader of the
transcript needs to follow the goal. The app server keeps these notices itself,
in `goal-notices.json` beside the session, and places them in the history it
returns: `history/entryAdded` delivers one live, and `session/read` and
`session/history/list` return them after a resume. A page that does not start
at the first entry shows a notice only when it shows the notice's turn (or,
for a notice without a turn, its time), and, of the notices without a turn,
none made at or after the time the first entry of the next newer page was
created, so paging shows a notice on the page that holds its turn or its time;
one that spans a page edge shows on both pages, equal, and a client skips an
equal entry it has. An
in-place rewind drops the notices of the turns it removes, and the notices
without a turn recorded after the rewound message. Its `detail` has `kind: "goal"`:

| Field | Type | Meaning |
| --- | --- | --- |
| `event` | `set`, `edited`, `paused`, `resumed`, `cleared`, `continued`, `completed`, `blocked`, `budget_limited`, `usage_limited`, `interrupted` | What happened. |
| `goalId` | string | The goal it is about. |
| `objective` | string or `null` | Set on `set`, on `edited` when the objective changed, and on `completed`, since a complete goal then leaves the session. |
| `status`, `statusReason` | as in `PublicGoal` | The goal's state right after the event. |
| `continuation` | int or `null` | On `continued`: the continuation's number for this goal. |
| `startsGoal` | `true` or absent | On the first `continued` of a goal the user set, when `session/rewind` can take the goal's `set` notice. Not kept in `goal-notices.json`: worked out again when the notices are read back. |
| `tokensUsed`, `tokenBudget`, `costBudgetUsd`, `timeUsedSeconds` | as in `PublicGoal` | Counters right after the event. |
| `reachedBudget` | as in `PublicGoal` | On `budget_limited`: the budget that stopped the goal. |
| `cost` | `GoalCost` or absent | As in `PublicGoal`, right after the event. |
| `error` | string or `null` | On `blocked`: why the goal was blocked and what to do next, at most 300 characters. With `statusReason: "turn_failed"`, the failed turn's error message or why the next turn cannot run; with `no_progress`, `tool_failures` or `model`, the server's explanation, as the message shows after its title. |
| `turnId` | string or `null` | Only on a `set` the model made: the turn whose tool call set the goal. The notice entry itself has no `turnId` and sits where its time puts it, inside that turn. Not kept in `goal-notices.json`, so a notice read back after a resume lacks it. |

The user's own actions (`goal/set`, `goal/clear`) record `set`, `edited`,
`paused`, `resumed` or `cleared`, and a goal the model creates records `set`.
Each continuation records `continued` with its `turnId`, once that turn has
started and only if it works on the goal: a continuation that starts just as
the goal stops records nothing and is interrupted. The server starts no
continuation until the end of every goal turn it saw start has been
processed, so a failed turn blocks the goal before the next one could start. A goal that stops
records `completed`, `blocked`, `budget_limited`, `usage_limited`,
`interrupted` for an interrupted goal turn, or `paused` (with
`statusReason: "model"`) when the model paused it, whoever stopped it. A stop made
during a turn is recorded when that turn ends, with its `turnId` and the
counters that include it, so a client can show it after that turn's output even
when a queued turn has already started. A goal blocked by a failed turn says
why in `message` and `detail.error`, and what to do next: `/goal resume` when
the error may pass on a retry, or `/rewind` or a new session when the same
request would fail again (a 4xx other than a timeout, conflict or rate limit,
a context or image error, an invalid model or key). Other changes the model makes stay
visible as its goal tool calls. `message` is a plain-text fallback, such as `Goal set:
<objective>`, `Working on the goal` or `Goal stopped: cost budget reached`
(naming the token budget when the goal reached both), for clients without a
dedicated rendering. The model never sees these notices.

`max_goal_token_budget` caps the budget a goal may set, and is the budget of
a goal set without one (`/goal <objective>`, `tokenBudget: null`, or the
model's `create_goal`); unset allows any budget and no budget. The server
records `vibe.goal.created`, `vibe.goal.updated` and `vibe.goal.deleted`
telemetry with ids, statuses and counts, never the objective text.
`vibe.goal.updated` fires on a status change, and on an edit that keeps the
status, where `has_objective_changed` and `has_token_budget_changed` say what
the user changed and `objective_chars` gives the new objective's length.

### Agent and approval policy

Every session runs one agent and one approval policy, chosen independently.
The agent (`default`, a custom or plugin agent) sets instructions,
model and tools; the policy (`ask`, `accept-edits`, `smart-approve`,
`auto-approve`, or a file overriding one) sets which tool calls run without
asking. The server decides which of each a session may run and lists them; a
client renders those lists and never filters them by its own rules.

- `session/agent/update` `{sessionId, agentName}` switches the agent in place
  and keeps the policy: same session, same history, with an `agent_change`
  checkpoint in the transcript. The new agent's model and tools apply from the
  next turn, and so do its instructions: that turn's system prompt is rebuilt
  for the running agent, which costs one uncached request. `session/approvalPolicy/update` `{sessionId, approvalPolicy}`
  switches the policy and keeps the agent, mid-turn included: the running
  turn's next tool call is gated by the new policy. Both answer a
  `RuntimeMutationResponse`.
- `RuntimeSnapshot` and `agents/list` carry `activeAgent`/`agents` (agent
  summaries `{name, displayName, description, agentType}`, subagents included
  with `agentType: "subagent"`) and `activeApprovalPolicy`/`approvalPolicies`
  (`{name, displayName, description, safety}`, in cycle order). A session in
  `session/list` and `session/read` carries `agent` and `approvalPolicy`.
- A refused switch or start is `INVALID_PARAMS` with `data.reason`:
  `not_found`, `disabled_by_organization`, `auto_approve_disabled`,
  `subagent` or `unavailable`.
- On a Session of the experimental target runtime, a model whose provider a
  target Session cannot run, one the conversation does not fit, or, on a
  Session saved without its provider record, a model setting for a model other
  than the one it runs, is refused with `INVALID_PARAMS`; a model of another
  provider applies from the next Turn, as on a local Session; see section 5.3 of
  `agents/harness/harness/docs/vibe-cli-app-server-migration.md`.
- Compatibility with clients from before the split: a policy name sent as
  `agentConfig.agent` or `agentName` selects that policy, and
  `agentConfig.autoApprove` starts the session in `auto-approve`. Without a
  requested policy, a session starts in `default_approval_policy`, whatever its
  agent.
- `session/spawn` carries the caller's `approvalPolicy`, its `agent` unless it
  runs the default agent; the client starts the child with that agent and
  `spawnedBySessionId`, and the server gives it the caller's policy.

```json
// before
{"method": "session/agent/update", "params": {"sessionId": "s1", "agentName": "auto-approve"}}
// after
{"method": "session/approvalPolicy/update", "params": {"sessionId": "s1", "approvalPolicy": "auto-approve"}}
{"method": "session/agent/update", "params": {"sessionId": "s1", "agentName": "task-lead"}}
```

An agent file's settings that an agent may not set, and a project's override
of an approval policy, are dropped and listed in the snapshot's `issues` with a
machine-readable `code` (left out for issues without one):

```json
{"file": "/repo/.vibe/agents/loose.toml", "code": "agent.setting_ignored",
 "message": "Agent 'loose' sets 'tools.bash.allowlist', which an agent may not set; it is ignored. ..."}
{"file": "/repo/.vibe/agents/ask.toml", "code": "approval_policy.project_override_ignored",
 "message": "A project cannot redefine the approval policy 'ask'; this file is ignored. ..."}
```

### Remembered approvals

An approval answered `approve_for_session` or `approve_permanently` is
remembered: the calls it covers run without asking. These two methods list
what a session remembers and take it back. Clients render the list and send
revokes; the server owns what each entry covers.

- **`session/rememberedApprovals/list`** `{sessionId}` returns
  `{approvals: RememberedApproval[]}`, newest first, with entries of unknown
  age last.
- **`session/rememberedApprovals/revoke`** `{sessionId, ids?, lifetime?}`
  revokes the entries named in `ids`, or, with `lifetime: "session"`, every
  `session` entry. It returns `{revoked: string[], failed: [{id, reason}],
  approvals}`, where `approvals` is the list after the revoke. An ID already
  gone counts as revoked; the only `reason` is `config_write_failed` (the entry
  stays listed). Sending both `ids` and `lifetime`, neither, or an empty `ids`
  is `invalid_params`.
- The `callback/result` response to an approval answered
  `approve_for_session` or `approve_permanently` carries `remembered`: the
  entry the answer added, as the list shows it, or `null` when it remembered
  nothing. An "always" answer carries its first rule's entry with the scopes
  of the whole answer and an `id` of its own, not in the list: passed to
  `revoke`, it revokes every rule the answer saved and what it keeps in the
  session. Clients word their note from it, never from the answer they sent:
  an "always" answer whose rule was already saved adds nothing to the config,
  so it carries a `session` entry when the Runtime remembered the exact call,
  or `null`.

| `RememberedApproval` field | Type | Meaning |
| --- | --- | --- |
| `id` | string | Opaque; pass it to `revoke`. |
| `lifetime` | `session` or `permanent` | `session`: until the session closes. `permanent`: saved in the user's config. |
| `scopes` | `GrantScope[]` | What it covers, as the prompt's `grantScopes` showed it; word them the same way. A `permanent` rule this session did not answer has one scope: `permission` with the saved pattern, or `tool` with the tool's config name, escaped like every other subject. |
| `toolName` | string | The tool the prompt was about, or the tool's config name for a rule this session did not answer. |
| `configFile` | string or `null` | For `permanent`: the config file it is saved in, `null` when the user config is not a file. |
| `grantedAt` | int or `null` | Milliseconds since the epoch; `null` when unknown. |

A revoked entry stops matching at once: the next call it covered goes back
through the approval policy. A `session` entry lives in the session's
memory. A `permanent` entry is a rule in the config layer "always" answers
are saved to, usually the user config, and lives there alone: every session
decides calls from what that config holds now, so a rule removed by hand,
through Settings or by another session stops allowing calls at once, in
every open session. `permanent` entries are one per pattern in the tool's
`allowlist_extra`, where "always" answers add theirs, or in its `allowlist`,
beyond the tool's default allowlist, and one per tool whose `permission` is
`always` where that is not already its default or this session's answer
replaced another value. Rules written by hand or saved by earlier sessions
are listed too, with `grantedAt` `null`. An "always" answer that saved
several rules lists one entry per rule, each scoped to its own rule. Under
smart approve, the Runtime also remembers the exact call an "always" answer
approved; that memory goes with the answer's rules. Any part of the answer
the tool's allowlist cannot hold, such as a sensitive file the command reads,
stays in the session and is listed as its own `session` entry, scoped to
what it holds; revoking that entry lets go of it and of the Runtime's memory
of the call, and keeps the rules saved.
Revoking a `permanent` entry removes its pattern from whichever of those
lists holds it, and never writes a list that did not hold it. When one
of an answer's rules leaves the config, by a revoke in any session or an
edit outside them, the answer lets go of what it keeps in the session, in
every open session, and the rule is no longer the answer's: written back by
hand, it is listed with `grantedAt` `null`. A tool `permission` this
session's answer changed to `always` goes back to the value it replaced; one
it does not know the earlier value of is removed. Subagent prompts remember
into their root session's list, and revoking one also forgets it in that
subagent. A session that moves to another folder starts with no session
answers: those it held are no longer listed, and an ID that was listed
revokes as already gone. When the config "always" answers are saved to
cannot be read, the rules this session saved stay listed as `permanent`, as
the config it last read still decides its calls, and revoking any
`permanent` entry fails with `config_write_failed` until it can be read.

```json
{"method": "session/rememberedApprovals/list", "params": {"sessionId": "s1"}}
{"approvals": [{"id": "ra-1", "lifetime": "session", "toolName": "file_system.read_file",
  "scopes": [{"kind": "reads_under", "subject": "~/notes"}], "configFile": null,
  "grantedAt": 1795522398962}]}
{"method": "session/rememberedApprovals/revoke", "params": {"sessionId": "s1", "ids": ["ra-1"]}}
{"revoked": ["ra-1"], "failed": [], "approvals": []}
```

### Scratchpad

The agent saves working notes in a private per-session scratchpad with the
`unified_harness_scratchpad` tool. **`session/scratchpad/read`** `{sessionId}`
returns those notes so a client can show them without a model call; it writes
nothing, and accepts a running turn. `sessionId` is the session the connection
serves: a subagent's scratchpad is not read (`not_found`).

It returns `{files: ScratchpadFile[], omittedFiles}`, sorted by path. Each
`ScratchpadFile` is `{path, content, truncated}`: `path` is relative to the
scratchpad, `content` is the note's text, and `truncated` is true when
`content` stops before the end of the file. Paths and contents together stay
within 100,000 characters: the note that crosses the limit is cut, and the
notes after it are left out and counted in `omittedFiles`. A session whose
agent saved no note returns no file. Like the tool, the read leaves out
symbolic and hard links that may reach outside the scratchpad, and returns no
file when the scratchpad directory itself is reached through a symlink.

```json
{"method": "session/scratchpad/read", "params": {"sessionId": "s1"}}
{"files": [{"path": "plan.md", "content": "Ship it", "truncated": false}], "omittedFiles": 0}
```

## Product resources and child sessions

Resource APIs expose canonical public values rather than managers. When a
mutation affects several derived views, `runtime/updated` carries a canonical
`RuntimeSnapshot` for config, agents, tools, skills, hooks, MCP, connectors,
config issues and statistics. Refer to the protocol catalogue for callable
methods; a projected resource need not have a standalone list RPC.

Each child has its own session, Runtime and projection. The parent effect links
to its child ID instead of embedding private child state. Hosting code routes
child events, callbacks, I/O and cleanup. Derived sessions receive inherited
resolved configuration before tool discovery or prompt rendering.

The root's stream summarizes each child in `session/childSessionUpdated`. A
client that advertises `capabilities.childSessionEvents` also receives each
child's own projection events on the root's connection, tagged with the child's
`sessionId` and numbered on the child's own sequence, so it can keep a replica
of the child as it does of the root. A child's callback then also arrives as a
history entry of the child. `session/read` of a live child answers the state
its next event continues. Clients that do not advertise the capability get
only the summaries.

`session/read` of a root no process holds lists its subagents in `childSessions`
as an open root does, each from its own saved session, so a client that
refetches after the server released the root still finds them. A root of the
target runtime lists none there yet.

The Rust CLI renders public values over the stdio API, in both interactive and
programmatic mode, and ACP translates protocol content and callbacks.
Clients own rendering and explicitly local facilities, while attached session
mutations use public APIs.

### Plugin and MCP server Apps

A tool that declares `_meta.ui.resourceUri` (`ui://`) renders its calls as an
MCP App when its server is a plugin's own MCP server or an MCP server of the
user's or the project's Vibe config (`mcp_servers`). Whose server a name is
comes from the merged catalog the session's runtime runs: a config entry that
takes a plugin server's name wins it, even disabled (then neither runs and the
name serves no app). A project plugin (shipped in the repository under
`.vibe/plugins`, never installed) is served as a config server: `kind:
"mcp_server"`, with its fingerprint; only an installed plugin is served as
`kind: "plugin"`. No app asks the user first: as installing a plugin does,
adding a server to the user's config, or trusting the project folder whose
config declares it (Vibe loads a project's config only in a trusted folder),
is the consent. Connectors keep their own apps. The effect's `mcpApp` is
tagged by `kind`: `{kind: "connector", resourceUri, connectorId, connectorName,
connectorDisplayName}` (an older server sends no `kind`; read it as
`connector`), `{kind: "plugin", resourceUri, pluginName, server}` or
`{kind: "mcp_server", resourceUri, server}`, where `server` is the server's
catalog name. The runtime reads each tool's `_meta.ui.visibility`: one that
omits `model` is not routed to the model, one that omits `app` cannot be called
by its app. The client reads the app's resources with
`session/mcpApp/readResource` (`{sessionId, server, uri}`)
and runs the app's calls with `session/mcpApp/callTool` (`{sessionId, server,
toolName, arguments}`); both reach only that server of
the session. A call runs only when the tool exists on that server, is visible
to `app`, its arguments validate against its `inputSchema`, the session's
`pre_tool` hooks let it through, the arguments they return validate against the
`inputSchema` too, and neither the user's tool filters nor a `never` rule (or a
session that denies tools) refuse it, in that order; the server gets the
arguments the hooks returned. An app's call never asks the user, whatever the
approval policy and the tool's `readOnlyHint`, as an app's call in Vibe Work
does not: Work checks only that the tool is visible to `app`. The approval
policy's `ask` (and smart approve's classifier) applies to the model's calls
only. Results go to the caller only, never to the history. Each
call is logged without its arguments, with `source=plugin` or
`source=mcp_server`.

A client that renders these apps sends `initialize.capabilities.mcpServerApps:
true`. Its `plugins/local/*` answers then leave `mcp_app` out of each plugin's
`unsupportedParts`, and the plugin notes its sessions' model reads no longer
say MCP Apps are not supported. Other clients (the CLI) keep both.

`session/mcpApp/readResource` answers `{contents, _meta?, source}`. `source`
comes from the session's own catalogs, never from the request, so a host
derives the app's origin from it:

- `{kind: "plugin", pluginName, pluginRoot}`: `pluginRoot` is the absolute
  install folder the session last pinned the plugin from (not its per-version
  copy): it stays the same when that install is updated, differs between two
  installs of the same name, and follows a re-pin from
  another install, whose code the session then runs; once the plugin leaves the
  session's pinned set, the server counts as unknown.
- `{kind: "mcp_server", server, fingerprint}`: `fingerprint` is the sha256
  hex of what decides which code the server runs or where it connects, never its name, prompt, timeouts or a
  secret value. For stdio it is hashed as the strings resolve: the absolute
  folder the process starts in (its `cwd`, else the session's folder, else
  the app server's working directory, as the process inherits it), its command (a path is
  resolved from that folder; a bare program name such as `npx` stays as
  written, with the `PATH` its config sets, so a toolchain upgrade keeps the
  fingerprint), its arguments, its environment variable names, and the trusted
  project folder whose `.vibe/config.toml` declares it, if one does. The same
  entry in two projects therefore has two fingerprints. For HTTP it is its
  transport, URL and authorization fingerprint. A host gives each fingerprint
  its own app origin, so a server that now runs other code gets none of its
  former app's storage.

Arguments are validated offline: a `$ref`
the tool's `inputSchema` does not hold itself is never retrieved, over the
network or from disk, and fails the call, as does a schema over 256 KiB.

A refusal carries its reason in the JSON-RPC error's `data.code`:

- `mcp_app_unknown_server`: no plugin's own server or config server of this
  session runs under that name.
- `mcp_app_unknown_tool`: the server lists no such tool.
- `mcp_app_tool_not_app_visible`: the tool's `_meta.ui.visibility` omits `app`.
- `mcp_app_invalid_arguments`: the arguments fail the `inputSchema`, or a
  `pre_tool` hook rewrote them into ones that do (the message says so, as a
  model call's `invalid_pre_hook_arguments`); the message names the failing
  path, never a value.
- `mcp_app_tool_denied`: the approval policy, the user's tool filters or a
  `pre_tool` hook refuse the tool, or (on a target-runtime session) the host
  cannot verify or persist the server's hook namespace before a
  `session/mcpApp/callTool` or `session/mcpApp/readResource` request.
- `mcp_app_resource_too_large`: the resource is over 5 MiB.
- `mcp_app_server_failed`: the MCP server failed the request; `data.mcpCode`
  names how.
- `mcp_app_unavailable`: the session has no MCP runtime to serve apps.

`vibe/tests/app_server/fixtures/mcp_app_refusal_codes.json` lists these codes;
clients pin their own list to it.

A call keeps the `mcpApp` it was first shown with, of any `kind`. The app
server records it with the call in the session's `tool-calls.jsonl`
(`mcp_app`: `{tool_name, app}`, keyed by the call's `toolCallId`) once it
decides it from the routes the session runs. A call with a record of the same
tool shows the recorded app, even after its connector or server changed or was
removed; a record of another tool (a rewind that reissued the ID) is ignored.
A session read without being opened in this app server's channel
(`session/read`, `session/history/list`, as Vibe Desktop reads a session the
app server resumed on its own after a restart) has no routes: each call shows
only the app it recorded, and a call with no record (shown before apps were
recorded, and not shown by a live session since) shows none. A live session
decides such a call's app from its routes when it first shows it, and records
it.

### Plugin of a tool call or skill load

An effect that a plugin owns carries `pluginName` in its `detail`: the
plugin's manifest name, the `name` `plugins/local/list` returns. A `kind:
"tool"` effect carries it for a call to a tool of a plugin's own MCP server
(`mcp_<server>.<tool>`), made directly or from a `run_typescript` program; a
`kind: "skill"` effect carries it for a load of a skill the plugin ships.
The app server names the plugin of a call it saw made, from the session's
merged MCP catalog or the plugin catalogue the session runs, and records it
with the call in the session's `tool-calls.jsonl` (`plugin_name`, keyed by
the call's `toolCallId`). A call made before the session opened in this app
server, and every call of a session read without being opened
(`session/read`, `session/history/list`), names only the plugin it recorded:
a reopened or only viewed session, even in a new app server, keeps naming the
plugin of its earlier calls after the plugin was turned off or removed, and a
call with no record (made before plugins were recorded) names none. A tool
name the session's MCP runtime now routes to a server no plugin owns (a config
server that took the name) names none for the calls made since. Other effects carry no `pluginName`: a connector, even
one a plugin declares, a built-in tool, a client tool group, or a skill of
the user's or the project's. A plugin skill the user invokes, with
`/plugin:skill` or by mentioning a plugin that has a single invocable skill,
is added to the turn's input and makes no `kind: "skill"` effect, so no effect
names its plugin. A mention's chip names the plugin; a typed `/plugin:skill`
shows only that text. A subagent's effects do not carry `pluginName` yet.

### Storage usage

`storage/usage/read`, `storage/usage/refresh` and the `storage/usage/updated`
notification report how much disk Vibe uses, in total and per session. They
need no session: a connection with none attached (Desktop's catalogue
connection) can call them. A client finds support by calling
`storage/usage/read`; an older server answers "method not found".

- `storage/usage/read` takes `{}` and answers at once from the shared cache:
  `status` (`up_to_date`, `refreshing`, `partial` or `failed`), `snapshot`
  (`null` before the first scan), `disk` (total, free, `lowThresholdBytes` =
  the lower of 10% of the disk and 20 GB, `isLow`, read live) and `stale`
  (an archive, delete or worktree removal happened after the scan started).
  Each session row's `open` and the snapshot's `archiveSuggestion` and
  `deleteSuggestion` are computed at read time. `archiveSuggestion` lists
  active sessions idle 30+ days and the worktrees archiving them frees;
  `deleteSuggestion` lists archived sessions idle as long, and its
  `reclaimableBytes` adds their histories to the worktrees whose every
  session would then be deleted or archived, which the delete removes. A worktree not measured yet counts for nothing in
  `reclaimableBytes`; when one the action would free is unmeasured, both
  suggestions set `reclaimableAtLeast` (absent, so false, from a server
  before it) and the number is a lower bound. A new managed worktree no
  session has joined yet is not offered for cleanup for its first 10
  minutes. A session row's `historyPath` is the absolute path
  of its own history folder (its subagent children's folders count in
  `historyBytes` but sit beside it), for a local client to reveal; it is
  `null` from a server before it, and never sent in telemetry. A row's
  `worktreeIds` lists every worktree the session claims, `worktreeId` (the
  one its folder is in) first; it is empty from a server before it.
  `leftoverCleanup` lists what `storage/leftovers/clean` would remove:
  `worktreeIds` (healthy managed worktrees no session claims any more),
  `brokenWorktreeIds` (managed worktrees whose Git checkout is broken and
  whose sessions are all deleted or archived — empty from a server before it),
  and `unknownFolders` (`id`, `path`, `bytes`: folders of a
  worktree bucket with no claim and no `.git`), with `reclaimableBytes` the
  total of `worktreeIds` and `unknownFolders` (`brokenWorktreeIds`
  are excluded from `reclaimableBytes` and left unselected by default in
  clients, because they are deleted as they are without saving to a git ref).
  A folder a saved session, active or archived, works in (its cwd or
  a worktree its metadata lists) is not listed.
- `storage/sessions/delete` takes `sessionIds` and is a plain delete of
  those sessions, archived or not, exactly as `session/delete` deletes one:
  each goes through it, one at a time, unless a live process holds its
  lease, checked again right before that session is deleted. Then their
  worktrees go by the same rule as `session/delete` (below). It answers `removed` and `kept` (`id`, `reason`: `in_use`,
  `not_found` or `error`), `removedWorktreeIds`, `keptWorktrees` (`id`,
  `reason`: `in_use` while a live process holds it or a session it names
  became active again during the removal, `kept_dirty` when its work could
  not be saved, `unsafe` when its claim never became a worktree Vibe can
  judge, `error` when the removal failed; the others still go; a worktree
  kept because another, active session still uses it is expected and in
  neither list) and `freedBytes`
  (the removed histories and worktrees, as the last measurement sized them;
  `freedBytesAtLeast` is true when a removed worktree was not measured yet,
  so `freedBytes` is a lower bound), then refreshes. A session row's
  `deleteBytes`, set at every read from the snapshot, is what deleting it
  alone frees: its history and each worktree it claims whose other sessions
  are all archived; `deleteBytesAtLeast` is true when one of those
  worktrees is not measured yet, so `deleteBytes` is a lower bound.
  `deleteBytes` is `null` (unknown) from a server before it.
- Worktrees on delete: after `session/delete` (and each session
  `storage/sessions/delete` deletes) the server reaps every managed worktree
  whose claim names the deleted session, the same reap an archive and the
  startup sweep run. The worktree goes once every session its claim names
  is deleted or archived and no live process holds it; an active session
  keeps it. Its state is first committed to
  `refs/vibe/reaped/<name>-<sha>`, `<sha>` the first 12 hex digits of that
  commit, so two worktrees given the same name never share a ref. While
  an archived session is left, a recovery record lets that session restore
  the worktree when it is unarchived and resumed; once none is left, no
  recovery record is kept and the ref alone holds the work. Deleting that
  last archived session later drops the recovery record too, freeing the
  name; the ref stays. (A recovery record written before an app server
  recorded its sessions in it is left alone.) For
  `session/delete` this is best effort: the answer stays `{}` whether or not
  the worktree went, and a failure is only logged. Clients need not remove a
  deleted session's worktree themselves.
- `storage/leftovers/clean` takes required `operationId` (a client-chosen
  non-empty string echoed on progress notifications and required by
  `storage/leftovers/clean/cancel`), `worktreeIds`,
  `brokenWorktreeIds` (optional, defaults to `[]`), and `folderIds` and
  answers `removed` (ids), `kept` (`id`, `reason`: `claimed`, `in_use`,
  `kept_dirty`, `not_found`, `unsafe` or `error`), and `cancelled` (boolean,
  default `false`); one item failing is kept with `error` and never stops
  the others, and an id no path can hold (a NUL byte, say) is kept as
  `unsafe`. When the call fails as a whole, what it removed before is still
  answered in `removed`. Every check runs again at removal time. A worktree
  sent in `worktreeIds` is kept while a session folder its claim names is on
  disk, or while its claim names no session and is younger than 10 minutes;
  then it goes through the plain snapshotted worktree removal: kept while a
  live process holds it or it is being created, and kept as `error` if its
  checkout is broken so `worktreeIds` never deletes without a git snapshot.
  When it has uncommitted changes, untracked files or commits since it was
  created, they are saved before its folder goes as one commit, on top of
  its HEAD, at `refs/vibe/reaped/<name>-<sha>` (`<sha>` the first 12 hex
  digits of that commit), so committed but unpushed work stays reachable
  from that ref even though the branch Vibe created is deleted; ignored
  files, and commits no longer reachable from HEAD, are not saved. A later
  removal of a worktree with the same name gets a ref of its own; a snapshot
  an older Vibe saved keeps its plain `refs/vibe/reaped/<name>`. A broken
  managed worktree sent explicitly in `brokenWorktreeIds` (missing `.git`,
  corrupt/dangling `gitdir`, or broken admin dir) whose sessions are all
  deleted or archived and that has no live holders is moved to `.trash` and
  deleted as-is without a git snapshot (keeping its branch and removing only
  its own admin entry under `<common_dir>/worktrees/` when its source repo
  is trusted); a broken worktree of an active session is kept `claimed`, and
  a healthy worktree sent in `brokenWorktreeIds` clears any stale broken
  mark and falls back to snapshotted removal when no session folder remains
  on disk (or is kept `claimed` when an archived session folder still
  exists). Nothing else records the removal. A folder must be a real folder
  directly in a bucket, strictly inside the worktrees root (no symlink),
  with no claim, no `.git`, no saved session working in it (kept `claimed`;
  an open one is `in_use`), and nothing in it, folder or file, at any depth,
  changed in the last 10 minutes (writes through a memory mapping that have
  not updated a file's time yet are not seen). That freshness check walks
  the full tree in chunks on the background worker process (so it does not
  hold the app server's GIL) with no time or entry limit, and when the first
  walk takes longer than 2 seconds it runs a warm-cache verification walk
  before moving the folder (using the first walk's cutoff) so writes into
  already-visited subtrees during a slow walk are caught; the remaining
  blind window is the duration of the final walk. While running, the server
  streams throttled `storage/leftovers/clean/progress` notifications
  (`operationId`, `phase`: `"checking" | "removing" | "finishing"`,
  `itemIndex`, `itemCount`, `itemId`, `entriesChecked`, `removedCount`,
  `keptCount`) to the requesting connection, including sessionless catalogue
  connections. If the requesting connection detaches or closes, its active
  and queued cleanups are cancelled. A removal starts a refresh.
- `storage/leftovers/clean/cancel` takes required `operationId` (matching
  an active or queued cleanup started by that connection) and answers
  `cancelled` (boolean). Cancelling a queued cleanup prevents it from
  starting and returns `cancelled: true` immediately; cancelling an active
  cleanup mid-walk or between items stops before removing further items,
  empties `.trash` for any items already moved, and returns `cancelled: true`
  with what was removed and kept so far.
- `storage/usage/refresh` takes `maxAgeMs`, `full` and `waitForSessionIds`, all
  optional, and answers `started`, or `started: false` with `reason`
  `fresh`, `already_running` or `running_elsewhere`. A plain refresh while
  another process scans reports `running_elsewhere` and forwards that scan's
  result. `full` and `waitForSessionIds` wait for the other scan, at most 11
  minutes, then run their own; past that they report `failed`.
  `waitForSessionIds` waits up to 60 s for the worktree folders of those
  sessions to go; the result then says `complete: false` if one stayed.
  The answer also carries `scanId`, the scan whose result will answer the
  request: the new scan when one started, the scan under way for a plain
  refresh during one, the scan queued behind it for `full` or
  `waitForSessionIds`, and this process's forwarding of the other process's
  scan for `running_elsewhere`. It is absent for `fresh`, where no event
  follows. Only a scan that starts after the call measures what the call
  followed (an archive, say): pass `waitForSessionIds` (or `full`) and the
  `scanId` always names one, since such a request never gets `fresh` or
  `running_elsewhere` and, behind a scan under way, gets the scan queued
  after it. A plain refresh answered `already_running` or
  `running_elsewhere` names a scan that started before the call.
- `storage/usage/updated` carries a read response plus `eventId`, increasing
  per process, and `complete`. It is sent with `refreshing` when a scan starts
  and with the result when it ends, success or `failed`, to every connection
  that called a storage method. Both carry the scan's `scanId`, so a client
  waiting for the scan its refresh named takes the first non-`refreshing`
  event with that id as its answer, and ignores a late result of an earlier
  scan. Scan ids increase per process; a server before them sends none.

Clients show the storage UI (`/storage` in the CLI, the Storage panel and
low-disk alert in Desktop) only when the config view's
`experimentalEnableStorageUsage` is true; it follows the
`vibe_storage_usage` experiment and defaults to false, absent from an older
server. The methods themselves answer whatever the flag says.

Sizes are the space really used on disk: on macOS the private size of each
file, so a copy-on-write worktree counts only what it added; the template
counts its allocated size, once. A worktree not measured yet has `bytes:
null` and is left out of the totals.

### Experimental: subagent control

The `session/subagents/*` methods are experimental: they are listed in
`EXPERIMENTAL_SERVER_METHODS` and may change in a minor release. Each takes the
root's `sessionId` and acts on the subagents (child sessions) that root
spawned. A headless client uses them to finish a run: wait for the subagents a
turn left running, interrupt them on a stop, then read what each did.

- `session/subagents/wait` takes `timeoutMs` and returns `settled`, whether
  every subagent finished in time, and `running`, the subagents still running
  when it returned (`sessionId`, `name`, `agentType`).
- `session/subagents/interrupt` takes a non-empty `reason` and interrupts every
  running subagent. It returns one result per subagent it found running:
  `outcome` is `interrupted`, `notRunning` (it finished first) or `failed`,
  with an `error` when it failed. One subagent's failure does not stop the
  others. An interrupted subagent's turn ends for good, as `turn/interrupt`
  ends a root's: a later restart or `session/resume` does not carry it on.
  An app server that predates these methods answers `method_not_found`; a
  client treats that as nothing to stop.
- `session/subagents/read` takes an optional `timeoutMs` (default 5000) and
  returns `subagents`, one row per subagent in spawn order: `sessionId`,
  `parentSessionId`, `rootSessionId`, `name`, `agentType`, `spawnActionId`,
  `spawnCallId`, `status` (`running`, `idle`, `interrupted`, `failed`,
  `closed` or `unknown`), `sessionDir`, `model`, `usage` (input, output,
  cached input and total tokens), `costUsd`, `pricingModel`,
  `pricingFallback` and `steps`. `model` is the provider model the
  subagent's agent called, `null` unless the server saw it call exactly one.
  The server prices `usage` at that model's configured rates, cached input at
  the cached rate; `pricingModel` is the alias whose rates it used. When the
  subagent's model is unknown (no call seen, several models, or a model not
  in the config), it falls back to the root's rates and sets
  `pricingFallback`. Each store read must finish
  by the deadline; a read that does not leaves only its own fields `null`, and
  the subagent is still listed. `spawnActionId` is the runtime action that
  spawned the subagent; a Session on the experimental target runtime, which
  exposes no action IDs, gives the ID of the spawn call's history entry
  instead, empty when the root's history no longer holds it or was not read
  in time.

## Shared app server

This section describes the shared app server of
[0023](../adr/0023-shared-app-server.md). It is being built behind
`experimental_shared_app_server`, off by default. Its value is, in this order:
the organization's config, then `VIBE_EXPERIMENTAL_SHARED_APP_SERVER=1|0`, then
the user's `config.toml` (or its `config.d` fragments), then the GrowthBook
feature `vibe_cli_shared_app_server`, then off. The variable overrides the
user's config and GrowthBook, never the organization's. GrowthBook only turns
the flag on: when it serves nothing, or when Vibe does not ask it (telemetry or
experiments off, a self-hosted deployment), the flag falls back to off.
`vibe-rs` decides before any app server runs. It reads the variable from its
own environment at launch, and the organization's, the user's or GrowthBook's
value from the startup cache, which the app server last wrote. The app server
leaves the variable out of what it reports. So a config or GrowthBook change
takes effect one launch late (the launch after the app server fetched it), and
the variable only affects its own launch. The cache keeps the value per
account, for the last four: GrowthBook and the organization's config give each
account its own. `vibe-rs` names the account by a hash of the variables that
choose it (`MISTRAL_API_KEY`, `VIBE_AUTH_MECHANISM`, and the
`VIBE_CLI_OIDC_*` issuer, client, audience, organization and workspace), never
storing their values, and reads only that account's value: a launch whose
account has none yet runs a private server. One exception: when the last
launch's organization turned the flag off, a launch with no value of its own
keeps it off, so the variable cannot override that organization before the
account's own value is known. The keyring's key and a stored sign-in are the
same for every launch of one Vibe home, so changing them takes effect one
launch late too. An older `vibe-rs` that rewrites the cache drops the
per-account values, so each account's next launch runs a private server. The
cache file is replaced whole, never written in place. With the flag off, every
client runs a private server.

### Who uses it

The interactive `vibe` TUI uses the shared server only when all of these hold:
- the flag is on;
- the launcher set `VIBE_APP_SERVER_BUILD`;
- stdin and stdout are terminals;
- `CI` is unset;
- the environment the launcher receives sets no app-server override
  (`VIBE_APP_SERVER_CMD`, `VIBE_APP_SERVER_BIN`, `VIBE_REPLAY_BIN`,
  `VIBE_REPLAY_FIXTURE`). The `VIBE_APP_SERVER_BIN` the launcher itself sets
  for a wheel install does not count. `VIBE_EXTERNAL_HARNESS=1` (an editable
  install without the bundled runtime) also means a private server.

Every other run and client keeps a private server over stdio: `vibe -p`,
`--prompt-file`, `vibe mcp`, `vibe config`, `vibe run-server`, `--setup`,
`--agent-socket`, `--worktree` (in milestone 1), a launch with no API key (the
setup wizard runs on a private server, and so does the session it opens),
`vibe-acp`, Desktop. On Windows, an elevated CLI keeps a private server too
(see [Endpoint](#endpoint)).

If the shared server cannot be started or reached, the CLI uses a private server
and says why in one line.

### Build id and rendezvous key

The `vibe` launcher computes the build id and passes it to `vibe-rs` as
`VIBE_APP_SERVER_BUILD`:

| Install | Build id |
| --- | --- |
| Release (wheel, Homebrew) | `<version>+r.<12 hex>`, from the SHA-256 of the install's `dist-info/RECORD` |
| Source checkout, sharing turned on with `VIBE_SHARED_APP_SERVER_FROM_SOURCE=1` (read by the launcher only) | `<version>+dev.<12 hex>`, from the SHA-256 of: the checkout's real path; `HEAD`; the output of `git diff HEAD` for the `vibe/` tree (the Python package, `vibe/vibe/cli-rust/`, `pyproject.toml`, `uv.lock`) and every path listed in `[tool.uv] cache-keys` of `vibe/pyproject.toml` (which covers the native harness core `agents/harness/harness/core/` and the local runtime `mistralai_vibe_local_harness`); the contents of untracked, non-ignored files in those paths; and the interpreter's real path |
| Source checkout without `VIBE_SHARED_APP_SERVER_FROM_SOURCE=1`, or any override | none: private server |

The server is started with the build id and recomputes its own. A mismatch stops
it before it binds.

Clients of one rendezvous key share a server:

```
key = first 16 hex of SHA-256( uid or user SID, realpath(VIBE_HOME), build id,
                               machine id, boot id, Linux mount-namespace inode
                               or Windows logon session )
```

Each field is UTF-8 encoded and followed by one NUL byte, in this order. A field
that cannot be read is the empty string, except the machine id. The fields:

| Field | macOS | Linux | Windows |
| --- | --- | --- | --- |
| user | effective uid, in decimal | effective uid, in decimal | user SID |
| Vibe home | `realpath` of `VIBE_HOME` | same | same |
| build id | `VIBE_APP_SERVER_BUILD` | same | same |
| machine id | the `IOPlatformUUID` that `gethostuuid()` returns, uppercase with hyphens (`XXXXXXXX-XXXX-XXXX-XXXX-XXXXXXXXXXXX`); never `kern.uuid`, which names the kernel build and changes with OS updates | the contents of `/etc/machine-id`, else of `/var/lib/dbus/machine-id`, with surrounding whitespace removed | the `MachineGuid` value of `HKLM\SOFTWARE\Microsoft\Cryptography`, with surrounding whitespace removed and the case kept as stored |
| boot id | `kern.bootsessionuuid` | the contents of `/proc/sys/kernel/random/boot_id`, with surrounding whitespace removed | empty: named pipes do not survive a reboot |
| mount namespace | empty | the inode of `/proc/self/ns/mnt`, in decimal (empty if it is missing) | the logon session of the process token: `GetTokenInformation(TokenStatistics)`'s `AuthenticationId`, as 16 lowercase hex digits, its `HighPart` then its `LowPart`, each as an unsigned 32-bit number (`00000000000a1b2c`) |

On Windows the logon session plays the part of Linux's mount namespace: each
logon of the same user (a console or RDP session, `runas` as the same user, a
scheduled task, an SSH connection) has its own drive letters (`subst`, mapped
drives), network credentials and protected-storage keys, and its own desktop.
A server of one logon session never serves a CLI of another.

When the machine id cannot be read, the host name stands in. On macOS the host
name changes with DHCP and Bonjour, so it would split clients of one machine
across servers.

The Vibe home is resolved as Python's `os.path.realpath` does: symbolic links
are resolved, and the case of letters is kept as given. On macOS, `realpath(3)`
and Rust's `canonicalize` may also change the case on a case-insensitive volume,
so an implementation that uses them must check it gets the same string. Every
implementation must compute the same key as the server on the same host,
including for a `VIBE_HOME` spelled in another case.

Test vector, which every implementation must match: uid `501`, Vibe home
`/Users/ada/.vibe`, build `3.2.0+r.3fa9c1d2e4b5`, machine id
`D3A1E5F7-2B4C-4D6E-8F0A-1B2C3D4E5F60`, boot id
`8C5B3A4E-6F2D-4E8B-9A1C-2D3E4F5A6B7C` and an empty mount namespace give
`90d976fb92f01d1c`.

Windows test vector: user SID `S-1-5-21-1111111111-2222222222-3333333333-1001`,
Vibe home `C:\Users\ada\.vibe`, build `3.2.0+r.3fa9c1d2e4b5`, machine id
`6f1e2d3c-4b5a-4968-8778-695a4b3c2d1e`, an empty boot id and the logon session
`00000000000a1b2c` give `6db6d83e8cbe1213`.

### Endpoint

- **macOS and Linux.**
  - The socket is `<run dir>/<key>.sock`. The server's lifetime lock is
    `<run dir>/<key>.lock`, and the CLI spawn lock is
    `<run dir>/<key>.spawn.lock`.
  - The run dir is `$VIBE_HOME/run` when `VIBE_HOME` is on a local file system
    and the socket path is at most 100 bytes. Otherwise it is `/tmp/vibe-<uid>`.
    It is never `$XDG_RUNTIME_DIR`.
  - The run dir must be a real directory (not a symlink), owned by the effective
    uid, with mode `0700`. The effective uid must also own `VIBE_HOME`. If a
    check fails, the client uses a private server.
  - The socket has mode `0600`.
- **Windows.**
  - The run dir is `$VIBE_HOME\run`, with an owner-only DACL. It holds
    `<key>.lock`, `<key>.spawn.lock` and the server's working directory `cwd`,
    but no socket.
  - The pipe is `\\.\pipe\vibe-<user SID>-<key>-<random 128-bit hex>`, created
    with:
    - a DACL that allows only the user's SID (and SYSTEM) and denies NETWORK;
    - `PIPE_REJECT_REMOTE_CLIENTS`;
    - `FILE_FLAG_FIRST_PIPE_INSTANCE` on the first instance.
  - The server publishes the pipe name in
    `$VIBE_HOME\active\shared-app-server\<key>.json`, in a directory with an
    owner-only DACL. The server refuses to start (exit 78) unless the user
    owns `$VIBE_HOME\active` and only the user, SYSTEM and Administrators may
    write in it. An OWNER RIGHTS (`S-1-3-4`) ACE counts as the user's: it
    grants the folder's owner only, as on a folder Python's `mkdtemp` made.
    Every Vibe process that makes `$VIBE_HOME\active`, any app server
    registering, makes it with the user as its owner and the DACL it
    inherits, even from an elevated terminal, whose token would otherwise make
    Administrators the owner. One that Administrators already own is refused,
    never fixed, with the advice to close every Vibe and delete it:

    ```json
    {"pipe": "\\\\.\\pipe\\vibe-<user SID>-<key>-<random 128-bit hex>", "pid": 5151}
    ```

    `pid` is the process id of the serving process, which may not be the
    process the CLI started (a launcher such as uv's trampoline may sit
    between them). Readers ignore unknown fields. A reader accepts only a
    `pipe` of exactly that local form, for its own user SID and the key the
    file is named after (`\\.\pipe\vibe-<user SID>-<key>-` and 32 lowercase
    hex digits), and a positive `pid`; anything else, such as a pipe on another
    host (`\\host\pipe\...`), whose opening would authenticate the user to
    that host, is an invalid publication: no server. The server
    writes the file only while it holds `<run dir>\<key>.lock`, only after the
    first pipe instance exists, and by writing a temporary file and renaming it
    to `<key>.json`. At exit it removes the file only if the file still names
    its own pipe.
  - An elevated server (a token with administrator elevation) refuses to start:
    it exits with code 78 and the reason `elevated`. An elevated CLI never
    connects to a shared server and uses a private server (VIBE-6428, P9b).
- **Both.**
  - Only the holder of `<key>.lock` creates, binds or removes the endpoint.
    Clients never remove it.
  - The server also extends its entry in `$VIBE_HOME/active/app-servers/` with
    `role: "cli-shared"`, `build`, `endpoint`, `startedAt`, `host` (for
    display), `machineId` and `bootId`.
    `vibe status` and `vibe stop` find servers of every build there, and ignore
    entries of another machine id or boot (a Vibe home on a network file system
    is shared across hosts).

### Start and election

The CLI starts the server itself, detached, when no server answers. The server
is never an OS service (no login item, user unit or scheduled task).

- A client that cannot connect takes `<key>.spawn.lock` without waiting, starts
  the server, and polls the endpoint for up to 30 s. A client that does not get
  the spawn lock only polls.
- The server takes `<key>.lock`, waiting up to 27 s for a server that is still
  draining, longer than an idle stop can hold it once its endpoint is gone: up
  to 15.1 s for the hellos still under way (see [Lifetime](#lifetime)), then at
  most 10 s to wind down, after which that server exits at once. A server that
  does not get it exits with code 75 and touches nothing.
- In that worst case, the new server gets the lock about 25 s after its client
  started it. Only about 5 s of the client's 30 s are then left for it to bind,
  load its runtime and answer the hello; a loaded machine may miss that, and the
  client then uses a private server.
- A spawning client that sees 75 keeps polling until its deadline. It may start
  the server once more 2 s after a 75, but a 75 comes at the earliest 27 s
  after the first start, so that second server practically never answers
  before the deadline.
- On macOS and Linux, a client whose hello goes unanswered for the hello timeout
  (15 s) by a server it did not see start (it got the spawn lock) checks when
  the socket file was last touched. A serving server touches it at every
  self-check, every 30 s, so a server whose loop is merely slow keeps it fresh.
  If it is at least four self-checks old (120 s, longer when
  `VIBE_SHARED_APP_SERVER_SELF_CHECK_MS` sets a longer interval), the client
  starts a new server with `VIBE_SHARED_APP_SERVER_REPLACE_STUCK_MS` set to
  that age, and removes nothing itself. The new server runs its build and run
  directory checks first; a server they refuse exits 78 and the stuck server
  keeps its place. Only once they pass does it check the socket's age again
  and, when another server holds `<key>.lock`, remove that file. It then takes
  a new `<key>.lock`, removes the old socket file and binds its own. The
  retired server is not signalled: once its loop runs again, its self-check
  finds its lock file replaced, so it closes its listening socket, which
  refuses new connects at the OS level, and serves the clients already
  connected until none is left (see [Lifetime](#lifetime)). `vibe stop
  --force` still finds it in the registry. Its sessions stay its own: they
  keep their session leases, so the new server refuses to resume them as busy
  until the retired server lets them go. A fresher socket, a deadline already
  past, or Windows (where an open lock file cannot be removed) keeps the
  earlier behavior: the client uses a private server. The age is read from the
  wall clock, so any forward jump of it (an NTP step, a laptop or VM resumed
  from sleep) makes a healthy server's socket look old until its next
  self-check: a client probing a server that also misses its hello in that
  window replaces it, while its connected sessions stay.
- A server waiting for `<key>.lock` opens the path again at each try, and keeps
  a lock only while the path still names the file it locked: it never waits on
  a lock file that was removed.
- Only then does the server remove a stale socket file and bind a new socket. It
  never binds by path in a way that removes a live socket.
- A server that must not serve this key exits with code 78, and writes the
  reason as the last line of its stderr log. Examples: a build id that does not
  match its own, or a run directory that fails its checks. The client then uses
  a private server at once and shows that reason. It finds the log as
  `<safe build>-<child pid>.stderr.log`, where the child is the process it
  started; else as the newest log of that build written after the spawn, which
  is unambiguous while the client holds the spawn lock; else it shows a generic
  reason. A refusal that happens before the log can exist (for example a
  `VIBE_HOME` owned by another user) leaves no stderr log, and the client shows
  the generic reason.
- On macOS and Linux the server leads its own session and is detached from the
  starting CLI's parent-process tree. The CLI double-forks through a short-lived
  detached monitor (already reparented to PID 1 or the nearest subreaper) that
  starts the server in its own session (`setsid()`), relays startup failures and
  early exit codes (75, 78) while the CLI holds the spawn lock, and exits once
  election finishes so the serving process reparents directly to PID 1 (or the
  nearest subreaper) with no zombie child left in the CLI. A server started
  directly without `setsid()` calls `setsid()` itself; one started only in a new
  process group cannot call `setsid()` (it already leads a group), and exits
  with 78.
- On Windows the server must outlive the CLI's job object: a server in a job
  object that kills its processes when the job closes
  (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) exits with 78, unless the job is a
  launcher's: it has `JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK` and the server is
  its only process (uv's trampoline wraps the interpreter in such a job). The
  server sees only its immediate job, not the jobs that contain it, so the CLI
  never starts the shared server without `CREATE_BREAKAWAY_FROM_JOB`; if
  breakaway is refused, the CLI uses a private server (VIBE-6428, P9b).
- On Windows a server in a launcher's job first starts itself again out of
  it (VIBE-6813): on the base interpreter (`sys._base_executable`, with
  `__PYVENV_LAUNCHER__` set in a venv, which the new process then removes),
  with the same arguments and environment and a private marker variable that
  holds the first process's pid, trusted only when it names the new process's
  parent. The launcher's job lets the children of its process leave it, and
  the CLI starts the launcher in no job, so the new process is in none, and
  runs the whole start (the refusals, the election, the publication, its
  stderr log). The first process does not serve: it waits for the new one for
  its whole life and exits with its exit code, so the process the CLI started
  lives as long as the server and exits with the server's code (75, 78, ...).
  If the new process cannot start, or is still in a job (it then exits at once
  with 77), the first process serves itself in the launcher's job, and its log
  says `could not restart out of its launcher's job`.
- On Windows the server puts itself in a job object of its own, which every
  process its sessions start is in unless started with
  `CREATE_BREAKAWAY_FROM_JOB` (access check 2). That job does not end its
  processes when it closes, so an ordinary process a session leaves running (a
  dev server, a watcher) outlives the shared server, as on POSIX and with a
  private server. In the fallback above, the job is nested in the launcher's,
  which ends its processes when the launcher exits after the server: such a
  process then stops with the server.
- The server runs without a controlling terminal. Its stdin and stdout are null,
  and its stderr goes to
  `$VIBE_HOME/logs/app-server/<safe build>-<pid>.stderr.log`, where
  `<safe build>` is the build id with every character other than `A-Z`, `a-z`,
  `0-9`, `.`, `+`, `_` and `-` replaced by `_`, and `<pid>` is the serving
  process's pid, which under a launcher (such as `uv run`, or uv's trampoline on
  Windows) is not the pid the CLI started. Its
  working directory is the empty, read-only `<run dir>/cwd`. It ignores SIGINT
  and SIGHUP, and drains on SIGTERM.
- Every 30 s the server checks its socket and lock file. It still holds
  `<key>.lock` when the file at that path is the same inode it locked.
  - if the socket file is gone and the server still holds `<key>.lock` and is
    not draining (or drains after an update, see [Lifetime](#lifetime)), it
    binds the socket again (it is the only process allowed to). Otherwise
    every new CLI would wait out its deadline and fall back to a private
    server for as long as an old client stays connected;
  - if the socket path now holds another file, or the lock file was replaced,
    it stops taking connections and drains once idle;
  - it refreshes the access and modification times of its socket and lock file
    and of the run directory, so that cleaners of `/tmp` keep them.

### Hello v1

Right after connecting, the client checks that the server runs as its own user:
the socket peer uid on POSIX, or the pipe server process token SID on Windows.
On Windows the client also:

- opens the pipe with `SECURITY_SQOS_PRESENT | SECURITY_IDENTIFICATION`, so the
  server can identify the client but never impersonate it;
- checks that the pipe's server process (`GetNamedPipeServerProcessId`) is the
  published `pid`. Any process of the user may create another instance of the
  pipe (the user's access includes `FILE_CREATE_PIPE_INSTANCE`), and a client
  may reach that instance; the SID check alone would pass it.

A server that fails one of these checks gets nothing from the client, which
uses a private server. Only then does it send the first line. The server answers one line, then
JSON-RPC follows for `connect`, or the connection closes for `status` and
`stop`.

The server closes a connection that sends no first line within 5 seconds. Each
access check below ends within 5 seconds too. For each of these steps, an
answer the server gets within 0.1 second of noticing its timeout is kept, so a
first line or a check held up only by a busy server is not lost. Reading the
sessions for `status` and `stop` takes at most about 2 seconds, because the
server reads them all at once and reports a session that does not answer as
`working`. A client should therefore wait for the answer longer than the access
checks take plus 2 seconds.

Hello v1 is the only part of the shared server that every build must understand.
Its fields are only ever added, and unknown ones are ignored.

```json
→ {"vibeHello":1,"build":"3.1.6+r.3fa9c1d2e4b5","intent":"connect","clientPid":4242}
← {"vibeHello":1,"ok":true,"build":"3.1.6+r.3fa9c1d2e4b5","pid":5151}
```

| `intent` | Success answer | Counts as a client |
| --- | --- | --- |
| `connect` | `ok: true`, then JSON-RPC starting with `initialize` | yes |
| `status` | `{ok, build, pid, startedAt, clients, sessions: [{id, title, cwd, state, held}], draining?}` for every session open in the server | no |
| `stop` (request adds `force`, default `false`) | `{ok, stopping: true, sessions: [...]}`. Without `force` and with a session in a turn: `{ok: false, error: "busy", sessions: [...]}` | no |

In these answers:
- `startedAt` is the server's start time in milliseconds since the Unix epoch;
- `state` takes the `PeerSessionStatus` values (`working`, `idle`,
  `waiting_for_user`, `failed`, `archived`). A session whose state cannot be
  read is reported as `working`;
- `held` is `true` when a connection's channel holds the session;
- `draining` is present only while the server drains until idle but still
  answers `status`. It says why: `install_changed` after an update (see
  [Lifetime](#lifetime)); `lock_lost`, `socket_lost` or `socket_replaced` for
  a hello heard as the server loses its endpoint. It is absent while the server
  takes connections and once it stops. Values may be added; a client shows one
  it does not know as a drain;
- the `sessions` of a `stop` answer, `busy` or not, are the sessions in a turn,
  with the same fields as in `status`, so the client can print
  `vibe --resume <id>` for each. A session in a turn is one whose state is
  `working` or `waiting_for_user`.

Errors are `{"vibeHello":1,"ok":false,"error":...}`:
- `bad_hello`, with a `message`, when the first line is not a hello or names an
  unknown `intent`;
- `build_mismatch`, for `connect` only, with the server's `build`;
- `not_allowed`, with a `reason`, when the access checks below refuse the peer;
- `overloaded` when the server could not start the peer's access checks in
  time, because too many other peers were being checked (see below). It says
  nothing about who the peer is. The `connect` client tries once more after a
  pause of 0.5 to 1 second, chosen at random so that the clients of one burst
  do not come back together, when its deadline leaves room for it; it uses a
  private server when that try is refused too, or when there is no room for it.
  `vibe status` and `vibe stop` say the server is too busy to check the CLI
  right now and to try again in a moment; `vibe stop` leaves it running, even
  with `--force`, since it answered. CLIs built before this error existed show it as a refusal of the
  CLI and report the fallback reason `not_allowed`;
- `check_failed` when an access check raised: a bug in the server, whose log
  (`vibe.log`) has the traceback. Like `overloaded`, it says nothing about who
  the peer is, and the connection is refused all the same. The `connect` client
  uses a private server and says the shared one failed while checking it; it
  does not try again, since the same check would fail again. `vibe status` and
  `vibe stop` say the same and point to the log; `vibe stop` leaves the server
  running, even with `--force`, since it answered. CLIs built before this error
  existed show it as a refusal and report the fallback reason `not_allowed`;
- `check_timed_out` when an access check itself did not end within 5 seconds,
  as when an OS read hangs. Like `check_failed`,
  it says nothing about who the peer is, the connection is refused all the
  same, and the server logs it. The `connect` client uses a private server and
  says the shared one took too long to check it; it does not try again, since
  the server already took its whole timeout. `vibe status` and `vibe stop` say
  the same and to try again in a moment; `vibe stop` leaves the server running,
  even with `--force`, since it answered. CLIs built before this error existed
  show it as a refusal and report the fallback reason `not_allowed`.

`status` and `stop` answer any build. A client shows a `state` value it does not
know as is: values are only ever added.

### Access checks

The server checks every accepted connection: checks 1 and 2 before it reads the
hello, check 3 once it knows the hello's `intent`. When check 1 fails, the server
closes the connection without an answer. When check 2 or 3 fails, it answers the
hello error `not_allowed` with the `reason` below, and closes the connection:

1. The peer runs as the server's user. POSIX: `SO_PEERCRED` / `getpeereid`.
   Windows: the token SID of `GetNamedPipeClientProcessId`. No answer: another
   user learns nothing about the server.
2. The peer is not a descendant of the server process, which is what a command
   run by a session is. On macOS and Linux, the peer's POSIX session
   (`getsid`) is also checked: the peer is refused when that session is the
   server's own session, a session that one of the server's processes runs in,
   or a session whose leader process has exited or cannot be read. On Windows,
   the server puts itself at start in a job object of its own, which every
   process its sessions start is in, and refuses a peer in that job
   (`IsProcessInJob`), or one it cannot ask about. The job allows breakaway on
   request (`JOB_OBJECT_LIMIT_BREAKAWAY_OK`), and the parent chain is not read.
   Reason: `started_by_a_session`.
3. For `connect`, the peer's executable is the `vibe-rs` binary of this build.
   For `status` and `stop`, which cross builds, it is a `vibe-rs` binary of any
   build (its file name is `vibe-rs` or `vibe-rs.exe`). Reason: `not_vibe_cli`.

A check that cannot be completed fails with its own reason: a process tree,
cgroup or POSIX session the server cannot read, or a peer it cannot name (one
that hung up already), gives `started_by_a_session`, and an executable it
cannot read gives `not_vibe_cli`. The server logs which check the peer failed
and why ("Pid … fails the shared app server's … check: …"), even for a check
that ends after the server answered `check_timed_out`: that line records what
the check found, not the answer. A check that raises instead gives the hello
error `check_failed`, and
one that does not end within 5 seconds gives `check_timed_out`, not a reason.
An answer the server gets within 0.1 second of noticing the 5-second timeout
is kept, as when a blocking call held the server up past it.

The server runs at most 4 checks at once. A check that would start while 4
run, as when several CLIs start together, waits for its turn, behind at most 64
other checks and for at most 4 seconds, within that check's 5 seconds. Each
connection runs two checks (2 before the hello, 3 after it), and each may wait
so: a connection may wait up to 8 seconds in all, still well within the
client's wait for the answer. When the queue is full, or a wait runs out, the
server answers the hello error `overloaded` instead of `not_allowed`, and
closes the connection.

These checks are not a security boundary against a process of the same user: a
command can leave the server's process tree. They do not cover, for example:
- a command that forks a child which calls `setsid()` and lives on as a
  daemon, then runs `vibe`;
- `vibe` run in a tmux pane, whether the agent started that tmux server or it
  is the user's own (each pane leads its own live POSIX session);
- on Windows, a command that leaves the server's job: one started with
  `CREATE_BREAKAWAY_FROM_JOB`, or by a process outside the job through WMI
  (`Win32_Process.Create`), a scheduled task (`schtasks`) or a service;
- on Windows, a process a session left running when its shared server exited
  (it outlives the server, VIBE-6813): it is in that server's job, not in the
  job of a later server, whose check 2 accepts it. On POSIX check 2 refuses it,
  since its session leader exited;
- on Windows, a pid reused before the server handled the connection: the
  server checks that the client's process was created before the time its
  event loop handled the connection, not before the client connected, so a
  process started in between under the pid of a client that already exited
  passes;
- the shared server's listener in the processes' loopback registry
  (`$VIBE_HOME/active/app-servers/`): a `127.0.0.1` port guarded by a
  per-process token, in a registration only the user may read. On POSIX, the
  registration has mode 0600 in a directory of mode 0700, which each
  app-server process, `vibe status` and `vibe stop` check before they trust a
  registration: a directory of the user that others may only read or enter
  is set to 0700. A directory that is a link, another user's, or one others
  may write in is refused: nothing is then registered, asked or signalled,
  and the message says to remove it, since Vibe makes a new one when it
  restarts. On Windows, each registration gets an owner-only DACL as it is
  created and the directory is not checked, so in a Vibe home where other
  users may create files, one could put a registration there that peers then
  ask; `vibe stop --force` skips a registration whose file another user owns,
  or that gives no start time. Checks 1 to 3 do not apply
  there: any process of the user that reads the token can use it. It answers
  only reads and holder-routed metadata changes, and refuses every other
  write, every interrupt and every callback answer (`session_not_here`). The
  security review tracked in VIBE-6440, not done yet, covers it;
- a process of the user, a command a session runs too, that ends the server
  with a signal and serves its endpoint in its place: it takes the freed
  lifetime lock and binds the socket (on Windows, makes a pipe and publishes
  its name). A CLI checks only that the endpoint's server runs as its user, so
  every later CLI connects to that process and sends it its `initialize`
  environment, the terminal's whole environment except the server's private
  variables.

The session ownership rule below
protects sessions that a client holds. A security review of these checks is
required before the shared server is on by default. It is tracked in
VIBE-6440 and has not been done yet. The shared
server's endpoint, run directory and registry paths are never put in the
environment of commands, hooks or MCP servers.

### Session ownership

On the shared server, the connection that opens or resumes a session holds it.
Every request that names a session, or that acts on the session a connection
has attached, is a **write**, except the requests listed below. A request names
a session by `sessionId`, by `sourceSessionId` (`session/fork`), or by letting
the server pick one (`session/continue` picks the latest). A
write is accepted only from the session's holder. The rule covers requests from
any other connection, and from another app-server process through the
processes' loopback registry (`$VIBE_HOME/active/app-servers`).

Requests that any connection may send for a session it does not hold:

- reads: `events/read`, `session/read`, `session/list`, `session/history/get`,
  `session/history/list`, `session/log/read`,
  `session/turns/list`, `session/turn/queue/read`, `session/context/read`,
  `session/scratchpad/read`, `session/subagents/read`, `session/subagents/wait`, `session/rewind/read`,
  `session/leftTurns/read`, `session/turnsInFlight/read`,
  `session/backgroundProcess/output`, `session/rememberedApprovals/list`,
  `session/ready/read`, `session/ready/wait`, `session/states/subscribe`,
  `session/stored/subscribe`, `session/lease/subscribe`, `goal/get`;
- metadata changes routed through the holder: `session/rename`, `session/pin`,
  `session/markAsSeen`, `session/markAsUnseen`, and `session/archive` with
  `requireIdle: true` (without it, archiving a session another connection
  holds is a write).

Everything else is a write. That includes:
- prompts and turns: `turn/*`, `session/turn/enqueue`,
  `session/turn/queue/*` (other than `read`), `session/continue`;
- callback answers: `callback/result`, `session/pendingCallback/answer`;
- session state: `goal/set`, `goal/clear`, `session/compact`, `session/rewind`,
  `session/history/clear`, `session/move`, `session/relocate`,
  `session/settings/update`, `session/agent/update`,
  `session/approvalPolicy/update`, `session/clientLoss/update`;
- processes: `session/shellCommand`, `session/subagents/interrupt`,
  `session/backgroundProcess/stop`;
- interrupts and stops: `session/leftTurns/interrupt`,
  `session/turnsInFlight/interrupt`, `session/stop`.

A method added later is a write until it is added to the list above.
On the shared server, `session/pendingCallbacks/read` lists only the open
callbacks of the sessions the calling connection holds, and `events/read` only
replays events buffered on the calling connection (never another connection's
stream).

A refused write fails with `conflict`, `data.reason:
"held_by_another_connection"`, and `data.holder: {clientPid, executable,
terminal}`: the holder's process id, the file name of its executable, and its
controlling terminal as `ps` names it (for example `ttys003`). Each is `null`
when unknown. These fail the same way, before they touch the store or the live
session:
- a second `session/resume` of a held session;
- `session/fork` of a session another connection holds;
- `session/continue` when the session it picks is held by another connection.

Every session the shared server's connections hold has the server's own lease,
so `leaseHolder.processId` in `session/lease/subscribe` and
`session/lease/updated` is the server's for all of them. The shared server adds
the same label there: `leaseHolder.client: {clientPid, executable, terminal}`
for a session another connection holds. It leaves `client` out for the
subscriber's own session, for a session no connection holds, and every other
app server never sends it, so a client reads a holder without `client` as
before. A connection taking or letting go of a session sends
`session/lease/updated` with the new label, even when the lease itself did not
change. Only the server's connections see the label, and they passed the
access checks: they are processes of the same user.

On the shared server, a message from one session to another (`send_to_session`,
or the reports of a session another session started) is a write to the target
session, and is refused. Take-over and scheduled tasks as sub-sessions
(VIBE-6438, VIBE-6468) decide when one session may write to another.

The shared server takes no write from another app-server process through the
loopback registry. Another process's `session/pendingCallback/answer` for a
session the shared server has open gets `{answered: false, reason:
"session_not_here"}`, and `session/pendingCallbacks/read` lists none of the
shared server's callbacks to another process.

Nor does the shared server write to a session another app-server process holds
(Desktop, for example). Through the loopback registry it forwards only the
requests listed above: reads, and the holder-routed metadata changes. Any other
request for such a session fails with `conflict` and `data.reason:
"held_by_another_process"`, before anything is forwarded. Examples:
`session/relocate`, `session/move`, `session/archive` without `requireIdle`,
`session/stop`, and a session-to-session message. `session/turnsInFlight/read`
and `session/leftTurns/read` still list the other processes' turns.
`session/turnsInFlight/interrupt` and `session/leftTurns/interrupt` interrupt
only turns of sessions the calling connection holds. They answer every other
turn that `session/turnsInFlight/read` lists (another connection's on this
server, or another process's) with outcome `running_elsewhere`.

The shared server resumes no left turn (it lends no channel to one, its own or
another process's) and reopens no session to run a due scheduled loop. A loop
of a session a connection holds runs as before. The only turns it runs without
a holder are those of [background sessions](#background-sessions), and
`session/leftTurns/interrupt` has none of its own to interrupt. Scheduled tasks
as sub-sessions (VIBE-6468) decide when it reopens scheduled loops.

On the shared server, a write to a session that **no connection holds but that
is still open in the server** (a background session) is refused with
`conflict`, `data.reason: "no_holder"` and `data.sessionId`. This includes
`session/pendingCallback/answer`, `session/fork`, and `session/continue` when
the session it picks is a background session. The one exception is taking a
background session back with `session/resume` (see
[Background sessions](#background-sessions)). Any other
take-over, such as watching a background session from a second client or
answering its callbacks without taking it back, is not offered yet (VIBE-6438).
Opening a session that no server has open is not a take-over.

Desktop's multiplexed processes keep their current behavior: one channel may
answer the pending callbacks of a session another channel holds. The rule
applies on the shared server.

The hold ends when the holder closes its connection or its process dies. The
session then stops, or runs on as a background session, as its connection's
switch says (see [Background sessions](#background-sessions)).

`initialize` reserves an optional `holdToken` (string), which the shared server
ignores for now. A later version may let a client that reconnects present the
token of its previous connection to reclaim its sessions without a take-over
(remote track). Clients do not send it yet.

### Background sessions

On the shared server, a CLI session may run on after its connection ends: it is
then a **background session**, parked with no holder as a session whose
channel closed in a multiplexed process (see
[Reconnect, shutdown and security](#reconnect-shutdown-and-security)), and its
lease stays the server's, with no `client` label. A private server is
unchanged: its sessions stop with it. CLI connections declare no
`platformCredentials`, so they neither lend nor borrow a sign-in: a closed
connection keeps its credential selection for the session it parked, and the
background turn goes on with it.

Taking back a live session does not require a saved copy. Once the session
stops, only a saved session can be reopened. With `session_logging.enabled`
set to `false`, reopening it with `session/resume` fails with `not_found`.

**The keep-running switch.** Each connection has one switch, set with
`session/clientLoss/update` `{sessionId, keepRunning: boolean}`, answered `{}`.
It says what the server does with the session the connection holds when the
connection ends without `session/stop`:

- `keepRunning: false`, the default of every connection: the server stops the
  session as `session/stop` does. A saved turn can continue on resume under
  the usual ownership rules.
- `keepRunning: true`: a session with turn work (a running or settling turn,
  or a queued prompt that can run), a manual compaction or turn-end actions
  runs on as a background session. A paused queue or scheduled loops alone
  do not keep an idle session open. As with `false`, the server stops it.
  A session on the target runtime (`experimental_target_runtime`) is
  never kept running either: the server cannot tell from memory whether it
  waits for the user, so it stops it as with `false`.

It is a write: `sessionId` must name the session the connection holds.
Otherwise it fails, with existing errors:

- on a connection that holds no session yet: `conflict` ("Start, resume, or
  continue a session before using this method");
- for a session another connection holds: `conflict` with
  `held_by_another_connection`;
- for a background session: `conflict` with `no_holder`;
- for any other session id (one the connection does not hold and that is not
  a background session): `not_found`.

The last value set wins, and it stays set when the connection opens another
session. The server reads it only
when the connection ends, however it ends: a client that quits and closes its
connection without `session/stop`, a crash, a closed terminal, SIGHUP, a closed
Windows console. Nothing has to run in the client as it goes. `session/stop`
never keeps a session running, whatever the switch says. Other app servers
accept the request and ignore it.

On the shared server, the CLI sets the switch when it opens a session, from
`running_sessions_on_exit` (`keep` sets `true`; `ask`, the default, and `stop`
set `false`). On a user quit (Ctrl+D or `/exit`), it reads the setting again,
sets the switch from it or from the answer to the quit question, and waits
for `{}` before closing the connection.

- If the session or a subagent is waiting for an approval or a question, the
  CLI never offers to keep the session or marks it as kept. On a deliberate
  quit it sends `session/stop`. If it handles SIGHUP, SIGTERM or loss of the
  terminal, it closes **without** `session/stop`, with either switch value.
  The server stops the waiting work and records `stopped` for a saved session.
- Otherwise, with the switch on, the CLI closes without `session/stop` while a
  turn runs or the queue has prompts and is not paused, even on a signal.
- With the switch off, a deliberate quit (including "Stop it") sends
  `session/stop`. On SIGHUP, SIGTERM or terminal loss during a turn, the CLI
  closes without `session/stop` so the server stops the turn and records
  `stopped` for a saved session.
- On a deliberate quit, an idle session or one only compacting still gets
  `session/stop`. On SIGHUP, SIGTERM or terminal loss, if the CLI cannot rule
  out work in a descendant, it closes without `session/stop` with either
  switch value, even if the root looks idle. The server determines whether a
  turn was cut. An idle tree or compaction alone gets no record.

The CLI changes for signals and terminal loss belong to M4-3 (VIBE-6434), not
M2. See [Cut background sessions](#cut-background-sessions).

**Waiting for the user.** No connection can answer a background session's
approval or question (`no_holder`). So when a turn of a background session, or
of one of its subagents, waits for the user (a tool approval or a question),
whether it already waited when the connection ended or starts to wait later,
the server stops the session as `session/stop` does. With session logging
enabled, the turn stays saved as running with its approval or question open.
A resume that carries the turn on asks again (see
[Reconnect, shutdown and security](#reconnect-shutdown-and-security)).
As with any stop, the server discards [queued prompts](#accepted-turn-queue),
even with `keepRunning: true`.

**Taking it back.** A `session/resume` of a background session, from a
connection that passed the access checks, attaches to it as a resume does in a
multiplexed process: the connection becomes its holder. The server sends
`turn/started` again only if a turn is still running when the connection
attaches. Only the resume's `historyLimit`,
`interruptLeftTurn` (which ends the running turn as interrupted) and the
workspace roots of its `agentConfig` (which widen the folders the session may
use) apply; the session keeps the client tools, plugins, environment and folder
it runs with until it stops. After a take-back, platform reads made through
the connection's credential selection use the new holder's credentials;
model calls, commands and subagents keep the session's environment.
A connection that declares other client tools still takes it back: a client
tool it did not declare fails as a tool error when called. The resume fails
with `conflict`:

- when the connection reported another `account` than the one that left the
  session;
- when another connection took it back first: that one is now its holder, and
  the resume gets `held_by_another_connection`;
- when the connection holds a busy session. Turn work (including a subagent's),
  compaction, turn-end actions and a pending deletion of that session all count
  as busy. So does an in-flight request on the connection that can start or
  feed a turn or start compaction, even before the work begins: `turn/start`,
  `turn/retry`, `turn/steer`, `session/turn/enqueue`, `session/turn/queue/resume`,
  `session/turn/queue/steer`, `session/turn/queue/edit/save`,
  `session/turn/queue/edit/cancel`, `goal/set`, `loops/run` or `session/compact`.

A connection that holds an idle session first checks that the background
session can be attached, then lets go of its own session as a resume that
replaces it does (it is stopped), then attaches. If the attach fails after
that, the connection holds no session. A failed take-back leaves the session in
the background.

A `session/resume` with `viewing: true` does not take it back: it is refused
with `no_holder`. Nor does `session/continue`: when the session it picks is a
background session, it is refused with `no_holder`. On the shared server,
`no_holder` carries `data.sessionId`, the background session's id, and the CLI
turns a refused `vibe --continue` into the hint that the session runs in the
background, with `vibe --resume <id>`. The CLI sends a take-back resume only on
a user action: `vibe --resume <id>`, or opening the session in the Sessions
page. A client interrupts a background turn by taking the session back first,
since `session/turnsInFlight/interrupt` reaches only turns of sessions the
calling connection holds.

After an update, the updated `vibe` cannot take back a session that still runs
on the old server: its resume, on the new server, fails as for any session
another process has open, with `conflict`, `data.harnessCode` `session_busy`
and, when known, the holder's process in `data.details.process_id`, until that
turn ends. Once the old server stops the session, `vibe --resume <id>` can
reopen it if it was saved.

**Lifetime.** A background turn keeps the server up, and the server stops about
its 5 s grace after the last one ends with no client connected (see
[Lifetime](#lifetime)). A background session's manual compaction or turn-end
actions do not keep it up: an idle stop stops them, as `session/stop` would.

Not decided here: watching a background session live from a second client, and
answering its callbacks without taking it back (VIBE-6438); forking a session
that runs (VIBE-6788), which will amend this rule. Background turns run with
the environment and folder of the client that left them, and sessions with no
holder are in the scope of the security review tracked in VIBE-6440, not done
yet.

#### Cut background sessions

A stop or crash can **cut** a turn short in a root session or a descendant
without the CLI seeing it. With session logging enabled, the CLI can offer
`vibe --resume <id>` for the root. The shared server keeps one record per
root in the session's store (`session_logging.save_dir`, by default
`$VIBE_HOME/logs/session`), at
`active/background-sessions/<sessionId>.json`. The server creates that folder
readable and writable only by the user (mode `0700` on POSIX). It writes a
record by writing a temporary file and renaming it, so a reader never sees a
partial one:

```json
{"kind": "kept", "cwd": "/home/me/project", "at": 1797355530990, "build": "3.1.6+r.3fa9c1d2e4b5"}
```

- `kind`: `kept` for a background session (its connection ended with the
  switch on), `stopped` for a turn the server stopped mid-way.
- `cwd`: the session's folder when the record was written.
- `at`: when the record was written, in milliseconds since the Unix epoch.
- `build`: the build id of the server that wrote it.

**When a record is written.** Only with session logging enabled (otherwise no
turn is saved to continue), and only by the shared server:

- `kept`, only when the switch parks a session with turn work. A manual
  compaction or turn-end actions alone get no record.
- `stopped`, replacing any `kept` record, when the server stops a turn mid-way
  in circumstances its CLI may never see:
  - the client disconnects without `session/stop` with the switch off (including
    on a signal or loss of the terminal), or the session uses the target runtime
    and loses its client;
  - the waiting rule stops a session or subagent, including when its client
    disconnects with an approval or question open, with either switch value;
  - closing the session on client loss or after parking cuts a recoverable
    descendant's turn short. Even if the root finished before disconnect and
    the session was never parked, the server writes `stopped` on the root
    with either switch value, replacing `kept` if present;
  - SIGTERM starts a drain that stops a held session mid-turn. This drain
    leaves existing `kept` records for parked sessions in place.

**When a record is removed:**

- a successful take-back of the live session, actual recovery of the saved
  work, or an explicit interruption that ends it (`turn/interrupt` or a
  resume with `interruptLeftTurn: true`);
- a deliberate `session/stop` of active work, or successful deletion with
  `session/delete` or `storage/sessions/delete`;
- a completed drain initiated by hello `stop` (including `vibe stop --force`)
  removes the records of the sessions it stops and writes none;
- on normal completion, only once the whole recoverable tree has finished,
  not just the root turn;
- 7 days after its `at`: the server deletes an older record when it reads it,
  and never lists it.

A successful open alone does not remove the record. Under the existing
ownership rules, `session/resume` or `session/continue` by another owner can
open the session without carrying its interrupted turn on. Neither that open,
a view nor a refused request clears the record. If `session/stop` merely
releases that session without recovering the other owner's turn, the unexpired
record survives and can be listed again.

The first drain reason wins. If the server accepts hello `stop` and hangs, a
later SIGTERM does not change that drain to `signal`. If SIGTERM initiates the
drain instead, the signal rules above apply. Abrupt termination (SIGKILL or
Windows `TerminateProcess`) is like a crash: cleanup is not guaranteed, and
records may survive even `vibe stop --force`. A crash cannot write a record
for a session a connection still held. Writing or removing a record is best
effort: a failure is logged and never fails or delays the stop.

Tracking recovery neither extends parking nor keeps the server alive. An
update does not cut a background turn: the old server lets it finish and
applies the same recovery rules when closing the session (see
[Lifetime](#lifetime)).

Readers ignore unknown fields, and skip a record they cannot read. The format
only grows: fields are only ever added, and a `kind` a reader does not know is
listed as is (the CLI shows it as stopped). Records written by one build are
read by every later one.

**Listing them.** `session/cut/read` `{}` names no session, so any connection
may send it. The server resolves the configured user store, including a custom
user `session_logging.save_dir` and any enforced configuration. It ignores the
client's working directory and project configuration. This is not equivalent
to `session/list {}`. Sessions saved in another store are not offered. The CLI
asks the shared server at startup. The answer lists cut sessions newest `at`
first:

```json
{"sessions": [{"sessionId": "3f2a9c1b-df78-472d-b173-23012c8b26af", "title": "Fix the login bug", "cwd": "/home/me/project", "kind": "kept", "at": 1797355530990}]}
```

`title` is the session's title, else its preview, else `null`. `cwd` comes
from the stored session, so it follows `session/move` and `session/relocate`.
Only if that folder is unavailable does the answer use the record's `cwd`.

The server skips sessions any live process has open, without removing their
unexpired records. This includes turns still running on an older server after
an update. For the rest, it lists a record only if the saved session or one of
its subagents still has a turn left running, as for
`session/list {interrupted: true}` but without the owner filter. If the session
is gone or no longer interrupted, the server removes the record instead. This
covers a turn completed in another process or a crash after the turn ended but
before cleanup. The read never changes or resumes a session.

At startup the CLI shows one line per cut session, using the full root session
ID, not a prefix. Once per nonempty list it tells the user where to run the
commands. For example:

```text
1 session was stopped mid-turn when Vibe closed: vibe --resume 3f2a9c1b-df78-472d-b173-23012c8b26af
Run from a folder that uses the user session store with session logging enabled,
for example outside projects that override these settings.
```

The full ID identifies a session, not a store. The CLI does not infer a folder
from `cwd`, change directories or change how resume selects a store.

Automatic recovery of `kept` sessions is future work (VIBE-6434).

### Connection environment

`initialize` takes an optional `environment: {vars: {name: value}, cwd}`. The
CLI sends its own environment and the folder it was started in, without:
- the server's private variables;
- the variables it loaded from `$VIBE_HOME/.env` (the CLI loads that file into
  its own environment; the server reads `.env` itself, see Credentials);
- Windows hidden variables (names starting with `=`, such as `=C:`), which the
  server also drops.

**Environment.** The server copies `vars` into each session the connection
opens. That session environment is the base environment of **every subprocess
the server starts for the session**:
- commands and the shell tool;
- hooks;
- MCP stdio servers, which get only the variable names the MCP SDK passes by
  default (on POSIX `PATH`, `HOME`, `SHELL`, `TERM`, `USER`, `LOGNAME`; the
  SDK's own list on Windows), valued from the session environment, plus their
  configured `env`. A default name the client did not send takes the server's
  value; these names carry no secrets. An MCP server never gets the whole
  session environment;
- background processes;
- `git`, `gh` and `glab` run for the session (worktrees, fetch, artifact
  detection). Pull and merge request status reads run with the environment of
  the connection that asked. Their cache is keyed by a fingerprint of only the
  variables these tools read: `GH_*`, `GITHUB_*`, `GLAB_*`, `GITLAB_*`, `GIT_*`,
  `PATH`, `HOME`, `XDG_CONFIG_HOME`, the proxy variables, and on Windows
  `APPDATA`, `LOCALAPPDATA` and `USERPROFILE`;
- helper processes of the runtime.

**Programs.** A program the server starts for a session by name is looked up on
the session's `PATH`, never the server process's: the client's, or the OS
default when it sent none, and never the server's working folder, which Windows
otherwise searches first. Relative and empty `PATH` entries are skipped on
purpose, on every OS: a program is never looked up relative to a working folder,
the server's or the session's. This covers `gh`, `glab` and credential helpers,
`node` for plugin libraries, and on Windows the Git Bash and PowerShell shells
(chosen per `PATH`, so a session's shell tool and system prompt follow its own
client). An MCP stdio server's command is looked up on the `PATH` it starts
with: the client's, or the one its config's `env` sets; the server's when
neither sets one, since the server then inherits it. The same rule applies:
relative and empty entries are skipped, although POSIX `exec` would search them
under the session's working folder. On POSIX, an entry is taken as written
(quotes are part of a folder's name) and, as `exec` does, a file that cannot run
(not executable, or a script whose `#!` interpreter is missing) is passed over
for the next one. On Windows, quotes around an entry are removed; the MCP SDK
and `CreateProcess` would otherwise search the server process's `PATH`. A bare
command name is looked up once each time the session's MCP configuration is
applied (session open, config reload, `/mcp` refresh), and that one program is
used throughout: the server's tools are discovered and cached under it, a
process pooled for other sessions is shared only if it started from it, and it
is what starts. Sessions whose `PATH`s find different programs for the same
config each list and run their own, and a session never lists the tools of a
bare command its `PATH` cannot start. A command written as a relative path
(`./mcp.sh`, `bin/mcp`) is not looked up on `PATH`: it names a file under the
server's working folder (its config's `cwd`, else the session's folder), and
that file's absolute path is used the same way, so sessions in different
folders each list and run their own. A relative config `cwd` is itself taken
under the root of the project whose `.vibe/config.toml` declares the server,
else under the session's folder. The app server's own working folder is only
the last fallback, for a server started with no session folder, on a private
app server as on the shared one. On Windows its
`.cmd`, `.bat` and `.exe` forms count, and its `.ps1` form when `PATHEXT` lists
it, as for a bare command. A command written
as an absolute path (`/opt/bin/mcp`) is used as written and cached by its text.
A bare command that `PATH` does not find is not started: the server is
unavailable, and its error in `mcp/read` (and the message of a call to one of
its tools) says the command "was not found on the session PATH"; one that
`PATH` finds but that cannot run says it "was found on the session PATH at
'<path>', but it cannot run"; a relative path that names no file says the
command "was not found in its working folder '<folder>'", and on POSIX one that
names a file that cannot run (no `chmod +x`, or a missing `#!` interpreter)
says it "was found in its working folder at '<path>', but it cannot run".
Such a server stays
unavailable until the configuration is applied again (a new session, a config
reload or an `/mcp` refresh): installing the program changes nothing before
that. A stdio server a project declares is also cached under that project's
root and the folder it starts in, so the same `uv run server.py` lists its own
tools in each project, and in each folder of one project. An entry of the same
name from a session's `mcp_servers`, a `VIBE_*` variable, an agent, managed or
admin config overrides the project's whole and is not the project's: its
relative `cwd` is taken under the session's folder, not the project's root.
Vibe's own `git` (worktrees, fetch, the status in the
system prompt) and the `ssh` a fetch runs are looked up the same way, with two
more rules: a binary inside the work folder (the folder Vibe runs that git
for, such as the session's folder or a worktree; not a repository root git finds
above it) or inside the folder the client was started in is skipped, and a
process-level `GIT_PYTHON_GIT_EXECUTABLE`
(an absolute path) wins for every session. Without one, a client's own
`GIT_PYTHON_GIT_EXECUTABLE` (an absolute path) wins for that client's
sessions only, as its `PATH` would. A shared server never has a process-level
one: the allow-list drops it, so one terminal's git cannot win for every other
terminal's sessions. A
session whose `PATH` finds no git gets the error a server started from that
terminal would give, never the server's git; on Windows, Git for Windows'
standard install folders are still searched last. The git found is kept until
its file is gone, then looked up again.

On the shared server, commands, hooks and stdio MCP servers get no stored
provider keys. A command that needs a key gets it from the terminal that
started the CLI. Without `environment` (a private server), subprocesses start
from `child_process_environ`, which adds keys setup holds or saved in this
process and the keys `.env` holds now.

The server reads environment variables on behalf of a session from that
session, not from the server process. This includes `VIBE_*` settings and
HTTP MCP static authentication (`api_key_env`). If the client does not export
the named token, the shared server also checks `$VIBE_HOME/.env` for:

- `MCP_*` variables dedicated to MCP. Variable references in the value expand
  against the client environment only.
- `MISTRAL_API_KEY` for `https://api.mistral.ai/mcp` in API-key mode only.

Static authentication never takes a token from the keyring or setup's
in-memory store. Desktop's ambient-key restriction covers shell exports too.

Requests that are not tied to a session (for example the `config/read` that
`vibe-rs` sends at start, or `setup/status`) read their environment, including
the `VIBE_*` settings layer, from the connection's `environment.vars`, as they
take `environment.cwd`. The process-wide settings of the keep list below are
the only exception.

The values are kept in memory with the session and never persisted.
Process-wide background tasks (catalog refreshes, sweeps) run with no session
environment. Taking back a [background session](#background-sessions) keeps
the environment it runs with until it stops. Whether watching a running
session from another client changes it is decided with VIBE-6438.

**Credentials.** On the shared server, the persisted auth mechanism decides
first (`effective_cli_auth_mechanism`):
- with OIDC, `MISTRAL_API_KEY` comes only from the stored OIDC sign-in;
- otherwise, and for every other provider, a session resolves its key in this
  order: its session environment (the one its client sent), then the key that
  setup holds in memory in this process (`setup/store-credential` when it
  cannot persist the key, and `setup/load-credential`), then the current
  `$VIBE_HOME/.env` (re-read when the file changes), then the keyring.

Only the first step is the client's own. The held key is process-wide, like
`.env` and the keyring: every connection reads the same one when its
environment does not set the key.

A key held in memory survives a sign-out in another process until this process
stores or removes a key again, or exits, as a key in the process environment
did before.

`providerAuth/read` lists a key held in memory with the kind `process_env`, as
before, plus `heldBySetup: true`; the field is omitted otherwise, so a client
that predates it still reads `process_env`. `setup/status`'s
`activeCredentialSource` never reports a held key: it names the later store
holding the same key, else the next one. There, `process_env` always means a
key the parent environment exports, which wins over any key setup stores.

When a key the parent environment exports is in use and setup also holds a
key in memory, the held key is listed right after it, as `process_env` with
`state: available` and `heldBySetup: true`: unsetting the export would send it.
A source listed after the in-use one carries `sameAsInUse: true` when it holds
the same key as the in-use source, so a client can tell a key that the in-use
one shadows from a copy of it. The field is omitted otherwise; the key itself
never leaves the server. The source right after the in-use one is the one a
model call sends once the in-use source is gone.

The ambient-key guard (`_ambient_mistral_api_key_allowed`) still applies, to
resolution and to children alike: the commands, background processes and hooks
of a session it rejects (Desktop) get no `MISTRAL_API_KEY` from the shell, from
`$VIBE_HOME/.env` or from setup.
A session never reads the process environment for a credential. Setup and
sign-in update the stored credential (`.env`, keyring or OIDC store) and notify
every connection that subscribed with `config/subscribe`, through
`config/changed`. They never write the process environment.

**Process environment.** The CLI starts a shared server with an allow-list of
its own environment (`vibe/cli-rust/src/shared_server/server_env.rs`), names
compared in any case:
- the system: `PATH`, `HOME`, `USER`, `LOGNAME`, `SHELL`, `TMPDIR`, `TZ`,
  `TERM`, `LANG`, `LANGUAGE`, `LC_*`, `XDG_*`, the Linux session's
  `DBUS_SESSION_BUS_ADDRESS`, `DISPLAY`, `WAYLAND_DISPLAY`, `XAUTHORITY`,
  `BROWSER`, and on Windows its system folders and names (`SystemRoot`,
  `ComSpec`, `PATHEXT`, `TEMP`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, ...);
- the proxy and TLS variables: `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`,
  `NO_PROXY`, `SSL_CERT_FILE`, `SSL_CERT_DIR`, `REQUESTS_CA_BUNDLE`,
  `CURL_CA_BUNDLE`;
- how the server runs: `MALLOC_ARENA_MAX`, `LD_LIBRARY_PATH`,
  `DYLD_LIBRARY_PATH`, `DYLD_FALLBACK_LIBRARY_PATH`, `PYTHONUTF8`,
  `PYTHONIOENCODING`, `PYTHONDONTWRITEBYTECODE`, `PYTHONPYCACHEPREFIX`, and
  for a source checkout's `uv run` `UV_CACHE_DIR`, `UV_CONFIG_FILE`,
  `UV_NO_CONFIG`, `UV_PROJECT_ENVIRONMENT`, `UV_PYTHON`,
  `UV_PYTHON_INSTALL_DIR`, `UV_PYTHON_PREFERENCE`, `UV_PYTHON_DOWNLOADS`,
  `UV_NATIVE_TLS`, `UV_OFFLINE`, `UV_FROZEN`, `UV_LOCKED`, `UV_NO_SYNC`,
  `UV_LINK_MODE`, `CARGO_HOME`, `RUSTUP_HOME` and `RUSTUP_TOOLCHAIN` (no
  index URL, token or password: uv reads those from its config files);
- what it reads for itself: `LOG_LEVEL`, `LOG_MAX_BYTES`, `DEBUG_MODE`,
  `SENTRY_DSN`, `AGENTS_HOME`, `RUST_LOG`, `RUST_BACKTRACE`, and the keyring
  backend's `PYTHON_KEYRING_BACKEND` and `KEYRING_PROPERTY_*`;
- every `VIBE_*` variable.

No other variable of the terminal that starts it reaches the server, nor the
processes it starts outside a session (the background worker, `git` for
worktree upkeep): tokens such as `GITHUB_TOKEN`, cloud settings such as
`KUBECONFIG` or `AWS_PROFILE`, provider keys, `SSH_AUTH_SOCK`, a project's
`PYTHONPATH`, `GIT_PYTHON_GIT_EXECUTABLE`. A session gets those from its own
client's `environment.vars`, `git` run through GitPython included: GitPython
adds the client's variables to the server's own, which the allow-list already
limits. The server then loads
`$VIBE_HOME/.env` as a private server does. Of the variables it keeps, these
are also the process-wide settings below:
- `VIBE_HOME`, `VIBE_CRASH_REPORT_DSN`, `VIBE_CLI_OIDC_*`,
  `VIBE_STRICT_CONFIG`, `VIBE_CUSTOM_CONSOLE_URL` and `VIBE_TEST_*`;
- `VIBE_ENABLE_SYSTEM_TRUST_STORE`, `VIBE_CLIENT_CERT`, `VIBE_CLIENT_KEY`,
  `VIBE_CLIENT_KEY_PASSPHRASE` (TLS) and `VIBE_LOG_LEVEL`;
- the proxy and TLS variables.

Of the `VIBE_CLI_OIDC_*` variables, only `VIBE_CLI_OIDC_MIGRATION_MODE`,
`VIBE_CLI_OIDC_MIGRATION_ENABLED` and `VIBE_CLI_OIDC_MIGRATION_INCLUDE_PAYG`
are read per client: the OIDC migration offer reads them,
`VIBE_AUTH_MECHANISM`, and the CI variables (`CI`, `GITHUB_ACTIONS`, ...), from
the calling connection's `environment.vars`.
Every other one is process-wide and comes from the process that started the
server: the OIDC configuration
(`VIBE_CLI_OIDC_ISSUER`, `_CLIENT_ID`, `_REDIRECT_URI`, `_AUDIENCE`, `_SCOPE`,
`_FLOW`, `_ORGANIZATION_ID`, `_WORKSPACE_ID`), since the OIDC sign-in it
configures is shared by every client.

It reads its private `VIBE_APP_SERVER_*` and `VIBE_SHARED_*` variables once at
start, then removes them from its process environment too, so that no process
it starts inherits them. Nothing reads them later.

**Folder.** Commands, hooks and MCP servers run in the **session's folder**: the
folder the session started in, as `--workdir`, `--worktree` and `/cd`
(`session/relocate`) set it, and the stored folder when it is resumed.
`environment.cwd` only replaces the server's own working directory where a
request needs a folder before any session exists (for example `setup/status`
or a project config lookup).

Process-wide settings come from the process that started the server: outbound
proxy, TLS trust and client certificate (the keep list above), log level and
crash reporting. A session's `vars` never override them. Without
`environment`, the server's own environment applies, as for a private server.

Crash reports carry `app_server_mode`: `shared` on the shared server; on a
private server the terminal UI started, `private`, or `private_fallback` when
it asked for the shared server and fell back, which it hands to the child in
`VIBE_APP_SERVER_MODE`, with the gate or fallback reason code in
`VIBE_APP_SERVER_MODE_REASON` (tag `app_server_reason`). A shared launch whose
first-run wizard moves it to a private server becomes `private` with reason
`onboarding`. The server takes both out of its environment at start, keeps the
mode only if it is `private` or `private_fallback` (`private` otherwise) and the
reason only if it is lowercase letters and underscores; a spawn that passes no
mode never hands the CLI's own values on. The CLI tags its own reports and
`vibe.startup` the same way. The shared server keeps the client tags
(`entrypoint`, `client_name`, `client_version`, `headless`) of the first
client that turned crash reporting on: every client it accepts runs this
build's `vibe-rs` in a terminal, so they are the same for all.

The shared server's own usage telemetry (`enable_telemetry`; crash reporting
is a separate setting) fails closed. It sends its exit report
(`vibe.shared_app_server.done`) only when none of these turns telemetry off:
the environment it started with, `$VIBE_HOME/.env`, the user's config and the
organization's config. In the first two, `VIBE_ENABLE_TELEMETRY` matches in
any case; only `1`, `true`, `yes` and `on` leave telemetry on (values also
match in any case and ignore surrounding spaces); an empty value counts as
unset; and a `.env` that cannot be read (or is not a regular file) turns it
off. The server reads both once at start, before it strips its process
environment. A server whose event loop stayed blocked cannot send its report:
when every source above allowed it, it leaves it, reason `loop_stuck`, under
`$VIBE_HOME/logs/app-server/stuck-reports/<key>/`, where `<key>` hashes its
build and its account (the non-secret principal of its Mistral credential).
Only the next shared server of the same build and account sends it, under
these same rules, and only once it has its telemetry client: a report is
never counted against another release or sent under another account's
consent. A server knows its account, and so where it would leave its own
report, once its telemetry client is built. When that fails at start (signed
out, telemetry off in the config, a sign-in refresh slower than its 10 s), it
logs that it leaves no report, and tries again on each config or sign-in
change and 10 s, 30 s, 2 min and 10 min later, at most every 5 s. Reports are
claimed by rename, so one is sent once; reports older than 30 days are deleted
unsent, as is another build's or account's directory once untouched for 30
days, and at most 20 are kept (see [Lifetime](#lifetime)).

Not yet in place (follow-up of VIBE-6456): a connection whose `environment`
turns telemetry off will also stop the shared server's process-level events,
including the storage-usage scan event, which today follows the config of the
newest connection. That opt-out will last until the server exits, not only
while the connection is open.

### Lifetime

- The server counts open `connect` connections.
- It stops when there are none and no session runs a turn, after a 5 s grace
  that a new connection cancels. A [background session](#background-sessions)'s
  turn counts: while one runs the server stays up, and it stops about 5 s after
  the last one ends with no client connected.
- When the grace ends, it first removes its socket path, so that no new client
  can reach it, then accepts the connections already queued on its listener. If
  one of them is a `connect`, the server cancels the stop, binds its socket
  again and serves them. Otherwise it drains. No client that connected before
  the stop decision is lost.
- Before deciding, it waits for the hellos still under way, those of the queued
  connections included. It decides as soon as none is left, and waits at most
  the longest a hello may take before its `connect` is answered: three times
  the 5 s hello timeout, one for each access check (with its wait for a check
  thread) and one for the hello read, so 15 s plus a 50 ms settle.
- While draining (after an idle stop, `vibe stop`, SIGTERM, a changed install,
  or a lost socket or lock file), it stops taking connections, closes the
  queued ones without serving them (their clients start a new server), removes
  its endpoint if it is still its own (after a changed install: only once it
  stops, see below), sends `server/closing` to each
  connected client, ends their connections, then stops each session, background
  sessions included, as `session/stop` does, then releases its lock.
- `server/closing` `{reason}` is a notification the shared server sends once to
  each connected client, after it stops taking connections and before it ends
  that client's connection. `reason` is why it stops. A client sees today `stop`
  (hello `stop`, as `vibe stop` sends) or `signal` (SIGTERM, as at logout);
  every other drain waits until no client is connected. Values may be added; a
  client shows one it does not know as a stop of the server. A client that got
  it treats the end of the stream that follows as the server's stop, not as a
  crash. It shows `vibe --resume <id>` only for a saved session. The server
  sends `server/closing` on a best-effort basis (a connection whose notifications
  are paused, see below, does not get it), so a client still handles an end of
  stream without it as before.
- While it serves, a watchdog thread, which needs nothing from the event loop,
  ends a server whose loop stays blocked: no beat of the loop for **60 s** of
  the time the watchdog itself ran (each of its checks, one a second, counts
  two seconds at most, so a suspended process or a machine that slept never
  looks blocked). It then writes the stack of every thread to the server's
  stderr log, leaves its exit report for the next server (see the telemetry
  rules above), and exits with code **70**. It drains nothing and sends no
  `server/closing`: its clients see the end of the stream, as for a crash. The
  OS releases its lock and its sessions' leases; the next client starts a new
  server, which removes the stale socket, and `vibe --resume <id>` opens those
  sessions again. Only a block in a call that releases the GIL counts (a
  read, a write, a process or a lock waited for on the loop): a call that
  holds it (a collection, a fork, a C extension) stops the watchdog too: the
  server neither ends nor leaves a dump (ADR 0023 says why). Tests set the
  threshold with `VIBE_SHARED_APP_SERVER_WATCHDOG_MS`, where `0` turns the
  watchdog off (a debugger that pauses the loop).
- Until the server runs from its own per-version install (VIBE-6432), it checks
  every 30 s whether its install's `dist-info` changed (an update replaced its
  files). If so, it stops taking clients: once a `connect` passes the access
  check before the hello, it is closed unanswered, as a stopping server does,
  without the check of its intent. The server keeps its endpoint and still
  answers `status` (with `draining: "install_changed"`) and `stop`, so that
  `vibe status` lists the sessions it still runs and `vibe stop` can end it.
  It keeps serving the clients already connected, goes on with the 30 s
  checks of its socket and lock file above, and drains once idle, as above.
  New clients of the updated build use a new key. The CLI's updater neither stops
  the old server nor waits for it. A client of the old build that loses its
  connection after that cannot connect again (the old server takes no new
  connections, and a new one is of another build); the user can reopen a
  saved session with `vibe --resume` from the updated `vibe`. A
  [background session](#background-sessions) still running on the old server
  cannot be taken back from the updated `vibe` until its turn ends (the resume
  fails with `conflict`, `data.harnessCode` `session_busy`, as for a session
  another process has open).
- 5 s after it starts serving, so that the first client's session start does
  not wait for it, a background thread imports the modules the server
  otherwise loads on first use (VIBE-6873), and stops once its install
  changed, so that an update replacing its files later breaks fewer of them.
- A client that disconnects without `session/stop` (a quit, a crash, a closed
  terminal) has its session handled by its connection's keep-running switch
  (see [Background sessions](#background-sessions)). The server stops the
  session by default, and always stops work waiting for an approval or a
  question. A saved turn can continue under the usual ownership rules.
- A client that stops reading (suspended with Ctrl-Z, frozen) is not
  disconnected and keeps its sessions:
  - responses and requests from the server (such as `callback/call`) are never
    dropped;
  - a client that keeps sending requests without reading the answers waits;
    nothing is dropped, and the server's memory stays bounded. Once **1,024**
    of a connection's requests are being answered, the server still reads its
    new requests but holds them, in order, until one is answered. It keeps
    reading and handling the client's answers to server requests and its
    notifications, so a turn that waits on a callback answer goes on. It stops
    reading the connection entirely once **8 MiB** of responses and server
    requests are queued for it, until the client reads them, or once **8 MiB**
    of its requests are held, until held requests are handled;
  - once the notifications queued for one connection reach **8 MiB**, the
    server stops forwarding **all** notifications to that connection;
  - once its queue has drained, the server first sends one `connection/resync`
    notification, then forwards notifications again;
  - on `connection/resync`, the client reads again every session it holds
    (`session/read`), or catches up through `events/read` from its watermark
    and falls back to `session/read` on `stale_cursor` (`event_gap`). Until
    catch-up completes, it keeps that session's live events aside. Once it
    answers, it drops those at or below the caught-up `eventId` and applies
    the others with the usual reducer rules (a gap means another read).
    It also re-subscribes to the global state it follows (`config/subscribe`,
    `session/states/subscribe`, `session/stored/subscribe`,
    `session/lease/subscribe`, `artifacts/subscribe`);
  - the server sends again that connection's open callbacks, as it does when a
    client reattaches.

  No process-wide task waits on one client.
- `vibe stop` asks each shared server, through hello `stop`, to drain. The first
  drain reason, not `--force`, determines how the server handles
  [cut session records](#cut-background-sessions). A completed `stop` drain
  clears the affected records; abrupt termination does not guarantee cleanup.
- `vibe status` and `vibe stop` find servers through the registry: entries with
  `role: "cli-shared"`, of this machine id and boot, whose lock is held. Their
  hello sends `build: ""` unless `VIBE_APP_SERVER_BUILD` is set.
- `vibe stop --force` implies `--yes`. When a server does not answer the hello
  but its registry lock is still held, or accepted `stop` but still holds its
  lock 15 s later (a drain that hangs), the CLI checks the lock again, then
  sends SIGTERM to the pid of that registry entry, and SIGKILL 10 s later if the
  lock is still held. Without `--force`, such a server is reported and left
  running. It never picks a process by name. On Windows, `vibe status` and
  `vibe stop` reach the server over the pipe its registry entry names (with the
  client's checks), and `--force` ends the pid of that registry entry with
  `TerminateProcess` (exit code 1), with no graceful step before it. The CLI
  first opens that pid, so it cannot name another process while the handle is
  open, then ends it only if its token user is this user's SID, it did not
  start more than 1 s after the entry's `startedAt` (a later start is a reused
  pid), and the registry lock is still held, read last. A free lock means the
  server exited: nothing is ended. `TerminateProcess` ends only the server:
  the processes its sessions started keep running, as when it exits, and the
  process the CLI started, which waits for the server, exits with code 1.
  Only when the server could not restart out of its launcher's job does that
  job end them, as when it exits (see the job rules under
  [Start and election](#start-and-election)).

## Reconnect, shutdown and security

A replaced in-process connection initializes again, reattaches the live session
and adopts its snapshot, queue, open callbacks and current retry state. Stdio
EOF closes a private server process; a shared server follows its own
[lifetime](#lifetime). Restart restores Runtime durable state according
to supported recovery rules, not from client projections; externally visible
effects are not promised exactly-once execution across arbitrary failures.

Detachment releases connection subscriptions and callback claims. The server
first settles or cancels that connection's pending requests, then asks a
backend supporting queued editing to abandon its unfinished edit. Abandonment
clears the hold, keeps the original queued message and pauses the queue. The
client discards the draft and exits editing. Reconnecting leaves the queue
paused until an explicit Resume. An accepted Save or Cancel takes precedence
over disconnect cleanup, even when its response was lost.

Desktop Code keeps its Start subscription open while editing and abandons the
matching edit when that subscription closes. The native app-server Start
method remains unary and uses connection detachment for this cleanup.

`session/stop` is the durability and cleanup boundary: persist session-owned
state, stop pending work, close children and release owned processes, clients
and other execution resources. Cleanup must attempt all owned resources even
when one fails.

A client that opens a session only to show it says so with
`session/resume` `viewing: true`, then reports whether it still shows it with
`session/view` (`{sessionId, viewing}`). Once no client has viewed it for at
least `VIEWED_SESSION_RELEASE_GRACE_S` and nothing uses it (`is_unused` in
`vibe/app_server/_idle_release.py`; one still in use then is checked again
every `BUSY_RECHECK_S`), the server sends `session/released`
(`{sessionId, reason: "not_viewed", lastRequestId}`), where `lastRequestId` is
the last request it had received on the channel. The client then closes the
channel, which saves the session and frees its lease, as for any idle session.
A client that declares `initialize.capabilities.idleSessionRelease: true` opts
in to general idle eviction for every attached session (`session/start`,
`session/resume`, `session/continue`, `session/fork`): once unviewed and idle
for `IDLE_SESSION_RELEASE_GRACE_S` (reset on requests, turn completion, or
settling after busy work), the server sends `session/released` with
`reason: "idle"`. A client that sent a request since `lastRequestId` keeps the
session instead: if a view-only session received a request beyond reads
(`REQUESTS_A_VIEW_SENDS`), it transitions to an ordinary session (released
after `IDLE_SESSION_RELEASE_GRACE_S` when `idleSessionRelease` is declared, or
kept until closed by the client otherwise). Once archived, by the user, another
session or itself, either release waits only `ARCHIVED_SESSION_RELEASE_GRACE_S`;
a restore before then keeps it.

In a multiplexed process (`--multiplex`), a session keeps running after its
channel closes if a turn is running, waiting on a callback or settling, or a
queued prompt can run. Its lease stays held. A `session/resume` on any channel
of the process attaches to the session. If a turn is still running, the server
sends `turn/started` and its open callbacks again, as for any resume. A session
with no channel stops when its turn work ends or the process exits.
Meanwhile its model calls use the sign-in of another channel
of the same account (`initialize.account`), an ID token only when it names the
account's organization and the user the session first ran as; with none, a call
waits for one, then fails the turn with `credential_unavailable`. A client tool
call (`tools/call`) in flight when the channel closes fails with
`client_tool_unavailable`, saying it may or may not have run, and is not sent
again, since the client may already have run it; callbacks stay open for the
next channel. An idle session still stops when its channel closes. The close
acknowledgement of a channel whose session runs on therefore does not mean its
lease is free. A resume that attaches it applies only its `historyLimit`,
`interruptLeftTurn` (which ends the running turn as interrupted) and the
workspace roots of its `agentConfig` (which widen the folders the session may
use); the session keeps the client tools and plugins it opened with until it
closes, and a client tool the attaching channel did not declare fails as a
tool error when called. It fails with `conflict` on a channel that already has
a session, or that reported another `account`. A session kept open only for
its scheduled loops, between their turns, is closed instead when the channel
declares other client tools or client requests (`capabilities.clientTools`,
`agentPlugins`, `clientToolDefinitions`), and the resume opens it from its
store.

A client that sends `initialize.capabilities.resumeLeftTurns: true` with an
`account` has the server carry on, by itself, the turns that owner (its
entrypoint and account) left mid-flight in an earlier process: once per owner
per process, the server lists them as `session/list {interrupted: true}` would,
on a channel of its own (so it needs no client's connection to stay open, and
gives up after two minutes), and resumes each on a channel no client holds, a
few at a time, then closes that channel so the session runs on as described
above. A client of the same
owner that resumes such a session waits while the server's own resume or stop
of it is in flight, then attaches to it, or opens it if it no longer runs. The
server gives its own resume of a session two minutes, its wait for the session
included, and a client's wait is bounded the same: past it, the
`session/resume` fails as for a session another holder has open (`conflict`,
`data.harnessCode: "session_busy"`). That conflict names the holder's process
in `data.details.process_id` when it can tell (as `initialize` reports
`processId`), so a client with a channel to that process can open the session
there instead.
`session/leftTurns/read` answers which of the owner's left turns the process is
carrying on (`waiting_for_lender` while no channel of its account declared
`platformCredentials.lifetime: "process"`, so a turn never runs on a sign-in
that leaves with a chat; `queued`, `resuming` while no client holds it open,
`running` with no client,
`failed` when its resume failed or took over two minutes before its turn ran,
or `running_elsewhere` while another live app-server process holds the session
open). `session/leftTurns/interrupt` ends them all, a queued one as interrupted
without running it, and answers each one's `outcome`: `interrupted`,
`ended_before_running`, `still_running` (it stays listed), `taken_by_client` (a
client holds it open now, so it is left alone), `already_ended`, `failed`, or
`running_elsewhere` (another process runs it, so this one left it alone; it
stays listed while that process holds it). Each other turn is answered once.
Both answer a `status`: `listing` (more may follow), `listed`, `listing_failed`
(the owner's next `initialize` with `resumeLeftTurns` lists again),
`listing_timed_out` (the stop gave up waiting for the listing), `not_resuming`
(nothing resumes this owner's left turns: it never opted in, or the server is
not multiplexed), `resumed_elsewhere` (another process resumes them, see
below), `needs_process_lender` (this connection asked for `resumeLeftTurns` but
its `platformCredentials.lifetime` is not `process`, so nothing was resumed),
or `no_account`. Only
`session/resume` waits for the server's own resume of a session;
`session/continue` does not, so a client that opts in opens left sessions with
`session/resume`. A stop holds for the owner until the process exits: turns
listed after it, even after `listing_timed_out` or a failed listing, end as
interrupted without running, and the next `session/leftTurns/interrupt` reports
them.

The same opt-in also indexes the owner's idle sessions with scheduled loops in
a lightweight process-level timer registry (`ScheduledLoopRegistry`), owned by
one process per owner under a persistent OS file lock in `active/loop-scheduler/`:
idle loop sessions are not eagerly reopened after a restart. When a loop comes
due (including one already overdue at restart), the registry waits for a durable
lender and opens the session on a channel of its own (reusing saved
`open_options.json`, with `interruptUnrecoverableLeftTurn: true`), fires the due
loop once, and parks the session while its turn runs. Once idle again (and with
no active turn, callback, goal, live background process, owed reply, or subagent
loop), a session whose next loop is due within 120 seconds stays warm in memory,
while one due later unloads and returns to the timer registry; idle-evicted
attached sessions with loops due after 120 seconds hand off to the registry the
same way. In-process loop changes update the registry immediately, and
cross-process changes are picked up by periodic disk reconciliation every 60
seconds (strictly shorter than the 120-second keep-warm threshold, so any
unloaded session's changes are seen before its next loop comes due).
`session/delete` and `storage/sessions/delete` close a warm parked loop session
first unless a turn runs in it, and hold the session's resume claim while
deleting so a wake under way finishes first. A client that closes its own
channel to a loop session still closes it once no turn runs.

When the server opens a session with the options its client saved (a left
turn, a loop, a message from another session to a closed one, or a fork that
names no options), it drops each saved `workspaceRoots` or `accessRoots`
folder that is, or holds, one of the folders the connection lists in
`initialize.capabilities.withdrawnRoots` (default `[]`). Folders inside a
withdrawn one are kept. The server's own channels take the capability from the
connection that started them. A client lists a folder it once gave every
session, such as Desktop's shared attachments folder, so that sessions saved
before it stopped doing so do not get it back. Entries that are not absolute
paths are ignored. A source's saved `open_options.json` is not rewritten, and
a session the client never opens again keeps the folder there, so the client
keeps listing it for as long as such records may exist; a fork's new record
leaves it out.

Any app-server process sharing the session store may be asked to opt in, and
the server makes sure only one of them resumes an owner's left turns at a time:
the process that lists them takes a claim on the owner in the store (an OS file
lock under `active/left-turns/`). It holds the claim while it lists and while
any turn it listed is still waiting for a lender, queued, being resumed, or
held by another process, then lets it go; a failed listing lets it go at once,
and so does an exit or a crash (on a clean exit only once the sessions it
carries on have stopped). The next opt-in for the owner, in any process, lists
again, so a turn left later, by a process that died after that listing, is
resumed too; turns another live process holds open are not listed again. A
process that opts in while another holds the claim resumes nothing and answers
`status: "resumed_elsewhere"`, and tries the claim again every few seconds: it
lists and resumes once the holder lets go. Meanwhile `session/leftTurns/read`
lists, as `running_elsewhere`, the turns the holder is resuming or runs with no
client, and `session/leftTurns/interrupt` stops none of them and answers each
with outcome `running_elsewhere`. It does not list the holder's `queued` or
`waiting_for_lender` turns, nor a session a client merely holds open. Once the
holder lets go, each process reports and stops only the left turns it runs
itself. To stop an owner's left turns, a client sends
`session/leftTurns/interrupt` to every process it runs; each stops what it
runs. A stop asked of a process while another held the claim does not carry
over once it takes it. When the holder finds a left session held open by
another process (a client there opened it), it reads and stops that turn as
`running_elsewhere`, never `failed`, and resumes it once that process lets the
session go (within a few seconds of its lease being freed), or ends it as
interrupted if a stop was asked meanwhile.

`session/turnsInFlight/read` answers every root session of the connection's
owner whose turn an app-server process runs or will run, so a client can ask
what quitting would leave without deciding from its own view: each one's
`sessionId`, `title` (its title, else its preview, or `null`), `holder` and
`state`. `holder` is `client` for a session a client holds open, with `state`
`waiting_for_user` (a question or an approval of the session or of a subagent
is open), else `running`, else `subagent_running` (its own turn ended, a
subagent's runs); it is `server` for
a session no client holds: a left turn the server carries on, with its
`session/leftTurns/read` state (`failed` ones left out), or a session a closed
channel left running (`running`). `session/turnsInFlight/interrupt` ends them
all at once, the left turns as `session/leftTurns/interrupt` does, and every
other one by interrupting its turn and its subagents', and answers each one's
`holder` and `outcome` (`interrupted`, `already_ended`, `still_running` or
`failed`, plus the left-turn outcomes; `running_elsewhere` comes only from the
shared app server, for a turn another connection or another process holds). A
left turn
a client took over is stopped and answered as that client's.

One request, on any connection of a multiplexed (`--multiplex`) process,
answers for every multiplexed process of the same Vibe home: the process asked
forwards it to the others over loopback, each answers for the connection's
owner, and each session is listed once. Each lists `unanswered`, the processes
that could not answer, as `processId` and `reason`: `timed_out` (no answer
within 3 seconds for a read, 8 for a stop), `unreachable` (alive, but not
accepting the request) or `failed` (it closed the request or answered something
unreadable). Their turns may still run, so an answer with `unanswered` is
incomplete. It can name a process that serves another owner of the same Vibe
home. A process that exited before it is asked is not listed; one that exits
while it is asked is, like any other that does not answer. A process that
closes stops taking requests but finishes the ones under way. Both answer the
`status` `session/leftTurns/read` would, from the process that resumes the
owner's left turns when it is another one. A connection without an `account`
gets `no_account`, and the sessions its entrypoint's clients run with no
account: no one resumes those, so a quit would lose them.

`session/stop` does not end a running turn, and neither does closing the
channel, losing the client or the app server exiting. When the session stops
with session logging enabled, the turn stays saved as running, as a crash
leaves it. Under the ownership rules above, another owner can open the
session without continuing the turn. When `session/resume` actually carries
the turn on, the client receives `turn/started` for it and these rules apply:

- A model call the stop cut is sent again. Under a completion budget it is
  admitted like a new call, so a spent budget ends the turn with `token_limit`.
  A model call that had already failed is not sent again.
- A question to the user (`user_input` callback) or a tool approval
  (`approval` callback) open at the stop stays open: the resume response lists
  it in `activeCallbacks` with the session `blocked` on it, and the server
  sends it again as `callback/call` with the same `callbackId`. Its answer
  carries the turn on; the tool the approval gates runs only once approved. An
  approval is asked as the approval policy asks it now: its body
  (`requiredPermissions`, reason, display, input) is rebuilt, only the
  `callbackId` is kept. When the policy now decides the call without asking (a
  tool mode changed to allow or deny, or a grant covers it), nothing is asked:
  the decision applies and the stored approval is settled. An approval whose
  tool call Core no longer holds is closed as failed.
- A subagent continues its saved turn when the server recovers the root's
  tree, not when another owner merely opens the session. Its parent receives
  the usual subagent notification when the turn ends. A subagent the server
  cannot reopen does not prevent its root from resuming: its turn is recorded
  as failed, its parent's model is told it could not be restored after the
  restart and to spawn a new subagent, and its store is left on disk.
- A background process is not started again. A stop ends it, and the resumed
  model is told it stopped because the app server shut down or restarted. A
  crash leaves it unmanaged and possibly still running, and the model is told
  to check whether it runs before starting it again.

To end a running turn rather than leave it for recovery, a client sends
`turn/interrupt` before `session/stop`. A turn ended as interrupted is never
resumed.

Tool/workspace/network/integration policy is enforced server-side. Rendering
metadata grants no permission. Public projections redact secrets and unsafe
internal errors; config views expose environment names rather than secret
values. Validate callback and client-tool results before execution-state
changes. Unknown protocol methods, fields and variants fail explicitly.

Boundary and lifecycle coverage lives in
[`tests/app_server`](../../tests/app_server),
[`client-e2e`](../../client-e2e),
[`tests/acp`](../../tests/acp) and source subprocess E2E tests.
