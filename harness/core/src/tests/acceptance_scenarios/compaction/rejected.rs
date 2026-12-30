//! Requests the provider rejects as invalid: which part of the rejected turn leaves the
//! model context after a compaction.

use super::super::instructions_support::context_message;
use super::super::read_file_images::{PNG_BASE64, REJECTED_IMAGE_NOTE, image_read_result};
use super::*;
use rstest::rstest;

/// *Prepare*: A manual compaction rebuilt the history, and the next turn's first request is
/// in flight.
/// *Do*: The provider rejects that request, then the user sends another message.
/// *Assert*: The rejected turn leaves the model context, and the next request replaces the
/// model input with the compacted history and the new message only.
#[test]
fn a_rejected_request_after_a_manual_compaction_leaves_the_model_context() {
    // Prepare
    let rejected_turn_id = "turn-rejected-after-compaction";
    let next_turn_id = "turn-after-compaction-rejection";
    let history = vec![
        Message::user_text("an earlier request"),
        assistant_text("an earlier answer"),
    ];
    let mut runtime = SynchronousRuntime::new_with_history(automatic_compaction_config(), history);
    let compaction = runtime
        .apply(
            compact(""),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();
    let mut compacted = context_compacted("", &compaction, "the earlier work");
    compacted["turn_id"] = Value::Null;
    compacted["trigger"] = json!("manual");
    runtime.apply(
        summary_completion(&compaction, "the earlier work"),
        idle().observe(compacted),
    );
    let rejected = runtime
        .apply(
            user_message(rejected_turn_id, "describe this image", "queue"),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(rejected_turn_id, "describe this image")),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    let update = &next["model_input"]["messages"];
    assert_eq!(update["type"], "replace");
    let texts: Vec<&str> = action_messages(&next)
        .iter()
        .filter_map(message_text)
        .collect();
    assert!(
        texts.iter().any(|text| text.contains("the earlier work")),
        "the compacted history stays: {texts:?}"
    );
    assert!(
        !texts
            .iter()
            .any(|text| text.contains("describe this image")),
        "the rejected turn left the model context: {texts:?}"
    );
    assert_eq!(texts.last(), Some(&"say hello"));
}

/// *Prepare*: A turn's first request needed compaction, and the request after the compaction
/// is in flight.
/// *Do*: The provider rejects that request, then the user sends another message.
/// *Assert*: Only the turn's own message leaves the model context: the next request keeps the
/// summary and the earlier carried request, and ends with the new message.
#[test]
fn a_rejected_request_after_a_compaction_in_its_turn_removes_only_its_input() {
    // Prepare
    let rejected_turn_id = "turn-rejected-after-own-compaction";
    let next_turn_id = "turn-after-own-compaction-rejection";
    let mut runtime = runtime_needing_compaction("new request");
    let compaction = start_continued_turn(&mut runtime, rejected_turn_id);
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "the earlier work"),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(
                    rejected_turn_id,
                    &compaction,
                    "the earlier work",
                )),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    assert_eq!(next["model_input"]["messages"]["type"], "replace");
    let texts: Vec<&str> = action_messages(&next)
        .iter()
        .filter_map(message_text)
        .collect();
    assert!(
        texts.iter().any(|text| text.contains("the earlier work")),
        "the summary stays: {texts:?}"
    );
    assert!(
        texts.contains(&"new request"),
        "the earlier carried request stays: {texts:?}"
    );
    assert!(
        !texts.contains(&"continue"),
        "the rejected turn's message left the model context: {texts:?}"
    );
    assert_eq!(texts.last(), Some(&"say hello"));
}

/// *Prepare*: A turn's first request needed compaction, steering arrived during the
/// compaction, and the request after it, which carries the steering, is in flight.
/// *Do*: The provider rejects that request, then the user sends another message.
/// *Assert*: The turn's own request leaves the model context and the steering stays, so the
/// next request holds the steering and the new message but not the rejected request.
#[test]
fn a_rejected_request_keeps_steering_delivered_before_it() {
    // Prepare
    let rejected_turn_id = "turn-rejected-with-early-steering";
    let next_turn_id = "turn-after-early-steering";
    let request = large_text("original direction");
    let mut runtime = SynchronousRuntime::new(automatic_compaction_config());
    let compaction = runtime
        .apply(
            user_message(rejected_turn_id, &request, "queue"),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(rejected_turn_id, &request)),
        )
        .only_action();
    runtime.receive_steering(rejected_turn_id, "new direction", &[&compaction]);
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "steered summary"),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(
                    rejected_turn_id,
                    &compaction,
                    "steered summary",
                ))
                .observe(turn_steered(rejected_turn_id, "new direction")),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    runtime.restart_from_checkpoint();
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    let texts: Vec<&str> = action_messages(&next)
        .iter()
        .filter_map(message_text)
        .collect();
    assert!(
        texts.contains(&"new direction"),
        "the steering stays: {texts:?}"
    );
    assert!(
        !texts
            .iter()
            .any(|text| text.starts_with("original direction")),
        "the rejected request left the model context: {texts:?}"
    );
    assert_eq!(texts.last(), Some(&"say hello"));
}

/// *Prepare*: An earlier exchange, then a turn whose own message is larger than the threshold,
/// so its preflight compaction puts that message back cut in the middle, as a message of its
/// own. With a large context message waiting before it, that context goes into the reduced
/// view.
/// *Do*: The provider rejects the request after the compaction, then the user sends another
/// message.
/// *Assert*: The cut message is the turn's input, so the rejection note takes its place: the
/// next request holds the earlier carried request and the summary, not the rejected input.
#[rstest]
#[case::alone(None, 2, None)]
#[case::after_waiting_context(Some("a notification ".repeat(8_000)), 3, Some("clipped"))]
fn a_rejected_request_whose_input_was_cut_leaves_the_model_context(
    #[case] waiting_context: Option<String>,
    #[case] reduced_messages: usize,
    #[case] view: Option<&str>,
) {
    // Prepare
    let rejected_turn_id = "turn-rejected-cut-input";
    let next_turn_id = "turn-after-cut-input";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![
            Message::user_text("an earlier request"),
            assistant_text("an earlier answer"),
        ],
    );
    if let Some(context) = &waiting_context {
        runtime.apply(context_message(context), idle());
    }
    let request = format!("unreadable input {}", "0123456789abcdef".repeat(6_000));
    let compaction = runtime
        .apply(
            user_message(rejected_turn_id, &request, "queue"),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(rejected_turn_id, &request)),
        )
        .only_action();
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "the earlier work"),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(
                    rejected_turn_id,
                    &compaction,
                    "the earlier work",
                ))
                .observe(inputs_reduced_with_cuts(
                    rejected_turn_id,
                    reduced_messages,
                    view,
                    1,
                )),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    runtime.restart_from_checkpoint();
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    let before: Vec<&str> = action_messages(&rejected)
        .iter()
        .filter_map(message_text)
        .collect();
    let after: Vec<&str> = action_messages(&next)
        .iter()
        .filter_map(message_text)
        .collect();
    let cut = before
        .last()
        .expect("the rejected request ends with its input");
    assert!(
        cut.starts_with("unreadable input 0123456789abcdef")
            && cut.contains("truncated here for size"),
        "the rejected request ends with its input, cut in the middle: {before:?}"
    );
    let mut expected = before[..before.len() - 1].to_vec();
    expected.extend([
        super::super::turn_lifecycle::REJECTED_INPUT_NOTE,
        "say hello",
    ]);
    assert_eq!(after, expected, "the note replaced the cut input");
}

/// *Prepare*: A turn's first request needed compaction, a context message arrived during the
/// compaction, and the request after it, which carries the context, is in flight.
/// *Do*: The provider rejects that request, then the user sends another message.
/// *Assert*: The context message does not count as steering: the turn's own request leaves
/// the model context, and the context message stays.
#[test]
fn a_rejected_request_after_a_context_message_still_removes_its_input() {
    // Prepare
    let rejected_turn_id = "turn-rejected-with-context";
    let next_turn_id = "turn-after-context-rejection";
    let request = large_text("original direction");
    let mut runtime = SynchronousRuntime::new(automatic_compaction_config());
    let compaction = runtime
        .apply(
            user_message(rejected_turn_id, &request, "queue"),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(rejected_turn_id, &request)),
        )
        .only_action();
    runtime.apply(
        json!({
            "type": "context_message",
            "content": [{"type": "text", "text": "database for this task: LOCAL-42"}],
        }),
        running(rejected_turn_id).keep(&compaction),
    );
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "the earlier work"),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(
                    rejected_turn_id,
                    &compaction,
                    "the earlier work",
                )),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    assert_eq!(next["model_input"]["messages"]["type"], "replace");
    let texts: Vec<&str> = action_messages(&next)
        .iter()
        .filter_map(message_text)
        .collect();
    assert!(
        texts.contains(&"database for this task: LOCAL-42"),
        "the context message stays: {texts:?}"
    );
    assert!(
        !texts
            .iter()
            .any(|text| text.starts_with("original direction")),
        "the rejected request left the model context: {texts:?}"
    );
    assert_eq!(texts.last(), Some(&"say hello"));
}

/// *Prepare*: An earlier exchange whose reply is larger than the threshold, then a turn with
/// a short message, so its preflight compaction reduces only that earlier reply.
/// *Do*: The provider rejects the request after the compaction, then the user sends another
/// message.
/// *Assert*: The turn's message survived the compaction whole, so it leaves the model context
/// and the next request ends with the new message.
#[test]
fn a_rejected_request_after_a_compaction_that_reduced_only_the_earlier_reply_removes_its_input() {
    // Prepare
    let rejected_turn_id = "turn-rejected-after-reduced-reply";
    let next_turn_id = "turn-after-reduced-reply";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![
            Message::user_text("an earlier request"),
            assistant_text(format!(
                "an earlier answer {}",
                "0123456789abcdef".repeat(6_000)
            )),
        ],
    );
    let compaction = runtime
        .apply(
            user_message(rejected_turn_id, "bad input", "queue"),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(rejected_turn_id, "bad input")),
        )
        .only_action();
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "the earlier work"),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(
                    rejected_turn_id,
                    &compaction,
                    "the earlier work",
                ))
                .observe(inputs_reduced_with_cuts(rejected_turn_id, 1, None, 0)),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    assert_eq!(next["model_input"]["messages"]["type"], "replace");
    let texts: Vec<&str> = action_messages(&next)
        .iter()
        .filter_map(message_text)
        .collect();
    assert!(
        !texts.contains(&"bad input"),
        "the rejected request left the model context: {texts:?}"
    );
    assert!(texts.contains(&"an earlier request"), "{texts:?}");
    assert_eq!(texts.last(), Some(&"say hello"));
}

/// *Prepare*: A turn's model called a tool whose result alone exceeds the threshold, so the
/// compaction after it shows the call and its result only in the reduced view, and the
/// request after the compaction is in flight.
/// *Do*: The provider rejects that request, then the user sends another message.
/// *Assert*: The model already answered in the turn, even though its reply now sits in the
/// reduced view, so Core removes nothing: the turn's request stays in the next request.
#[test]
fn a_rejected_request_after_a_compaction_reduced_the_turns_reply_keeps_the_model_context() {
    // Prepare
    let rejected_turn_id = "turn-rejected-after-reduced-tool-result";
    let next_turn_id = "turn-after-reduced-tool-result";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let tool_action = read_large_file(&mut runtime, rejected_turn_id);
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(5_000));
    let tool_result = file_read_success(&tool_action, &tool_output);
    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "summary"),
            running(rejected_turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(rejected_turn_id, &compaction, "summary"))
                .observe(inputs_reduced(rejected_turn_id, 2, "clipped")),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(&next, "append", &[model_user_text("say hello")]);
}

/// *Prepare*: As above, with `read_file` returning images; after the compaction the model
/// reads a picture, and the request holding it is in flight.
/// *Do*: The provider rejects that request because of an image, then the user sends another
/// message.
/// *Assert*: The next request holds a note in place of the picture: a reduced input only
/// keeps the turn's input in place.
#[test]
fn an_image_refusal_after_a_compaction_reduced_the_turns_reply_replaces_the_picture() {
    // Prepare
    let rejected_turn_id = "turn-image-rejected-after-reduced-tool-result";
    let next_turn_id = "turn-after-image-rejected-reduced-tool-result";
    let mut config = serde_json::to_value(automatic_compaction_config_with_threshold(20_000))
        .expect("config serializes");
    config["settings"]["tools"]["file_system"] =
        json!({"mode": "enabled", "read_file": {"images": "native"}});
    let mut runtime = SynchronousRuntime::new_with_history(
        serde_json::from_value(config).expect("read_file images configure"),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let tool_action = read_large_file(&mut runtime, rejected_turn_id);
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(5_000));
    let tool_result = file_read_success(&tool_action, &tool_output);
    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();
    let after_compaction = runtime
        .apply(
            summary_completion(&compaction, "summary"),
            running(rejected_turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(rejected_turn_id, &compaction, "summary"))
                .observe(inputs_reduced(rejected_turn_id, 2, "clipped")),
        )
        .only_action();
    let arguments = json!({"path": "picture.png"});
    let read = runtime
        .complete_with_tool_calls(
            rejected_turn_id,
            &after_compaction,
            &[tool_call("picture-read", "read_file", arguments.clone())],
            [runtime_tool("file_system.read_file", arguments)],
        )
        .only_action();
    let picture = image_read_result(&read, "picture.png");
    let rejected = runtime
        .apply(
            picture.clone(),
            running(rejected_turn_id)
                .dispatch(llm_call(2))
                .observe_completed_tool_result(&read, &picture, 1),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_image_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    let (messages, _) = runtime.last_model_request();
    let request = Value::Array(messages.to_vec()).to_string();
    assert!(!request.contains(r#""type":"image""#), "{request}");
    assert!(request.contains(REJECTED_IMAGE_NOTE), "{request}");
}

/// *Prepare*: A turn's message holds a picture, and its model calls a tool whose result alone
/// exceeds the threshold, so the compaction after it shows the turn's reply only in the
/// reduced view: no model answer is left in the model context. The first request after the
/// compaction is in flight.
/// *Do*: The provider rejects that request because of an image, then the user sends another
/// message.
/// *Assert*: With no answer left, the note replaces the turn's picture.
#[test]
fn an_image_refusal_after_a_compaction_left_no_answer_replaces_the_turns_picture() {
    // Prepare
    let rejected_turn_id = "turn-image-rejected-after-compaction-without-answer";
    let next_turn_id = "turn-after-compaction-without-answer";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let content = json!([
        {"type": "text", "text": "read the large file"},
        {"type": "image", "data": PNG_BASE64, "mimeType": "image/png"},
    ]);
    let first_agent = runtime
        .apply(
            user_message_with_content(rejected_turn_id, content.clone()),
            running(rejected_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(rejected_turn_id, content)),
        )
        .only_action();
    let arguments = json!({"path": "large.txt"});
    let tool_action = runtime
        .complete_with_tool_calls(
            rejected_turn_id,
            &first_agent,
            &[tool_call("large-read", "read_file", arguments.clone())],
            [runtime_tool("file_system.read_file", arguments)],
        )
        .only_action();
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(5_000));
    let tool_result = file_read_success(&tool_action, &tool_output);
    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "summary"),
            running(rejected_turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(rejected_turn_id, &compaction, "summary"))
                .observe(inputs_reduced(rejected_turn_id, 2, "clipped")),
        )
        .only_action();
    first_action_block_with_type(&rejected, "image");
    assert!(
        action_messages(&rejected)
            .iter()
            .all(|message| message["role"] != "assistant")
    );
    let rejection = completion_failed(&rejected, "completion_image_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    let (messages, _) = runtime.last_model_request();
    let request = Value::Array(messages.to_vec()).to_string();
    assert!(!request.contains(r#""type":"image""#), "{request}");
    assert!(request.contains(REJECTED_IMAGE_NOTE), "{request}");
}

/// *Prepare*: A turn's model called a tool, steering arrived while it ran, and the tool's
/// result alone exceeds the threshold, so the compaction after it shows the turn's reply
/// only in the reduced view while the steering stays whole.
/// *Do*: The provider rejects the request after the compaction, then the user sends another
/// message.
/// *Assert*: The model already answered in the turn, so Core removes nothing even though the
/// steering is the newest user message: the next request appends to the model input.
#[test]
fn a_rejected_request_after_steering_and_a_reduced_turn_reply_keeps_the_model_context() {
    // Prepare
    let rejected_turn_id = "turn-rejected-after-steering-and-reduced-reply";
    let next_turn_id = "turn-after-steering-and-reduced-reply";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let tool_action = read_large_file(&mut runtime, rejected_turn_id);
    runtime.receive_steering(rejected_turn_id, "also check the logs", &[&tool_action]);
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(5_000));
    let tool_result = file_read_success(&tool_action, &tool_output);
    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(rejected_turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 2)
                .observe(turn_steered(rejected_turn_id, "also check the logs")),
        )
        .only_action();
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "summary"),
            running(rejected_turn_id)
                .dispatch(llm_call(1))
                .observe(context_compacted(rejected_turn_id, &compaction, "summary"))
                .observe(inputs_reduced(rejected_turn_id, 2, "clipped")),
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable image");
    let error = rejection["error"].clone();

    // Do
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(&next, "append", &[model_user_text("say hello")]);
}

/// *Prepare*: A turn started by a `context_input` underwent preflight compaction and its
/// context input survived either verbatim (zero-reply) or cut in place (zero-reply,
/// after-reply without a reduced view, or after-reply with a reduced view ahead of it).
/// *Do*: The session restarts from a checkpoint while the post-compaction request is in
/// flight, the provider rejects that request, and the user sends another message.
/// *Assert*: `REJECTED_INPUT_NOTE` replaces the kept or cut context input cleanly (leaving
/// any preceding reduced view intact).
#[rstest]
#[case::zero_reply_verbatim(false, false, false)]
#[case::zero_reply_cut_in_place(false, true, false)]
#[case::after_reply_cut_in_place(true, true, false)]
#[case::after_reply_with_view_cut_in_place(true, true, true)]
fn a_rejected_context_input_after_compaction_leaves_the_model_context(
    #[case] has_reply: bool,
    #[case] oversized: bool,
    #[case] with_sidecar_context: bool,
) {
    // Prepare
    let rejected_turn_id = "turn-rejected-context-input";
    let next_turn_id = "turn-after-rejected-context-input";
    let history = if has_reply {
        vec![
            Message::user_text("an earlier request"),
            assistant_text("an earlier answer"),
        ]
    } else if oversized {
        vec![]
    } else {
        vec![Message::user_text(large_text("prior history"))]
    };
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        history,
    );
    if with_sidecar_context {
        runtime.apply(context_message("sidecar context before turn input"), idle());
    }
    let payload = if oversized {
        format!(
            "unreadable context {}\nend of context",
            "0123456789abcdef".repeat(6_000)
        )
    } else {
        "unreadable context payload".to_string()
    };
    let expected_call = if has_reply {
        compaction_call("automatic", 0, 1)
    } else {
        standalone_compaction_call("automatic", 0, 1)
    };
    let compaction = runtime
        .apply(
            json!({
                "type": "context_input",
                "turn_id": rejected_turn_id,
                "mode": "queue",
                "content": [{"type": "text", "text": payload}],
            }),
            running(rejected_turn_id)
                .dispatch(expected_call)
                .observe(json!({
                    "type": "turn_started",
                    "turn_id": rejected_turn_id,
                    "content": [{"type": "text", "text": payload}],
                    "input_kind": "context",
                })),
        )
        .only_action();
    let mut expected_resume =
        running(rejected_turn_id)
            .dispatch(llm_call(0))
            .observe(context_compacted(
                rejected_turn_id,
                &compaction,
                "the earlier work",
            ));
    if oversized {
        let reduced_count = if !has_reply {
            1
        } else if with_sidecar_context {
            3
        } else {
            2
        };
        let view = with_sidecar_context.then_some("clipped");
        expected_resume = expected_resume.observe(inputs_reduced_with_cuts(
            rejected_turn_id,
            reduced_count,
            view,
            1,
        ));
    }
    let rejected = runtime
        .apply(
            summary_completion(&compaction, "the earlier work"),
            expected_resume,
        )
        .only_action();
    let rejection = completion_failed(&rejected, "completion_rejected", "unreadable input");
    let error = rejection["error"].clone();

    // Do
    runtime.restart_from_checkpoint();
    apply_agent_completion_failure(&mut runtime, &rejected, rejection, rejected_turn_id, error);
    let next = runtime
        .apply(
            user_message(next_turn_id, "say hello", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "say hello")),
        )
        .only_action();

    // Assert
    let before: Vec<&str> = action_messages(&rejected)
        .iter()
        .filter_map(message_text)
        .collect();
    let after: Vec<&str> = action_messages(&next)
        .iter()
        .filter_map(message_text)
        .collect();
    assert!(
        before
            .last()
            .is_some_and(|text| text.starts_with("unreadable context")),
        "rejected request ends with the context input: {before:?}"
    );
    if with_sidecar_context {
        assert!(
            before[before.len() - 2].contains("ContextMessage: sidecar context before turn input"),
            "reduced view sits directly ahead of the cut context input: {before:?}"
        );
    }
    let mut expected = before[..before.len() - 1].to_vec();
    expected.extend([
        super::super::turn_lifecycle::REJECTED_INPUT_NOTE,
        "say hello",
    ]);
    assert_eq!(
        after, expected,
        "the rejection note replaced the context input"
    );
}
