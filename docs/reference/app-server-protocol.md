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

Serialized in-process queues and newline-delimited stdio share JSON-RPC 2.0
models and handlers. In-process calls do not bypass serialization. Transport
queues are bounded; the stdio writer preserves order and applies backpressure.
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
2. Receive server identity, protocol version, methods, callbacks and transports.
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
config (organization config included) defines the provider. `setup/load-credential`
stores nothing: it makes a key another process already stored usable in this one.
Each model in a config view carries `missingApiKey` (`provider`, `envVar`) when its
provider's key cannot be found.
Opening a session transfers the connection to `AppServerSession`.

One `AppServer` instance currently owns one attached root and its child-session
registry. The protocol does not promise multiple simultaneous attached
observers of one Runtime.

Clients send typed action/resource requests. Servers send typed state/resource
notifications and participation requests (`callback/call`, advertised
`clientTool/*` operations and advertised `session/spawn`). Queue editing and queued steering commit independently
of response delivery: their state updates may precede the response, and a lost
response does not undo acceptance. Other accepted responses precede notifications
caused by that action. Attachment establishes the snapshot, watermark and live
route atomically so there is no read/subscribe gap.

## Session operations and turns

`session/start` creates an attached session. It can also carry the session's
agent (`agentConfig.agent`), approval policy (`agentConfig.approvalPolicy`),
title, model, reasoning effort and first turn,
applied and pinned as the matching mid-session changes are: like
`config/model/write`, the model and level also become the user's default unless
`sessionOnly` is set. If a choice or the first turn fails, the server deletes
the session it opened and fails the start. `project` (`{kind: "local" |
"cloud", id}`) stamps the session's metadata with its project once; forks,
rewinds and `/clear` replacements inherit their source's stamp. Without it the
session stays unstamped, as CLI sessions are. `{kind: "none"}` starts a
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
`usage_limit` means the provider refused the request because the account has
no credit left (HTTP 402); retrying does not help until credit is added.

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
turn. A session whose channel closes while its queue holds a prompt that can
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

Compaction preserves session identity and appends a checkpoint. Rewind can
explicitly truncate in place or create a fork; clear/context replacement may
return a new session. Every such mutation returns authoritative replacement
state. Handoffs contain old identity, replacement state, watermark and log
summary; clients adopt them atomically before later events. Root replacement
is serialized and closes staged resources if adoption fails.

Projection events carry positive monotonic IDs within their session: a
connection carries the root's sequence and, for a client that asks for them,
one sequence per child (see below). The snapshot's `eventId` is its watermark.
Reducers, per session:

1. Ignore IDs at or below the watermark.
2. Accept the next ID.
3. Treat a larger ID as a gap.
4. Recover through `session/read` or a fresh atomic subscription, replacing
   the projection and reconciling public events.

Subscriptions do not promise historical replay across connections or processes.
After restore, adopt the new snapshot's watermark rather than assuming the
previous live event sequence is reusable as a durable log.

Notifications include session snapshots/handoffs/updates, history additions
and patches, queue updates, turn start/completion and session statistics.
Warnings, errors and resource notifications remain typed.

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

`session/pendingCallbacks/read` lists, in one place, every open approval and
question of the connection's owner, so a client can show them outside each
session's pane: each entry's `sessionId`, `title` (its title, else its
preview, or `null`), `cwd`, `project` when the session has one, `openedAt` and
`callback`, the `PublicCallbackEntry` `callback/call` delivers (an approval's
`choices`, a question's `request`). Oldest first. Only a root session's own
`approval` and `user_input` callbacks are listed: not a subagent's, not those
of an archived session or of one a session host started, and no other
callback kind. Like `session/turnsInFlight/read`, a
multiplexed process answers for the other multiplexed processes of its Vibe
home, and names those that did not answer in `unanswered`.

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

  An unknown `kind` shows its `subject`, or nothing without one. The server
  escapes control and bidi characters in subjects; render them as plain text.
  A remembering answer missing from `grantScopes`, or with an empty list, gets
  its plain label. Session and permanent answers can cover different things,
  e.g. reading files under `~/notes` for the session but only `~/notes/a.md`
  permanently.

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

Desktop advertises `capabilities.clientTools: ["tools/call"]`,
`capabilities.agentPlugins: [{name, root}]` and
`capabilities.clientToolDefinitions: [{namespace, name, description, inputSchema, outputSchema}]`.
The client supplies the tool definitions and implementation. Its bundled Plugins
supply portable guidance and determine which tools belong to a pinned session;
they do not declare client tools as MCP servers or carry a `tools.json` proxy.

Client execution sends **`tools/call`** `{callId, name, input, toolCallId, caller}`.
The client returns `{output?, annotations?, error?}`; `error` has
`{message, code?, details?}`. Cancellation sends **`tools/cancel`** `{callId}`.
The server allows a call only when its namespace names a Plugin declared by
the client at initialization and that Plugin is enabled with built-in scope in
the caller's live, pinned session. The advertised `root` remains required by the
initialization contract and is checked for uniqueness; it is not compared with
the session's installed root, checkout or data root and grants no permission.
Disabling or releasing the Plugin revokes pending calls. Desktop dispatches on
the `caller` sent with the call.
Model arguments never select the caller or Code session.
No HTTP listener, bridge token, MCP marker or capability file is used.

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
process_id}`. Only `session/read`, `session/turn/enqueue`, `session/archive`,
`session/rename`, `session/pin` and `session/markAsSeen` are ever asked of the
holding process, which runs nothing else from that registry. A holder that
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
- `send_to_session` queues the message on the peer as `session/turn/enqueue`
  does, with the sender, `delivery`, hops and reply flags. A peer no process
  holds is opened on a channel of the server's own, under the process's resume
  claim, as a loop reopen opens one, and that channel closes once the message
  is in: a turn the message started runs on there, parked, and a client that
  opens the session attaches to it. The call waits for a slow open (up to 180
  seconds) instead of dropping the message.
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
a budget runs until it ends. Past `MAX_SESSION_HOPS` (32)
the server refuses `send_to_session` and `start_session`. A detached session
keeps the hops of its first turn too, so detached starts cannot chain past it.
It also refuses `start_session` from a session attached to the one that started
it (read from the starter the session saved, so it holds across restarts), and
past `MAX_TURN_STARTED_SESSIONS` (32) sessions started in one turn. Each refusal is a tool error whose `details.reason` is
`session_depth`, `started_sessions`, `session_hops` or `reply_pending`. A turn a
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
it.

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

Every `PublicSession` carries its `project` stamp (`{kind, id}`), null while
unstamped. A listing gives an
unstamped session, or one stamped with a removed local project, the local
project whose folder is the session's working folder or contains it, and saves
that stamp. The deepest project folder wins. A session in a managed worktree
matches only a project on exactly its folder. When several projects share the
folder, it picks a single-folder project, then one whose primary folder it is,
then the oldest, then the lowest id. A session another process holds gets the match in
the answer only, and a later listing saves it; a legacy session is matched on
every listing.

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
`/goal/tokensUsed` or `/goal/timeUsedSeconds` while a goal turn runs, or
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
| `tokensUsed` | int | Billable tokens of the turns bound to the goal, subagents included; live while a goal turn runs. |
| `timeUsedSeconds` | int | Time those turns ran, without the time spent waiting for the user; live while a goal turn runs. |
| `createdAt`, `updatedAt` | int | Milliseconds since the epoch. |

Status transitions:

- `paused`: the user paused it (`user`), interrupted a goal turn
  (`interrupted`), or reopened the session while it was active (`suspended`);
  or the model paused it at the user's request (`model`).
- `blocked`: the model reported a blocker (`model`), three continuations in a
  row called no tool (`no_progress`), three continuations in a row had only
  failed tool calls (`tool_failures`), or a goal turn failed (`turn_failed`).
  `turn_failed` also covers a goal whose next turn cannot run: its model
  requires a plan upgrade, the continuation failed to start, or the session
  was archived. The goal stops instead of waiting active with nothing to say
  it stopped, and its `blocked` notice says why.
- `budget_limited`: `tokensUsed` reached `tokenBudget`. The limit is soft:
  the running turn is not interrupted, and no new continuation starts.
- `usage_limited`: a goal turn failed with the `usage_limit` turn error.
- `complete`: the model marked the goal complete. Once the turn that
  completed it ends, the server records the `completed` notice and clears the
  goal: `PublicSession.goal` is removed and `goal.json` deleted.

### `goal/*` methods

- **`goal/get`** `{sessionId}` returns `{goal: PublicGoal | null}`. It and the
  `goal/set` response count the goal's running turns, as `PublicSession.goal`
  does.
- **`goal/set`** `{sessionId, idempotencyKey?, expectedGoalId?,
  expectedRevision?, replace?, objective?, status?, tokenBudget?}` returns
  `{goal}`. Without a current goal, or with `replace: true`, it creates a new
  goal and needs `objective`; `status: "paused"` creates it paused. Otherwise
  it edits the current goal: a new `objective`, a `status` of `active`
  (resume) or `paused`, and `tokenBudget`. An omitted `tokenBudget` keeps
  the budget; an explicit `null` removes it, or sets it to
  `max_goal_token_budget` when that is set. Raising or removing the budget of
  a `budget_limited` goal makes it active again; resuming it without that
  fails. A request that changes nothing returns the goal unchanged; pausing a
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

| Error | When | Client action |
| --- | --- | --- |
| `conflict` | `expectedGoalId` or `expectedRevision` is stale, or names a goal that no longer exists. | Reload the goal, then retry or tell the user. |
| `invalid_params` | Empty or over-4,000-character objective; budget `<= 0` or above `max_goal_token_budget`; a new goal without an objective; resuming a `budget_limited` goal; editing a `complete` goal. | Show the message. |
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
the error quotes the new objective, so the model checks it before completing.

Interrupting a goal turn (`turn/interrupt`, or an approval answered with
"cancel turn") pauses the goal on the server; the client sends nothing else.
A disconnect or restart does not count as a user interrupt.

The goal is stored in `goal.json` beside the session. When the session is
reopened, an active goal comes back `paused` with `statusReason: "suspended"`,
so no work starts until the user resumes it. `session/history/clear` and
`session/fork` start without a goal; `session/rewind` hands the goal and its
counters to the rewound session. A rewind into a new session keeps the goal
notices in the source session: the fork's copied entries carry no turn ids and
share the fork's time, so the notices could not be placed among them. Headless sessions (`vibe -p`, `vibe-acp`)
have no goal.

### Goal notices in the transcript

The server adds a `notice` history entry for each step a reader of the
transcript needs to follow the goal. The app server keeps these notices itself,
in `goal-notices.json` beside the session, and places them in the history it
returns: `history/entryAdded` delivers one live, and `session/read` and
`session/history/list` return them after a resume. A page that does not start
at the first entry shows a notice only when it shows the notice's turn (or,
for a notice without a turn, its time), and never as its first item, so the
page's cursor stays a history entry and paging repeats and skips nothing. An
in-place rewind drops the notices of the turns it removes, and the notices
without a turn recorded after the rewound message. Its `detail` has `kind: "goal"`:

| Field | Type | Meaning |
| --- | --- | --- |
| `event` | `set`, `edited`, `paused`, `resumed`, `cleared`, `continued`, `completed`, `blocked`, `budget_limited`, `usage_limited`, `interrupted` | What happened. |
| `goalId` | string | The goal it is about. |
| `objective` | string or `null` | Set on `set`, on `edited` when the objective changed, and on `completed`, since a complete goal then leaves the session. |
| `status`, `statusReason` | as in `PublicGoal` | The goal's state right after the event. |
| `continuation` | int or `null` | On `continued`: the continuation's number for this goal. |
| `tokensUsed`, `tokenBudget`, `timeUsedSeconds` | as in `PublicGoal` | Counters right after the event. |
| `error` | string or `null` | On `blocked` with `statusReason: "turn_failed"`: the failed turn's error message, or why the next turn cannot run, at most 300 characters. |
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
<objective>` or `Working on the goal`, for clients without a dedicated
rendering. The model never sees these notices.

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
- On a Session of the experimental target runtime, switching the agent and
  choosing `smart-approve` are refused with `NOT_IMPLEMENTED` and `data.reason` `target_runtime_unsupported`,
  and a model of another provider, one the conversation does not fit, or, on a
  Session saved without its provider record, a model setting for a model other
  than the one it runs, with `INVALID_PARAMS`; see section 5.3 of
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
  folder the process starts in (its `cwd`, or the app server's working
  directory when unset, as the process inherits it), its command (a path is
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
  `pre_tool` hook refuse the tool.
- `mcp_app_resource_too_large`: the resource is over 5 MiB.
- `mcp_app_server_failed`: the MCP server failed the request; `data.mcpCode`
  names how.
- `mcp_app_unavailable`: the session has no MCP runtime to serve apps.

`vibe/tests/app_server/fixtures/mcp_app_refusal_codes.json` lists these codes;
clients pin their own list to it.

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
  and `unknownFolders` (`id`, `path`, `bytes`, `unverified`: folders of a
  worktree bucket with no claim and no `.git`), with `reclaimableBytes` the
  total of `worktreeIds` and verified `unknownFolders` (`brokenWorktreeIds`
  are excluded from `reclaimableBytes` and left unselected by default in
  clients, because they are deleted as they are without saving to a git ref).
  A folder a saved session, active or archived, works in (its cwd or
  a worktree its metadata lists) is not listed. A folder a cleanup answered
  `too_large_to_check` for stays listed with `unverified: true` and is left
  out of `reclaimableBytes`, until its own modification time changes or the
  app server restarts; `unverified` is absent (false) from a server before
  it.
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
- `storage/leftovers/clean` takes `worktreeIds`, `brokenWorktreeIds`
  (optional, defaults to `[]`), and `folderIds` and answers `removed` (ids)
  and `kept` (`id`, `reason`: `claimed`, `in_use`, `kept_dirty`, `not_found`,
  `unsafe`, `error` or `too_large_to_check`); one item failing is kept with
  `error` and never stops the others, and an id no path can hold (a NUL byte,
  say) is kept as `unsafe`. When the call fails as a whole, what it removed
  before is still answered in `removed`. Every check runs again at removal
  time. A worktree sent in `worktreeIds` is kept while a session folder its
  claim names is on disk, or while its claim names no session and is younger
  than 10 minutes; then it goes through the plain snapshotted worktree
  removal: kept while a live process holds it or it is being created, and
  kept as `error` if its checkout is broken so `worktreeIds` never deletes
  without a git snapshot. When it has uncommitted changes, untracked files or
  commits since it was created, they are saved before its folder goes as one
  commit, on top of its HEAD, at `refs/vibe/reaped/<name>-<sha>` (`<sha>`
  the first 12 hex digits of that commit), so committed but unpushed work
  stays reachable from that ref even though the branch Vibe created is
  deleted; ignored files, and commits no longer reachable from HEAD, are not
  saved. A later removal of a worktree with the same name gets a ref of its
  own; a snapshot an older Vibe saved keeps its plain
  `refs/vibe/reaped/<name>`. A broken managed worktree sent explicitly in
  `brokenWorktreeIds` (missing `.git`, corrupt/dangling `gitdir`, or broken
  admin dir) whose sessions are all deleted or archived and that has no live
  holders is moved to `.trash` and deleted as-is without a git snapshot
  (keeping its branch and removing only its own admin entry under
  `<common_dir>/worktrees/` when its source repo is trusted); a broken
  worktree of an active session is kept `claimed`, and a healthy worktree
  sent in `brokenWorktreeIds` clears any stale broken mark and falls back to
  snapshotted removal when no session folder remains on disk (or is kept
  `claimed` when an archived session folder still exists). Nothing else
  records the removal. A folder must be a real folder directly in a bucket,
  strictly inside the worktrees root (no symlink), with no claim, no
  `.git`, no saved session working in it (kept `claimed`; an open one is
  `in_use`), and nothing in it, folder or file, at any depth, changed in the
  last 10 minutes (writes through a memory mapping that have not updated a
  file's time yet are not seen). That check gives up after 5 seconds or a
  million entries; a folder it could not finish is kept as
  `too_large_to_check`, and stays listed in
  `leftoverCleanup.unknownFolders` with `unverified: true`, out of its
  `reclaimableBytes`, until the folder's own modification time changes or
  the app server restarts. A removal starts a refresh.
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
  the subagent is still listed.

## Reconnect, shutdown and security

A replaced in-process connection initializes again, reattaches the live session
and adopts its snapshot, queue, open callbacks and current retry state. Stdio
EOF closes the server process. Restart restores Runtime durable state according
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

In a multiplexed process (`--multiplex`), closing a channel whose session still
has turn work (a turn running, waiting on a callback, queued or settling) does
not stop the session: it keeps running with no channel, and its lease stays
held. A `session/resume` of it on any channel of the process attaches to the
running session, with `turn/started` and its open callbacks sent again, as for
any resume. A session with no channel stops once its turn work ends, and when
the process exits. Meanwhile its model calls use the sign-in of another channel
of the same account (`initialize.account`), an ID token only when it names the
account's organization and the user the session first ran as; with none, a call
waits for one, then fails the turn with `credential_unavailable`. A client tool
call (`tools/call`) in flight when the channel closes fails with
`client_tool_unavailable`, saying it may or may not have run, and is not sent
again, since the client may already have run it; callbacks stay open for the
next channel. An idle session still stops when its channel closes. The close
acknowledgement of a channel whose session runs on therefore does not mean its
lease is free. A resume that attaches it applies only its `historyLimit` and
`interruptLeftTurn` (which ends the running turn as interrupted); it fails with
`conflict` on a channel that already has a session, that reported another
`account`, or that declared other client tools or client requests
(`capabilities.clientTools`, `agentPlugins`, `clientToolDefinitions`) than the
one that started it.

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
`running`, `waiting_for_user` (a question or an approval is open) or
`subagent_running` (its own turn ended, a subagent's runs); it is `server` for
a session no client holds: a left turn the server carries on, with its
`session/leftTurns/read` state (`failed` ones left out), or a session a closed
channel left running (`running`). `session/turnsInFlight/interrupt` ends them
all at once, the left turns as `session/leftTurns/interrupt` does, and every
other one by interrupting its turn and its subagents', and answers each one's
`holder` and `outcome` (`interrupted`, `already_ended`, `still_running` or
`failed`, plus the left-turn outcomes except `running_elsewhere`). A left turn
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
channel, losing the client or the app server exiting. The turn stops where it
is and stays saved as running, as a crash leaves it, and the next
`session/resume` continues it, and the client receives `turn/started` for it:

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
- A subagent whose turn was cut continues that turn when its root resumes, and
  its parent receives the usual subagent notification when the turn ends. A
  subagent the server cannot reopen does not prevent its root from resuming:
  its turn is recorded as failed, its parent's model is told it could not be
  restored after the restart and to spawn a new subagent, and its store is left
  on disk.
- A background process is not started again. A stop ends it, and the resumed
  model is told it stopped because the app server shut down or restarted. A
  crash leaves it unmanaged and possibly still running, and the model is told
  to check whether it runs before starting it again.

Only `turn/interrupt` ends a turn: a client that means to end it sends
`turn/interrupt` before `session/stop`. An interrupted turn is never resumed.

Tool/workspace/network/integration policy is enforced server-side. Rendering
metadata grants no permission. Public projections redact secrets and unsafe
internal errors; config views expose environment names rather than secret
values. Validate callback and client-tool results before execution-state
changes. Unknown protocol methods, fields and variants fail explicitly.

Boundary and lifecycle coverage lives in
[`tests/app_server`](../../tests/app_server),
[`client-e2e`](../../client-e2e),
[`tests/acp`](../../tests/acp) and source subprocess E2E tests.
