# 0006 Local Sessions

## Decision

Execution restoration uses Runtime-private durable state. Public snapshots and
events are projections, never restore formats. The prompt queue belongs to
the app server (see [0020](0020-runtime-access-through-the-session-api.md)), not to
a Runtime. It is kept while the Session is open: closing the Session, or
stopping the process, drops it. Queued prompts are not part of execution
restoration.

Compaction preserves session identity and the complete public transcript,
appending a checkpoint while replacing model context. Rewind explicitly
chooses a new fork that preserves the source, or in-place history truncation.
Never infer destructive rewind from an omitted option. File restoration is a
separate choice. Metadata replacement remains atomic.

The app server keeps its own per-Session data in its files in a Unified
Session's folder, next to the runtime's: `meta.json` for small per-Session
values, `tool-calls.jsonl` for data per tool call, one appended line each,
keyed by `(session_id, tool_call_id)`, and, for a target Session, whose runtime
keeps none, `host-effects.jsonl` for the transcript rows the app server
authors. One module, `_session_data_store`, writes them under a short
cross-process file lock taken from a fixed pool in the store root (never adding
a lock file inside each Session's folder) that depends on no runtime.
`meta.json` is compatible both ways between builds sharing a store: a write
starts from the file on disk and replaces only the top-level fields its caller
changed, so a field, value or subfield this build does not know is kept; an
invalid field or list item is dropped alone from what this build reads (and an
invalid list item is dropped from the file when a caller rewrites that list, as
the artifact service does for `artifacts`); and a
file it cannot use (not a JSON object, or a required field missing or invalid)
is set aside as `meta.json.unreadable-<timestamp>` before a new one is written,
never overwritten. A fork writes a new file and copies the tool-call records
its history keeps; a delete removes the app server's files; an in-place rewind
leaves them, except `host-effects.jsonl`, which drops the rows the rewind cuts,
as the runtime cuts its history, and keeps every other line as written. A
target Session's fork copies, as written, the host effect lines of the history
it keeps: the rows of the Turns it copies, and the rows of no Turn recorded
before its last Turn ended. The runtime's fork drops the context waiting for a
next Turn, so the fork does not show it either.

Historical Vibe 2.0+ folders (`meta.json`, `messages.jsonl`) import validated
committed history into an independent Unified session with provenance. The
importer never executes stored tools, restores source checkpoints or modifies
the source. Vibe 1.x single-JSON sessions are unsupported.

## Rationale

Explicit durability and destructive choices protect history while allowing
private recovery formats to evolve independently of client projections.

## Agent Guidance

- Define feature-state behavior for resume, fork, rewind and cleanup.
- Preserve source history on import and fork.
- Test durable recovery through session operations, including failure paths.
- Keep ordinary history writes append-friendly outside explicit truncation.
- Write a Unified Session's `meta.json`, `tool-calls.jsonl` and
  `host-effects.jsonl` only through
  `_session_data_store`, and read them through it in new code. Give every new
  `meta.json` field a value for "absent" and its fork rule, and never write a
  new optional field as null where an older build expects a value.

## Flag To User When

- A change breaks supported resume/import or silently discards history.
- A change makes an older or newer build lose a `meta.json` field it did not
  write, or makes `meta.json` unreadable to a released build.
- Compaction changes identity or rewrites earlier public transcript entries.
- Recovery would promise exactly-once external effects beyond its guarantees.
