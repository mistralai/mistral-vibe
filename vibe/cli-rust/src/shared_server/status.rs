//! `vibe status`: the shared app servers of this Vibe home and the sessions open in each.

use std::io::{self, Write};
use std::path::PathBuf;

use super::endpoint::ask_registered;
use super::hello::{HelloRequest, Intent};
use super::registry::{shared_servers, Host};
use super::report::{
    check_failed, check_timed_out, now_ms, refusal, server_line, server_name, session_line,
    status_failure_line, too_busy, unreadable_line,
};

/// Which servers the commands reach, and the build they say they are.
#[derive(Clone, Debug)]
pub struct Scope {
    pub registry: PathBuf,
    pub host: Host,
    /// `VIBE_APP_SERVER_BUILD`, else empty: `status` and `stop` cross builds.
    pub build: String,
}

/// Print every server and its sessions; false when a registration cannot be read, as the list
/// may then miss a server.
pub async fn status(scope: &Scope, out: &mut dyn Write) -> io::Result<bool> {
    let registry = shared_servers(&scope.registry, &scope.host)?;
    if !registry.any() {
        writeln!(out, "No shared app server is running.")?;
        return Ok(true);
    }
    let request = HelloRequest::new(Intent::Status, scope.build.as_str());
    for (index, entry) in registry.servers.iter().enumerate() {
        if index > 0 {
            writeln!(out)?;
        }
        match ask_registered(&entry.endpoint, entry.pid, &request).await {
            Ok(answer) if answer.ok => {
                writeln!(out, "{}", server_line(entry, &answer, now_ms()))?;
                if answer.sessions.is_empty() {
                    writeln!(out, "  No open session.")?;
                }
                for session in &answer.sessions {
                    writeln!(out, "{}", session_line(session))?;
                }
            }
            Ok(answer) if too_busy(&answer) => writeln!(
                out,
                "{} is too busy to check this CLI right now (too many connections waiting to be \
                 checked). Try again in a moment.",
                server_name(entry)
            )?,
            Ok(answer) if check_failed(&answer) => writeln!(
                out,
                "{} failed while checking this CLI, a bug in the server (see vibe.log).",
                server_name(entry)
            )?,
            Ok(answer) if check_timed_out(&answer) => writeln!(
                out,
                "{} took too long to check this CLI (see vibe.log). Try again in a moment.",
                server_name(entry)
            )?,
            Ok(answer) => writeln!(
                out,
                "{} refused to answer ({}).",
                server_name(entry),
                refusal(&answer)
            )?,
            Err(failure) => writeln!(out, "{}", status_failure_line(entry, &failure, now_ms()))?,
        }
    }
    if !registry.servers.is_empty() && !registry.unreadable.is_empty() {
        writeln!(out)?;
    }
    for unreadable in &registry.unreadable {
        writeln!(out, "{}", unreadable_line(unreadable))?;
    }
    Ok(registry.unreadable.is_empty())
}
