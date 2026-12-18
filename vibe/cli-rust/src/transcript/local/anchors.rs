//! Carry client-only rows across snapshot rebuilds, each placed under the row it was created below.

use serde_json::Value;

use crate::transcript::{StoredEntry, Transcript};

/// The raw key holding the id of the row a client-only row was created under, `null` for none.
const ANCHOR: &str = "anchorId";

/// The client-only rows of a transcript a rebuild replaces, in order.
pub struct Preserved {
    rows: Vec<Row>,
    /// The replaced server rows, where a row whose anchor is gone looks for the next one kept.
    server_ids: Vec<String>,
}

struct Row {
    id: String,
    raw: Value,
    /// Index in `server_ids` of the first server row below it.
    below: usize,
}

/// Record, once, the row a settled client-only row lands under: a queued prompt takes it when promoted.
pub(in crate::transcript) fn anchor(entries: &[StoredEntry], stored: &mut StoredEntry, at: usize) {
    if !stored.local || stored.pending || stored.pinned_bottom || stored.raw.get(ANCHOR).is_some() {
        return;
    }
    let above = at.checked_sub(1).and_then(|above| entries.get(above));
    stored.raw[ANCHOR] = above.map_or(Value::Null, |above| Value::from(above.id.as_str()));
}

/// A server row placed right above a settled client-only row becomes its anchor, so a rebuild keeps that order.
pub(in crate::transcript) fn reanchor(entries: &mut [StoredEntry], at: usize) {
    let Some(id) = entries
        .get(at)
        .filter(|row| !row.local)
        .map(|row| row.id.clone())
    else {
        return;
    };
    if let Some(below) = entries
        .get_mut(at + 1)
        .filter(|row| row.raw.get(ANCHOR).is_some())
    {
        below.raw[ANCHOR] = Value::from(id);
    }
}

pub fn preserve(transcript: &Transcript) -> Preserved {
    let mut preserved = Preserved {
        rows: Vec::new(),
        server_ids: Vec::new(),
    };
    let mut after_server = false;
    for entry in &transcript.entries {
        // A merged follow-up's text is already in its echoed head's server entry.
        if entry.local && entry.follows_user && after_server {
            continue;
        }
        after_server = !entry.local;
        if !entry.local {
            preserved.server_ids.push(entry.id.clone());
            continue;
        }
        preserved.rows.push(Row {
            id: entry.id.clone(),
            raw: entry.raw.clone(),
            below: preserved.server_ids.len(),
        });
    }
    preserved
}

/// Put the preserved rows back into the rebuilt history: under their anchor when it is kept; when it
/// is gone (or was none), above the first server row that followed them and was kept; else at the end.
pub fn restore(transcript: &mut Transcript, preserved: Preserved) {
    let Preserved { rows, server_ids } = preserved;
    let mut next_kept: Vec<Option<&str>> = vec![None; server_ids.len() + 1];
    for (index, id) in server_ids.iter().enumerate().rev() {
        let kept = transcript.indices.contains_key(id);
        next_kept[index] = if kept { Some(id) } else { next_kept[index + 1] };
    }
    let mut head_in_history = false;
    for row in rows {
        // The rebuilt history already merged this follow-up into its head.
        if row.raw["followsUser"] == true && head_in_history {
            continue;
        }
        head_in_history = transcript.indices.contains_key(&row.id);
        let Some(&index) = transcript.indices.get(&row.id) else {
            let anchor = row.raw[ANCHOR].as_str().map(str::to_owned);
            transcript.insert(row.raw, false);
            place(transcript, &row.id, anchor.as_deref(), next_kept[row.below]);
            continue;
        };
        let stored = &mut transcript.entries[index];
        if preserve_file_image_links(&row.raw, &mut stored.raw) {
            stored.typed = crate::server::HistoryEntry::from_value(&stored.raw);
            transcript.next_rev += 1;
            stored.rev = transcript.next_rev;
        }
    }
}

/// Move a restored row from where `insert` put it to under `anchor`, or above `fallback`, below
/// the rows restored there before it. Queued and pinned rows keep their own place.
fn place(transcript: &mut Transcript, id: &str, anchor: Option<&str>, fallback: Option<&str>) {
    let index_of = |id: Option<&str>| id.and_then(|id| transcript.indices.get(id)).copied();
    let Some(from) = index_of(Some(id)) else {
        return;
    };
    let target = index_of(anchor).map(|anchor| anchor + 1);
    let Some(mut to) = target.or_else(|| index_of(fallback)) else {
        return;
    };
    let restored = |stored: &StoredEntry| stored.local && !stored.pending && !stored.pinned_bottom;
    if !restored(&transcript.entries[from]) {
        return;
    }
    while to < from && restored(&transcript.entries[to]) {
        to += 1;
    }
    if to < from {
        let stored = transcript.entries.remove(from);
        transcript.entries.insert(to, stored);
        transcript.reindex(to);
    }
}

/// Keep clickable file metadata when the server echoes the same images as inline bytes.
pub(in crate::transcript) fn preserve_file_image_links(local: &Value, server: &mut Value) -> bool {
    if local.get("role").and_then(Value::as_str) != Some("user")
        || server.get("role").and_then(Value::as_str) != Some("user")
    {
        return false;
    }
    let Some(local_content) = local.get("content").and_then(Value::as_array) else {
        return false;
    };
    let local_images: Vec<Value> = local_content
        .iter()
        .filter(|block| block.get("type").and_then(Value::as_str) == Some("image"))
        .map(|block| block["attachment"].clone())
        .collect();
    let Some(server_content) = server.get_mut("content").and_then(Value::as_array_mut) else {
        return false;
    };
    let server_image_count = server_content
        .iter()
        .filter(|block| block.get("type").and_then(Value::as_str) == Some("image"))
        .count();
    if local_images.len() != server_image_count {
        return false;
    }
    let mut changed = false;
    for (block, attachment) in server_content
        .iter_mut()
        .filter(|block| block.get("type").and_then(Value::as_str) == Some("image"))
        .zip(local_images)
    {
        let local_is_file =
            attachment.pointer("/source/kind").and_then(Value::as_str) == Some("file");
        let server_is_inline = block
            .pointer("/attachment/source/kind")
            .and_then(Value::as_str)
            == Some("inline");
        if local_is_file && server_is_inline {
            block["attachment"] = attachment;
            changed = true;
        }
    }
    changed
}
