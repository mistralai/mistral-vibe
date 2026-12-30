# 0023 Shared App Server

## Decision

Behind `experimental_shared_app_server`, interactive `vibe` terminals of one
build share one app server process. Every other client keeps a private app
server: `vibe -p`, `--prompt-file`, `vibe mcp`, `vibe config`, `vibe run-server`,
`--setup`, `--agent-socket`, `--worktree` (in milestone 1), a launch with no API
key, replays, `vibe-acp`, Desktop, an elevated CLI on Windows, and any run
without a terminal on stdin and stdout or with `CI` set. The wire contract is
in the [protocol reference](../reference/app-server-protocol.md#shared-app-server).

- **One server per rendezvous key:** user, real `VIBE_HOME`, build id, machine
  id (stable, unlike the host name), boot id, and Linux mount namespace or
  Windows logon session. A
  release build id is its version plus a fingerprint of its install. A run with
  an app-server override set by hand (`VIBE_APP_SERVER_CMD`,
  `VIBE_APP_SERVER_BIN`, `VIBE_REPLAY_*`, `VIBE_EXTERNAL_HARNESS`) always uses a
  private server. A source checkout uses a private server unless sharing is
  turned on explicitly, and its id then includes the checkout, commit and
  uncommitted diff.
- **Local endpoint only.** A Unix socket in a run directory on local disk, or
  a named pipe that only the user can open, that denies network access and
  rejects remote clients. Never a TCP port. An OS lock held for the server's
  whole life makes it the only instance that takes new clients, until a stuck
  server is replaced (below). Only the lock holder creates, binds or deletes
  the endpoint. The shared server also joins the processes' loopback
  registry (`$VIBE_HOME/active/app-servers/`): a `127.0.0.1` listener guarded
  by a per-process token that only the user may read, through which other
  app-server processes get only reads and holder-routed metadata changes.
- **Hello v1 is the only cross-build contract.** It is one line each way,
  sent before JSON-RPC, and fields are only ever added. Everything after it
  assumes the same build on both sides.
- **Connections are checked before they are served:** same user, not from the
  network, peer is not a descendant of the server (a command a session runs),
  and peer is this build's `vibe-rs`. The client checks that the server runs as
  its user before it sends anything.
- **On the shared server, only a session's holder connection writes to it.**
  Every request about a session is a write unless it is on the reference's
  short list of reads and holder-routed metadata changes, so a new method is a
  write by default. A write to a session open with no holder (a background
  session), including a pending-approval answer, is refused, with one
  exception: a `session/resume` of a background session from a connection that
  passed the checks, of the same account, takes it back and becomes its
  holder. The CLI sends it only
  on a user action (`vibe --resume <id>`, or opening the session in the
  Sessions page). Every other take-over, such as watching a background session
  from a second CLI, will need a connection that passed the checks and a user
  action in that CLI (VIBE-6438). `initialize` reserves a `holdToken` so that a
  reconnecting client can later reclaim its sessions without amending this
  record.
- **A CLI session may keep running in the background** (VIBE-6433,
  VIBE-6434). Its holder sets one switch on its connection,
  `session/clientLoss/update`, whose default is to stop. When the connection
  ends without `session/stop`, whether the CLI quit or was lost (crash, closed
  terminal, SIGHUP, closed Windows console), the server reads the switch: keep
  parks a session whose turn runs, with no holder (never one on the target
  runtime, which is stopped as with the switch off); stop stops it as
  `session/stop` does. With either switch value, the server stops a session
  if it or a subagent needs an approval or answer at client loss or later in
  the background. A CLI handling SIGHUP, SIGTERM or terminal loss while waiting
  closes without `session/stop` and never reports the session as kept. A
  deliberate quit while waiting sends `session/stop`. Saved turns retain open
  approvals and questions. Queued prompts do not survive a stop.
- **Offer interrupted work at startup.** With session logging enabled, the
  shared server records cuts the CLI may never see. If closing a session on
  client loss or after parking cuts a recoverable descendant's turn short,
  the server writes `stopped` on the root, replacing `kept` if present. This
  does not extend parking or server lifetime. The CLI lists interrupted roots
  from the configured user store regardless of the client's folder. It shows
  `vibe --resume <id>` with the full ID and explains where to run it. Merely
  opening and releasing another owner's session leaves its interrupted work
  and record intact. A completed hello `stop` drain clears affected records,
  even with `--force`; abrupt termination may leave them. An update does not
  cut a background turn.
- **The server says why it closes.** Before it ends the connections of a
  drain, it sends each client `server/closing` with its reason (today `stop`
  or `signal`; values may be added), so that a CLI tells a stop from a crash
  (VIBE-7268).
- **One connection is one channel** of the multiplexed server, with
  per-channel state. A connection sends its environment. Every subprocess the
  server starts for a session (commands, hooks, MCP servers, background
  processes, `git` and `gh`, runtime helpers) gets that session's environment
  (an MCP stdio server only the names the MCP SDK passes by default) and runs
  in the session's folder. Every variable read on behalf of a session
  comes from its environment. The persisted auth mechanism decides first:
  OIDC takes the Mistral key from the stored sign-in only; other keys resolve
  from the session environment, then a key setup holds in memory in this
  process, then `$VIBE_HOME/.env`, then the keyring,
  never from the server's process environment. The CLI starts the server
  with an allow-list of variables (system, locale, proxy and TLS, `VIBE_*`,
  the few the server reads for itself, and what its launch needs), so no
  other variable of the terminal that starts it, such as a token, reaches the
  process that serves every terminal. Every process the server starts for a
  session, `git` through GitPython included, starts from that session's
  client environment. The server's own working directory is never a user
  folder.
- **Lifetime follows the work, not a terminal.** The server stops once no client
  is connected and no session runs a turn, after a short grace. A background
  turn keeps it up: it stops about that grace after the last one ends with no
  client connected. A lost client's session is handled by its connection's
  switch above.
- **A blocked server ends itself.** A watchdog thread, independent of the
  event loop, exits the process when the loop has not run for 60 s while the
  watchdog did, after writing every thread's stack to the stderr log and
  leaving its exit report (`loop_stuck`) for the next server of its build and
  account to send. The exit, not a drain, releases its lock and its sessions'
  leases, so the next CLI starts a new server and `vibe --resume` works again.
  Only a block in a call that releases the GIL counts (a read, a write, a
  process or a lock waited for on the loop): one that holds it (a collection,
  a fork, a C extension) stops the watchdog too, and gets no dump. A
  `faulthandler` delayed dump, once re-armed at each beat for those, froze
  healthy servers: its thread reads the other threads' frames without the
  GIL, and could spin forever as a paused process resumed, while the loop,
  re-arming it, waited for it with the GIL held. `VIBE_DEBUG_LOOP_STALLS=1`
  still arms one, with that risk, for debugging only. A server that cannot
  tell its account at start (signed out, a slow sign-in refresh) leaves no
  report until it can: it tries again on config and sign-in changes and
  after a few delays. Meanwhile
  each CLI that connects to a blocked server waits out its 15 s hello and uses
  a private server. On macOS and Linux, once the server's socket has gone
  untouched for four of its 30 s self-checks (120 s), a CLI whose hello gets
  no answer starts a new server that replaces it: the new one takes the key's
  lock and socket, and the stuck one keeps its connected clients and its
  sessions' leases until it serves them again or exits. On Windows the CLIs
  keep using a private server.
- **The CLI starts the server itself, detached, on demand.** It is never bound
  to the starting CLI's lifetime (`kill_on_drop`, process-group kill,
  `PR_SET_PDEATHSIG`, the CLI's Job Object). It is never an OS service. A
  server that loses the election exits with code 75, and one that must not
  serve its key (build mismatch, rejected run directory) exits with 78. An
  idle exit never loses a client that connected before the stop decision.
- **An update never stops the shared server or waits for it.** `uv tool
  upgrade` and `brew upgrade` run as they do without it. The updated `vibe`
  has a new build id, so it starts its own server. The old server sees that
  its install changed, stops taking clients, keeps serving the CLIs
  already connected and exits once they are gone and no turn runs. Until
  then it keeps its endpoint for hello `status` and `stop` only, so `vibe
  status` still lists the sessions it runs and `vibe stop` can end it. An old
  window that loses its connection after the update cannot connect again: its
  user can reopen a saved session with `vibe --resume` from the new `vibe`.
  A background session still running on the old server cannot be taken back
  from the new `vibe` until its turn ends. A few seconds after it starts
  serving, the server imports in a background thread the modules it would
  otherwise load on first use (VIBE-6873), and stops once its install
  changed, so that fewer imports read the new files later. Running each
  server from its own per-version install, with its own Python (VIBE-6432),
  will remove the rest of the risk and the lost-connection case.

## Rationale

One process makes new terminals start faster and lets work outlive a
terminal. Keying by build means server and client never need to stay
compatible with each other. Only the hello must. Any process of the user can
reach a local endpoint, including commands the agent runs, and the OS sandbox
of [0024](0024-local-os-sandbox.md) is off by default and covers only target
runtime sessions, which never run in the background. So the peer checks reject
the simple cases, and session ownership protects a session the user holds even
from a process that passed them. Sessions with no holder remain a known risk
until a sandbox covers them.
Background sessions are what creates them: a background turn runs on with the
environment and folder of the CLI that left it, and no connection may write to
it until a user takes it back. A security review of the shared server is
required before it is on by default. The review is tracked in VIBE-6440 and
has not been done yet.

The keep-or-stop choice is read by the server when the connection ends, not
sent by the CLI as it goes, because a crashed CLI, a closed terminal or a
closed Windows console (about 5 s, with no handler in `vibe-rs`) cannot be
relied on to send anything. Stopping a background turn that waits for the user
keeps it from holding the server up for good on a question nobody can answer.
Taking a session back with `vibe --resume` reuses the multiplexed server's
attach of a parked session, and the explicit user action is the condition
this record already set for a take-over.

In-place updates already break long-lived processes, rarely, and they fail
new sessions rather than crash the process. Over 90 days, Sentry shows lazy
imports that read a newer version's files, or find none (`VIBE-ACP-1EC`: a
3.2.0 `vibe-acp` loaded a 3.2.1 module, 20 events; `VIBE-CLI-1M6`,
`VIBE-CLI-1N2` and `VIBE-CLI-2DV` in the former Python TUI), a file read
while the install was writing it (`VIBE-CLI-24C`), and a uv-managed Python
replaced under a running app server (`VIBE-CLI-27W`). On the app server, about 27 of 12,519 events are
import errors, and only a few come from a replaced install. Stopping the old
server, or refusing the update while a terminal uses it, would cost every
user an update flow for a rare failure that `vibe --resume` recovers from.
The shared server lives longer and serves more terminals, which raises its
exposure; the background import at start lowers it, and per-version
installs will remove it.

## Agent Guidance

- Serve shared connections through the multiplex channel factory. Never add a
  second session-hosting path.
- Add a new connection-independent field to hello v1 only as an optional
  field, and handle its absence. Put anything else in the JSON-RPC protocol.
- Route every write to a session through its holder connection. A new
  cross-connection route (peer process, pending callbacks, left turns) must
  refuse writes to a session a CLI connection holds, or that is open with no
  holder.
- In new session work, use the session's environment and folder, never
  `os.environ` or `Path.cwd()`, including for `git` and `gh`.
- Add a new session method to the reference's read list only if it changes
  nothing. Otherwise it is a write.
- Keep the endpoint, run directory and registry out of tool, hook and MCP
  environments.
- Add a variable to the server's start allow-list
  (`vibe/cli-rust/src/shared_server/server_env.rs`) only when the server
  reads it for itself, or its launch (a source checkout's `uv run`, the
  Python it starts) or its own children need it; never for a session's work,
  which gets its variables from its client. Never add a credential, a token,
  an index URL or a project's `PYTHONPATH`. When the Python server starts
  reading a variable from its own process environment, add it to both
  `server_env.rs` and `tests/app_server/test_shared_server_env_sync.py`.
- Decide what happens to a lost client's session in the server, from the
  switch its holder set, never from code that must run in the departing CLI.
- Take a background session back only on its `session/resume`, and send that
  resume from the CLI only for a user action. Never attach to a background
  session, or answer its callbacks, on any other request.
- Keep `vibe -p` and the other private paths on `Connect::Spawn`.

## Flag To User When

- A change lets a client of another build, another user, the network or a
  session's own command reach a shared server.
- A change lets a connection write to a session a CLI connection holds
  without a take-over.
- A change keeps a CLI session running with no holder other than through its
  holder's switch, or lets a background turn wait for the user.
- A change ties the shared server's lifetime to one terminal, or makes a
  private path use the shared server.
- A change installs an OS service for the shared server.
- A change makes an update stop the shared server or wait for it.
