//! `vibe stop`: drain each shared app server through hello `stop`, after confirmation when a
//! session is in a turn; `--force` also ends the process of a server that does not answer.

use std::io::{self, Write};
use std::time::Duration;

use super::endpoint::ask_registered;
use super::hello::{HelloAnswer, HelloFailure, HelloRequest, Intent, SharedSession};
use super::registry::{lock_state, shared_servers, LockState, SharedServerEntry};
use super::report::{
    check_failed, check_timed_out, endpoint_closed, not_answering, not_taking_connections, now_ms,
    refusal, resume_line, server_name, session_line, too_busy, unreadable_line, FORCE_HINT,
};
use super::status::Scope;
use super::terminate::{terminate, wait_until_free};

#[derive(Clone, Copy, Debug, Default)]
pub struct StopOptions {
    /// Stop sessions in a turn without asking.
    pub yes: bool,
    /// As `yes`, and end the process of a server that does not answer.
    pub force: bool,
}

#[derive(Clone, Copy, Debug)]
pub struct StopTimings {
    /// How long a stopping server may take to exit.
    pub exit: Duration,
    /// How long `--force` waits after SIGTERM before SIGKILL.
    pub term: Duration,
    /// How long `--force` waits after SIGKILL. On Windows it waits `term + kill` after
    /// `TerminateProcess`.
    pub kill: Duration,
}

impl Default for StopTimings {
    fn default() -> Self {
        Self {
            exit: Duration::from_secs(15),
            term: Duration::from_secs(10),
            kill: Duration::from_secs(5),
        }
    }
}

/// Whether the user agrees to stop sessions in a turn, already listed.
pub type Confirm<'a> = &'a mut dyn FnMut(&[SharedSession]) -> bool;

/// Stop every shared server; true when each one stopped. A registration that cannot be read is
/// named and makes it false: its server, if any, was not stopped.
pub async fn stop(
    scope: &Scope,
    options: StopOptions,
    timings: StopTimings,
    confirm: Confirm<'_>,
    out: &mut dyn Write,
) -> io::Result<bool> {
    let registry = shared_servers(&scope.registry, &scope.host)?;
    if !registry.any() {
        writeln!(out, "No shared app server is running.")?;
        return Ok(true);
    }
    let mut stopped = true;
    for entry in &registry.servers {
        stopped &= stop_one(entry, scope, options, timings, &mut *confirm, out).await?;
    }
    for unreadable in &registry.unreadable {
        writeln!(out, "{}", unreadable_line(unreadable))?;
    }
    Ok(stopped && registry.unreadable.is_empty())
}

async fn stop_one(
    entry: &SharedServerEntry,
    scope: &Scope,
    options: StopOptions,
    timings: StopTimings,
    confirm: Confirm<'_>,
    out: &mut dyn Write,
) -> io::Result<bool> {
    let mut request = HelloRequest::new(Intent::Stop, scope.build.as_str());
    request.force = options.yes || options.force;
    // The sessions in a turn the stop ends, from the server's last list of them.
    let mut turns: Vec<SharedSession> = Vec::new();
    // At most two hellos: a busy answer is confirmed once, then asked again with `force`.
    let answer = loop {
        let answer = match ask_or_end(entry, &request, options, timings, out).await? {
            Asked::Answer(answer) => answer,
            Asked::Ended(gone) => return finish(gone, &turns, out),
        };
        if !is_busy(&answer) || request.force {
            break answer;
        }
        writeln!(out, "{} has sessions in a turn:", server_name(entry))?;
        for session in &answer.sessions {
            writeln!(out, "{}", session_line(session))?;
        }
        // The question goes to stderr: the list must show before it, even when stdout is piped.
        out.flush()?;
        if !confirm(&answer.sessions) {
            writeln!(
                out,
                "Left it running. `vibe stop --yes` stops it; the turns can be resumed."
            )?;
            return Ok(false);
        }
        turns = answer.sessions;
        request.force = true;
    };
    let name = server_name(entry);
    if too_busy(&answer) {
        // Not a refusal of this CLI: it may get through a moment later.
        writeln!(
            out,
            "{name} is too busy to check this CLI right now (too many connections waiting to be \
             checked), so it did not stop. Run `vibe stop` again in a moment."
        )?;
        return Ok(false);
    }
    if check_failed(&answer) {
        // It answered: `--force` ends only a server that does not.
        writeln!(
            out,
            "{name} failed while checking this CLI, a bug in the server (see vibe.log), so it \
             did not stop."
        )?;
        return Ok(false);
    }
    if check_timed_out(&answer) {
        // It answered: `--force` ends only a server that does not.
        writeln!(
            out,
            "{name} took too long to check this CLI (see vibe.log), so it did not stop. Run \
             `vibe stop` again in a moment."
        )?;
        return Ok(false);
    }
    if !answer.ok {
        writeln!(out, "{name} refused to stop ({}).", refusal(&answer))?;
        return Ok(false);
    }
    // The answer lists the turns the stop ends; one that finished after the busy answer is
    // not in it and has nothing to resume.
    turns = answer.sessions;
    let gone = if wait_until_free(&entry.lock, timings.exit).await {
        writeln!(out, "Stopped. {name} has exited.")?;
        true
    } else if options.force {
        // It took the stop but did not exit (a drain that hangs): end it as one that does not
        // answer, through its lock.
        writeln!(out, "{name} accepted the stop but has not exited.")?;
        terminate(entry, timings, out).await?
    } else {
        writeln!(out, "{name} is still stopping. {FORCE_HINT}")?;
        false
    };
    // It answered that it stops them: they are resumable once it is done.
    write_resume_lines(&turns, out)?;
    Ok(gone)
}

enum Asked {
    Answer(HelloAnswer),
    Ended(bool),
}

/// Ask the server; when it gives no answer, say why, wait for a server that is stopping, and
/// with `--force` end one that is not.
async fn ask_or_end(
    entry: &SharedServerEntry,
    request: &HelloRequest,
    options: StopOptions,
    timings: StopTimings,
    out: &mut dyn Write,
) -> io::Result<Asked> {
    let mut failure = match ask_registered(&entry.endpoint, entry.pid, request).await {
        Ok(answer) => return Ok(Asked::Answer(answer)),
        Err(failure) => failure,
    };
    if endpoint_closed(&failure) {
        writeln!(out, "{}", not_taking_connections(entry, &failure, now_ms()))?;
        if wait_until_free(&entry.lock, timings.exit).await {
            writeln!(out, "{} has exited.", server_name(entry))?;
            return Ok(Asked::Ended(true));
        }
        // Still running: it was starting, or it took a client back and bound its socket again.
        // What follows goes by this second hello, and by the lock once it failed.
        failure = match ask_registered(&entry.endpoint, entry.pid, request).await {
            Ok(answer) => return Ok(Asked::Answer(answer)),
            Err(failure) => failure,
        };
        if matches!(lock_state(&entry.lock), LockState::Free) {
            writeln!(out, "{} has exited.", server_name(entry))?;
            return Ok(Asked::Ended(true));
        }
        if !endpoint_closed(&failure) {
            writeln!(out, "{}", not_answering(entry, &failure))?;
        }
    } else {
        writeln!(out, "{}", not_answering(entry, &failure))?;
    }
    if matches!(failure, HelloFailure::OtherUser(_)) {
        writeln!(out, "Not signalling it: it runs as another user.")?;
        return Ok(Asked::Ended(false));
    }
    if matches!(failure, HelloFailure::NotOurServer(_)) {
        writeln!(out, "Not ending it: it is not this user's server.")?;
        return Ok(Asked::Ended(false));
    }
    if !options.force {
        writeln!(out, "{FORCE_HINT}")?;
        return Ok(Asked::Ended(false));
    }
    Ok(Asked::Ended(terminate(entry, timings, out).await?))
}

/// The resume lines of the turns a server that is gone stopped.
fn finish(gone: bool, turns: &[SharedSession], out: &mut dyn Write) -> io::Result<bool> {
    if gone {
        write_resume_lines(turns, out)?;
    }
    Ok(gone)
}

fn is_busy(answer: &HelloAnswer) -> bool {
    !answer.ok && answer.error.as_deref() == Some("busy")
}

/// D9: a stopped turn is resumable.
fn write_resume_lines(sessions: &[SharedSession], out: &mut dyn Write) -> io::Result<()> {
    if sessions.is_empty() {
        return Ok(());
    }
    writeln!(out, "Its turns were stopped. To resume one:")?;
    for session in sessions {
        writeln!(out, "{}", resume_line(session))?;
    }
    Ok(())
}
