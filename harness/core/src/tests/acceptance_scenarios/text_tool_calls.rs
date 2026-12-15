use super::*;

const WRITTEN_READ_FILE_CALL: &str = "Let me read the notes.\n<tool_call>\n{\"name\": \"read_file\", \"arguments\": {\"path\": \"notes.txt\",}}\n</tool_call>";
const WRITTEN_READ_FILE_FEEDBACK: &str = "Your previous response was discarded because it contained a `read_file` tool call written as text, which could not be read, so no tool ran. If you meant to call a tool, call it with its arguments as one valid JSON object that matches its input schema. If you meant to show tool-call syntax, put it in a code block.";

/// Sends a reply that writes a `read_file` call as text. Checks that Core
/// discards it and asks again with feedback, at `next_iteration`.
fn written_call_retried(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    completion: &Value,
    next_iteration: u64,
) -> Value {
    let next = runtime
        .apply(
            text_completion(completion, WRITTEN_READ_FILE_CALL),
            running(turn_id).dispatch(llm_call(next_iteration)).observe(
                agent_completion_candidate_discarded(turn_id, completion, "retry"),
            ),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next,
        "append",
        &[model_user_text(WRITTEN_READ_FILE_FEEDBACK)],
    );
    next
}

fn turn_limited_to(max_iterations: u32) -> HarnessConfig {
    let mut config = config();
    config.settings.turn = serde_json::from_value(json!({"max_iterations": max_iterations}))
        .expect("turn settings deserialize");
    config
}

///
/// *Prepare*: A turn offers the model the `read_file` tool.
/// *Do*: Answer with a reply that writes a `read_file` call as text with invalid JSON, then call the tool, then answer.
/// *Assert*: Core discards the written call without running anything and asks again with feedback that names the tool; the next reply's tool call runs and the turn ends on the final answer.
///
#[test]
fn a_tool_call_written_as_text_is_asked_for_again() {
    // Prepare
    let turn_id = "turn-written-tool-call";
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn(turn_id, "summarize notes.txt");

    // Do
    let second = written_call_retried(&mut runtime, turn_id, &first, 1);
    let calls = vec![tool_call(
        "read-notes",
        "read_file",
        json!({"path": "notes.txt"}),
    )];
    let read = runtime
        .complete_with_tool_calls(
            turn_id,
            &second,
            &calls,
            [runtime_tool(
                "file_system.read_file",
                json!({"path": "notes.txt"}),
            )],
        )
        .only_action();
    let read_result = text_tool_success(&read, "buy milk");
    let last = runtime
        .apply(
            read_result.clone(),
            running(turn_id)
                .dispatch(llm_call(2))
                .observe_completed_tool_result(&read, &read_result, 1),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &last, "The notes say: buy milk.");

    // Assert
    runtime.assert_last_model_message_update(
        &last,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            model_tool_text("read-notes", "read_file", "buy milk"),
        ],
    );
}

///
/// *Prepare*: A turn offers the model the `read_file` tool.
/// *Do*: Answer four times in a row with a reply that writes a `read_file` call as text.
/// *Assert*: The first three replies are discarded and asked for again; the fourth is committed as the turn's answer, so a model that keeps writing calls as text cannot hold the turn open.
///
#[test]
fn written_tool_calls_are_asked_for_again_three_times_in_a_row() {
    // Prepare
    let turn_id = "turn-written-tool-call-budget";
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn(turn_id, "summarize notes.txt");

    // Do
    let second = written_call_retried(&mut runtime, turn_id, &first, 1);
    let third = written_call_retried(&mut runtime, turn_id, &second, 2);
    let fourth = written_call_retried(&mut runtime, turn_id, &third, 3);
    runtime.finish_turn_with_text(turn_id, &fourth, WRITTEN_READ_FILE_CALL);

    // Assert
    assert_eq!(fourth["iteration"], 3);
}

///
/// *Prepare*: A turn offers the model the `read_file` tool, and Core already asked again three times in a row for written calls.
/// *Do*: Answer with a real `read_file` call, then again with a call written as text.
/// *Assert*: The accepted tool call resets the count, so the next written call is asked for again instead of ending the turn.
///
#[test]
fn an_accepted_reply_resets_the_written_tool_call_count() {
    // Prepare
    let turn_id = "turn-written-tool-call-reset";
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn(turn_id, "summarize notes.txt");
    let second = written_call_retried(&mut runtime, turn_id, &first, 1);
    let third = written_call_retried(&mut runtime, turn_id, &second, 2);
    let fourth = written_call_retried(&mut runtime, turn_id, &third, 3);

    // Do
    let calls = vec![tool_call(
        "read-notes",
        "read_file",
        json!({"path": "notes.txt"}),
    )];
    let read = runtime
        .complete_with_tool_calls(
            turn_id,
            &fourth,
            &calls,
            [runtime_tool(
                "file_system.read_file",
                json!({"path": "notes.txt"}),
            )],
        )
        .only_action();
    let read_result = text_tool_success(&read, "buy milk");
    let fifth = runtime
        .apply(
            read_result.clone(),
            running(turn_id)
                .dispatch(llm_call(4))
                .observe_completed_tool_result(&read, &read_result, 1),
        )
        .only_action();
    let sixth = written_call_retried(&mut runtime, turn_id, &fifth, 5);

    // Assert
    assert_eq!(sixth["iteration"], 5);
}

///
/// *Prepare*: A turn offers the model the `read_file` tool.
/// *Do*: Answer with text that shows tool-call syntax inside a code block and an inline code span.
/// *Assert*: Code is not read as a call, so the reply is the turn's answer.
///
#[test]
fn tool_call_syntax_shown_as_code_is_an_answer() {
    // Prepare
    let turn_id = "turn-tool-call-syntax-as-code";
    let mut runtime = SynchronousRuntime::new(config());
    let completion = runtime.start_turn(turn_id, "how does the model call tools?");
    let answer = "It wraps each call in `<tool_call>` tags:\n```\n<tool_call>\n{\"name\": \"read_file\", \"arguments\": {\"path\": \"notes.txt\"}}\n</tool_call>\n```";

    // Do
    runtime.finish_turn_with_text(turn_id, &completion, answer);

    // Assert
    assert_eq!(completion["iteration"], 0);
}

///
/// *Prepare*: A turn is limited to two iterations and offers the model the `read_file` tool.
/// *Do*: Answer twice with a reply that writes a `read_file` call as text.
/// *Assert*: The first is asked for again; the second is committed as the turn's answer, because asking again would spend the turn's last iteration.
///
#[test]
fn a_written_tool_call_does_not_spend_the_last_iteration() {
    // Prepare
    let turn_id = "turn-written-tool-call-last-iteration";
    let mut runtime = SynchronousRuntime::new(turn_limited_to(2));
    let first = runtime.start_turn(turn_id, "summarize notes.txt");

    // Do
    let second = written_call_retried(&mut runtime, turn_id, &first, 1);
    runtime.finish_turn_with_text(turn_id, &second, WRITTEN_READ_FILE_CALL);

    // Assert
    assert_eq!(second["iteration"], 1);
}

///
/// *Prepare*: A turn offers the model the `read_file` tool, and Core asked again twice in a row for written calls.
/// *Do*: Restore Core from its checkpoint, then answer four more times with a written call.
/// *Assert*: The checkpoint does not hold the count, so the restored Core asks again three more times and commits the fourth written call as the turn's answer.
///
#[test]
fn a_restored_turn_starts_the_written_tool_call_count_again() {
    // Prepare
    let turn_id = "turn-written-tool-call-restore";
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn(turn_id, "summarize notes.txt");
    let second = written_call_retried(&mut runtime, turn_id, &first, 1);
    let third = written_call_retried(&mut runtime, turn_id, &second, 2);
    let checkpoint = runtime.checkpoint_value();

    // Do
    runtime.restart_from_checkpoint();
    let restored = runtime
        .apply(
            json!({
                "type": "completion_model_input_resync_requested",
                "action_id": action_id(&third),
            }),
            running(turn_id).refresh(llm_call(2)),
        )
        .only_action();
    let fourth = written_call_retried(&mut runtime, turn_id, &restored, 3);
    let fifth = written_call_retried(&mut runtime, turn_id, &fourth, 4);
    let sixth = written_call_retried(&mut runtime, turn_id, &fifth, 5);
    runtime.finish_turn_with_text(turn_id, &sixth, WRITTEN_READ_FILE_CALL);

    // Assert
    assert!(checkpoint["turn"].get("text_tool_call_retries").is_none());
    assert_eq!(sixth["iteration"], 5);
}

///
/// *Prepare*: A turn offers the model the `read_file` tool, and a post-LLM Hook is bound.
/// *Do*: Answer with a reply that writes a `read_file` call as text.
/// *Assert*: Core discards the reply before the Hook sees it: the only Action is the next model call.
///
#[test]
fn a_written_tool_call_is_discarded_before_any_hook() {
    // Prepare
    let turn_id = "turn-written-tool-call-hook";
    let mut runtime = SynchronousRuntime::new(config_with_post_llm_hook());
    let first = runtime.start_turn(turn_id, "summarize notes.txt");

    // Do
    let second = written_call_retried(&mut runtime, turn_id, &first, 1);

    // Assert
    assert_eq!(second["type"], "llm_call");
}

///
/// *Prepare*: A turn offers the model the `read_file` tool.
/// *Do*: Answer with the tool name glued to broken JSON arguments, the text a server leaves when it strips the tool-call tokens and cannot parse the rest.
/// *Assert*: Core reads it as a `read_file` call written as text and asks again with feedback that names the tool.
///
#[test]
fn a_tool_name_glued_to_its_arguments_is_asked_for_again() {
    // Prepare
    let turn_id = "turn-glued-tool-call";
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn(turn_id, "summarize notes.txt");

    // Do
    let second =
        runtime
            .apply(
                text_completion(&first, "Let me read it.read_file{\"path\": \"notes.txt\",}"),
                running(turn_id).dispatch(llm_call(1)).observe(
                    agent_completion_candidate_discarded(turn_id, &first, "retry"),
                ),
            )
            .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &second,
        "append",
        &[model_user_text(WRITTEN_READ_FILE_FEEDBACK)],
    );
}

///
/// *Prepare*: A turn offers the model the `read_file` tool; output-limit recovery is off, as by default.
/// *Do*: Answer with a reply cut off at the output limit while it writes a `read_file` call as text.
/// *Assert*: A cut-off reply is left to output-limit recovery, so with it off the reply is the turn's answer, with the `output_limit` stop reason.
///
#[test]
fn a_cut_off_reply_is_not_read_for_a_written_tool_call() {
    // Prepare
    let turn_id = "turn-written-tool-call-cut-off";
    let mut runtime = SynchronousRuntime::new(config());
    let completion = runtime.start_turn(turn_id, "summarize notes.txt");
    let mut cut_off = text_completion(&completion, WRITTEN_READ_FILE_CALL);
    cut_off["result"]["finish_reason"] = json!("length");
    let mut candidate = text_candidate(WRITTEN_READ_FILE_CALL);
    candidate["finish_reason"] = json!("length");

    // Do
    runtime.apply(
        cut_off,
        completed(
            turn_id,
            vec![json!({"type": "text", "text": WRITTEN_READ_FILE_CALL})],
        )
        .observe(json!({
            "type": "assistant_message_committed",
            "turn_id": turn_id,
            "action_id": action_id(&completion),
            "candidate": candidate,
        }))
        .observe(turn_completed_at_output_limit(
            turn_id,
            WRITTEN_READ_FILE_CALL,
        )),
    );

    // Assert
    assert_eq!(completion["iteration"], 0);
}
