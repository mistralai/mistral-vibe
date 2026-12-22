# 0020 Runtime Access Through the Session API

## Decision

The app server reaches a Session's runtime through the Session API
(`app_server/session/*`, models in `mistralai.vibe.harness.app_server.session`),
so the local runtime can be replaced by the target runtime without changing
clients. Clients keep the app server's own routes; only the app server to
runtime connection moves. Ownership stays as in
[0002](0002-core-engine-and-delivery-surfaces.md).

- **Path per Session.** The Session API path is the default. The path is
  chosen when a Session opens: `VIBE_EXPERIMENTAL_LOCAL_RUNTIME_SESSION_API`,
  then `experimental_local_runtime_session_api` (see
  [0005](0005-layered-configuration.md)); setting either to false takes the
  direct path, which stays as a rollback until the local runtime is removed.
  The value is pinned in memory for that Session and never saved, so turning
  the switch off moves every Session back to the direct path at its next open.
  `meta.json` records `runtime_path`. A Host procedure that opens no Session
  has no path to pin: `session/delete` of a local Session always sends
  `app_server/catalog/delete` through the local runtime's `LocalSessionApiHost`,
  whatever the switch says.
- **Runtime per Session, saved.** The runtime that owns a Session (`local` or
  `target`) is saved as `runtime` in `meta.json` when the Session is created,
  and never changes; a Session without it is local. Only a new Session reads
  `experimental_target_runtime` (off by default); a fork, rewind, clear or
  subagent takes its source's runtime. Every later
  open follows the saved owner, read apart from the rest of `meta.json`, and is
  never retried on the other runtime. The app server drives target Sessions
  through the Session API, serving file tools, host `bash`, background
  processes, host-configured MCP servers (and the MCP Apps those configured
  servers expose), Mistral connectors, skills, hooks, and
  subagents (plain ones and the agents folders' agent types, which bind to
  their root's folder, and to their root's credential unless they run on
  another Mistral provider). Configured-server MCP App requests
  (`session/mcpApp/readResource` and `session/mcpApp/callTool`) terminate at
  the app server's configured-MCP host boundary (`TargetSessionMCP` and
  target `pre_tool_call` hooks) rather than crossing the Session API; plugin-owned
  MCP servers remain explicitly excluded from target MCP Apps (refused with
  `mcp_app_unknown_server` and emitting no `mcp_app` metadata). What target
  Sessions do not support yet (such as unsupported provider API styles)
  is refused with `NOT_IMPLEMENTED` and reason `target_runtime_unsupported`.
- **Direct calls are gaps.** On that path, a direct call to a runtime object is
  allowed only where the Session API has no procedure or field for the request.
  Each one is temporary and is removed when the procedure or field exists. Two
  narrow temporary exceptions read saved child storage directly without
  reopening or starting idle subagents:
  - Cold-resume preflight validates a running child's saved journal, snapshot,
    and Core checkpoint before counting recovery attempts via `local_store` and
    `local_saved` (`_load_and_verify_running_child_state` in
    `vibe/app_server/_target_recovery.py`, invoked only from `prepare_reopen`).
  - Resume (including when the root is resident) and closed-source fork check
    saved child `client:*` hook bindings without opening the unloaded child via
    `load_reopen_snapshot` and `load_reopen_state` (backed by `local_saved`
    storage helpers in `_read_saved_child_conflict` and
    `_verify_saved_children_without_root_lock` of
    `vibe/app_server/_target_session_store.py`).
  Both are temporary until `agents/harness/` exposes a typed non-reopening
  Session API preflight for recovery status and ordered saved hook bindings.
- **No product extension point.** Vibe-only data does not become a Session API
  extension. Data the runtime produces becomes a Session API field. The app
  server keeps its own per-Session data in its files in the Session folder
  (`meta.json`, `tool-calls.jsonl`, and a target Session's
  `host-effects.jsonl`; see [0006](0006-local-sessions.md)),
  recomputes what it can from history, and sends data that belongs to a history
  entry as optional annotations on the request that creates the entry, with the
  `vibe.*` keys `_vibe_annotations` names. The local runtime's `vibe.*`
  extension items are a stopgap for the same data. A target Session keeps no
  entry annotations yet, so there a message's display content rides whole in
  its first content block's `meta` under `vibe.userDisplayContent`, the same
  kind of stopgap until the Session API takes annotations. One exception, not a gap:
  the model and tool facts of a target Session reach the app server through
  the runtime's in-process observability interface, because the runtime runs
  in the app server's process (the "Model and tool facts" row of
  [vibe-cli-app-server-migration.md](../../../agents/harness/harness/docs/vibe-cli-app-server-migration.md)).
- **Vibe work stays in the app server.** The prompt queue, titles, Smart
  Approve, approval rules and grants, approval text, rewind's file restore and
  worktrees are app-server responsibilities, so they survive the runtime swap.
  The app server answers the runtime's approvals itself: the runtime only ever
  receives "allow once" or "deny".

## Rationale

The target runtime serves any product and only the Session API. Code that
reaches into local runtime objects, or depends on Vibe-only runtime behavior,
would block the swap or move Vibe product logic into a shared runtime. Pinning
the path per Session keeps a Session consistent while it is open; not saving it
keeps a rollback from leaving saved Sessions bound to a broken path. The
runtime, unlike the path, is saved: a Session's history lives in its runtime's
store, so the owner must survive a restart, and turning the opt-in flag off
stops new target Sessions without stranding the ones that exist.

## Agent Guidance

- Send new Session work through `SessionApiCommands` and the Session API reads
  in `_session_api_path.py`. Never add a direct runtime call for something the
  Session API already covers.
- Keep both paths working: the backend contract suite runs `both_paths` tests
  on the direct and Session API paths, and the others on the Session API path.
- Read the Session's pinned value, never the switch, after the Session opens.
- Route an existing Session by its saved `runtime`, never by
  `experimental_target_runtime`; read the flag only when a client creates a
  Session. One exception: the app server guesses it once at startup
  (`_target_preload.py`) to decide whether to import the target runtime before
  its GC freeze; a wrong guess changes cost, never a Session's runtime. Reach a
  Session's runtime through its `RuntimeHost`
  (`_runtime_host.py`), which refuses what its runtime does not support.
  Branch on `runtime_type` only where a route's own work differs by runtime,
  such as pinning a closed Session the target runtime cannot read.
- Translate Session API errors back to the runtime errors the adapter maps in
  `_session_api_commands.py`, rather than branching on the path elsewhere.
- After a change to the Session API models, refresh the local runtime's copy
  with its refresh script; never edit the copy by hand.

## Flag To User When

- A feature needs a new direct runtime call, a new `vibe.*` extension item, or a
  Session API change.
- A change makes the two paths behave differently for a client.
- A change would fall back to the other runtime, or rewrite a Session's saved
  `runtime`.
- Work would move Vibe product behavior into a runtime.
