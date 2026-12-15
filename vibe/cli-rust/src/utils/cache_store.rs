//! `cache.toml` section reads and writes under `VIBE_HOME`; one section is
//! left untouched by another's write.

use std::fs::{File, OpenOptions};
use std::io::{self, Write};
use std::path::Path;

use toml_edit::{value, DocumentMut, Item, Table};

use super::paths;

const FILE_NAME: &str = "cache.toml";

/// One section key's value: a string or an integer.
pub enum SectionValue {
    Str(String),
    Int(i64),
}

// Matches Python's `exclusive_file_lock(cache_path)`; the sibling survives atomic replacement.
fn open_lock(path: &Path) -> io::Result<File> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent)?;
    }
    OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .open(path.with_file_name(".cache.toml.lock"))
}

fn read() -> Option<DocumentMut> {
    let text = std::fs::read_to_string(cache_file()?).ok()?;
    text.parse::<DocumentMut>().ok()
}

/// The store a write starts from: an absent file opens a fresh document, while
/// one that exists but does not parse fails the write instead of rewriting the
/// file without its unparsed sections.
fn read_for_write(path: &Path) -> std::io::Result<DocumentMut> {
    let text = match std::fs::read_to_string(path) {
        Ok(text) => text,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(DocumentMut::new()),
        Err(err) => {
            tracing::warn!(%err, "failed to read cache.toml; skipping write");
            return Err(err);
        }
    };
    match text.parse::<DocumentMut>() {
        Ok(doc) => Ok(doc),
        Err(err) => {
            tracing::warn!(%err, "cache.toml is malformed; skipping write");
            Err(std::io::Error::new(
                std::io::ErrorKind::InvalidData,
                "cache.toml is malformed",
            ))
        }
    }
}

fn cache_file() -> Option<std::path::PathBuf> {
    paths::vibe_home().map(|home| home.join(FILE_NAME))
}

fn section_mut<'a>(doc: &'a mut DocumentMut, name: &str) -> Option<&'a mut Table> {
    doc.entry(name)
        .or_insert(Item::Table(Table::new()))
        .as_table_mut()
}

/// The string one section key holds, or `None` when file, section, or key is absent.
pub fn read_string(section: &str, key: &str) -> Option<String> {
    read()?.get(section)?.get(key)?.as_str().map(str::to_owned)
}

/// The integer one section key holds, or `None` when it is not one.
pub fn read_int(section: &str, key: &str) -> Option<i64> {
    read()?.get(section)?.get(key)?.as_integer()
}

/// The strings of one section key's array, or `None` when it is not an array.
pub fn read_string_list(section: &str, key: &str) -> Option<Vec<String>> {
    let doc = read()?;
    let items = doc.get(section)?.get(key)?.as_array()?;
    Some(
        items
            .iter()
            .filter_map(|item| item.as_str().map(str::to_owned))
            .collect(),
    )
}

/// One section's table, or `None` when file, section, or table is absent.
pub fn read_section(section: &str) -> Option<Table> {
    read()?.get(section)?.as_table().cloned()
}

/// Merge several keys of one section into an in-memory document, preserving
/// every other section and key. Optional
/// keys are simply omitted from `entries` by the caller, so an omitted key
/// keeps its stored value.
pub fn insert_section(doc: &mut DocumentMut, section: &str, entries: &[(&str, SectionValue)]) {
    if let Some(table) = section_mut(doc, section) {
        for (key, new_value) in entries {
            match new_value {
                SectionValue::Str(text) => {
                    table.insert(key, value(text));
                }
                SectionValue::Int(number) => {
                    table.insert(key, value(*number));
                }
            }
        }
    }
}

/// Write several keys of one section, preserving every other section and key.
pub fn write_section(section: &str, entries: &[(&str, SectionValue)]) -> std::io::Result<()> {
    modify(|doc| {
        insert_section(doc, section, entries);
        true
    })
}

/// Atomically modify the file; the closure returns whether to persist its changes.
pub fn modify<F>(modify: F) -> io::Result<()>
where
    F: FnOnce(&mut DocumentMut) -> bool,
{
    let path = cache_file().ok_or_else(|| io::Error::other("no Vibe home"))?;
    let lock = open_lock(&path)?;
    lock.try_lock().map_err(|error| match error {
        std::fs::TryLockError::WouldBlock => io::Error::from(io::ErrorKind::WouldBlock),
        std::fs::TryLockError::Error(error) => error,
    })?;
    update(&path, modify)?;
    Ok(())
}

/// Do not wait for another writer when an optional UI hint is about to paint.
pub fn try_modify<F>(modify: F) -> io::Result<bool>
where
    F: FnOnce(&mut DocumentMut) -> bool,
{
    let path = cache_file().ok_or_else(|| io::Error::other("no Vibe home"))?;
    let lock = open_lock(&path)?;
    match lock.try_lock() {
        Ok(()) => update(&path, modify),
        Err(std::fs::TryLockError::WouldBlock) => Ok(false),
        Err(std::fs::TryLockError::Error(err)) => Err(err),
    }
}

fn update(path: &Path, modify: impl FnOnce(&mut DocumentMut) -> bool) -> io::Result<bool> {
    let mut doc = read_for_write(path)?;
    if !modify(&mut doc) {
        return Ok(false);
    }
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::other("no Vibe home"))?;
    let mut tmp = tempfile::NamedTempFile::new_in(parent)?;
    tmp.write_all(doc.to_string().as_bytes())?;
    tmp.persist(path)?;
    Ok(true)
}

/// Write one section key, preserving every other section and key.
pub fn write_string(section: &str, key: &str, new_value: &str) {
    write_value(section, key, SectionValue::Str(new_value.to_owned()));
}

/// Write one section's integer key, preserving every other section and key.
pub fn write_int(section: &str, key: &str, new_value: i64) {
    write_value(section, key, SectionValue::Int(new_value));
}

fn write_value(section: &str, key: &str, new_value: SectionValue) {
    let (section, key) = (section.to_owned(), key.to_owned());
    update_with_retry(move |doc| {
        let Some(table) = section_mut(doc, &section) else {
            return false;
        };
        let item = match &new_value {
            SectionValue::Str(text) => value(text),
            SectionValue::Int(number) => value(*number),
        };
        table.insert(&key, item);
        true
    });
}

fn update_with_retry(edit: impl Fn(&mut DocumentMut) -> bool + Send + Sync + 'static) {
    if !modify(&edit).is_err_and(|err| err.kind() == io::ErrorKind::WouldBlock) {
        return;
    }
    let edit = std::sync::Arc::new(edit);
    crate::work::spawn(async move {
        let _ = retry_on_contention(|| {
            let edit = edit.clone();
            async move {
                crate::work::spawn_blocking(move || modify(|doc| edit(doc)))
                    .await
                    .map_err(io::Error::other)?
            }
        })
        .await;
    });
}

/// Retry a user-requested write briefly without waiting on the file lock.
pub async fn retry_on_contention<F: std::future::Future<Output = io::Result<()>>>(
    mut write: impl FnMut() -> F,
) -> io::Result<()> {
    for _ in 0..10 {
        match write().await {
            Err(err) if err.kind() == io::ErrorKind::WouldBlock => {
                crate::clock::sleep_real(std::time::Duration::from_millis(25)).await;
            }
            result => return result,
        }
    }
    write().await
}

/// Add entries to a section's string-array key without losing concurrent additions.
pub fn merge_string_list(section: &str, key: &str, additions: &[String]) {
    let (section, key, additions) = (section.to_owned(), key.to_owned(), additions.to_vec());
    update_with_retry(move |doc| {
        let Some(table) = section_mut(doc, &section) else {
            return false;
        };
        let mut merged: Vec<&str> = table
            .get(&key)
            .and_then(Item::as_array)
            .into_iter()
            .flat_map(toml_edit::Array::iter)
            .filter_map(toml_edit::Value::as_str)
            .chain(additions.iter().map(String::as_str))
            .collect();
        merged.sort_unstable();
        merged.dedup();
        let array: toml_edit::Array = merged.into_iter().collect();
        table.insert(&key, value(array));
        true
    });
}
