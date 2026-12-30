//! `read_file` on an image file: the Core-owned output schema accepts the
//! image metadata next to the text output, the model receives the image block,
//! and each exposure describes what an image read returns.

use super::turn_lifecycle::{
    completion_failed, failed_candidate, rejected_input_note, turn_failed,
};
use super::*;
use crate::core::testing::{AssistantPart, ContentBlock, Message};

const READ_FILE_TEXT_DESCRIPTION: &str = "Read a text file with optional zero-based line `offset` and line `limit`. If `was_truncated` is true, continue at `next_offset` if numeric, stop if null, or use `offset + lines_read` if the field is absent. Advancing skips the rest of a cut line. Past EOF, expect empty text or an error. Some runtimes reject directories; others list up to 500 entries per call, marking subdirectories with `/`.";
const READ_FILE_DOCUMENTS: &str =
    "PDF, Word, PowerPoint, and email files return their extracted text.";
/// The note Core keeps in place of an image the provider rejected.
pub(super) const REJECTED_IMAGE_NOTE: &str =
    "[Image omitted: the model provider rejected the request that held it.]";
/// A 1x1 PNG: Core omits an image whose header does not parse.
pub(super) const PNG_BASE64: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";

fn with_read_file(read_file: Value) -> HarnessConfig {
    let mut value = serde_json::to_value(config()).unwrap();
    value["settings"]["tools"]["file_system"] = json!({"mode": "enabled", "read_file": read_file});
    serde_json::from_value(value).expect("read_file support deserializes")
}

fn image_output(path: &str) -> Value {
    json!({"path": path, "mime_type": "image/png", "file_size_bytes": 11})
}

/// The content a Runtime returns for an image read: its metadata as JSON text, then the image.
fn image_content(path: &str) -> Value {
    json!([
        {"type": "text", "text": image_output(path).to_string()},
        {"type": "image", "data": PNG_BASE64, "mimeType": "image/png"},
    ])
}

/// The result Core commits for one direct `read_file` call that returns `result`.
fn committed_read_file_result(result: Value) -> Value {
    let mut session = HarnessSession::create(config()).expect("session creates");
    let started = accepted_value(session.apply(input(
        1,
        user_message("turn-read-file-schema", "read the file", "queue"),
    )));
    let completion_action_id = dispatched_action_id(&started).to_string();
    let pending = accepted_value(session.apply(input(
        2,
        tool_call_completion(
            &completion_action_id,
            vec![tool_call(
                "call-read-file-schema",
                "read_file",
                json!({"path": "picture.png"}),
            )],
        ),
    )));
    let action = &pending["transition"]["next"]["directives"][0]["action"];
    let resumed = accepted_value(session.apply(input(
        3,
        json!({
            "type": "tool_succeeded",
            "action_id": action["action_id"],
            "call_id": action["call_id"],
            "result": result,
        }),
    )));
    let committed = &resumed["transition"]["observations"][0];
    assert_eq!(committed["type"], "tool_result_committed");
    committed["result"].clone()
}

/// AC6.
/// *Prepare*: A Session declares native `read_file` images, and its model reads images.
/// *Do*: The model calls `read_file` on a PNG file, and the Runtime returns the image
/// metadata as `structured_content` with the metadata text and the image as `content`.
/// *Assert*: Core commits the result unchanged, and the next model input holds the tool
/// message with the metadata text and the image block.
#[test]
fn ac6_direct_read_file_image_reaches_the_model_as_an_image_block() {
    let turn_id = "turn-read-file-image";
    let mut runtime = SynchronousRuntime::new(with_read_file(json!({"images": "native"})));
    let first_completion = runtime.start_turn(turn_id, "look at the picture");
    let calls = vec![tool_call(
        "call-read-image",
        "read_file",
        json!({"path": "picture.png"}),
    )];
    let read = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [runtime_tool(
                "file_system.read_file",
                json!({"path": "picture.png"}),
            )],
        )
        .only_action();
    let read_result = image_read_result(&read, "/workspace/picture.png");

    let next_completion = runtime
        .apply(
            read_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&read, &read_result, 1),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &next_completion,
        "append",
        &[
            model_assistant_tool_calls(&calls),
            json!({
                "role": "tool",
                "tool_call_id": "call-read-image",
                "name": "read_file",
                "outcome": "success",
                "content": image_content("/workspace/picture.png"),
            }),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &next_completion, "a picture");
}

/// The `tool_succeeded` input of a `read_file` call on the image at `path`.
pub(super) fn image_read_result(action: &Value, path: &str) -> Value {
    json!({
        "type": "tool_succeeded",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": {
            "type": "success",
            "content": image_content(path),
            "structured_content": image_output(path),
        },
    })
}

///
/// *Prepare*: A turn's model reads a first picture with `read_file`, the next request is
/// accepted and reads a second picture, and the completion after it is in flight.
/// *Do*: The provider rejects that request for good because of an image, then the user sends
/// another message.
/// *Assert*: The next request carries a note in place of the second picture, which no
/// accepted request held, so it does not fail every later turn; the first picture, which
/// an accepted request held, and the turn's other messages stay.
///
#[test]
fn an_image_refusal_replaces_the_images_read_since_the_last_answer_with_a_note() {
    let second = json!([
        {"type": "text", "text": image_output("second.png").to_string()},
        {"type": "text", "text": REJECTED_IMAGE_NOTE},
    ]);

    assert_request_after_rejection("completion_image_rejected", second);
}

///
/// *Prepare*: As above.
/// *Do*: The provider rejects that request for good for another reason, such as too many
/// images or a tool schema it refuses, then the user sends another message.
/// *Assert*: The next request still holds both pictures: nothing ties the refusal to them.
///
#[test]
fn another_refusal_keeps_the_images_read_since_the_last_answer() {
    assert_request_after_rejection("completion_rejected", image_content("second.png"));
}

///
/// *Prepare*: A turn has completed, then a context message brings a picture and an embedded
/// image resource while the session is idle, and the next turn's first request is in flight.
/// *Do*: The provider rejects that request for good because of an image, then the user sends
/// another message.
/// *Assert*: The next request carries notes in place of both images, which came before the
/// turn's message, and the rejected-input note in place of that message.
///
#[test]
fn an_image_refusal_replaces_an_image_that_reached_the_context_before_the_turn() {
    assert_context_image_refused(true, true);
}

///
/// *Prepare*: As above, in a session whose model never answered: the images arrive before
/// the first turn.
/// *Do*, *Assert*: As above.
///
#[test]
fn an_image_refusal_replaces_an_image_that_reached_the_context_before_the_first_turn() {
    assert_context_image_refused(false, true);
}

///
/// *Prepare*: As in the first case, but an empty context input starts the turn on the waiting
/// context, as a notification wake does, so the turn has no message of its own.
/// *Do*, *Assert*: As above, without a rejected-input note.
///
#[test]
fn an_image_refusal_replaces_the_images_of_a_turn_started_without_a_message() {
    assert_context_image_refused(true, false);
}

/// Sends a context message holding a picture and an embedded image resource, after a
/// completed turn when `after_an_answer`; starts a turn with a user message, or with an empty
/// context input unless `with_a_message`; rejects its request because of an image; starts
/// another turn, and checks its request holds notes in place of the images and the message.
fn assert_context_image_refused(after_an_answer: bool, with_a_message: bool) {
    // Prepare
    let earlier_turn_id = "turn-before-context-image";
    let turn_id = "turn-context-image-rejected";
    let next_turn_id = "turn-after-context-image";
    let uri = "file:///workspace/picture.png";
    let mut runtime = SynchronousRuntime::new(config());
    let mut expected = vec![model_system()];
    if after_an_answer {
        let earlier = runtime.start_turn(earlier_turn_id, "first request");
        runtime.finish_turn_with_text(earlier_turn_id, &earlier, "first answer");
        expected.push(model_user_text("first request"));
        expected.push(model_assistant_text("first answer"));
    }
    runtime.apply(
        json!({
            "type": "context_message",
            "content": [
                {"type": "image", "data": PNG_BASE64, "mimeType": "image/png"},
                {"type": "resource", "resource": {"uri": uri, "mimeType": "image/png", "blob": PNG_BASE64}},
            ],
        }),
        idle(),
    );
    let (start, started) = if with_a_message {
        (
            user_message(turn_id, "describe the picture", "queue"),
            turn_started(turn_id, "describe the picture"),
        )
    } else {
        (
            json!({"type": "context_input", "turn_id": turn_id, "mode": "queue"}),
            json!({"type": "turn_started", "turn_id": turn_id, "content": [], "input_kind": "context"}),
        )
    };
    let rejected = runtime
        .apply(
            start,
            running(turn_id).dispatch(llm_call(0)).observe(started),
        )
        .only_action();
    let error = json!({
        "code": "completion_image_rejected",
        "message": "the provider refused the request",
        "retryable": false,
        "details": {"status_code": 400},
    });

    // Do
    runtime.apply(
        completion_failed(&rejected, &error),
        failed(turn_id, error.clone())
            .observe(failed_candidate(turn_id, &rejected, &error))
            .observe(turn_failed(turn_id, &error)),
    );
    runtime
        .apply(
            user_message(next_turn_id, "continue", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "continue")),
        )
        .only_action();

    // Assert
    expected.push(json!({
        "role": "user",
        "content": [
            {"type": "text", "text": REJECTED_IMAGE_NOTE},
            {"type": "text", "text": format!("{REJECTED_IMAGE_NOTE} [resource: {uri}]")},
        ],
        "context": true,
    }));
    if with_a_message {
        expected.push(rejected_input_note());
    }
    expected.push(model_user_text("continue"));
    let (messages, _) = runtime.last_model_request();
    assert_json_subset(&Value::Array(expected), &Value::Array(messages.to_vec()));
}

///
/// *Prepare*: A session imported with history whose last answer holds a picture, as a
/// post-agent Hook or an import can leave it, and a turn's first request is in flight.
/// *Do*: The provider rejects that request because of an image, then the user sends another
/// message.
/// *Assert*: The next request carries a note in place of the answer's picture: no request
/// held it before the rejected one.
///
#[test]
fn an_image_refusal_replaces_an_image_in_the_last_answer() {
    // Prepare
    let turn_id = "turn-answer-image-rejected";
    let next_turn_id = "turn-after-answer-image";
    let image: ContentBlock = serde_json::from_value(
        json!({"type": "image", "data": PNG_BASE64, "mimeType": "image/png"}),
    )
    .expect("image block parses");
    let mut runtime = SynchronousRuntime::new_with_history(
        config(),
        vec![
            Message::user_text("draw it"),
            Message::assistant(vec![AssistantPart::Content(image)]),
        ],
    );
    let rejected = runtime
        .apply(
            user_message(turn_id, "describe it", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "describe it")),
        )
        .only_action();
    let error = json!({
        "code": "completion_image_rejected",
        "message": "the provider refused the request",
        "retryable": false,
        "details": {"status_code": 400},
    });

    // Do
    runtime.apply(
        completion_failed(&rejected, &error),
        failed(turn_id, error.clone())
            .observe(failed_candidate(turn_id, &rejected, &error))
            .observe(turn_failed(turn_id, &error)),
    );
    runtime
        .apply(
            user_message(next_turn_id, "continue", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "continue")),
        )
        .only_action();

    // Assert
    let (messages, _) = runtime.last_model_request();
    assert_json_subset(
        &json!([
            model_system(),
            model_user_text("draw it"),
            model_assistant_text(REJECTED_IMAGE_NOTE),
            rejected_input_note(),
            model_user_text("continue"),
        ]),
        &Value::Array(messages.to_vec()),
    );
}

/// Runs a turn whose model reads `first.png` then `second.png`, rejects the request after
/// the second read with `code`, starts the next turn, and checks its request holds
/// `second_content` as the second read's result.
fn assert_request_after_rejection(code: &str, second_content: Value) {
    // Prepare
    let turn_id = "turn-read-rejected-image";
    let next_turn_id = "turn-after-rejected-image";
    let mut runtime = SynchronousRuntime::new(with_read_file(json!({"images": "native"})));
    let mut completion = runtime.start_turn(turn_id, "compare the pictures");
    let mut calls = Vec::new();
    for (iteration, path) in [(1, "first.png"), (2, "second.png")] {
        let call = vec![tool_call(
            &format!("call-read-{path}"),
            "read_file",
            json!({"path": path}),
        )];
        let read = runtime
            .complete_with_tool_calls(
                turn_id,
                &completion,
                &call,
                [runtime_tool("file_system.read_file", json!({"path": path}))],
            )
            .only_action();
        let result = image_read_result(&read, path);
        completion = runtime
            .apply(
                result.clone(),
                running(turn_id)
                    .dispatch(llm_call(iteration))
                    .observe_completed_tool_result(&read, &result, 1),
            )
            .only_action();
        calls.push(call);
    }
    let error = json!({
        "code": code,
        "message": "the provider refused the request",
        "retryable": false,
        "details": {"status_code": 400},
    });

    // Do
    runtime.apply(
        completion_failed(&completion, &error),
        failed(turn_id, error.clone())
            .observe(failed_candidate(turn_id, &completion, &error))
            .observe(turn_failed(turn_id, &error)),
    );
    runtime
        .apply(
            user_message(next_turn_id, "continue", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "continue")),
        )
        .only_action();

    // Assert
    let tool_message = |path: &str, content: Value| {
        json!({
            "role": "tool",
            "tool_call_id": format!("call-read-{path}"),
            "name": "read_file",
            "outcome": "success",
            "content": content,
        })
    };
    let (messages, _) = runtime.last_model_request();
    assert_json_subset(
        &json!([
            model_system(),
            model_user_text("compare the pictures"),
            model_assistant_tool_calls(&calls[0]),
            tool_message("first.png", image_content("first.png")),
            model_assistant_tool_calls(&calls[1]),
            tool_message("second.png", second_content),
            model_user_text("continue"),
        ]),
        &Value::Array(messages.to_vec()),
    );
}

/// AC6.
/// *Prepare*: Direct `read_file` results: the unchanged text output, the image metadata
/// with its image, then shapes that mix or drop fields of the two.
/// *Do*: Return each one to a fresh Session as a successful Runtime built-in result.
/// *Assert*: The text and image outputs are committed as successes; the mixed and
/// incomplete shapes become the Core-owned output schema failure.
#[test]
fn ac6_read_file_output_schema_accepts_text_and_image_and_rejects_mixed_shapes() {
    let text_output = json!({
        "path": "picture.png",
        "content": "content",
        "file_size_bytes": 7,
        "returned_bytes": 7,
        "offset": 0,
        "lines_read": 1,
        "was_truncated": false,
    });
    let mut image_with_content = image_output("picture.png");
    image_with_content["content"] = json!("content");
    let mut image_without_mime_type = image_output("picture.png");
    image_without_mime_type
        .as_object_mut()
        .unwrap()
        .remove("mime_type");
    let cases = [
        ("text output", text_output, json!([]), true),
        (
            "image output",
            image_output("picture.png"),
            image_content("picture.png"),
            true,
        ),
        (
            "image output with content",
            image_with_content,
            image_content("picture.png"),
            false,
        ),
        (
            "image output without mime_type",
            image_without_mime_type,
            image_content("picture.png"),
            false,
        ),
    ];

    for (case, structured_content, content, accepted) in cases {
        let committed = committed_read_file_result(json!({
            "type": "success",
            "content": content,
            "structured_content": structured_content,
        }));

        if accepted {
            assert_eq!(committed["type"], "success", "{case}: {committed}");
            assert_eq!(
                committed["structured_content"], structured_content,
                "{case}"
            );
        } else {
            assert_eq!(committed["type"], "failure", "{case}: {committed}");
            assert_eq!(
                committed["error"]["code"], "runtime_builtin_output_schema_mismatch",
                "{case}"
            );
        }
    }
}

/// AC7.
/// *Prepare*: Sessions that declare native `read_file` images, alone and with extracted
/// document text, for a model that reads images.
/// *Do*: Compile their tools and select the direct `read_file` definition and the
/// `tools.file_system.read_file` declaration.
/// *Assert*: The direct description still ends with the image sentence; the declaration a
/// program calls ends with the sentence that an image read returns its media type and size.
#[test]
fn ac7_programmatic_read_file_describes_the_image_media_type_and_size() {
    let descriptions = |config: &HarnessConfig| {
        let tools = crate::core::tools::resolved::ResolvedTools::compile(config)
            .expect("the configuration compiles");
        let direct = tools
            .top_level_tools()
            .iter()
            .find(|tool| tool.name == "read_file")
            .expect("Core exposes read_file directly")
            .description
            .clone();
        let programmatic = tools
            .program_descriptors()
            .iter()
            .find(|tool| {
                tool.programmatic_name.namespace == "file_system"
                    && tool.programmatic_name.name == "read_file"
            })
            .expect("Core declares tools.file_system.read_file")
            .description
            .clone();
        (direct, programmatic)
    };

    let native_images = descriptions(&with_read_file(json!({"images": "native"})));
    let documents_and_native_images = descriptions(&with_read_file(
        json!({"documents": "extracted_text", "images": "native"}),
    ));

    assert_eq!(
        native_images,
        (
            format!(
                "{READ_FILE_TEXT_DESCRIPTION} An image file returns the image itself. `offset` and `limit` do not apply to an image file."
            ),
            format!(
                "{READ_FILE_TEXT_DESCRIPTION} An image file returns its media type and size. `offset` and `limit` do not apply to an image file."
            ),
        )
    );
    assert_eq!(
        documents_and_native_images,
        (
            format!(
                "{READ_FILE_TEXT_DESCRIPTION} {READ_FILE_DOCUMENTS} An image file returns the image itself. `offset` and `limit` do not apply to an image file."
            ),
            format!(
                "{READ_FILE_TEXT_DESCRIPTION} {READ_FILE_DOCUMENTS} An image file returns its media type and size. `offset` and `limit` do not apply to an image file."
            ),
        )
    );
}

/// The note Core keeps in place of an older image read from a file that it omits to fit a
/// host's size limit.
const OLDER_FILE_IMAGE_NOTE: &str = "[Image omitted: an older image was dropped to keep the conversation small. Read the file again to see it.]";

/// Runs the turn `turn_id`, whose model reads the picture at `path` and then answers
/// `answer`. The session's first turn when `first`. Returns the model's `read_file` call.
fn run_read_picture_turn(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    first: bool,
    path: &str,
    answer: &str,
) -> Vec<Value> {
    let request = format!("look at {path}");
    let completion = if first {
        runtime.start_turn(turn_id, &request)
    } else {
        runtime
            .apply(
                user_message(turn_id, &request, "queue"),
                running(turn_id)
                    .dispatch(llm_call(0))
                    .observe(turn_started(turn_id, &request)),
            )
            .only_action()
    };
    let calls = vec![tool_call(
        &format!("call-read-{path}"),
        "read_file",
        json!({"path": path}),
    )];
    let read = runtime
        .complete_with_tool_calls(
            turn_id,
            &completion,
            &calls,
            [runtime_tool("file_system.read_file", json!({"path": path}))],
        )
        .only_action();
    let result = image_read_result(&read, path);
    let completion = runtime
        .apply(
            result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&read, &result, 1),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &completion, answer);
    calls
}

/// The model messages of a turn `run_read_picture_turn` ran, its tool result holding
/// `read_content`.
fn read_picture_turn_messages(
    path: &str,
    calls: &[Value],
    read_content: Value,
    answer: &str,
) -> [Value; 4] {
    [
        model_user_text(&format!("look at {path}")),
        model_assistant_tool_calls(calls),
        json!({
            "role": "tool",
            "tool_call_id": format!("call-read-{path}"),
            "name": "read_file",
            "outcome": "success",
            "content": read_content,
        }),
        model_assistant_text(answer),
    ]
}

/// The content of an image read whose image Core omitted.
fn omitted_read_content(path: &str) -> Value {
    json!([
        {"type": "text", "text": image_output(path).to_string()},
        {"type": "text", "text": OLDER_FILE_IMAGE_NOTE},
    ])
}

///
/// *Prepare*: A session's model read `first.png` in one turn and `second.png` in the next.
/// *Do*: The Runtime omits the older images keeping the newest one, as it does before it saves
/// a state over its host's size limit, then restores the checkpoint and the user sends
/// another message.
/// *Assert*: One image was omitted, and the checkpoint holds the image bytes once. The next
/// request replaces the conversation: a note stands in place of the first picture, after its
/// metadata, and the second picture stays.
///
#[test]
fn omitting_older_images_keeps_the_newest_and_replaces_the_rest_with_a_note() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(with_read_file(json!({"images": "native"})));
    let first_calls = run_read_picture_turn(
        &mut runtime,
        "turn-first-picture",
        true,
        "first.png",
        "a cat",
    );
    let second_calls = run_read_picture_turn(
        &mut runtime,
        "turn-second-picture",
        false,
        "second.png",
        "a dog",
    );
    let image_copies = |checkpoint: &Value| checkpoint.to_string().matches(PNG_BASE64).count();
    assert_eq!(image_copies(&runtime.checkpoint_value()), 2);

    // Do
    let omitted = runtime.omit_older_images(1);
    let checkpoint = runtime.checkpoint_value();
    runtime.restart_from_checkpoint();
    let next = runtime
        .apply(
            user_message("turn-after-omission", "compare them", "queue"),
            running("turn-after-omission")
                .dispatch(llm_call(0))
                .observe(turn_started("turn-after-omission", "compare them")),
        )
        .only_action();

    // Assert
    assert_eq!(omitted, 1);
    assert_eq!(image_copies(&checkpoint), 1);
    let mut expected = vec![model_system()];
    expected.extend(read_picture_turn_messages(
        "first.png",
        &first_calls,
        omitted_read_content("first.png"),
        "a cat",
    ));
    expected.extend(read_picture_turn_messages(
        "second.png",
        &second_calls,
        image_content("second.png"),
        "a dog",
    ));
    expected.push(model_user_text("compare them"));
    runtime.assert_last_model_message_update(&next, "replace", &expected);
}

///
/// *Prepare*: A session's model read `first.png` in a turn, then a context message brought a
/// picture while the session is idle: it waits for the next turn.
/// *Do*: The Runtime omits every older image, keeping none, then restores the checkpoint and
/// the user sends another message.
/// *Assert*: Only the read picture was omitted. The waiting context keeps its picture, which a
/// restore finds again by its content, and it reaches the next request.
///
#[test]
fn omitting_older_images_keeps_the_context_waiting_for_the_next_turn() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(with_read_file(json!({"images": "native"})));
    let calls = run_read_picture_turn(
        &mut runtime,
        "turn-read-picture",
        true,
        "first.png",
        "a cat",
    );
    let waiting_picture = json!([{"type": "image", "data": PNG_BASE64, "mimeType": "image/png"}]);
    runtime.apply(
        json!({"type": "context_message", "content": waiting_picture}),
        idle(),
    );

    // Do
    let omitted = runtime.omit_older_images(0);
    runtime.restart_from_checkpoint();
    let next = runtime
        .apply(
            user_message("turn-after-omission", "and this one?", "queue"),
            running("turn-after-omission")
                .dispatch(llm_call(0))
                .observe(turn_started("turn-after-omission", "and this one?")),
        )
        .only_action();

    // Assert
    assert_eq!(omitted, 1);
    let mut expected = vec![model_system()];
    expected.extend(read_picture_turn_messages(
        "first.png",
        &calls,
        omitted_read_content("first.png"),
        "a cat",
    ));
    expected.push(json!({"role": "user", "content": waiting_picture, "context": true}));
    expected.push(model_user_text("and this one?"));
    runtime.assert_last_model_message_update(&next, "replace", &expected);
}
