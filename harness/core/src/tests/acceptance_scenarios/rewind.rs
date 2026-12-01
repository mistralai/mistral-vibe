//! In-place rewinds: Core cuts its own conversation and keeps everything else it holds.

use super::instructions_support::*;
use super::*;
use crate::core::Message;
use crate::core::testing::assistant_text;

fn cut(user_messages: usize, context_messages: usize) -> Value {
    json!({"user_messages": user_messages, "context_messages": context_messages})
}

fn model_imported_system(text: &str) -> Value {
    json!({"role": "system", "content": [{"type": "text", "text": text}]})
}

/// *Prepare*: A Session created from history that holds a system message, given instructions,
/// then two finished Turns.
/// *Do*: Rewind to the second Turn's message, restore Core from its checkpoint, and start a Turn.
/// *Assert*: The model input replaces the conversation: the imported system message, the
/// imported exchange, the instructions note and the first Turn stay, and the second is gone.
#[test]
fn a_rewind_keeps_imported_system_messages_and_instructions_before_its_anchor() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        config(),
        vec![
            Message::system_text("You review payments."),
            Message::user_text("hello"),
            assistant_text("hi"),
        ],
    );
    runtime.apply(upsert("style", "terse"), idle());
    run_turn(&mut runtime, "first", "one", "1");
    run_turn(&mut runtime, "second", "two", "2");

    // Do
    runtime
        .rewind_conversation(cut(1, 0))
        .expect("the rewind cuts");
    runtime.restart_from_checkpoint();
    let action = start(&mut runtime, "third", "three");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            model_imported_system("You review payments."),
            model_user_text("hello"),
            model_assistant_text("hi"),
            note("style", "terse"),
            model_user_text("one"),
            model_assistant_text("1"),
            model_user_text("three"),
        ],
    );
}

/// *Prepare*: A Session whose instructions changed after its first Turn, then after its second.
/// *Do*: Rewind to the second Turn's message, start a Turn, then delete the instructions.
/// *Assert*: The rewound conversation holds the change made before the anchor and drops the
/// one made after it. The key stays live, so the delete is accepted.
#[test]
fn a_rewind_keeps_instructions_set_before_its_anchor_and_undoes_later_ones() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    runtime.apply(upsert("style", "terse"), idle());
    run_turn(&mut runtime, "first", "one", "1");
    runtime.apply(upsert("style", "verbose"), idle());
    run_turn(&mut runtime, "second", "two", "2");
    runtime.apply(upsert("style", "loud"), idle());

    // Do
    runtime
        .rewind_conversation(cut(1, 0))
        .expect("the rewind cuts");
    let action = start(&mut runtime, "third", "three");
    runtime.finish_turn_with_text("third", &action, "3");
    runtime.apply(
        json!({"type": "instructions_delete", "key": "style"}),
        idle(),
    );

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            note("style", "terse"),
            model_user_text("one"),
            model_assistant_text("1"),
            overwrite_note("style", "verbose"),
            model_user_text("three"),
        ],
    );
}

/// *Prepare*: A finished Turn, then context and instructions given before a second Turn.
/// *Do*: Rewind to the second Turn's message, with its one context message, and start a Turn.
/// *Assert*: The context message is gone with the message, and the instructions, set before
/// it, stay.
#[test]
fn a_rewind_removes_the_anchors_context_and_keeps_the_instructions_given_with_it() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    run_turn(&mut runtime, "first", "one", "1");
    runtime.apply(context_message("open file"), idle());
    runtime.apply(upsert("style", "terse"), idle());
    run_turn(&mut runtime, "second", "two", "2");

    // Do
    runtime
        .rewind_conversation(cut(1, 1))
        .expect("the rewind cuts");
    let action = start(&mut runtime, "third", "three");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            model_user_text("one"),
            model_assistant_text("1"),
            note("style", "terse"),
            model_user_text("three"),
        ],
    );
}

/// *Prepare*: Two finished Turns.
/// *Do*: Rewind with no user message to remove.
/// *Assert*: The conversation is unchanged, and the next model input still replaces it.
#[test]
fn a_rewind_that_removes_no_message_keeps_the_conversation() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    run_turn(&mut runtime, "first", "one", "1");

    // Do
    runtime
        .rewind_conversation(cut(0, 0))
        .expect("the rewind cuts");
    let action = start(&mut runtime, "second", "two");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            model_user_text("one"),
            model_assistant_text("1"),
            model_user_text("two"),
        ],
    );
}

/// *Prepare*: Two finished Turns.
/// *Do*: Rewind to the first Turn's message, checkpoint and restore, then start a Turn.
/// *Assert*: Core holds no conversation, as a new Session, and the Turn's input is the system
/// prompt and its message.
#[test]
fn a_rewind_to_the_first_message_leaves_no_conversation() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    run_turn(&mut runtime, "first", "one", "1");
    run_turn(&mut runtime, "second", "two", "2");

    // Do
    runtime
        .rewind_conversation(cut(2, 0))
        .expect("the rewind cuts");
    runtime.restart_from_checkpoint();
    let action = start(&mut runtime, "third", "three");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[model_system(), model_user_text("three")],
    );
}

/// *Prepare*: A Session with one finished Turn, and one with a running Turn.
/// *Do*: Rewind past every user message, before context the message did not come with, and
/// during the running Turn.
/// *Assert*: Each rewind is refused and leaves the conversation as it was.
#[test]
fn a_rewind_core_cannot_place_or_that_meets_a_running_turn_is_refused() {
    // Prepare
    let mut idle_runtime = SynchronousRuntime::new(config());
    run_turn(&mut idle_runtime, "first", "one", "1");
    let before = idle_runtime.checkpoint_value();
    let mut busy_runtime = SynchronousRuntime::new(config());
    start(&mut busy_runtime, "first", "one");
    let busy_before = busy_runtime.checkpoint_value();

    // Do
    let too_many = idle_runtime.rewind_conversation(cut(2, 0));
    let no_context = idle_runtime.rewind_conversation(cut(1, 1));
    let running = busy_runtime.rewind_conversation(cut(1, 0));

    // Assert
    assert!(too_many.unwrap_err().contains("fewer than the 2"));
    assert!(no_context.unwrap_err().contains("context messages"));
    assert_eq!(
        running.unwrap_err(),
        "Core rewinds only an idle conversation"
    );
    assert_eq!(idle_runtime.checkpoint_value(), before);
    assert_eq!(busy_runtime.checkpoint_value(), busy_before);
}

/// *Prepare*: A finished Turn whose completion reported its context size, and one whose
/// Session then received a notification Core holds for the next Turn.
/// *Do*: Rewind each to its Turn's message.
/// *Assert*: The first rewind ends the Turn that ended with the conversation it removed, and
/// drops the context size measured on it. The second is refused, as its pending input belongs
/// to a conversation the rewind would change, and leaves Core as it was.
#[test]
fn a_rewind_drops_the_measured_context_size_and_is_refused_with_input_pending() {
    // Prepare
    let mut measured = SynchronousRuntime::new(config());
    let action = measured.start_turn("first", "one");
    let mut reply = text_completion(&action, "1");
    reply["result"]["usage"]["input_tokens"] = json!(500);
    reply["result"]["usage"]["total_tokens"] = json!(520);
    let mut committed = assistant_text_committed("first", &action, "1");
    committed["candidate"]["usage"] = reply["result"]["usage"].clone();
    measured.apply(
        reply,
        completed("first", vec![json!({"type": "text", "text": "1"})])
            .observe(committed)
            .observe(turn_completed("first", "1")),
    );
    let measured_before = measured.inspection_value();
    let mut pending = SynchronousRuntime::new(config());
    run_turn(&mut pending, "first", "one", "1");
    let notification = json!({
        "id": "research-result",
        "source": {
            "type": "agent_result",
            "sender_agent_path": "/root/research",
            "termination": {"outcome": "completed", "output": {"archive": "checked"}},
        },
        "level": "info",
        "message": "Research completed",
    });
    pending.apply(
        json!({"type": "notification", "notification": notification}),
        completed("first", vec![json!({"type": "text", "text": "1"})])
            .observe(json!({"type": "notification_received", "notification": notification})),
    );
    let pending_before = pending.checkpoint_value();

    // Do
    measured
        .rewind_conversation(cut(1, 0))
        .expect("the rewind cuts");
    let refused = pending.rewind_conversation(cut(1, 0));

    // Assert
    let measured_after = measured.inspection_value();
    assert_eq!(
        (
            &measured_before["status"],
            &measured_before["context_tokens"]
        ),
        (&json!("completed"), &json!(520))
    );
    assert_eq!(
        (&measured_after["status"], &measured_after["context_tokens"]),
        (&json!("idle"), &Value::Null)
    );
    assert_eq!(
        measured_after["token_usage"],
        measured_before["token_usage"]
    );
    assert_eq!(
        refused.unwrap_err(),
        "Core rewinds only an idle conversation"
    );
    assert_eq!(pending.checkpoint_value(), pending_before);
}
