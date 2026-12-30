//! What `vibe status` and `vibe stop` print about a shared app server and its sessions.

use super::elect::SPAWN_DEADLINE;
use super::hello::{
    HelloAnswer, HelloFailure, SharedSession, CHECK_FAILED, CHECK_TIMED_OUT, OVERLOADED,
};
use super::registry::{SharedServerEntry, Unreadable};

/// `Shared app server <build> (pid N)`.
pub fn server_name(entry: &SharedServerEntry) -> String {
    format!(
        "Shared app server {} (pid {})",
        shown(&entry.build),
        entry.pid
    )
}

/// `Shared app server <build> (pid N), up 2h 05m, 1 client`, as the server answered, else as it
/// registered.
pub fn server_line(entry: &SharedServerEntry, answer: &HelloAnswer, now_ms: i64) -> String {
    let build = answer.build.as_deref().unwrap_or(&entry.build);
    let pid = answer.pid.unwrap_or(entry.pid);
    let mut line = format!("Shared app server {} (pid {pid})", shown(build));
    if let Some(started_at) = answer.started_at.or(entry.started_at) {
        line.push_str(&format!(", up {}", uptime(now_ms - started_at)));
    }
    if let Some(clients) = answer.clients {
        let plural = if clients == 1 { "" } else { "s" };
        line.push_str(&format!(", {clients} client{plural}"));
    }
    if let Some(reason) = answer.draining.as_deref() {
        let why = if reason == "install_changed" {
            " after an update"
        } else {
            ""
        };
        line.push_str(&format!(
            ", draining{why}: takes no new client, stops once idle"
        ));
    }
    line
}

/// `  working  <id>  <title>  <cwd>`, then `(no client)` when no connection holds it. Control
/// characters are dropped: a command a session runs may set its title.
pub fn session_line(session: &SharedSession) -> String {
    let mut line = format!("  {:<16}  {}", session.state, session.id);
    if let Some(title) = session.title.as_deref().filter(|title| !title.is_empty()) {
        line.push_str(&format!("  {title}"));
    }
    if let Some(cwd) = session.cwd.as_deref().filter(|cwd| !cwd.is_empty()) {
        line.push_str(&format!("  {cwd}"));
    }
    if !session.held {
        line.push_str("  (no client)");
    }
    printable(&line)
}

/// A registration that cannot be read: a server this cannot see may be running.
pub fn unreadable_line(unreadable: &Unreadable) -> String {
    format!(
        "Cannot read the shared app server registration {} ({}): its server may be running.",
        unreadable.path.display(),
        unreadable.error
    )
}

/// The command that resumes `session`.
pub fn resume_line(session: &SharedSession) -> String {
    printable(&format!("  vibe --resume {}", session.id))
}

/// `text` without its control characters, which could drive the terminal.
pub fn printable(text: &str) -> String {
    text.chars().filter(|c| !c.is_control()).collect()
}

/// Why an answer is a refusal, as the server said it.
pub fn refusal(answer: &HelloAnswer) -> String {
    let error = answer.error.as_deref().unwrap_or("refused");
    match answer.reason.as_deref().or(answer.message.as_deref()) {
        Some(why) => format!("{error}: {why}"),
        None => error.to_owned(),
    }
}

/// Whether the server was too busy to check this CLI: not a refusal of it.
pub fn too_busy(answer: &HelloAnswer) -> bool {
    !answer.ok && answer.error.as_deref() == Some(OVERLOADED)
}

/// Whether the server failed while checking this CLI, a bug in it: not a refusal of it.
pub fn check_failed(answer: &HelloAnswer) -> bool {
    !answer.ok && answer.error.as_deref() == Some(CHECK_FAILED)
}

/// Whether the server's check of this CLI did not end in time, as when an OS read hangs:
/// not a refusal of it.
pub fn check_timed_out(answer: &HelloAnswer) -> bool {
    !answer.ok && answer.error.as_deref() == Some(CHECK_TIMED_OUT)
}

/// A server whose process is alive but that gave no answer.
pub fn not_answering(entry: &SharedServerEntry, failure: &HelloFailure) -> String {
    format!("{} is not answering ({failure}).", server_name(entry))
}

/// What `vibe status` says of a server that does not answer, and whether `vibe stop --force`
/// can end it: it signals no process of another user.
pub fn unanswered_status(entry: &SharedServerEntry, failure: &HelloFailure) -> String {
    let hint = match failure {
        HelloFailure::OtherUser(_) => {
            "It runs as another user: `vibe stop` does not end it.".into()
        }
        HelloFailure::NotOurServer(_) => {
            "It is not this user's server: `vibe stop` does not end it.".into()
        }
        _ => "Run `vibe stop --force` to end it.".to_owned(),
    };
    format!("{} {hint}", not_answering(entry, failure))
}

/// What `vibe status` says of a server it could not ask: one whose socket is gone or closed is
/// starting, stopping or draining; any other, a busy Windows pipe included, is not answering,
/// with how to end it.
pub fn status_failure_line(
    entry: &SharedServerEntry,
    failure: &HelloFailure,
    now_ms: i64,
) -> String {
    if endpoint_closed(failure) && !matches!(failure, HelloFailure::Busy) {
        return not_taking_connections(entry, failure, now_ms);
    }
    unanswered_status(entry, failure)
}

/// How to end a server's process.
pub const FORCE_HINT: &str = "`vibe stop --force` ends its process.";

/// Whether `failure` means the server's socket is gone or closed while its lock is held: a
/// server starting, or draining after it stopped taking connections (on Windows, a pipe whose
/// instances all stay busy, held by its connected clients).
pub fn endpoint_closed(failure: &HelloFailure) -> bool {
    match failure {
        HelloFailure::Io(error) => matches!(
            error.kind(),
            std::io::ErrorKind::NotFound | std::io::ErrorKind::ConnectionRefused
        ),
        HelloFailure::Busy => true,
        _ => false,
    }
}

/// A server whose socket is gone or closed: it is starting or stopping, or, registered longer
/// ago than a start takes, stopping or draining, as a build that removed its socket after an
/// update does. On Windows, a pipe whose instances all stayed busy may also be a stuck server's
/// (one hello took its last instance), so that one reads as not answering.
pub fn not_taking_connections(
    entry: &SharedServerEntry,
    failure: &HelloFailure,
    now_ms: i64,
) -> String {
    if matches!(failure, HelloFailure::Busy) {
        return not_answering(entry, failure);
    }
    let name = server_name(entry);
    match entry.started_at {
        Some(started_at) if now_ms - started_at >= SPAWN_DEADLINE.as_millis() as i64 => format!(
            "{name}, up {}, is not taking connections: it is stopping, or draining until its \
             clients leave. Its sessions cannot be listed.",
            uptime(now_ms - started_at)
        ),
        _ => format!("{name} is not taking connections: it is starting or stopping."),
    }
}

/// `45s`, `3m`, `2h 05m` or `1d 4h`.
pub fn uptime(elapsed_ms: i64) -> String {
    let seconds = elapsed_ms.max(0) / 1000;
    let (days, hours, minutes) = (seconds / 86_400, seconds / 3600 % 24, seconds / 60 % 60);
    match (days, hours, minutes) {
        (0, 0, 0) => format!("{seconds}s"),
        (0, 0, minutes) => format!("{minutes}m"),
        (0, hours, minutes) => format!("{hours}h {minutes:02}m"),
        (days, hours, _) => format!("{days}d {hours}h"),
    }
}

/// Milliseconds since the Unix epoch.
pub fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |since| since.as_millis() as i64)
}

fn shown(build: &str) -> &str {
    if build.is_empty() {
        "of an unknown build"
    } else {
        build
    }
}
