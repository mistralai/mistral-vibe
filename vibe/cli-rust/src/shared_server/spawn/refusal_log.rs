//! Refusal stderr log discovery for the shared app server.

use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};
use std::time::SystemTime;

const LOG_TAIL_BYTES: u64 = 4096;
const MAX_REASON_CHARS: usize = 300;

pub fn safe_build(build: &str) -> String {
    build
        .chars()
        .map(|c| match c {
            'A'..='Z' | 'a'..='z' | '0'..='9' | '.' | '+' | '_' | '-' => c,
            _ => '_',
        })
        .collect()
}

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

fn last_write(path: &Path) -> Option<SystemTime> {
    let metadata = std::fs::metadata(path).ok().filter(|m| m.is_file())?;
    metadata.modified().ok()
}

fn born(path: &Path) -> Option<SystemTime> {
    let metadata = std::fs::metadata(path).ok().filter(|m| m.is_file())?;
    metadata.created().or_else(|_| metadata.modified()).ok()
}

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
