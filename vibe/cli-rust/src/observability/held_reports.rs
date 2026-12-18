//! Crash reports captured before Ready, while the config gate is unknown. They
//! wait on disk, one directory per launch inputs that can turn telemetry off,
//! until a Ready with the same inputs sends them or deletes them. Mirrors
//! `vibe/observability/held_reports.py`.

use std::path::{Path, PathBuf};
use std::sync::{Arc, OnceLock};
use std::time::{Duration, SystemTime};

use sentry::{Envelope, Transport, TransportFactory};
use sha2::{Digest, Sha256};

/// Bounds the disk a directory that never reaches Ready can fill; the oldest go
/// first. Below the SDK's 30-envelope send queue, so a release next to live
/// events at Ready never overflows it.
const MAX_HELD: usize = 20;
/// Reports and directories older than this are deleted unsent.
const MAX_AGE: Duration = Duration::from_secs(30 * 24 * 60 * 60);
const EXTENSION: &str = "envelope";
/// A write or send still unfinished after this long was cut off by a crash.
const ABANDONED_AGE: Duration = Duration::from_secs(60 * 60);
/// Set by the launchers, never an opt-out: keying on them would strand reports.
const LAUNCHER_ENV: [&[u8]; 3] = [
    b"VIBE_SETUP_ENTRYPOINT",
    b"VIBE_INVOCATION_BIN",
    b"VIBE_CRASH_REPORT_DSN",
];
const LAUNCHER_ENV_PREFIX: &[u8] = b"VIBE_APP_SERVER_";

/// Every surface's held reports, vibe-acp's too.
fn crash_reports_root() -> Option<PathBuf> {
    Some(crate::utils::paths::vibe_home()?.join("crash-reports"))
}

fn root() -> Option<PathBuf> {
    Some(crash_reports_root()?.join("vibe-rs"))
}

fn keys_held_reports(name: &[u8]) -> bool {
    let name = name.to_ascii_uppercase();
    name.starts_with(b"VIBE_")
        && !LAUNCHER_ENV.contains(&name.as_slice())
        && !name.starts_with(LAUNCHER_ENV_PREFIX)
}

/// The agent of this launch, whose profile can turn telemetry off.
pub enum LaunchAgent {
    /// `--agent NAME`, or `None` for the config's default.
    Selected(Option<String>),
    /// `--continue`/`--resume`: the session's own agent, unknown before Ready.
    Resumed,
}

static LAUNCH_AGENT: OnceLock<LaunchAgent> = OnceLock::new();

pub fn set_launch_agent(agent: LaunchAgent) {
    let _ = LAUNCH_AGENT.set(agent);
}

/// This launch's directory, keyed by what can turn telemetry off for it
/// alone: the working directory, the agent and the `VIBE_*` environment, so
/// only a launch with the same ones sends what it held. `None` holds nothing,
/// as for a resumed session.
pub fn dir() -> Option<PathBuf> {
    let agent = match LAUNCH_AGENT.get() {
        Some(LaunchAgent::Resumed) => return None,
        Some(LaunchAgent::Selected(agent)) => agent.as_deref().unwrap_or_default(),
        None => "",
    };
    let cwd = std::env::current_dir().ok()?;
    // `vars_os`: `vars` panics on any variable that is not UTF-8.
    let mut env: Vec<Vec<u8>> = std::env::vars_os()
        .filter(|(name, _)| keys_held_reports(name.as_encoded_bytes()))
        .map(|(name, value)| {
            let mut entry = name.as_encoded_bytes().to_ascii_lowercase();
            entry.push(b'=');
            entry.extend_from_slice(value.as_encoded_bytes());
            entry
        })
        .collect();
    env.sort();
    let mut key = cwd.as_os_str().as_encoded_bytes().to_vec();
    key.push(0);
    key.extend_from_slice(agent.as_bytes());
    for entry in env {
        key.push(0);
        key.extend(entry);
    }
    let digest = Sha256::digest(&key);
    let name: String = digest[..8]
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect();
    Some(root()?.join(name))
}

/// The startup window's transport: writes each envelope to `dir`, sends nothing.
pub struct HoldTransport {
    dir: PathBuf,
}

impl HoldTransport {
    pub fn factory(dir: PathBuf) -> Arc<dyn TransportFactory> {
        Arc::new(Arc::new(Self { dir }))
    }
}

impl Transport for HoldTransport {
    fn send_envelope(&self, envelope: Envelope) {
        if let Err(err) = hold(&self.dir, &envelope) {
            tracing::debug!(%err, "could not hold a crash report");
        }
    }
}

fn hold(dir: &Path, envelope: &Envelope) -> std::io::Result<()> {
    let mut builder = std::fs::DirBuilder::new();
    builder.recursive(true);
    #[cfg(unix)]
    std::os::unix::fs::DirBuilderExt::mode(&mut builder, 0o700);
    builder.create(dir)?;
    let held = held_files(dir);
    for oldest in &held[..(held.len() + 1).saturating_sub(MAX_HELD)] {
        let _ = std::fs::remove_file(oldest);
    }
    let mut bytes = Vec::new();
    envelope.to_writer(&mut bytes)?;
    let stamp = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap_or_default()
        .as_nanos();
    let name = format!("{stamp:020}-{}", uuid::Uuid::new_v4().simple());
    // Renamed once complete, so a concurrent release never reads half a file.
    let partial = dir.join(format!("{name}.partial"));
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    std::io::Write::write_all(&mut options.open(&partial)?, &bytes)?;
    std::fs::rename(&partial, dir.join(format!("{name}.{EXTENSION}")))
}

/// Oldest first.
pub fn held_files(dir: &Path) -> Vec<PathBuf> {
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)
        .into_iter()
        .flatten()
        .filter_map(|entry| Some(entry.ok()?.path()))
        .filter(|path| path.extension().is_some_and(|ext| ext == EXTENSION))
        .collect();
    files.sort();
    files
}

/// Ready's gate: `send` each of this directory's held reports when enabled,
/// and delete other directories past `MAX_AGE`. Disabled deletes every
/// surface's reports: the gate does not say which opt-out refused it, and the
/// user's and the org's hold in every folder.
pub fn release(enabled: bool, mut send: impl FnMut(Envelope)) {
    if !enabled {
        if let Some(root) = crash_reports_root() {
            let _ = std::fs::remove_dir_all(root);
        }
        return;
    }
    let Some(dir) = dir() else {
        return;
    };
    for path in held_files(&dir) {
        // Claimed by rename, so two launches releasing at once never both send it.
        let claimed = path.with_extension("sending");
        if std::fs::rename(&path, &claimed).is_err() {
            continue;
        }
        if !older_than(&claimed, MAX_AGE) {
            if let Ok(envelope) = Envelope::from_path(&claimed) {
                send(envelope);
            }
        }
        let _ = std::fs::remove_file(&claimed);
    }
    remove_abandoned(&dir);
    prune_stale(&dir);
}

fn remove_abandoned(dir: &Path) {
    let Ok(entries) = std::fs::read_dir(dir) else {
        return;
    };
    for path in entries.filter_map(|entry| Some(entry.ok()?.path())) {
        if path
            .extension()
            .is_some_and(|ext| ext == "partial" || ext == "sending")
            && older_than(&path, ABANDONED_AGE)
        {
            let _ = std::fs::remove_file(&path);
        }
    }
}

fn older_than(path: &Path, age: Duration) -> bool {
    std::fs::metadata(path)
        .and_then(|meta| meta.modified())
        .ok()
        .and_then(|modified| modified.elapsed().ok())
        .is_some_and(|elapsed| elapsed > age)
}

fn prune_stale(current: &Path) {
    let Some(root) = root() else {
        return;
    };
    let Ok(entries) = std::fs::read_dir(root) else {
        return;
    };
    for path in entries.filter_map(|entry| Some(entry.ok()?.path())) {
        if path != current && older_than(&path, MAX_AGE) {
            let _ = std::fs::remove_dir_all(&path);
        }
    }
}
