//! Pre-run a pending uv upgrade on a throwaway copy of the install, so the real upgrade hits uv's cache.

use std::path::{Path, PathBuf};
use std::process::{Output, Stdio};

use tokio::process::Command;

use super::cache::UpdateCacheRepository;
use super::gateway::UpdateSource;
use super::pep440::parse_pep440_version;
use super::update::{
    pending_update_from_cache, plain_output_env, UPDATE_CACHE_TTL_SECONDS, UV_UPGRADE_ARGS,
};
use super::uv_oracle::{for_each_tool_table, this_install_receipt, PROJECT_NAME};
use super::uv_pin::blocking_pin_from_receipt;
use crate::utils::tls::apply_uv_tls_trust;

/// Bounds a download that stalls; uv keeps whatever it already cached.
const WARM_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(10 * 60);
/// Under the check interval, so the next check sweeps a copy left by a quit; a warm asleep longer (a laptop lid) just fails.
const STALE_AFTER: std::time::Duration =
    std::time::Duration::from_secs(UPDATE_CACHE_TTL_SECONDS as u64 - WARM_TIMEOUT.as_secs());
const SANDBOX_PREFIX: &str = ".vibe-update-warm-";
/// The oldest uv the update check trusts (`tool list --outdated`); uv 0.2 relinks the real launchers.
const MIN_UV: &str = "0.10.10";
/// Requirement keys of a local or VCS source, which `uv tool upgrade` rebuilds from source.
const SOURCE_KEYS: [&str; 5] = ["git", "directory", "path", "url", "editable"];
/// Receipt arrays whose entries can name a source: `--with`, `--constraints`, `--overrides`, `--build-constraints`.
const SOURCE_LISTS: [&str; 4] = [
    "requirements",
    "constraints",
    "overrides",
    "build-constraint-dependencies",
];

/// Warm after a background check that succeeded through uv: a PyPI or brew source, or a failed check, never warms.
pub async fn warm_after_check<R: UpdateCacheRepository, T, E>(
    checked: &Result<T, E>,
    source: UpdateSource,
    repository: &R,
    current_version: &str,
    checked_at: i64,
) {
    if checked.is_ok() && source == UpdateSource::Uv {
        warm_pending_upgrade(repository, current_version, checked_at).await;
    }
}

/// Remove copies left by warms cut short by a quit, once per contacted check, pending update or not.
async fn sweep_leftover_copies() {
    let Some((tool_dir, _)) = this_install_receipt().await else {
        return;
    };
    let parent = copies_parent(&tool_dir);
    let _ = crate::work::spawn_blocking(move || sweep_stale_sandboxes(&parent)).await;
}

/// Next to the tool dir (uv's data dir unless UV_TOOL_DIR moves it), never inside it, where `uv tool list` would flag a folder without a receipt.
fn copies_parent(tool_dir: &Path) -> PathBuf {
    tool_dir.parent().unwrap_or(tool_dir).to_owned()
}

/// Sweep and warm once per contacted check (`checked_at` is the check's time): a launch answered from the cache spawns no uv.
pub async fn warm_pending_upgrade<R: UpdateCacheRepository>(
    repository: &R,
    current_version: &str,
    checked_at: i64,
) {
    if repository.get().map(|cache| cache.stored_at_timestamp) != Some(checked_at) {
        return;
    }
    sweep_leftover_copies().await;
    if let Some(pending) = pending_update_from_cache(repository, current_version) {
        warm_uv_cache(&pending.latest_version).await;
    }
}

/// Run the same `uv tool upgrade` the prompt runs, on a throwaway copy that shares the receipt's index and options.
pub async fn warm_uv_cache(pin_check_version: &str) {
    let Some((tool_dir, receipt)) = this_install_receipt().await else {
        return;
    };
    if blocking_pin_from_receipt(&receipt, pin_check_version).is_some()
        || !installs_from_registry(&receipt)
        || !uv_is_recent().await
    {
        return;
    }
    let Some(python) = tool_python(&tool_dir) else {
        return;
    };
    let parent = copies_parent(&tool_dir);
    let sandbox = crate::work::spawn_blocking(move || {
        tempfile::Builder::new()
            .prefix(SANDBOX_PREFIX)
            .tempdir_in(&parent)
    })
    .await;
    // Kept on drop: a warm cancelled by quitting leaves its copy to the sweep instead of deleting it during shutdown.
    let sandbox = match sandbox {
        Ok(Ok(sandbox)) => sandbox.keep(),
        Ok(Err(err)) => return tracing::debug!(%err, "uv cache warm has no sandbox"),
        Err(_) => return,
    };
    let run = upgrade_copy(&sandbox, &python, &receipt);
    match tokio::time::timeout(WARM_TIMEOUT, run).await {
        Ok(Ok(output)) if output.status.success() => tracing::debug!("uv cache warmed"),
        // Warn with uv's own words in the local log, so a uv that stops accepting the copy is diagnosable there.
        Ok(Ok(output)) => tracing::warn!(
            status = %output.status,
            stderr = %stderr_tail(&output.stderr),
            "uv cache warm failed"
        ),
        Ok(Err(err)) => tracing::warn!(%err, "uv cache warm could not run"),
        Err(_) => tracing::debug!("uv cache warm timed out"),
    }
    let _ = crate::work::spawn_blocking(move || std::fs::remove_dir_all(sandbox)).await;
}

async fn upgrade_copy(sandbox: &Path, python: &Path, receipt: &str) -> std::io::Result<Output> {
    let tools = sandbox.join("tools");
    let bin = sandbox.join("bin");
    let env = tools.join(PROJECT_NAME);
    let Some(receipt) = sandboxed_receipt(receipt, &bin) else {
        return Err(std::io::Error::other("receipt entrypoints unreadable"));
    };
    let mut venv = Command::new("uv");
    venv.arg("venv")
        .arg("--quiet")
        .arg("--python")
        .arg(python)
        .arg(&env);
    let created = run_uv(&mut venv).await?;
    if !created.status.success() {
        return Ok(created);
    }
    let path = env.join("uv-receipt.toml");
    crate::work::spawn_blocking(move || std::fs::write(path, receipt))
        .await
        .map_err(std::io::Error::other)??;
    let mut upgrade = Command::new("uv");
    upgrade
        .args(UV_UPGRADE_ARGS)
        .env("UV_TOOL_DIR", &tools)
        .env("UV_TOOL_BIN_DIR", &bin);
    run_uv(&mut upgrade).await
}

/// True when this project and every `--with`, constraint and override package come from a registry: uv rebuilds local and VCS sources.
pub fn installs_from_registry(receipt: &str) -> bool {
    let Ok(mut document) = receipt.parse::<toml_edit::DocumentMut>() else {
        return false;
    };
    let mut named = false;
    for_each_tool_table(&mut document, "requirements", &mut |table| {
        named |= table.get("name").and_then(toml_edit::Item::as_str) == Some(PROJECT_NAME);
    });
    let mut registry_only = true;
    for list in SOURCE_LISTS {
        for_each_tool_table(&mut document, list, &mut |table| {
            registry_only &= SOURCE_KEYS.iter().all(|key| !table.contains_key(key));
        });
    }
    named && registry_only
}

async fn uv_is_recent() -> bool {
    let mut command = Command::new("uv");
    command
        .arg("--version")
        .stdin(Stdio::null())
        .kill_on_drop(true);
    let run = plain_output_env(&mut command).output();
    let Ok(Ok(output)) = tokio::time::timeout(std::time::Duration::from_secs(10), run).await else {
        return false;
    };
    uv_version_is_recent(&String::from_utf8_lossy(&output.stdout))
}

/// `uv 0.13.5 (abc 2026-11-02)` at or past `MIN_UV`.
pub fn uv_version_is_recent(version_output: &str) -> bool {
    let version = version_output
        .split_whitespace()
        .nth(1)
        .and_then(parse_pep440_version);
    version.is_some() && version >= parse_pep440_version(MIN_UV)
}

/// The receipt with every entrypoint moved into `bin`: uv deletes the receipt's entrypoints before relinking them.
pub fn sandboxed_receipt(receipt: &str, bin: &Path) -> Option<String> {
    let mut document: toml_edit::DocumentMut = receipt.parse().ok()?;
    let (mut moved, mut failed) = (0, false);
    for_each_tool_table(
        &mut document,
        "entrypoints",
        &mut |entry| match retarget(entry, bin) {
            Some(()) => moved += 1,
            None => failed = true,
        },
    );
    (moved > 0 && !failed).then(|| document.to_string())
}

fn retarget(entry: &mut dyn toml_edit::TableLike, bin: &Path) -> Option<()> {
    let name = Path::new(entry.get("install-path")?.as_str()?).file_name()?;
    let path = bin.join(name).to_str()?.to_owned();
    entry.insert("install-path", toml_edit::value(path));
    Some(())
}

/// Remove sandboxes left by runs that exited before cleaning up.
fn sweep_stale_sandboxes(parent: &Path) {
    let Ok(entries) = std::fs::read_dir(parent) else {
        return;
    };
    for entry in entries.flatten() {
        let stale = entry
            .metadata()
            .and_then(|meta| meta.modified())
            .is_ok_and(|at| at.elapsed().is_ok_and(|age| age > STALE_AFTER));
        if stale
            && entry
                .file_name()
                .to_string_lossy()
                .starts_with(SANDBOX_PREFIX)
        {
            let _ = std::fs::remove_dir_all(entry.path());
        }
    }
}

async fn run_uv(command: &mut Command) -> std::io::Result<Output> {
    apply_uv_tls_trust(plain_output_env(command))
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .kill_on_drop(true)
        .output()
        .await
}

/// The last lines of uv's stderr, enough to name the error.
fn stderr_tail(stderr: &[u8]) -> String {
    let text = String::from_utf8_lossy(stderr);
    let lines: Vec<&str> = text
        .lines()
        .filter(|line| !line.trim().is_empty())
        .collect();
    lines[lines.len().saturating_sub(5)..].join(" | ")
}

fn tool_python(tool_dir: &Path) -> Option<PathBuf> {
    let env = tool_dir.join(PROJECT_NAME);
    let python = if cfg!(windows) {
        env.join("Scripts").join("python.exe")
    } else {
        env.join("bin").join("python")
    };
    python.exists().then_some(python)
}
