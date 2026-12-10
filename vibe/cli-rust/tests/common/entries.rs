//! History-entry JSON as the app-server sends it.

use serde_json::{json, Value};

/// A history entry under construction; `json()` or `wrapped()` finishes it.
pub struct Entry(Value);

/// A text message, without a generation status.
pub fn msg(id: &str, role: &str, text: &str) -> Entry {
    Entry(json!({
        "id": id,
        "type": "message",
        "role": role,
        "content": [{"type": "text", "text": text}],
    }))
}

pub fn user(id: &str, text: &str) -> Entry {
    msg(id, "user", text)
}

pub fn assistant(id: &str, text: &str) -> Entry {
    msg(id, "assistant", text)
}

/// A tool run of `kind` (`shell`, `file_edit`...) in `status`.
pub fn effect(id: &str, kind: &str, status: &str) -> Entry {
    Entry(
        json!({"id": id, "type": "effect", "detail": {"kind": kind}, "state": {"status": status}}),
    )
}

pub fn reasoning(id: &str, text: &str) -> Entry {
    Entry(json!({"id": id, "type": "reasoning", "text": text}))
}

/// A notice whose detail is of `kind` (`hook_completed`, `compaction`...).
pub fn notice(id: &str, kind: &str) -> Entry {
    Entry(
        json!({"id": id, "type": "notice", "level": "info", "message": kind, "detail": {"kind": kind}}),
    )
}

/// An entry of a `type` this client does not model.
pub fn unknown(id: &str, kind: &str) -> Entry {
    Entry(json!({"id": id, "type": kind}))
}

impl Entry {
    pub fn set(mut self, key: &str, value: impl Into<Value>) -> Self {
        self.0[key] = value.into();
        self
    }

    pub fn turn(self, turn_id: &str) -> Self {
        self.set("turnId", turn_id)
    }

    pub fn status(self, status: &str) -> Self {
        self.set("generationStatus", status)
    }

    pub fn completed(self) -> Self {
        self.status("completed")
    }

    pub fn local(self) -> Self {
        self.set("local", true)
    }

    pub fn json(self) -> Value {
        self.0
    }

    /// The `{"entry": ...}` event a transcript adds.
    pub fn wrapped(self) -> Value {
        json!({ "entry": self.0 })
    }
}

impl From<Entry> for Value {
    fn from(entry: Entry) -> Self {
        entry.0
    }
}
