//! Builders the keyed-instructions scenarios share: notes as the model reads
//! them, instructions commands, and Turns.

use super::*;

pub(super) const PREAMBLE: &str = r#"You are continuing a trajectory after a context compaction.

Here are some of the most recent previous user messages, preserved verbatim where possible. Treat them as prior context, not as new requests.

<previous_user_messages>"#;

pub(super) fn upsert(key: &str, content: &str) -> Value {
    json!({"type": "instructions_upsert", "key": key, "content": content})
}

pub(super) fn context_message(text: &str) -> Value {
    json!({"type": "context_message", "content": [{"type": "text", "text": text}]})
}

/// The note that delivers `content` for `key`, as the model reads it.
pub(super) fn note(key: &str, content: &str) -> Value {
    model_context_text(&format!(
        "<Instructions key=\"{key}\">\n{content}\n</Instructions>"
    ))
}

/// The note that delivers `content` for a live `key` and says its previous
/// text no longer applies.
pub(super) fn overwrite_note(key: &str, content: &str) -> Value {
    model_context_text(&format!(
        "Instructions `{key}` have been overwritten: the previous text no longer applies.\n<Instructions key=\"{key}\">\n{content}\n</Instructions>"
    ))
}

pub(super) fn invalid_command(message: &str) -> Value {
    json!({"code": "invalid_command", "error": {
        "code": "invalid_command", "message": message,
        "retryable": false, "details": null,
    }})
}

/// The rejection of a configuration Core refuses, naming the refused setting.
pub(super) fn invalid_configuration(field: &str, message: &str) -> Value {
    json!({"code": "invalid_command", "error": {
        "code": "invalid_command", "message": message,
        "retryable": false, "details": {"field": field},
    }})
}

/// Text of about `tokens` estimated tokens.
pub(super) fn text_of_tokens(tokens: usize) -> String {
    "k".repeat(tokens * 4)
}

/// Starts a Turn and returns its completion Action.
pub(super) fn start(runtime: &mut SynchronousRuntime, turn_id: &str, text: &str) -> Value {
    runtime
        .apply(
            user_message(turn_id, text, "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, text)),
        )
        .only_action()
}

/// Runs a Turn that answers `answer` and returns its completion Action.
pub(super) fn run_turn(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    text: &str,
    answer: &str,
) -> Value {
    let action = start(runtime, turn_id, text);
    runtime.finish_turn_with_text(turn_id, &action, answer);
    action
}
