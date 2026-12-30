//! Git-backed index rebuilds.

use std::collections::BTreeMap;
use std::io::{BufRead, BufReader};
use std::path::Path;
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};

use super::{collect_files, MAX_ENTRIES};

/// `None` when nothing can stop this enumeration; a stopped one returns a
/// partial map its caller must not publish.
pub fn rebuild_index(root: &Path, stop: Option<&AtomicBool>) -> (BTreeMap<String, bool>, bool) {
    rebuild_index_within(root, stop, MAX_ENTRIES)
}

/// `rebuild_index` holding at most `limit` entries.
pub fn rebuild_index_within(
    root: &Path,
    stop: Option<&AtomicBool>,
    limit: usize,
) -> (BTreeMap<String, bool>, bool) {
    let (entries, git_backed) = match git_ls_files_within(root, stop, limit) {
        Some(entries) => (entries, true),
        None => (collect_files(root, root, stop, limit), false),
    };
    if entries.len() >= limit {
        tracing::info!(
            limit,
            "file index capped: @ completion covers part of the folder"
        );
    }
    (entries, git_backed)
}

pub fn git_ls_files(root: &Path, stop: Option<&AtomicBool>) -> Option<BTreeMap<String, bool>> {
    git_ls_files_within(root, stop, MAX_ENTRIES)
}

fn git_ls_files_within(
    root: &Path,
    stop: Option<&AtomicBool>,
    limit: usize,
) -> Option<BTreeMap<String, bool>> {
    if stop.is_some_and(|stop| stop.load(Ordering::Relaxed)) {
        return None;
    }
    let mut cmd = Command::new("git");
    cmd.arg("-C")
        .arg(root)
        // A repo's fsmonitor can run its own command or hang on a wedged daemon.
        .args(["-c", "core.fsmonitor="])
        .args([
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null());
    crate::child_env::strip_std_command(&mut cmd);
    let mut child = crate::job_control::spawn(&mut cmd).ok()?;
    // Read as git writes: a listing of millions of paths never sits in memory whole.
    let mut stdout = BufReader::new(child.stdout.take()?);
    let mut entries = BTreeMap::new();
    let mut raw = Vec::new();
    loop {
        if entries.len() >= limit || stop.is_some_and(|stop| stop.load(Ordering::Relaxed)) {
            let _ = child.kill();
            let _ = child.wait();
            return Some(entries);
        }
        raw.clear();
        match stdout.read_until(0, &mut raw) {
            Ok(0) => break,
            Ok(_) => {}
            Err(_) => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
        if raw.last() == Some(&0) {
            raw.pop();
        }
        if raw.is_empty() {
            continue;
        }
        let rel = String::from_utf8_lossy(&raw).into_owned();
        let path = root.join(&rel);
        if !path.exists() {
            continue;
        }
        // Parent dirs exist only as ancestors of a listed file.
        let parts: Vec<&str> = rel.split('/').collect();
        let mut parent = String::new();
        for part in &parts[..parts.len() - 1] {
            if !parent.is_empty() {
                parent.push('/');
            }
            parent.push_str(part);
            entries.entry(parent.clone()).or_insert(true);
        }
        entries.insert(rel, path.is_dir());
    }
    if !child.wait().ok()?.success() {
        return None;
    }
    Some(entries)
}
