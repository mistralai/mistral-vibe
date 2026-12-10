//! Start the shared server detached: its own session (POSIX) or outside this CLI's job and
//! console (Windows), null stdio, never tied to this CLI.

use std::io::{Read, Seek, SeekFrom};
#[cfg(unix)]
use std::os::unix::process::CommandExt;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::SystemTime;

use super::outcome::FallbackReason;
use crate::server::Launch;

/// Exit code of a server that lost the election.
pub const EXIT_LOST_ELECTION: i32 = 75;
/// Exit code of a server that must not serve this key; the reason ends its stderr log.
pub const EXIT_REFUSED: i32 = 78;
const LOG_TAIL_BYTES: u64 = 4096;
const MAX_REASON_CHARS: usize = 300;

/// What the detached server is started with.
pub struct SpawnParams<'a> {
    pub launch: &'a Launch,
    pub build: &'a str,
    pub run_dir: &'a Path,
    pub vibe_home: &'a Path,
    pub cwd: &'a Path,
}

/// The launch's command plus `--shared --build --run-dir`.
pub fn command_args(launch: &Launch, build: &str, run_dir: &Path) -> Vec<String> {
    let mut args = launch.args.clone();
    args.extend([
        "--shared".to_owned(),
        "--build".to_owned(),
        build.to_owned(),
        "--run-dir".to_owned(),
        run_dir.display().to_string(),
    ]);
    args
}

/// Spawn without `ChildHandle`, `kill_on_drop`, a process group or `PDEATHSIG`:
/// `setsid` makes it lead its own session, so closing this terminal never reaches it. On
/// Windows: no console, a process group of its own, and out of this CLI's job (D16).
pub fn spawn_detached(params: &SpawnParams) -> std::io::Result<Child> {
    let mut command = Command::new(&params.launch.program);
    command
        .args(command_args(params.launch, params.build, params.run_dir))
        .current_dir(params.cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        // Long-lived and multi-session, like a `--multiplex` server.
        .envs(crate::server::child::default_malloc_env());
    crate::child_env::strip_std_command(&mut command);
    // The server reads `.env` itself: python-dotenv decides those keys, as for a private server.
    for key in crate::credentials::dotenv::dotenv_set_keys() {
        command.env_remove(key);
    }
    // Set after that strip: the server must use the home this CLI hashed into the key, even
    // when `VIBE_HOME` itself came from `.env`.
    command.env("VIBE_HOME", params.vibe_home);
    if let Some(dsn) = crate::observability::sentry::dsn() {
        command.env(crate::observability::sentry::CRASH_REPORT_DSN_ENV, dsn);
    }
    detach(&mut command);
    let child = command.spawn()?;
    #[cfg(windows)]
    let child = release_out_of_every_job(child)?;
    Ok(child)
}

/// What to do with a server started suspended, given whether it is still in a job.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SuspendedStart {
    Resume,
    /// Still in a job (an outer one that refused breakaway while the immediate one allowed
    /// it), or unknown: the job would end it with this terminal, so it never runs (D16).
    Abandon,
}

/// [`SuspendedStart`] for the answer of `IsProcessInJob(child, NULL)`.
pub fn after_suspended_start(in_job: std::io::Result<bool>) -> SuspendedStart {
    match in_job {
        Ok(false) => SuspendedStart::Resume,
        _ => SuspendedStart::Abandon,
    }
}

/// The start error of a server left inside a job, which [`spawn_failure`] reports as D16's.
#[derive(Debug)]
struct StillInJob;

impl std::fmt::Display for StillInJob {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("the started server is still in a job")
    }
}

impl std::error::Error for StillInJob {}

/// The error [`spawn_detached`] returns for a server it had to end because a job held it.
pub fn still_in_job() -> std::io::Error {
    std::io::Error::other(StillInJob)
}

/// The breakaway leaves only the jobs that allow it: a job further out that refuses it keeps
/// the server, and `CreateProcess` still succeeds (nested jobs). The server, started suspended,
/// runs only when no job holds it; else it is ended before it ran a line.
#[cfg(windows)]
fn release_out_of_every_job(mut child: Child) -> std::io::Result<Child> {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::System::JobObjects::IsProcessInJob;
    use windows_sys::Win32::System::Threading::ResumeThread;

    let mut in_job = 0;
    // SAFETY: the child's handle is open for its lifetime; a null job asks for any job.
    let answer =
        if unsafe { IsProcessInJob(child.as_raw_handle(), std::ptr::null_mut(), &mut in_job) } == 0
        {
            Err(std::io::Error::last_os_error())
        } else {
            Ok(in_job != 0)
        };
    let failure = match after_suspended_start(answer) {
        SuspendedStart::Abandon => still_in_job(),
        SuspendedStart::Resume => match crate::server::windows_job::initial_thread(child.id()) {
            // SAFETY: the owned initial-thread handle, opened with resume rights.
            Ok(thread) => match unsafe { ResumeThread(thread.as_raw_handle()) } {
                1 => return Ok(child),
                u32::MAX => std::io::Error::last_os_error(),
                count => std::io::Error::other(format!("unexpected suspend count {count}")),
            },
            Err(error) => std::io::Error::other(format!("{error:#}")),
        },
    };
    // Reaped only once ended: waiting on a suspended process that would not end never returns.
    match child.kill() {
        Ok(()) => {
            let _ = child.wait();
        }
        Err(error) => tracing::warn!(
            pid = child.id(),
            "the suspended shared app server could not be ended: {error}"
        ),
    }
    Err(failure)
}

#[cfg(unix)]
fn detach(command: &mut Command) {
    // SAFETY: `setsid` is async-signal-safe; a failure leaves the server to refuse with 78.
    unsafe {
        command.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
}

/// The server sees only its immediate job, so the CLI never starts it inside its own: a job
/// that refuses breakaway fails the start (`ERROR_ACCESS_DENIED`), and the CLI uses a private
/// server (D16).
#[cfg(windows)]
fn detach(command: &mut Command) {
    use windows_sys::Win32::System::Threading::{
        CREATE_BREAKAWAY_FROM_JOB, CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW, CREATE_SUSPENDED,
    };
    // Suspended until no job holds it: see `release_out_of_every_job`.
    command.creation_flags(
        CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB | CREATE_SUSPENDED,
    );
}

/// Windows' `ERROR_ACCESS_DENIED`, which `CreateProcess` returns when this CLI's job does not
/// allow `CREATE_BREAKAWAY_FROM_JOB`, and also for a server binary it cannot run.
const ERROR_ACCESS_DENIED: i32 = 5;

/// Why the start failed, as the fallback reports it.
pub fn spawn_failure(error: &std::io::Error) -> FallbackReason {
    #[cfg(windows)]
    let breakaway_refused = super::win::job_refuses_breakaway().unwrap_or(false);
    #[cfg(not(windows))]
    let breakaway_refused = false;
    spawn_failure_on(error, breakaway_refused)
}

/// The D16 line: the likely cause, a job that refuses breakaway.
const STAYS_IN_JOB: &str =
    "this terminal's job likely refuses to let it break away, so it would not outlive the terminal";

/// [`spawn_failure`], given whether this CLI's job refuses breakaway. Access denied names the
/// job only then, and a server ended because a job held it always; any other cause keeps the
/// system's message.
pub fn spawn_failure_on(error: &std::io::Error, breakaway_refused: bool) -> FallbackReason {
    let held = error
        .get_ref()
        .is_some_and(|inner| inner.downcast_ref::<StillInJob>().is_some());
    if held || (breakaway_refused && error.raw_os_error() == Some(ERROR_ACCESS_DENIED)) {
        return FallbackReason::SpawnFailed(STAYS_IN_JOB.into());
    }
    FallbackReason::SpawnFailed(error.to_string())
}

/// Reap the server whenever it exits, on a plain thread that never holds up this process's exit.
pub fn reap_in_background(mut child: Child) {
    let _ = std::thread::Builder::new()
        .name("shared-app-server-reaper".into())
        .spawn(move || {
            let _ = child.wait();
        });
}

/// The build id as the server writes it into its stderr log's name.
pub fn safe_build(build: &str) -> String {
    build
        .chars()
        .map(|c| match c {
            'A'..='Z' | 'a'..='z' | '0'..='9' | '.' | '+' | '_' | '-' => c,
            _ => '_',
        })
        .collect()
}

/// The refusal reason, the last line of the refusing server's stderr log, as the contract finds
/// it: `<safe build>-<child pid>.stderr.log` when the child started is the server; else the
/// newest log of that build written since the start, which a launcher's server (`uv run`, or a
/// console script's trampoline on Windows) wrote under its own pid, unambiguous while this CLI
/// holds the spawn lock: the newest created since the start, else (a reused pid's older file the
/// server appended to) the newest written since the start. The child's own log must have been
/// written since the start: the server appends to it, so a reused pid's older log counts once
/// the child writes to it, and one untouched since is stale. `None` for the generic reason.
pub fn refusal_reason(
    vibe_home: &Path,
    build: &str,
    child_pid: u32,
    since: SystemTime,
) -> Option<String> {
    let dir = vibe_home.join("logs").join("app-server");
    let own = dir.join(format!("{}-{child_pid}.stderr.log", safe_build(build)));
    let path = match last_write(&own) {
        Some(written) if written >= since => own,
        _ => newest_log(&dir, build, since, born)
            .or_else(|| newest_log(&dir, build, since, last_write))?,
    };
    last_line(&path)
}

/// When a log was last written: only the process of that pid writes to its log, so a write since
/// the spawn under the child's pid is the child's, even in a reused pid's older file.
fn last_write(path: &Path) -> Option<SystemTime> {
    let metadata = std::fs::metadata(path).ok().filter(|m| m.is_file())?;
    metadata.modified().ok()
}

/// A log's birth time: a server writes a new log per pid, so its birth is that server's start.
/// Where the file system keeps none, the last write, which a draining server can also move.
fn born(path: &Path) -> Option<SystemTime> {
    let metadata = std::fs::metadata(path).ok().filter(|m| m.is_file())?;
    metadata.created().or_else(|_| metadata.modified()).ok()
}

/// The newest log of `build` whose `time` is since the start.
fn newest_log(
    dir: &Path,
    build: &str,
    since: SystemTime,
    time: fn(&Path) -> Option<SystemTime>,
) -> Option<PathBuf> {
    let prefix = format!("{}-", safe_build(build));
    std::fs::read_dir(dir)
        .ok()?
        .filter_map(Result::ok)
        .filter(|entry| {
            let name = entry.file_name();
            let name = name.to_string_lossy();
            name.starts_with(&prefix) && name.ends_with(".stderr.log")
        })
        .filter_map(|entry| {
            let path = entry.path();
            let at = time(&path)?;
            (at >= since).then_some((at, path))
        })
        .max_by_key(|(at, _)| *at)
        .map(|(_, path)| path)
}

/// The last non-empty line of the file's tail, without control characters, bounded.
pub fn last_line(path: &Path) -> Option<String> {
    let mut file = std::fs::File::open(path).ok()?;
    let len = file.metadata().ok()?.len();
    file.seek(SeekFrom::Start(len.saturating_sub(LOG_TAIL_BYTES)))
        .ok()?;
    let mut tail = Vec::new();
    file.read_to_end(&mut tail).ok()?;
    let text = String::from_utf8_lossy(&tail);
    let line = text.lines().rev().find(|line| !line.trim().is_empty())?;
    let clean: String = line
        .chars()
        .filter(|c| !c.is_control())
        .take(MAX_REASON_CHARS)
        .collect();
    Some(clean.trim().to_owned()).filter(|line| !line.is_empty())
}
