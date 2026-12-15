# 0019 Process Services

## Decision

State one OS process shares across all its channels and sessions lives on a
service held by `ProcessServices` (`vibe/app_server/_process_services.py`),
never in a module global and never on `HarnessProcess`.

- An entry point (`stdio`, `local`) builds `ProcessServices` once with
  `ProcessServices.create()`, passes it to every `HarnessProcess` it builds,
  and closes it when it stops. A multiplexed server builds one `HarnessProcess`
  per channel; they all get the same services.
- The parameter is required: no class builds its own services as a fallback.
  A component takes the one service it uses, not the whole container
  (ADR 0018).
- A pure function of its arguments, or of what is fixed for the process (the
  OS version, the files shipped with Vibe, the roots resolved at start such as
  the Vibe home), may be memoized in its module with a bounded `lru_cache`.
  What a link points to below those roots can change while the process runs,
  so it is resolved on each use.
- One exception: the API keys setup keeps (the keys it holds, what it saved
  for child processes, and the parsed `$VIBE_HOME/.env`) are a process-wide
  singleton, `_keys` in `vibe/utils/api_keys.py`, made when the module is
  imported and reached only through that module's functions, not a
  `ProcessServices` service. About twenty resolvers in `vibe/core` and
  `vibe/setup` read them, and those modules also serve `vibe-acp`, which has
  no `ProcessServices`.
  The state is process-wide by nature: the process's own credentials and the
  one `.env` of its Vibe home. It is one object behind one lock, held in a
  plain module slot rather than a ContextVar so plain threads read it too.
  The autouse `_process_api_keys` fixture gives each test a fresh one.
- Process-startup CLI flag exception: `vibe/core/config/_external_monitoring.py`
  holds `_disabled`, set once in `stdio.main()` from
  `--disable-external-monitoring` or `VIBE_DISABLE_EXTERNAL_MONITORING` for the
  lifetime of the OS process and read by `vibe/core` config/telemetry/experiment
  helpers that have no `ProcessServices`. The autouse
  `_reset_external_monitoring_disabled` fixture in `tests/conftest.py` resets
  it before and after each test.

A read that must never be served old (the account, the caller's identity, the
registry skills listing) is not a remote value: no copy on disk, no background
refresh, and no backoff, since the next caller asks again after a failure. A
service shares it through a `KeyedCache` (`vibe/core/utils/keyed_cache.py`):
one fetch per key, kept a few seconds or, for the identity, as long as the
credential revision it was read with, run in a context of its own, and each
caller raises its own copy of a failure, as with a `RemoteCache`.

A remote value refreshed for everyone (the org config, the connector catalog,
experiments and the model catalog) follows one path:

1. **Held by a service** in a `RemoteCache` (`vibe/core/utils/remote_cache.py`):
   served at once, refreshed in the background once old, one fetch per key,
   backoff after a failure, a copy on disk shared across processes. The
   backoff is the only memory of a failure: a session that waits for a value
   none holds (a session start for the org config, a first turn or a model
   pick for the eval and the catalog) finds a failed fetch over until its
   retry is due, then waits for the retry within its own cap, and joins a
   fetch still running past another session's cap. Within a session, every
   wait on one eval or catalog fetch ends at that fetch's cap, counted from
   when it started (`BackgroundFetch`, `vibe/core/utils/fetch_wait.py`).
2. **Followed by each session** with a `RemoteFollower`
   (`_remote_follower.py`). It only tells whether the value held differs from
   the one the session's config was last built from. It applies nothing.
3. **Committed at the session's turn boundary**, through one step
   (`DeferredConfiguration.commit`) that changes nothing the session reads
   until Core runs it. The value is loaded into a copy of the session's config
   as a config input (the org config into the copy's admin layer, with the
   mode it leaves; the model catalog into the copy's catalog layer; a value
   that is not config, like the connector catalog, feeds the step that
   resolves it). What that copy derives is pushed to Core,
   and only then is it installed on the shared config, recorded on the
   context, and published to the user.
   - Refused, by the preflight or by Core: nothing was installed, so there is
     nothing to undo. The refusal is recorded on the context, so no session on
     it (`/clear`, rewind) tries the value again until it changes or `/reload`.
   - Displaced by a turn that started first: nothing was installed either, and
     the value stays due for that turn's boundary.

   A session no turn runs does not wait for a boundary: as soon as the
   process holds a changed org config or catalog, and before a `config/read`
   answers, it loads the remote values as its boundary would, so a client
   shows what the session runs before the user types. A session that opened
   without a copy (its fetch failed or outlasted the wait) takes the next one
   held as a change and, for the org config, its `config/read` fetches one
   once a failed fetch may be retried.
4. **Followed by everything else**: once Core runs the value, MCP servers and
   connectors follow the config (`_converge_integrations`), at the boundary,
   before a reserved turn is promoted, or once a session no turn runs loaded
   an org config. A failure there leaves them due.

The org config is old after 10 minutes to a turn, and after 1 minute to a
session start and a `config/read` (`ORG_CONFIG_OPEN_REFRESH_AFTER_S`): both
follow a user's action, so an admin's change reaches a session opened a
minute later, while sessions opened in a burst share one fetch.

A running turn keeps the config it started with. `/reload` reloads the local
files, refreshes the remote values, then converges at once. An org config the
session refuses is reported as a notice, as at a session start, and the other
values still load.

A session's mode is chosen when it is built. A `default_agent` that arrives
later (an eval that lands after the session opened, an org config refreshed
since) applies from the next session: the org config only moves a running
session off a mode it disables, since switching modes under a user who may
already be typing changes what runs without asking. A session start waits for
the org config only within its cap, so an org default also arrives late when
the org config is refreshed mid-session, or failed or was slow at the start.

The GrowthBook eval (`ExperimentsService`) is held in a `RemoteCache` too, with
its own copy on disk (`experiment_held_eval_cache.json`: the response with the
attributes and plan telemetry segments it by). A session loads the eval held
for its account and client once, after it opens, and its config variants take
steps 2 and 3 from the eval its context holds, not from the service: they
change only when another session on the context settles that eval, or when a
worktree move rebuilds the context from the copy on disk. A refresh therefore
reaches the sessions opened after it and a session that moves, and a session
loads no variants as they land.

The model catalog (`ModelCatalogService`) takes steps 1 to 3, one catalog per
account and endpoint with its own copy on disk (`model_catalog_cache.json`).
A session opens on the catalog held, from memory or disk with no request,
and waits, within its cap, only for an account never fetched on this machine.
A catalog that arrives after the session opened (a retry after a failure, an
account known only later, the eval or an org config turning it on) follows
steps 1 to 3 like the org config: the session's next boundary or `config/read`
starts its fetch, and the first one after it lands loads it. As for a late
eval, neither a turn nor a model pick waits for it: only the fetch the session
opened with holds them. A `/reload` waits for it, within its cap.
A session whose model is pinned keeps it: a refreshed catalog that retires the
pinned model is refused for that session, which says so once (one that renames
it, keeping the old name as an alias, is loaded). A session pins the model it
runs when a turn starts, so this applies to every session that has run a turn.
A catalog fetched while a CLI OIDC sign-in changed the account is neither held
nor written.
A plan upgrade unlocks models, so a catalog is old after 30 seconds rather
than 10 minutes to a session running a model it locks and to a model picker
showing an upsell. A session on a runnable model keeps the 10 minutes, though
every plan below the top one lists locked models. A catalog that changes
publishes `config/changed`, as does a session that loads a new one. Three
paths refresh a catalog, each in the process that holds it:

- a `config/read` (the model picker, which a client re-reads as the user
  returns to it) refreshes an old catalog in the background;
- a `config/read` with `refreshModelCatalog` (the picker opening), when the
  catalog locks a model, fetches it right away whatever its age and waits
  for the fetch, so a user back from upgrading their plan sees the unlocked
  models;
- a turn on a locked model refreshes an old catalog and waits up to 2 seconds
  for it before it is refused.

A session with no turn running loads a changed catalog as it lands, and the
held catalog on its next `config/read` or turn. Loading the held catalog never
fetches.

MCP tool descriptors take steps 1 and 4 only. `MCPDiscoveryService` holds the
process's Harness `MCPDiscoveryFlights`, which every session's MCP runtime
discovers through: one discovery per server and credential, shared by every
session that would send it, and a backoff for that server and credential after
a failure, so an unreachable server is asked once rather than by every session
that opens. Each session keeps its own copy of the descriptors over the
on-disk cache, which is what sessions and processes share; a background
refresh takes a copy another session has just written there, so a server is
refreshed once. It is not a `RemoteCache`, because the fetch runs over the
session's own connections and credential (a stdio server lives in the
session's pool), so the flights share the request instead of making it. A
refreshed copy reaches the sessions opened after it; a running session keeps
the descriptors it opened with, apart from its own refresh.

## Rationale

A module global is shared by every channel but hides its lifetime and leaks
between tests; state on `HarnessProcess` is per channel, so a multiplexed
server fetched and cached the same remote value once per connection. One
container built at the entry point makes both explicit: what is shared, and
who creates and closes it.

Applying each remote value by writing it into the shared config first meant a
hand-written rollback for every failure and every interleaving with turns,
`/clear`, worktree moves, MCP and the other values. Building it on a copy and
installing it only once Core runs it leaves nothing to roll back.

## Agent Guidance

- Add a process-wide service as a field of `ProcessServices` and in
  `create()`/`close()`; reach it through the context or the component that
  needs it.
- Add a remote value as: a service built on `RemoteValueService`
  (`_remote_value_service.py`, which holds the `RemoteCache` and the copy on
  disk, and drops a value fetched across a sign-in to another account; the
  connector catalog, whose key may name no account yet, keeps its own), a
  `RemoteFollower` on the session, and these pieces, modelled on the org
  config's:
  - one method that answers the follower the session follows now, the only
    place it is read (`_org_config_follower`; the catalog's,
    `_model_catalog_following`, answers its key too);
  - a `_due_x` that answers the follower when a value is due;
  - a `_commit_x` that builds the value into a copy of the session's config,
    on that value's layer alone (`_candidate_on_layer`), and commits it
    through `_commit_value` (which calls `DeferredConfiguration.commit`);
  - a loader called from `_load_remote_values` that passes `_due_x` and a
    commit step (`_runs_already`, then `_commit_x`) to `_load_due_value`;
    also from `_load_idle_remote_values` when a client must show the value
    before the user types, as for the org config and the catalog.

  Then follow these rules:
  - Never write the shared config before the push lands, and keep nothing to
    restore.
  - A session records the remote values it runs only from the derivation it
    handed to Core (`RemoteValuesRun`), never from the shared config, which
    other sessions change meanwhile. While an install rebuilds the shared
    config, `_installing_remote_value` (which `_install_layer_value` wraps)
    holds the values the shared config was built from.
  - Record a value the config cannot be built from on the context
    (`RefusedValueSlot`), so `/clear` and rewind skip it. It stays due until
    a session runs it and clears it. A refusal Core makes for one session's
    own state stays on that session.
  - Do not reconfigure MCP or connectors from the loader:
    `_converge_integrations` does.
- Background work that runs Python for long (a walk over every worktree or
  session on disk) is a job of the `background` worker process
  (`_background_worker.py`), not a thread: a thread holds the GIL every
  session of a multiplexed server shares. Add a job set (`{name: Job}`) and
  register it with `add_jobs`, as `WorktreeHousekeeping` does.
- In tests, take the `process_services` fixture (with `org_server` for the
  managed-config endpoint) instead of patching module functions, and cross a
  boundary with `_settle_configuration`.

## Flag To User When

- A change needs process-wide state outside `ProcessServices`.
- A service must be closed before a channel's sessions, or depends on one
  channel's state.
- A remote value must reach a turn already running.
