//! The update use-case: check, cache, prompt state, and the upgrade run.

use std::process::Stdio;

use tokio::io::AsyncReadExt;
use tokio::process::Command;
use tokio::sync::watch;

use super::cache::{UpdateCache, UpdateCacheRepository};
use super::gateway::{
    default_gateway_message, Update, UpdateGateway, UpdateGatewayError, UpdateSource,
};
use super::progress::UpdateProgress;
use super::version::parse_version;
use crate::utils::tls::apply_uv_tls_trust;

/// How long a stored check stays fresh.
pub const UPDATE_CACHE_TTL_SECONDS: i64 = 24 * 60 * 60;

/// One list of uv arguments for both the shell command and the cache warm's argv.
macro_rules! uv_upgrade {
    ($($arg:literal)+) => {
        /// The uv upgrade, run through a shell by `do_update`.
        pub(super) const UV_UPGRADE_COMMAND: &str = concat!("uv" $(, " ", $arg)+);
        /// The same upgrade's arguments after `uv`, pre-run by the cache warm.
        pub(super) const UV_UPGRADE_ARGS: &[&str] = &[$($arg),+];
    };
}
uv_upgrade!("tool" "upgrade" "mistral-vibe");

/// The upgrade commands, run in order by `do_update`.
const UPDATE_COMMANDS: [&str; 2] = [UV_UPGRADE_COMMAND, "brew upgrade mistral-vibe"];

/// The package the evidence words must name, so another line of the captured
/// output cannot pose as an upgrade.
pub(super) const PROJECT_PACKAGE: &str = "mistral-vibe";

/// A newer version the gateway or the cache reports.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UpdateAvailability {
    pub latest_version: String,
    pub should_notify: bool,
}

/// A failed check with its user-facing message. The update cache's write
/// failures are never surfaced: the cache store swallows the write's error,
/// so a read-only or malformed `cache.toml` degrades to "no cache" instead
/// of failing the check.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UpdateError {
    pub message: String,
}

/// One update command's run: exit status plus the captured stdout/stderr,
/// relayed to the user after the dialog (so a "was updated" line never claims
/// an upgrade a no-op exit code never performed).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct UpdateCommandOutcome {
    pub command: String,
    pub succeeded: bool,
    pub output: String,
}

/// The user-facing message for a gateway failure.
fn describe_gateway_error(error: &UpdateGatewayError) -> String {
    error
        .user_message
        .clone()
        .unwrap_or_else(|| default_gateway_message(error.cause).to_owned())
}

/// Whether the stored check is younger than the TTL.
fn is_cache_fresh(cache: &UpdateCache, now: i64) -> bool {
    cache.stored_at_timestamp > now - UPDATE_CACHE_TTL_SECONDS
}

/// A fresh cached newer version, without
/// re-notifying. Callers have already checked the entry's manager against
/// their own (`entry_source_trusted`), so an answer another install's check
/// wrote never reaches this.
fn cached_update_if_any(cache: &UpdateCache, current_version: &str) -> Option<UpdateAvailability> {
    let latest = parse_version(&cache.latest_version)?;
    let current = parse_version(current_version)?;
    if latest <= current {
        return None;
    }
    Some(UpdateAvailability {
        latest_version: cache.latest_version.clone(),
        should_notify: false,
    })
}

/// True when a cache entry's `source` was written by the reader's own
/// manager. A missing source is a legacy entry: every historical writer
/// before the tag existed answered from PyPI, so it counts only for PyPI
/// readers — managed installs re-check rather than trust it.
pub fn entry_source_trusted(entry_source: Option<&str>, source: UpdateSource) -> bool {
    match entry_source {
        None => source == UpdateSource::Pypi,
        Some(entry) => entry == source.as_str(),
    }
}

/// The manager whose answer this entry is, when the tag still belongs to it:
/// `stored_at_timestamp` is rewritten together with `latest_version` by every
/// writer, and a writer that does not know the tag (an older version's
/// key-merge write) voids the pairing rather than let a stale tag speak for
/// its own answer. An unpaired tag reads as a legacy entry.
pub fn entry_answer_source(cache: &UpdateCache) -> Option<&str> {
    (cache.source_stored_at == Some(cache.stored_at_timestamp))
        .then_some(cache.source.as_deref())
        .flatten()
}

/// Read-modify-write that keeps the seen and dismissed fields. The entry is
/// stamped with the manager that performed the check, replacing whatever
/// install wrote the previous one. A write that cannot persist is logged,
/// never surfaced, so the check's answer survives a read-only or malformed
/// `cache.toml`.
async fn write_update_cache<R: UpdateCacheRepository>(
    repository: &R,
    version: &str,
    now: i64,
    source: UpdateSource,
) {
    let mut retrying = false;
    let result = crate::utils::cache_store::retry_on_contention(|| {
        // A timestamp tie cannot tell us which result arrived while we waited.
        let keep_tie = std::mem::replace(&mut retrying, true);
        std::future::ready(repository.modify(&mut |cache| {
            if cache.as_ref().is_some_and(|cache| {
                cache.stored_at_timestamp > now || (keep_tie && cache.stored_at_timestamp == now)
            }) {
                return None;
            }
            Some(UpdateCache {
                latest_version: version.to_owned(),
                stored_at_timestamp: now,
                seen_whats_new_version: cache
                    .as_ref()
                    .and_then(|cache| cache.seen_whats_new_version.clone()),
                dismissed_version: cache
                    .as_ref()
                    .and_then(|cache| cache.dismissed_version.clone()),
                source: Some(source.as_str().to_owned()),
                source_stored_at: Some(now),
            })
        }))
    })
    .await;
    if let Err(err) = result {
        tracing::debug!(%err, "Failed to write the update cache");
    }
}

/// A non-forced check answers from a fresh
/// cache without contacting the gateway; every contacted outcome rewrites the
/// cache, and a write that cannot persist only costs the caching, not the
/// answer.
pub async fn get_update_if_available<G: UpdateGateway, R: UpdateCacheRepository>(
    gateway: &G,
    current_version: &str,
    repository: &R,
    now: i64,
    force_check: bool,
) -> Result<Option<UpdateAvailability>, UpdateError> {
    if parse_version(current_version).is_none() {
        return Ok(None);
    }
    let source = gateway.source();
    if !force_check {
        if let Some(cache) = repository.get() {
            // A fresh entry answers only when the reading install's own
            // manager wrote it; a foreign answer (another install's check)
            // falls through to this manager's gateway and is rewritten.
            if is_cache_fresh(&cache, now)
                && entry_source_trusted(entry_answer_source(&cache), source)
            {
                return Ok(cached_update_if_any(&cache, current_version));
            }
        }
    }

    let fetched: Result<Option<Update>, UpdateGatewayError> = gateway.fetch_update().await;
    let update = match fetched {
        Ok(update) => update,
        Err(error) => {
            write_update_cache(repository, current_version, now, source).await;
            return Err(UpdateError {
                message: describe_gateway_error(&error),
            });
        }
    };
    let Some(update) = update else {
        write_update_cache(repository, current_version, now, source).await;
        return Ok(None);
    };
    let Some(latest) = parse_version(&update.latest_version) else {
        return Ok(None);
    };
    let current = parse_version(current_version);
    if current.is_some_and(|current| latest <= current) {
        write_update_cache(repository, current_version, now, source).await;
        return Ok(None);
    }
    write_update_cache(repository, &update.latest_version, now, source).await;
    Ok(Some(UpdateAvailability {
        latest_version: update.latest_version,
        should_notify: true,
    }))
}

/// The cached newer version the user
/// has not dismissed yet, with the manager that wrote it. Callers gate the
/// answer on `entry_source_trusted` with their own install's manager — the
/// startup prompt defers that check until a pending update exists at all, so
/// a quiet cache costs no manager probes.
pub fn pending_update_from_cache<R: UpdateCacheRepository>(
    repository: &R,
    current_version: &str,
) -> Option<PendingUpdate> {
    let current = parse_version(current_version)?;
    let cache = repository.get()?;
    let latest = parse_version(&cache.latest_version)?;
    if latest <= current {
        return None;
    }
    if cache.dismissed_version.as_deref() == Some(cache.latest_version.as_str()) {
        return None;
    }
    let source = entry_answer_source(&cache).map(str::to_owned);
    Some(PendingUpdate {
        latest_version: cache.latest_version,
        source,
    })
}

/// A cached pending update and the manager whose answer it is.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PendingUpdate {
    pub latest_version: String,
    pub source: Option<String>,
}

/// Cache a landed Homebrew revision as its bare release (`2.25.8+1` ->
/// `2.25.8`). The binary's version never includes the formula revision, so
/// leaving the local segment cached re-prompts on every launch while the
/// entry is still inside the TTL. A no-op for any other version, and for a
/// cache that has already moved on from this offer.
pub async fn record_revision_upgrade<R: UpdateCacheRepository>(
    repository: &R,
    latest_version: &str,
) {
    let Some(installed) = revision_base(latest_version) else {
        return;
    };
    let result = crate::utils::cache_store::retry_on_contention(|| {
        std::future::ready(repository.modify(&mut |cache| {
            let mut cache = cache?;
            if cache.latest_version != latest_version {
                return None;
            }
            cache.latest_version = installed.to_owned();
            Some(cache)
        }))
    })
    .await;
    if let Err(err) = result {
        tracing::debug!(%err, "Failed to record the installed revision");
    }
}

/// Inverse of brew's `_N` revision encoding: a single numeric local segment.
fn revision_base(version: &str) -> Option<&str> {
    let (base, revision) = version.rsplit_once('+')?;
    if base.is_empty() || base.contains('+') || revision.is_empty() {
        return None;
    }
    revision.bytes().all(|b| b.is_ascii_digit()).then_some(base)
}

/// A no-op without a stored cache. A write that cannot persist is logged
/// here, since this is the only production caller.
pub async fn mark_update_as_dismissed<R: UpdateCacheRepository>(repository: &R, version: &str) {
    let result = crate::utils::cache_store::retry_on_contention(|| {
        std::future::ready(repository.modify(&mut |cache| {
            cache.map(|cache| UpdateCache {
                dismissed_version: Some(version.to_owned()),
                ..cache
            })
        }))
    })
    .await;
    if let Err(err) = result {
        tracing::debug!(%err, "Failed to persist dismissed update");
    }
}

/// Run each update command through the shell, stdin detached and output
/// captured for the evidence match and the result line. A shell that cannot
/// spawn is logged and skipped rather than aborting the loop. Once
/// `terminate` is set, the running command is asked to stop gently and the
/// remaining ones are skipped.
pub async fn do_update(
    terminate: &watch::Receiver<bool>,
    progress: &watch::Sender<UpdateProgress>,
) -> Vec<UpdateCommandOutcome> {
    run_update_commands(UPDATE_COMMANDS, |command| {
        progress.send_if_modified(|current| current.start(command));
        let run = spawn_update_command(command.to_owned(), terminate.clone(), progress.clone());
        async move {
            let outcome = run.await;
            progress.send_if_modified(|current| current.finish(outcome.succeeded));
            outcome
        }
    })
    .await
}

/// The command loop over an injectable runner, so tests never touch real
/// package managers. Each command runs even after a failure.
pub async fn run_update_commands<F, Fut>(
    commands: [&str; 2],
    mut run: F,
) -> Vec<UpdateCommandOutcome>
where
    F: FnMut(&str) -> Fut,
    Fut: std::future::Future<Output = UpdateCommandOutcome>,
{
    let mut outcomes = Vec::with_capacity(commands.len());
    for command in commands {
        outcomes.push(run(command).await);
    }
    outcomes
}

/// True when a command's output carries positive evidence of an upgrade:
/// a line leading with `Updated mistral-vibe` (uv's success line) or, after
/// brew's `==> ` header prefix, `Upgrading mistral-vibe` — case-insensitive.
/// Requiring the verb to lead the package name rejects brew's auto-update
/// preamble (`Updated 2 taps …`, `Updated Homebrew from …`) and its no-op
/// `Not upgrading mistral-vibe`. A bare exit 0 does not count either:
/// `uv tool upgrade` exits 0 on "Nothing to upgrade" too, and claiming
/// success there reports an update that never happened.
pub fn performed_upgrade(outcome: &UpdateCommandOutcome) -> bool {
    outcome.succeeded && outcome.output.lines().any(upgrade_evidence_in_line)
}

/// One line's evidence, case-insensitive: the upgrade verb must lead the
/// package name.
fn upgrade_evidence_in_line(line: &str) -> bool {
    let line = line.trim_start().to_lowercase();
    let line = line.strip_prefix("==> ").unwrap_or(&line);
    line.starts_with(&format!("updated {PROJECT_PACKAGE}"))
        || line.starts_with(&format!("upgrading {PROJECT_PACKAGE}"))
}

/// The offer's own manager's outcome, when one ran. `do_update` runs both
/// commands, so a verdict on the offer must read its manager's outcome, not
/// another install's. `None` when the offer's manager has no command (a
/// PyPI offer), where every outcome is the only signal there is.
fn own_outcome(
    outcomes: &[UpdateCommandOutcome],
    source: UpdateSource,
) -> Option<&UpdateCommandOutcome> {
    outcomes
        .iter()
        .find(|outcome| command_source(&outcome.command) == source)
}

/// True when a command upgraded — the dialog's Updated-vs-UpdateFailed
/// answer, settled by the offer's own manager's evidence so a leftover
/// other-manager install upgrading itself cannot pass as this one.
pub fn any_command_upgraded(outcomes: &[UpdateCommandOutcome], source: UpdateSource) -> bool {
    match own_outcome(outcomes, source) {
        Some(outcome) => performed_upgrade(outcome),
        None => outcomes.iter().any(performed_upgrade),
    }
}

/// The version the evidence line says the upgrade landed on — the offer's
/// own manager's answer, which can differ from the dialog's advertised
/// latest when a lagging brew formula or a re-resolved uv constraint
/// delivered something else. `None` when no evidence line carries a
/// `-> version` tail.
pub fn upgraded_version(outcomes: &[UpdateCommandOutcome], source: UpdateSource) -> Option<String> {
    let evidence =
        |outcome: &UpdateCommandOutcome| outcome.output.lines().find_map(version_after_arrow);
    match own_outcome(outcomes, source) {
        Some(outcome) => outcome.succeeded.then(|| evidence(outcome)).flatten(),
        None => outcomes
            .iter()
            .filter(|outcome| outcome.succeeded)
            .find_map(evidence),
    }
}

/// The version token after the last `->` of one evidence line, without the
/// leading `v` uv prints. Only a token that parses as a version counts.
fn version_after_arrow(line: &str) -> Option<String> {
    if !upgrade_evidence_in_line(line) {
        return None;
    }
    let (_, tail) = line.rsplit_once("->")?;
    let token = tail.split_whitespace().next()?.trim_start_matches('v');
    parse_version(token).is_some().then(|| token.to_owned())
}

/// Why no upgrade happened: a no-op command's own summary explains the real
/// cause (nothing newer available) better than a second manager's install
/// error, so prefer it; then a failed command's reason; then the fallback.
/// The offer's own manager's reason wins over both, so a leftover install's
/// no-op cannot mask the failure of the command that matters.
pub fn not_updated_reason(outcomes: &[UpdateCommandOutcome], source: UpdateSource) -> String {
    if let Some(reason) = own_outcome(outcomes, source).and_then(output_reason) {
        return reason;
    }
    let succeeded = outcomes.iter().filter(|outcome| outcome.succeeded);
    let failed = outcomes.iter().filter(|outcome| !outcome.succeeded);
    succeeded
        .chain(failed)
        .find_map(output_reason)
        .unwrap_or_else(|| "no update command reported an upgrade".to_owned())
}

/// A manager's error block (uv's `error:` with its `cause:` lines, brew's
/// `Error:`), else its last line: download progress comes first and explains nothing.
fn output_reason(outcome: &UpdateCommandOutcome) -> Option<String> {
    let lines: Vec<&str> = outcome
        .output
        .lines()
        .filter(|line| !line.trim().is_empty())
        .collect();
    let start = lines
        .iter()
        .position(|line| line.trim_start().to_lowercase().starts_with("error"))
        .or(lines.len().checked_sub(1))?;
    Some(lines[start..].join("\n"))
}

/// The manager a command speaks for, from its command line: the offer's own
/// manager settles what a run meant, so an unrelated manager's exit 0 cannot
/// mask the failure of the command that matters.
pub fn command_source(command: &str) -> UpdateSource {
    if command.starts_with("uv ") {
        UpdateSource::Uv
    } else if command.starts_with("brew ") {
        UpdateSource::Brew
    } else {
        UpdateSource::Pypi
    }
}

/// True when a run that upgraded nothing was a no-op rather than a failure,
/// as settled by the offer's own manager: `do_update` runs both commands, so
/// the outcome of the manager whose answer the offer carries decides — its
/// exit 0 without upgrade evidence means the advertised version cannot be
/// delivered and the offer is stale. An offer without a matching command (a
/// PyPI offer has no update command) falls back to any command's exit 0:
/// with no manager to single out, that is the only no-op signal there is.
pub fn run_was_no_op(outcomes: &[UpdateCommandOutcome], source: UpdateSource) -> bool {
    match outcomes
        .iter()
        .find(|outcome| command_source(&outcome.command) == source)
    {
        Some(outcome) => outcome.succeeded,
        None => outcomes.iter().any(|outcome| outcome.succeeded),
    }
}

/// Force plain output from an update-related subprocess: the captured lines
/// are parsed for upgrade evidence (`Updated mistral-vibe …`) and for the
/// oracle's outdated-list, and ANSI escapes around the verb would defeat the
/// match. A user's `FORCE_COLOR`/`CLICOLOR_FORCE` forces uv to color even
/// into a pipe, so they are removed and `NO_COLOR` is set on top.
/// `UV_NO_PROGRESS` drops uv's `\r`-redrawn bars from the captured lines.
pub fn plain_output_env(command: &mut Command) -> &mut Command {
    command.env("NO_COLOR", "1");
    command.env("UV_NO_PROGRESS", "1");
    command.env_remove("FORCE_COLOR");
    command.env_remove("CLICOLOR_FORCE");
    crate::child_env::strip_tokio_command(command);
    command
}

/// One `sh -c` (or `cmd /C` on Windows) run with a detached stdin and its
/// stdout/stderr captured for the post-dialog relay. The pipes are drained
/// concurrently so a chatty manager cannot fill them and deadlock the wait.
/// `kill_on_drop` makes abandoning the
/// wait kill the child instead of orphaning it. `HOMEBREW_NO_AUTO_UPDATE`
/// keeps brew's tap auto-update out of the dialog: it costs seconds of wait
/// and its `Updated N taps` line is not evidence of an upgrade. When
/// `terminate` is set mid-run, the child is asked to stop gently first (see
/// `terminate_child`). Public for the units tests that exercise the
/// child's environment and cancellation.
pub async fn spawn_update_command(
    command: String,
    mut terminate: watch::Receiver<bool>,
    progress: watch::Sender<UpdateProgress>,
) -> UpdateCommandOutcome {
    // Once cancellation was requested, no further command is started. The
    // borrow also marks the current value seen, so `changed()` below fires
    // only for a termination request that arrives while this command runs.
    if *terminate.borrow_and_update() {
        return UpdateCommandOutcome {
            succeeded: false,
            output: "update cancelled".to_owned(),
            command,
        };
    }
    let shell = if cfg!(windows) {
        std::env::var_os("COMSPEC").unwrap_or_else(|| "cmd".into())
    } else {
        std::ffi::OsString::from("sh")
    };
    let mut spawned = if cfg!(windows) {
        let mut command_line = Command::new(&shell);
        command_line.args(["/C", &command]);
        command_line
    } else {
        let mut shell_command = Command::new(&shell);
        shell_command.arg("-c").arg(&command);
        shell_command
    };
    plain_output_env(&mut spawned);
    apply_uv_tls_trust(&mut spawned);
    crate::child_env::strip_tokio_command(&mut spawned);
    let child = match spawned
        .env("HOMEBREW_NO_AUTO_UPDATE", "1")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .spawn()
    {
        Ok(child) => child,
        Err(err) => {
            tracing::warn!(%err, command, "update command could not run");
            return UpdateCommandOutcome {
                succeeded: false,
                output: err.to_string(),
                command,
            };
        }
    };
    wait_update_command(command, child, &mut terminate, progress).await
}

/// Wait out one spawned update command, draining its pipes and honoring a
/// termination request: `select` between the natural exit and the terminate
/// signal, then always wait for the child so it is never orphaned. The pipe
/// readers watch the same signal, so a terminated run never waits on a pipe
/// a grandchild still holds.
async fn wait_update_command(
    command: String,
    mut child: tokio::process::Child,
    terminate: &mut watch::Receiver<bool>,
    progress: watch::Sender<UpdateProgress>,
) -> UpdateCommandOutcome {
    let stdout = crate::work::spawn_daemon(read_pipe(
        child.stdout.take(),
        terminate.clone(),
        progress.clone(),
    ));
    let stderr =
        crate::work::spawn_daemon(read_pipe(child.stderr.take(), terminate.clone(), progress));
    let status = tokio::select! {
        status = child.wait() => status,
        changed = terminate.changed() => {
            // `changed` resolves with an error once every sender is dropped:
            // nobody can request a termination then, so the command just runs
            // to its natural exit.
            if changed.is_ok() && *terminate.borrow() {
                terminate_child(&mut child).await;
            }
            child.wait().await
        }
    };
    let stdout = stdout.await.unwrap_or_default();
    let stderr = stderr.await.unwrap_or_default();
    match status {
        Ok(status) => {
            let output = combine_command_output(&stdout, &stderr);
            if !status.success() {
                tracing::warn!(%status, command, output, "update command failed");
            }
            UpdateCommandOutcome {
                succeeded: status.success(),
                output,
                command,
            }
        }
        Err(err) => {
            tracing::warn!(%err, command, "update command failed to report a status");
            UpdateCommandOutcome {
                succeeded: false,
                output: err.to_string(),
                command,
            }
        }
    }
}

/// Read one end of a captured pipe to its end. A detached reader task, so
/// the command never blocks on a full pipe while its exit status is awaited.
/// Only the direct child is signaled on termination; a grandchild that
/// inherited the pipe (a uv helper, Windows' `cmd /C`, which never execs)
/// could hold it open forever, so once termination is requested the drain is
/// bounded by `TERMINATED_PIPE_DRAIN` and whatever was read so far is kept.
async fn read_pipe<P: tokio::io::AsyncRead + Unpin>(
    pipe: Option<P>,
    mut terminate: watch::Receiver<bool>,
    progress: watch::Sender<UpdateProgress>,
) -> Vec<u8> {
    let mut buffer = Vec::new();
    let mut reported = 0;
    let Some(mut pipe) = pipe else { return buffer };
    // A fresh clone reports the current value as a change; mark it seen so
    // `changed()` only fires on a real request.
    terminate.borrow_and_update();
    let mut chunk = [0u8; 8192];
    let mut drain_deadline: Option<tokio::time::Instant> = None;
    let mut terminate_armed = true;
    loop {
        let read = match drain_deadline {
            None if terminate_armed => tokio::select! {
                read = pipe.read(&mut chunk) => Some(read),
                changed = terminate.changed() => {
                    match changed {
                        Err(_) => terminate_armed = false,
                        Ok(()) if *terminate.borrow() => {
                            drain_deadline = Some(
                                tokio::time::Instant::from_std(crate::clock::real_now()) + TERMINATED_PIPE_DRAIN,
                            );
                        }
                        Ok(()) => {}
                    }
                    continue;
                }
            },
            None => Some(pipe.read(&mut chunk).await),
            Some(deadline) => tokio::time::timeout_at(deadline, pipe.read(&mut chunk))
                .await
                .ok(),
        };
        match read {
            Some(Ok(0)) | Some(Err(_)) | None => break,
            Some(Ok(n)) => {
                let scanned = buffer.len();
                buffer.extend_from_slice(&chunk[..n]);
                report_lines(&buffer, scanned, &mut reported, &progress);
            }
        }
    }
    buffer
}

/// Feed the progress every line ending in the bytes read from `scanned` on, `\r` redraws included.
fn report_lines(
    buffer: &[u8],
    scanned: usize,
    reported: &mut usize,
    progress: &watch::Sender<UpdateProgress>,
) {
    for (end, byte) in buffer.iter().enumerate().skip(scanned) {
        if matches!(byte, b'\n' | b'\r') {
            let line = String::from_utf8_lossy(&buffer[*reported..end]);
            progress.send_if_modified(|current| current.observe(&line));
            *reported = end + 1;
        }
    }
}

/// How long a terminated command's pipes are still drained for the outcome
/// line before the read gives up on whatever holds them open.
const TERMINATED_PIPE_DRAIN: std::time::Duration = std::time::Duration::from_secs(2);

/// How long a terminated command has to exit on its own before the hard
/// kill.
const TERMINATE_GRACE_SECONDS: std::time::Duration = std::time::Duration::from_secs(2);

/// A SIGKILLed package manager can leave the tool
/// environment half-installed, so the child is asked to stop gently first —
/// SIGTERM on Unix, where uv and brew shut down cleanly — and the hard kill
/// only follows once the grace window runs out. On Windows the kill is
/// immediate (TerminateProcess).
async fn terminate_child(child: &mut tokio::process::Child) {
    #[cfg(unix)]
    {
        if let Some(pid) = child.id() {
            // SAFETY: a signal to the pid of a child this process spawned.
            unsafe { libc::kill(pid as libc::pid_t, libc::SIGTERM) };
        }
        let deadline =
            tokio::time::Instant::from_std(crate::clock::real_now()) + TERMINATE_GRACE_SECONDS;
        while tokio::time::Instant::from_std(crate::clock::real_now()) < deadline {
            if matches!(child.try_wait(), Ok(Some(_))) {
                return;
            }
            crate::clock::sleep_real(std::time::Duration::from_millis(50)).await;
        }
    }
    let _ = child.start_kill();
}

/// Interleave the captured streams the way the terminal would have shown
/// them: stdout first, then stderr, each trimmed of the trailing newline,
/// and each line reduced to its last `\r`-redrawn frame.
fn combine_command_output(stdout: &[u8], stderr: &[u8]) -> String {
    let mut text = String::new();
    for stream in [stdout, stderr] {
        let stream = String::from_utf8_lossy(stream);
        let frames: Vec<&str> = stream.trim_end().lines().map(last_frame).collect();
        let stream = frames.join("\n");
        if !stream.is_empty() {
            if !text.is_empty() {
                text.push('\n');
            }
            text.push_str(&stream);
        }
    }
    text
}

/// What a terminal leaves of a line redrawn with bare `\r`: its last frame.
fn last_frame(line: &str) -> &str {
    let line = line.trim_end_matches('\r');
    line.rsplit_once('\r').map_or(line, |(_, last)| last)
}
