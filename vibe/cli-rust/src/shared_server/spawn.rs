//! Start the shared server detached: reparented in its own session (POSIX) or outside this CLI's
//! job and console (Windows), null stdio, never tied to this CLI.

mod failure;
mod refusal_log;

use std::collections::BTreeMap;
#[cfg(not(windows))]
use std::ffi::OsStr;
use std::ffi::OsString;
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::path::Path;
#[cfg(windows)]
use std::process::{Child, Command, Stdio};
use std::time::Duration;

#[cfg(unix)]
pub use super::unix_detach::DetachedChild;
use crate::server::Launch;
pub use failure::{
    after_suspended_start, spawn_failure, spawn_failure_on, still_in_job, thread_failure,
    StillInJob, SuspendedStart,
};
pub use refusal_log::{last_line, refusal_reason, safe_build};

#[cfg(windows)]
pub struct DetachedChild(Child);

#[cfg(windows)]
impl DetachedChild {
    pub fn id(&self) -> u32 {
        self.0.id()
    }

    pub fn try_wait(&mut self) -> std::io::Result<Option<std::process::ExitStatus>> {
        self.0.try_wait()
    }

    pub fn wait(&mut self) -> std::io::Result<std::process::ExitStatus> {
        self.0.wait()
    }
}

/// Exit code of a server that lost the election.
pub const EXIT_LOST_ELECTION: i32 = 75;
/// Exit code of a server that must not serve this key; the reason ends its stderr log.
pub const EXIT_REFUSED: i32 = 78;
pub const REPLACE_STUCK_ENV: &str = "VIBE_SHARED_APP_SERVER_REPLACE_STUCK_MS";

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

fn remove_env_key(env: &mut BTreeMap<OsString, OsString>, key: &str) {
    #[cfg(windows)]
    env.retain(|existing, _| !existing.eq_ignore_ascii_case(key));
    #[cfg(not(windows))]
    env.remove(OsStr::new(key));
}

fn set_env_key(env: &mut BTreeMap<OsString, OsString>, key: &str, value: OsString) {
    remove_env_key(env, key);
    env.insert(OsString::from(key), value);
}

fn child_environment(
    vibe_home: &Path,
    replace_stuck_after: Option<Duration>,
) -> Vec<(OsString, OsString)> {
    let mut env = super::server_env::allowed(std::env::vars_os());
    // Long-lived and multi-session, like a `--multiplex` server.
    for (key, value) in crate::server::child::default_malloc_env() {
        set_env_key(&mut env, key, OsString::from(value));
    }
    for key in crate::child_env::private_keys() {
        remove_env_key(&mut env, &key);
    }
    // The server reads `.env` itself: python-dotenv decides those keys, as for a private server.
    for key in crate::credentials::dotenv::dotenv_set_keys() {
        remove_env_key(&mut env, &key);
    }
    // Set after that strip: the server uses the home hashed into the key, even when from `.env`.
    set_env_key(&mut env, "VIBE_HOME", vibe_home.as_os_str().to_owned());
    remove_env_key(&mut env, REPLACE_STUCK_ENV);
    if let Some(after) = replace_stuck_after {
        let millis = OsString::from(after.as_millis().to_string());
        set_env_key(&mut env, REPLACE_STUCK_ENV, millis);
    }
    if let Some(dsn) = crate::observability::sentry::dsn() {
        set_env_key(
            &mut env,
            crate::observability::sentry::CRASH_REPORT_DSN_ENV,
            OsString::from(dsn),
        );
    }
    env.into_iter().collect()
}

/// Spawn without `ChildHandle`, `kill_on_drop`, a process group or `PDEATHSIG`: on POSIX,
/// double-forking reparents it off this CLI's PPID tree and `setsid` makes it lead its own
/// session. On Windows: no console, a process group of its own, and out of this CLI's job (D16).
pub fn spawn_detached(params: &SpawnParams) -> std::io::Result<DetachedChild> {
    spawn_replacing(params, None)
}

#[cfg(unix)]
pub fn spawn_replacing(
    params: &SpawnParams,
    replace_stuck_after: Option<Duration>,
) -> std::io::Result<DetachedChild> {
    let args = command_args(params.launch, params.build, params.run_dir);
    let env = child_environment(params.vibe_home, replace_stuck_after);
    super::unix_detach::spawn_detached(&params.launch.program, &args, params.cwd, &env)
}

#[cfg(windows)]
pub fn spawn_replacing(
    params: &SpawnParams,
    replace_stuck_after: Option<Duration>,
) -> std::io::Result<DetachedChild> {
    let mut command = Command::new(&params.launch.program);
    command
        .args(command_args(params.launch, params.build, params.run_dir))
        .current_dir(params.cwd)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .env_clear()
        .envs(child_environment(params.vibe_home, replace_stuck_after));
    detach(&mut command);
    let child = command.spawn()?;
    let child = release_out_of_every_job(child)?;
    Ok(DetachedChild(child))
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
        SuspendedStart::Abandon(why) => still_in_job(why),
        SuspendedStart::Resume => match crate::server::windows_job::initial_thread(child.id()) {
            // SAFETY: the owned initial-thread handle, opened with resume rights.
            Ok(thread) => match unsafe { ResumeThread(thread.as_raw_handle()) } {
                1 => return Ok(child),
                u32::MAX => std::io::Error::last_os_error(),
                count => std::io::Error::other(format!("unexpected suspend count {count}")),
            },
            Err(error) => thread_failure(&error),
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

/// Detach from the started server once election ends so it outlives this CLI with no zombie.
#[cfg(unix)]
pub fn reap_in_background(child: DetachedChild) {
    child.detach();
}

/// Reap the server whenever it exits, on a plain thread that never holds up this process's exit.
#[cfg(windows)]
pub fn reap_in_background(mut child: DetachedChild) {
    let _ = std::thread::Builder::new()
        .name("shared-app-server-reaper".into())
        .spawn(move || {
            let _ = child.0.wait();
        });
}
