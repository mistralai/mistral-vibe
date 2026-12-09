//! Start the shared server detached: its own session, null stdio, never tied to this CLI.

use std::io::{Read, Seek, SeekFrom};
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::SystemTime;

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
/// `setsid` makes it lead its own session, so closing this terminal never reaches it.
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
    // SAFETY: `setsid` is async-signal-safe; a failure leaves the server to refuse with 78.
    unsafe {
        command.pre_exec(|| {
            libc::setsid();
            Ok(())
        });
    }
    command.spawn()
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

/// Which stderr log can hold this refusal's reason.
pub enum RefusalLog {
    /// The started process is the server: its log is named by its pid.
    Pid(u32),
    /// `uv run` started the server as a child of its own: any log written since the start.
    Since(SystemTime),
}

/// The refusal reason: the last line of this server's stderr log; `None` for the generic one.
pub fn refusal_reason(vibe_home: &Path, build: &str, log: RefusalLog) -> Option<String> {
    let dir = vibe_home.join("logs").join("app-server");
    let path = match log {
        RefusalLog::Pid(pid) => dir.join(format!("{}-{pid}.stderr.log", safe_build(build))),
        RefusalLog::Since(since) => newest_log(&dir, build, since)?,
    };
    last_line(&path)
}

/// Whether `launch` runs the server through `uv run`, which starts it as its own child.
pub fn runs_through_uv(launch: &Launch) -> bool {
    Path::new(&launch.program)
        .file_stem()
        .is_some_and(|stem| stem == "uv")
}

fn newest_log(dir: &Path, build: &str, since: SystemTime) -> Option<PathBuf> {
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
            let modified = entry.metadata().ok()?.modified().ok()?;
            (modified >= since).then(|| (modified, entry.path()))
        })
        .max_by_key(|(modified, _)| *modified)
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
