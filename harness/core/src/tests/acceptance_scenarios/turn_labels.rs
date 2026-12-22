//! Turn ID labels: each Turn group of the conversation carries the ID of its Turn, through
//! export, import and checkpoint restore.

use super::*;

/// Each exported message as `[turn_index, turn_id, what]`: `what` is a user message's first
/// text, or the role of any other message.
pub(super) fn labelled_messages(seed: &Value) -> Vec<Value> {
    seed["messages"]
        .as_array()
        .expect("a conversation seed holds messages")
        .iter()
        .map(|item| {
            let message = &item["message"];
            let what = match message["role"].as_str() {
                Some("user") => message["content"][0]["text"].clone(),
                _ => message["role"].clone(),
            };
            json!([
                item["turn_index"],
                item.get("turn_id").cloned().unwrap_or(Value::Null),
                what,
            ])
        })
        .collect()
}

fn export_all(runtime: &SynchronousRuntime) -> Value {
    runtime.export_conversation(json!({"mode": "forked", "turns": "all"}))
}

fn context_message(text: &str) -> Value {
    json!({
        "type": "context_message",
        "content": [{"type": "text", "text": text}],
    })
}

/// Starts a Turn after the first one. Returns its completion Action.
fn start_next_turn(runtime: &mut SynchronousRuntime, turn_id: &str, text: &str) -> Value {
    runtime
        .apply(
            user_message(turn_id, text, "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, text)),
        )
        .only_action()
}

/// A Session that ran `turn-a` to its end, then got context while idle, then started `turn-b`,
/// whose tool call still runs.
fn runtime_with_a_running_tool_call() -> SynchronousRuntime {
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn("turn-a", "first request");
    runtime.finish_turn_with_text("turn-a", &first, "first answer");
    runtime.apply(context_message("the deploy finished"), idle());
    let second = start_next_turn(&mut runtime, "turn-b", "read a.txt");
    runtime.complete_with_tool_calls(
        "turn-b",
        &second,
        &[tool_call("call-a", "read_file", json!({"path": "a.txt"}))],
        [runtime_tool(
            "file_system.read_file",
            json!({"path": "a.txt"}),
        )],
    );
    runtime
}

/// *Prepare*: A Session runs `turn-a` to its end, then gets context while idle.
/// *Do*: Export the conversation while the context waits, and again while `turn-b` waits on
/// its tool call.
/// *Assert*: The waiting context has no label until `turn-b` adopts its group. Each group then
/// carries its Turn's ID, including the result that closes the running call.
#[test]
fn an_export_labels_each_turn_group_with_its_turn() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn("turn-a", "first request");
    runtime.finish_turn_with_text("turn-a", &first, "first answer");
    runtime.apply(context_message("the deploy finished"), idle());

    // Do
    let waiting = export_all(&runtime);
    let second = start_next_turn(&mut runtime, "turn-b", "read a.txt");
    runtime.complete_with_tool_calls(
        "turn-b",
        &second,
        &[tool_call("call-a", "read_file", json!({"path": "a.txt"}))],
        [runtime_tool(
            "file_system.read_file",
            json!({"path": "a.txt"}),
        )],
    );
    let running_turn = export_all(&runtime);

    // Assert
    assert_eq!(
        labelled_messages(&waiting),
        vec![
            json!([0, "turn-a", "first request"]),
            json!([0, "turn-a", "assistant"]),
            json!([1, null, "the deploy finished"]),
        ]
    );
    assert_eq!(
        labelled_messages(&running_turn),
        vec![
            json!([0, "turn-a", "first request"]),
            json!([0, "turn-a", "assistant"]),
            json!([1, "turn-b", "the deploy finished"]),
            json!([1, "turn-b", "read a.txt"]),
            json!([1, "turn-b", "assistant"]),
            json!([1, "turn-b", "tool"]),
        ]
    );
}

/// *Prepare*: A pre-agent hook is bound, and `turn-a` ran to its end.
/// *Do*: The hook skips `turn-b`, then `turn-c` runs.
/// *Assert*: `turn-b` committed no message and has no group: `turn-c` takes the next one.
#[test]
fn a_turn_that_commits_no_message_has_no_group() {
    // Prepare
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": "pre-agent",
        "point": "pre_agent_turn",
        "order": 0,
        "selector": {"type": "always"},
    }]))
    .expect("pre-agent hook config deserializes");
    let mut runtime = SynchronousRuntime::new(config);
    let pre_agent = |text: &str| {
        hook_call(
            "pre_agent_turn",
            &["pre-agent"],
            json!({"user_content": [{"type": "text", "text": text}]}),
        )
    };
    let continue_with =
        |text: &str| json!({"type": "continue", "user_content": [{"type": "text", "text": text}]});
    let hook = runtime
        .apply(
            user_message("turn-a", "first request", "queue"),
            running("turn-a")
                .dispatch(pre_agent("first request"))
                .observe(turn_started("turn-a", "first request")),
        )
        .only_action();
    let first = runtime
        .apply(
            hook_completed(&hook, "pre_agent_turn", continue_with("first request")),
            running("turn-a")
                .observe(turn_input_settled_committed("turn-a", "first request"))
                .dispatch(llm_call(0)),
        )
        .only_action();
    runtime.finish_turn_with_text("turn-a", &first, "first answer");

    // Do
    let hook = runtime
        .apply(
            user_message("turn-b", "skipped request", "queue"),
            running("turn-b")
                .dispatch(pre_agent("skipped request"))
                .observe(turn_started("turn-b", "skipped request")),
        )
        .only_action();
    let reason = vec![json!({"type": "text", "text": "disabled"})];
    runtime.apply(
        hook_completed(
            &hook,
            "pre_agent_turn",
            json!({"type": "skip", "reason": reason.clone()}),
        ),
        completed("turn-b", reason.clone())
            .observe(turn_input_discarded("turn-b", "skipped", "skipped request"))
            .observe(turn_completed_skipped("turn-b", reason)),
    );
    let after_skip = export_all(&runtime);
    let hook = runtime
        .apply(
            user_message("turn-c", "third request", "queue"),
            running("turn-c")
                .dispatch(pre_agent("third request"))
                .observe(turn_started("turn-c", "third request")),
        )
        .only_action();
    let third = runtime
        .apply(
            hook_completed(&hook, "pre_agent_turn", continue_with("third request")),
            running("turn-c")
                .observe(turn_input_settled_committed("turn-c", "third request"))
                .dispatch(llm_call(0)),
        )
        .only_action();
    runtime.finish_turn_with_text("turn-c", &third, "third answer");
    let after_third = export_all(&runtime);

    // Assert
    assert_eq!(
        labelled_messages(&after_skip),
        vec![
            json!([0, "turn-a", "first request"]),
            json!([0, "turn-a", "assistant"]),
        ]
    );
    assert_eq!(
        labelled_messages(&after_third),
        vec![
            json!([0, "turn-a", "first request"]),
            json!([0, "turn-a", "assistant"]),
            json!([1, "turn-c", "third request"]),
            json!([1, "turn-c", "assistant"]),
        ]
    );
}

/// *Prepare*: A source Session that ran `turn-a` and runs `turn-b`, exported in full.
/// *Do*: Create a Session from the export, run `turn-child` there, and export it.
/// *Assert*: The imported groups keep their labels, and the new Turn's group carries its own.
#[test]
fn an_imported_conversation_keeps_its_labels() {
    // Prepare
    let source = runtime_with_a_running_tool_call();
    let seed = export_all(&source);

    // Do
    let mut child = SynchronousRuntime::new_with_conversation(config(), seed.clone());
    let reexported = export_all(&child);
    let turn = start_next_turn(&mut child, "turn-child", "continue");
    child.finish_turn_with_text("turn-child", &turn, "done");
    let after_turn = export_all(&child);

    // Assert
    assert_eq!(reexported, seed);
    assert_eq!(
        labelled_messages(&after_turn),
        vec![
            json!([0, "turn-a", "first request"]),
            json!([0, "turn-a", "assistant"]),
            json!([1, "turn-b", "the deploy finished"]),
            json!([1, "turn-b", "read a.txt"]),
            json!([1, "turn-b", "assistant"]),
            json!([1, "turn-b", "tool"]),
            json!([2, "turn-child", "continue"]),
            json!([2, "turn-child", "assistant"]),
        ]
    );
}

/// *Prepare*: The checkpoint of a Session that ran `turn-a`, with every Turn ID removed, as a
/// release without labels wrote it.
/// *Do*: Restore it, then run `turn-b`.
/// *Assert*: The restored groups have no label, and `turn-b`'s group carries its ID.
#[test]
fn a_checkpoint_without_labels_restores_unlabelled() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn("turn-a", "first request");
    runtime.finish_turn_with_text("turn-a", &first, "first answer");
    let mut checkpoint = runtime.checkpoint_value();
    let messages = checkpoint["context"]["messages"]
        .as_array_mut()
        .expect("the checkpoint holds the model context");
    for message in messages.iter_mut() {
        message
            .as_object_mut()
            .expect("a checkpoint message is an object")
            .remove("turn_id")
            .expect("the message is labelled");
    }

    // Do
    runtime.restore_checkpoint_value(checkpoint, config());
    let restored = export_all(&runtime);
    let second = start_next_turn(&mut runtime, "turn-b", "second request");
    runtime.finish_turn_with_text("turn-b", &second, "second answer");
    let after_turn = export_all(&runtime);

    // Assert
    assert_eq!(
        labelled_messages(&restored),
        vec![
            json!([0, null, "first request"]),
            json!([0, null, "assistant"]),
        ]
    );
    assert_eq!(
        labelled_messages(&after_turn),
        vec![
            json!([0, null, "first request"]),
            json!([0, null, "assistant"]),
            json!([1, "turn-b", "second request"]),
            json!([1, "turn-b", "assistant"]),
        ]
    );
}
