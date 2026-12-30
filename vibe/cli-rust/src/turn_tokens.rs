//! The running turn's output tokens, shown on the loading line: billed calls plus an estimate of the one streaming.

use serde_json::Value;

use crate::app::{App, Status};

/// Characters per token for the streaming call's estimate.
const CHARS_PER_TOKEN: u64 = 4;
/// The patch paths a streaming model call appends to: reasoning text, then assistant text.
const STREAMED_PATHS: [&str; 2] = ["/text", "/content/0/text"];

/// Output tokens since the turn started.
#[derive(Default)]
pub struct TurnTokens {
    /// Completion tokens of the calls that settled this turn.
    billed: u64,
    /// The session's completion tokens at the last reading; `None` until one comes after a resumed turn.
    reading: Option<u64>,
    /// Characters streamed by the call still running.
    streamed: u64,
}

/// A turn starts counting from the session's current completion tokens.
pub fn start(app: &mut App, resumed: bool) {
    let reading = (!resumed).then_some(app.session.stats.session_completion_tokens);
    app.session.turn_tokens = TurnTokens {
        reading,
        ..TurnTokens::default()
    };
}

/// A stats reading bills the calls settled since the last one, replacing their estimate.
pub fn on_stats(app: &mut App, completion_tokens: u64) {
    let tokens = &mut app.session.turn_tokens;
    if let Some(previous) = tokens
        .reading
        .filter(|&previous| completion_tokens > previous)
    {
        tokens.billed += completion_tokens - previous;
        tokens.streamed = 0;
    }
    tokens.reading = Some(completion_tokens);
}

/// An entry update's streamed reasoning or assistant text.
pub fn on_patch(app: &mut App, params: &Value) {
    let ops = params.get("patch").and_then(Value::as_array);
    let ops = ops.map(Vec::as_slice).unwrap_or(&[]);
    let chars: usize = STREAMED_PATHS
        .iter()
        .map(|path| {
            crate::transcript::patch::appended_text(ops, path)
                .chars()
                .count()
        })
        .sum();
    app.session.turn_tokens.streamed += chars as u64;
}

/// A streaming entry's opening reasoning or assistant text.
pub fn on_added(app: &mut App, entry: &Value) {
    if entry.get("generationStatus").and_then(Value::as_str) != Some("in_progress") {
        return;
    }
    let chars: usize = STREAMED_PATHS
        .iter()
        .filter_map(|path| entry.pointer(path).and_then(Value::as_str))
        .map(|text| text.chars().count())
        .sum();
    app.session.turn_tokens.streamed += chars as u64;
}

/// The turn's output tokens so far, `None` before the first one or when no turn is running.
pub fn shown(app: &App) -> Option<u64> {
    let tokens = &app.session.turn_tokens;
    let count = tokens.billed + tokens.streamed.div_ceil(CHARS_PER_TOKEN);
    (count > 0 && matches!(app.session.status, Status::Generating { .. })).then_some(count)
}
