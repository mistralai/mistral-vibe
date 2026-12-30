//! Find the shared server, or start it under the spawn lock, within one deadline.

use std::time::{Duration, Instant, SystemTime};

use tokio::io::BufReader;

use super::attempt::{self, Attempt};
use super::endpoint::{SharedEndpoint, SharedStream};
use super::heartbeat;
use super::hello::{HELLO_TIMEOUT, OVERLOADED};
use super::outcome::{FallbackReason, Outcome};
use super::run_dir::{self, Rendezvous, SpawnLock};
use super::spawn::{self, DetachedChild, SpawnParams, EXIT_LOST_ELECTION, EXIT_REFUSED};
use crate::clock;

/// How long a CLI waits for a server it started, or that another CLI starts.
pub const SPAWN_DEADLINE: Duration = Duration::from_secs(30);
/// After a lost election, how long the winner has to answer before one more start.
const RESPAWN_AFTER_LOSS: Duration = Duration::from_secs(2);
const POLL_FIRST: Duration = Duration::from_millis(50);
const POLL_MAX: Duration = Duration::from_millis(200);
/// The pause before the one connect retried after `overloaded`, plus up to as much again at
/// random, so the CLIs of one burst do not come back together.
const OVERLOADED_RETRY_PAUSE: Duration = Duration::from_millis(500);
/// While a server judged stuck is being replaced (by this CLI, or by the one holding the spawn
/// lock), the first hello wait. Each wait left unanswered doubles the next, up to
/// `HELLO_TIMEOUT`, so a replacement whose checks are slow still gets its answer in; a dial that
/// landed on the old, stuck server ends as soon as the replacement binds the path, whatever its
/// wait.
const STUCK_REPLACEMENT_HELLO_WAIT: Duration = Duration::from_secs(1);

/// A hello `ok`, and whether this CLI started the server.
pub struct Found {
    pub stream: BufReader<SharedStream>,
    pub spawned: bool,
}

/// What the election needs from its caller.
pub struct Election<'a> {
    /// The run directory and key: where the spawn lock is.
    pub rendezvous: &'a Rendezvous,
    /// Where the server is found: the socket, or the published pipe name.
    pub address: &'a SharedEndpoint,
    pub build: &'a str,
    pub spawn: SpawnParams<'a>,
    pub deadline: Instant,
}

/// The server's own process, while this CLI waits for it.
struct Started {
    child: DetachedChild,
    at: SystemTime,
}

/// Poll the socket; start the server once under the spawn lock (twice after a lost election).
///
/// A server answers its hello only once it serves, which may take a while after it listens. So
/// while a start is under way (this CLI's, or another CLI's under the spawn lock) the hello may
/// take until the deadline; only a server found running with no start under way gets the plain
/// hello timeout.
pub async fn find_or_start(election: &Election<'_>) -> Result<Found, FallbackReason> {
    let mut lock: Option<SpawnLock> = None;
    let mut started: Option<Started> = None;
    let mut spawns = 0;
    let mut lost_at: Option<Instant> = None;
    let mut starting = false;
    let mut replacing_stuck = false;
    let mut waiting_on_stuck = false;
    let mut stuck_wait = STUCK_REPLACEMENT_HELLO_WAIT;
    let mut retried_overloaded = false;
    // Set for the one attempt that follows the pause after `overloaded`.
    let mut after_overloaded = false;
    let mut pause = POLL_FIRST;
    let result = loop {
        // Set when the probe below finds the spawn lock held: that holder may be another CLI
        // probing a stuck server, which lets go at once, so this pass must not take the lock to
        // start a server of its own.
        let mut held_off = false;
        let retrying_overloaded = std::mem::take(&mut after_overloaded);
        // A later pass, such as the search again after an `ok` then end of stream, keeps the
        // same deadline: the plain hello timeout never outlasts it. Waiting on the replacement of
        // a server judged stuck is the one case that waits less than that: the path may still be
        // the stuck server's own socket, which accepts but never answers, until the replacement
        // rebinds it.
        let on_stuck = replacing_stuck || waiting_on_stuck;
        let wait = if on_stuck {
            stuck_wait.min(remaining(election.deadline))
        } else if starting {
            remaining(election.deadline)
        } else {
            HELLO_TIMEOUT.min(remaining(election.deadline))
        };
        let dialled = stuck::socket_identity(election.address);
        let reached = attempt::connect(election.address, election.build, wait);
        let reached = if on_stuck {
            tokio::select! {
                biased;
                reached = reached => reached,
                () = stuck::rebinding(dialled, election.address) => Attempt::Closed,
            }
        } else {
            reached.await
        };
        match reached {
            Attempt::Accepted { stream, pid } => {
                let spawned = started
                    .as_ref()
                    .is_some_and(|server| is_our_server(pid, server.child.id()));
                break Ok(Found { stream, spawned });
            }
            Attempt::Refused(error) => {
                // Its queue was full or a wait ran out: it may have room a moment later. Once
                // only, and only when the retry fits before the deadline; the refusal stands.
                if error == OVERLOADED && !retried_overloaded {
                    let retry_pause = overloaded_retry_pause();
                    if election
                        .deadline
                        .saturating_duration_since(clock::real_now())
                        > retry_pause
                    {
                        retried_overloaded = true;
                        after_overloaded = true;
                        tracing::info!(
                            pause_ms = retry_pause.as_millis() as u64,
                            "the shared app server is overloaded; retrying the connect once"
                        );
                        // A server answered: nothing to start, only to ask again.
                        clock::sleep_real(retry_pause).await;
                        continue;
                    }
                }
                break Err(FallbackReason::HelloRefused(clean(&error)));
            }
            Attempt::WrongOwner => break Err(FallbackReason::WrongOwner),
            // The server is busy, not stuck: its queue still holds the retried hello when the
            // wait, cut short by the deadline, ends. A full hello timeout is past a busy
            // server's worst answer: that one is stuck, and gets the usual no-answer path. The
            // short wait on a stuck server's replacement is not the deadline cutting it short, so
            // it never means overloaded.
            Attempt::NoAnswer if retrying_overloaded && wait < HELLO_TIMEOUT && !on_stuck => {
                break Err(FallbackReason::HelloRefused(OVERLOADED.into()))
            }
            Attempt::NoAnswer if !starting => {
                match run_dir::try_spawn_lock(&election.rendezvous.spawn_lock()) {
                    // Another CLI is starting this server: wait for it as for one's own.
                    Ok(None) => {
                        starting = true;
                        held_off = true;
                        waiting_on_stuck = heartbeat::endpoint_is_stuck(election.address);
                    }
                    // Nobody is starting it: it was running already, and is stuck.
                    Ok(Some(held)) => {
                        if stuck::may_replace(election) {
                            lock = Some(held);
                            replacing_stuck = true;
                        } else if stuck::rebound(dialled, election.address) {
                            drop(held);
                            held_off = true;
                        } else {
                            break Err(FallbackReason::NotResponding);
                        }
                    }
                    Err(error) => break Err(FallbackReason::RunDirRejected(error.to_string())),
                }
            }
            Attempt::NoAnswer if on_stuck => stuck_wait = (stuck_wait * 2).min(HELLO_TIMEOUT),
            Attempt::NoAnswer | Attempt::NoServer | Attempt::Closed => {}
        }
        if let Some(server) = started.as_mut() {
            match server.child.try_wait() {
                Ok(None) => {}
                Ok(Some(status)) if status.code() == Some(EXIT_LOST_ELECTION) => {
                    if replacing_stuck {
                        tracing::warn!(
                            pid = server.child.id(),
                            "the replacement for a stuck shared app server exited before \
                             serving; retrying"
                        );
                    }
                    lost_at = Some(clock::real_now());
                    started = None;
                }
                Ok(Some(status)) if status.code() == Some(EXIT_REFUSED) => {
                    let reason = spawn::refusal_reason(
                        election.spawn.vibe_home,
                        election.build,
                        server.child.id(),
                        server.at,
                    );
                    break Err(FallbackReason::Refused(reason));
                }
                Ok(Some(status)) => break Err(FallbackReason::ServerExited(status.code())),
                Err(_) => started = None,
            }
        }
        // Before any start: a server started after the deadline would be left behind unused.
        if clock::real_now() >= election.deadline {
            break Err(FallbackReason::NotResponding);
        }
        if started.is_none() && !held_off && may_start(spawns, lost_at) {
            if lock.is_none() {
                lock = match run_dir::try_spawn_lock(&election.rendezvous.spawn_lock()) {
                    Ok(lock) => lock,
                    Err(error) => break Err(FallbackReason::RunDirRejected(error.to_string())),
                };
            }
            starting = true;
            if lock.is_some() {
                let at = SystemTime::now();
                match spawn::spawn_replacing(&election.spawn, stuck::replace_after(replacing_stuck))
                {
                    Ok(child) => {
                        tracing::info!(
                            pid = child.id(),
                            build = election.build,
                            "started the shared app server"
                        );
                        started = Some(Started { child, at });
                        spawns += 1;
                    }
                    Err(error) => break Err(spawn::spawn_failure(&error)),
                }
            }
        }
        clock::sleep_real(pause).await;
        pause = (pause * 2).min(POLL_MAX);
    };
    // Never waited on beyond this point: it outlives this CLI.
    if let Some(server) = started {
        spawn::reap_in_background(server.child);
    }
    result
}

/// `OVERLOADED_RETRY_PAUSE`, plus up to as much again at random.
fn overloaded_retry_pause() -> Duration {
    let mut byte = [0u8; 1];
    if getrandom::fill(&mut byte).is_err() {
        // No randomness: the CLIs' own pids still spread them.
        byte[0] = std::process::id() as u8;
    }
    OVERLOADED_RETRY_PAUSE + OVERLOADED_RETRY_PAUSE.mul_f64(f64::from(byte[0]) / 255.0)
}

/// The time left before `deadline`, and never so little that a ready server cannot answer.
fn remaining(deadline: Instant) -> Duration {
    deadline
        .saturating_duration_since(clock::real_now())
        .max(POLL_MAX)
}

/// Most parents between the answering server and this CLI's child; the chains are in the tests.
const LAUNCHER_DEPTH: usize = 4;

/// Whether the server that answered with `pid` is the child this CLI started, or runs under it
/// through launchers.
fn is_our_server(pid: Option<u32>, child: u32) -> bool {
    pid.is_some_and(|pid| descends_from(pid, child, LAUNCHER_DEPTH, parent_pid))
}

/// Whether `ancestor` is `pid` or one of its first `depth` parents, as `parent_of` tells them.
pub fn descends_from(
    pid: u32,
    ancestor: u32,
    depth: usize,
    parent_of: impl Fn(u32) -> Option<u32>,
) -> bool {
    let mut current = pid;
    for _ in 0..=depth {
        if current == ancestor {
            return true;
        }
        match parent_of(current) {
            // Pid 0 (Windows' idle process, or no parent) ends the walk.
            Some(parent) if parent != 0 && parent != current => current = parent,
            _ => return false,
        }
    }
    false
}

#[cfg(windows)]
pub fn parent_pid(pid: u32) -> Option<u32> {
    super::win::parent_pid(pid)
}

#[cfg(target_os = "macos")]
pub fn parent_pid(pid: u32) -> Option<u32> {
    // SAFETY: a zeroed plain-data struct, filled by the kernel up to `size` bytes.
    let mut info: libc::proc_bsdinfo = unsafe { std::mem::zeroed() };
    let size = std::mem::size_of::<libc::proc_bsdinfo>() as libc::c_int;
    // SAFETY: `info` is valid for `size` bytes.
    let filled = unsafe {
        libc::proc_pidinfo(
            pid as libc::c_int,
            libc::PROC_PIDTBSDINFO,
            0,
            (&mut info as *mut libc::proc_bsdinfo).cast(),
            size,
        )
    };
    (filled == size).then_some(info.pbi_ppid)
}

#[cfg(all(unix, not(target_os = "macos")))]
pub fn parent_pid(pid: u32) -> Option<u32> {
    // `pid (comm) state ppid ...`; `comm` may hold spaces and parentheses.
    let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
    let after_comm = stat.get(stat.rfind(')')? + 1..)?;
    after_comm.split_whitespace().nth(1)?.parse().ok()
}

/// The first start, then one more only once the winner of a lost election stayed silent.
fn may_start(spawns: u32, lost_at: Option<Instant>) -> bool {
    match (spawns, lost_at) {
        (0, _) => true,
        (1, Some(lost)) => clock::real_now().duration_since(lost) >= RESPAWN_AFTER_LOSS,
        _ => false,
    }
}

/// A server-sent string, shown and logged: printable and bounded.
pub fn clean(text: &str) -> String {
    super::report::printable(text).chars().take(120).collect()
}

pub fn outcome(found: &Found) -> Outcome {
    if found.spawned {
        Outcome::Spawned
    } else {
        Outcome::Connected
    }
}

mod stuck;

// POSIX only: it prepares a socket run dir under `/tmp`.
#[cfg(all(test, unix))]
mod tests;
