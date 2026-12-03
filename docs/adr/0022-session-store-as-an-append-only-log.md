# 0022 The session store becomes an append-only log, read one release before it is written

- Status: Accepted (reader); the writer follows in a later release
- Supersedes: none
- Related: [0006](./0006-local-sessions.md); harness ADRs
  [0016](../../../agents/harness/harness/docs/ADRs/0016-projection-delta-journal-records.md) and
  [0019](../../../agents/harness/harness/docs/ADRs/0019-persisted-shapes-are-compatible-both-ways.md)

## Context

A Unified session is a generation (`CURRENT`, a manifest, a checkpoint, the
runtime and projection states, pool chunks) plus a journal that is folded
into a new generation at every turn end, idle settle and configuration change.
On a busy machine, generation writes and chunk writes outweigh the journal
itself, and every journal record is fsynced. Most of those bytes rewrite what
the previous generation already held.

Several builds share one store (harness ADR 0019), so a new layout must be readable by
every build that may meet it before any build writes it.

## Decision

A session may be kept as an append-only log.

- `CURRENT` says so with `layout: "log"` and `store_format_minor` 12. It is
  written once, when the log starts, and names no generation.
- The records live in `logs/<first sequence:016>-<log id>.jsonl`, one per
  line, in the journal's encoding. A line counts once its `\n` is on disk. The
  current log is the newest one, by first sequence.
- Every journal record type keeps its meaning. A log adds `log_header`
  (identity, and a fork or continuation parent), `checkpoint`, and `turn`, a
  marker only an index reads, which a resume skips. Anything that changes the
  session goes through journal records or a checkpoint, never through a
  record a reader may skip.
- A `checkpoint` is a generation published by appending. Its documents are
  content-addressed and written once under `documents/`, and its history
  stays in `chunks/`. Its sequence is the generation's snapshot sequence, and
  the records after it are its journal. Every log starts with `log_header`,
  then a `checkpoint`, so a resume never reads an older log.
- A rewind is a checkpoint of the rewound state with a `cutoff_sequence`: the
  records between the cutoff and the checkpoint stay in the log and no longer
  count, and the checkpoint alone already says so to a reader.
- A writer puts a checkpoint's documents and chunks on disk before its line,
  and publishes a new log by renaming it into `logs/` once its header and
  first checkpoint are on disk. A sealed log may be compressed
  (`.jsonl.gz`); a reader lists plain logs only.
- A resume reads the current log backward to its newest checkpoint, then
  replays the records after it. A checkpoint whose documents or chunks are
  missing, or a current log without a checkpoint, makes the store invalid, as
  a missing record does: no older checkpoint or log stands in for it.
- Integrity rests on each record's own digest and on contiguous sequences.
  Log records carry `previous_record_sha256: null`: a chain cannot step over a
  torn line that a later writer ended with `\n`, and a missing record already
  shows as a sequence gap. A line whose digest does not verify is such a torn
  write and is skipped.
- A record type the reader does not know needs a newer reader. Only the
  newest record can be lost unseen; a reader logs every line it skips.
- `CURRENT`, `logs/`, `documents/` and `chunks/` belong to the log's writer.
  The session folder's other files (`meta.json`, scheduled loops,
  `owner.json`, listing summaries, the history index, attachments) stay
  outside it, and any build may write them, as today. A rename is refused all
  the same: the title is session state, kept in the log.

Rollout runs over two releases:

- **N, the reader.** A build reads a log session, lists it, pages its history
  and forks it into a generation-layout session. It never writes a log
  session: resume, rename, delete and every store write are refused with
  `store_requires_newer_writer`, and the host reports that reason on list and
  read, so clients show the session read-only and read it without resuming
  it. A fork restores Core from the checkpoint and the records after it, in
  memory, and writes the new session in the generation layout; when the newer
  build left a turn running, the fork ends before that turn, since nothing
  here may settle it. The shared
  catalogue document leaves log sessions out, because an older build drops
  that whole document when one entry fails to validate.
- **N+1, the writer.** It writes logs for new sessions and migrates an
  existing session on its first write, only once N has shipped. It starts or
  migrates a log only while it holds the session's lease: N trusts a session
  it holds to stay in the generation layout.

## Consequences

- Builds before N refuse a log session with `store_requires_newer_reader`
  and leave it out of their listings, as they would any newer minor.
- N meets log sessions once an N+1 build has written them: after a
  downgrade, or when a newer CLI or Desktop shares the Vibe home with it, in
  which case the newer process may also hold the session's lease. Either way
  the session is read-only in N, and forking continues it in the generation
  layout.
- Harness ADR 0019's "integrity rests on the digest chain" holds for generation stores
  only; a log replaces the chain with per-record digests and sequences.
