//! Source images: MCP images with empty data whose bytes the Runtime holds,
//! named by `_meta["ai.mistral.agents/source"]`. Core keeps the source on
//! the image, projects it for the model that serves each request, refuses a
//! malformed one, and never lets one into assistant content.

use super::*;
use crate::core::{InputModality, Message};

const IMAGE_URI: &str = "upload://agents/picture";

fn source_image(uri: &str) -> Value {
    json!({
        "type": "image",
        "data": "",
        "mimeType": "image/png",
        "_meta": {"ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": uri}},
    })
}

fn invalid_command(message: &str) -> Value {
    json!({"code": "invalid_command", "error": {
        "code": "invalid_command",
        "message": message,
        "retryable": false,
        "details": null,
    }})
}

fn text(text: &str) -> Value {
    json!({"type": "text", "text": text})
}

fn text_only_config() -> HarnessConfig {
    let mut config = config();
    config.settings.context.model_facts.input_modalities = vec![InputModality::Text];
    config
}

fn user_message_with_content(turn_id: &str, content: &Value) -> Value {
    json!({"type": "user_message", "turn_id": turn_id, "mode": "queue", "content": content})
}

fn turn_started_with_content(turn_id: &str, content: &Value) -> Value {
    json!({"type": "turn_started", "turn_id": turn_id, "content": content})
}

/// The content of the last message of `role` that a completion Action sends.
fn last_model_content<'a>(action: &'a Value, role: &str) -> &'a Value {
    &action["model_input"]["messages"]["messages"]
        .as_array()
        .expect("completion has model messages")
        .iter()
        .rev()
        .find(|message| message["role"] == role)
        .unwrap_or_else(|| panic!("completion has a {role} message"))["content"]
}

/// The content of every stored message of `role`, as a forked export holds it.
fn exported_contents(runtime: &SynchronousRuntime, role: &str) -> Vec<Value> {
    runtime.export_conversation(json!({"mode": "forked", "turns": "all"}))["messages"]
        .as_array()
        .expect("export has messages")
        .iter()
        .filter(|item| item["message"]["role"] == role)
        .map(|item| item["message"]["content"].clone())
        .collect()
}

/// *Prepare*: A model that reads images, and a tool result that holds text and
/// a source image with annotations and a second `_meta` key, whose source has
/// a field Core does not know.
/// *Do*: The model calls `read_file`, and the Runtime returns that result.
/// *Assert*: The next completion holds the image with its whole source and
/// nothing else, the bytes left for the Runtime to put in, and a forked export
/// keeps the stored tool message.
#[test]
fn a_source_image_a_tool_returns_keeps_only_its_source() {
    // Prepare
    let turn_id = "turn-source-tool-image";
    let call_id = "call-source-image";
    let mut returned = source_image(IMAGE_URI);
    returned["annotations"] = json!({"priority": 0.5});
    returned["_meta"]["example.com/key"] = json!("hidden");
    returned["_meta"]["ai.mistral.agents/source"]["page"] = json!(2);
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "look at the picture");
    let calls = vec![tool_call(
        call_id,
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
    let read_result = json!({
        "type": "tool_succeeded",
        "action_id": read["action_id"],
        "call_id": read["call_id"],
        "result": {"type": "success", "content": [text("picture.png"), returned]},
    });

    // Do
    let next_completion = runtime
        .apply(
            read_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&read, &read_result, 1),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &next_completion, "a picture");

    // Assert
    let mut kept = source_image(IMAGE_URI);
    kept["_meta"]["ai.mistral.agents/source"]["page"] = json!(2);
    let stored = json!([text("picture.png"), kept]);
    assert_eq!(last_model_content(&next_completion, "tool"), &stored);
    assert_eq!(exported_contents(&runtime, "tool"), [stored]);
}

/// *Prepare*: A model without image input.
/// *Do*: A Runtime queues a user message that holds a source image, the turn
/// ends, the Session moves to a model that reads images, and a second turn
/// starts.
/// *Assert*: The first model reads `[Image]` and the image's source; after the
/// switch Core replaces the model messages, and the image reaches the model.
#[test]
fn a_source_image_is_its_link_until_the_model_reads_images() {
    // Prepare
    let first_turn_id = "turn-source-image-text-only";
    let second_turn_id = "turn-source-image-vision";
    let mut config = text_only_config();
    let mut runtime = SynchronousRuntime::new(config.clone());
    let content = json!([source_image(IMAGE_URI), text("describe it")]);

    // Do
    let text_only_completion = runtime
        .apply(
            user_message_with_content(first_turn_id, &content),
            running(first_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(first_turn_id, &content)),
        )
        .only_action();
    runtime.finish_turn_with_text(first_turn_id, &text_only_completion, "I cannot see it");
    config.settings.context.model_facts.input_modalities =
        vec![InputModality::Text, InputModality::Image];
    runtime.reconfigure_settings(
        config.settings,
        completed(first_turn_id, vec![text("I cannot see it")]),
    );
    let vision_completion = runtime
        .apply(
            user_message(second_turn_id, "and now?", "queue"),
            running(second_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(second_turn_id, "and now?")),
        )
        .only_action();

    // Assert
    assert_eq!(
        last_model_content(&text_only_completion, "user"),
        &json!([
            text(&format!("[Image] [resource: {IMAGE_URI}]")),
            text("describe it"),
        ])
    );
    assert_eq!(
        vision_completion["model_input"]["messages"]["type"],
        "replace"
    );
    assert_eq!(
        vision_completion["model_input"]["messages"]["messages"][1]["content"],
        content
    );
}

/// *Prepare*: An idle Session, and source images that do not name their
/// bytes: one with data, one whose source is not an object, ones whose source
/// has a missing, unknown or non-integer `version`, ones whose version 1
/// source has a missing, non-string or unknown `type`, and ones whose type
/// `"uri"` source has a blank, missing or non-string `uri`. The shared case table
/// (`fixtures/image_source_cases.json`) holds every case Core and the Runtimes
/// read alike.
/// *Do*: Queue a user message that holds a well-formed source image, then
/// each one.
/// *Assert*: Core rejects each command with the rule it breaks and keeps its
/// state.
#[test]
fn a_source_image_that_does_not_name_its_bytes_is_refused() {
    // Prepare
    let mut with_data = source_image(IMAGE_URI);
    with_data["data"] = json!("aGVsbG8=");
    let with_source = |source: Value| {
        let mut image = source_image(IMAGE_URI);
        image["_meta"]["ai.mistral.agents/source"] = source;
        image
    };
    let not_an_object = "ai.mistral.agents/source must be an object";
    let not_version_1 = "ai.mistral.agents/source must have the integer version 1";
    let not_type_uri = "ai.mistral.agents/source version 1 must have the type \"uri\"";
    let no_uri = "ai.mistral.agents/source of type \"uri\" must have a uri that is not blank";
    let cases = [
        (
            with_data,
            "an image with ai.mistral.agents/source must have empty data",
        ),
        (with_source(json!("upload://agents/picture")), not_an_object),
        (
            with_source(json!({"type": "uri", "uri": IMAGE_URI})),
            not_version_1,
        ),
        (
            with_source(json!({"version": 2, "type": "uri", "uri": IMAGE_URI})),
            not_version_1,
        ),
        (
            with_source(json!({"version": "1", "type": "uri", "uri": IMAGE_URI})),
            not_version_1,
        ),
        (
            with_source(json!({"version": null, "type": "uri", "uri": IMAGE_URI})),
            not_version_1,
        ),
        (
            with_source(json!({"version": 1, "type": "uri", "uri": "  "})),
            no_uri,
        ),
        (
            with_source(json!({"version": 1, "uri": IMAGE_URI})),
            not_type_uri,
        ),
        (
            with_source(json!({"version": 1, "type": "id", "uri": IMAGE_URI})),
            not_type_uri,
        ),
        (
            with_source(json!({"version": 1, "type": 1, "uri": IMAGE_URI})),
            not_type_uri,
        ),
        (with_source(json!({"version": 1, "type": "uri"})), no_uri),
        (
            with_source(json!({"version": 1, "type": "uri", "uri": 1})),
            no_uri,
        ),
    ];
    let mut runtime = SynchronousRuntime::new(config());

    for (image, message) in cases {
        // Do / Assert
        runtime.reject(
            user_message_with_content(
                "turn-malformed-source",
                &json!([source_image(IMAGE_URI), image]),
            ),
            invalid_command(message),
        );
    }
}

/// *Prepare*: A turn waits for a `read_file` result.
/// *Do*: The Runtime returns a well-formed source image, then a source image
/// with data.
/// *Assert*: Core rejects the result and keeps its state; a valid result still
/// lands.
#[test]
fn a_tool_result_cannot_hold_a_source_image_with_data() {
    // Prepare
    let turn_id = "turn-tool-malformed-source";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "look at the picture");
    let calls = vec![tool_call(
        "call-malformed-source",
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
    let result = |image: Value| {
        json!({
            "type": "tool_succeeded",
            "action_id": read["action_id"],
            "call_id": read["call_id"],
            "result": {"type": "success", "content": [source_image(IMAGE_URI), image]},
        })
    };
    let mut with_data = source_image(IMAGE_URI);
    with_data["data"] = json!("aGVsbG8=");

    // Do / Assert
    runtime.reject(
        result(with_data),
        invalid_command("an image with ai.mistral.agents/source must have empty data"),
    );
    let valid = result(source_image(IMAGE_URI));
    let next_completion = runtime
        .apply(
            valid.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&read, &valid, 1),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &next_completion, "a picture");
}

/// *Prepare*: A program reads a file whose tool result holds a source image.
/// *Do*: Return that result to the program, which returns the source image.
/// *Assert*: The program's array is an ordinary JSON result, so a program
/// cannot make a source image, and the image reaches the model with the
/// program's retained tool content.
#[test]
fn a_program_that_returns_a_source_image_gets_a_json_result() {
    // Prepare
    let turn_id = "turn-program-source";
    let call_id = "program-source";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "read the picture");
    let source = "async function main() { const blocks = await tools.file_system.read_file({ path: 'picture.png' }); return blocks.filter((block) => block.type === 'image'); }";
    let read = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            call_id,
            source,
            [runtime_tool(
                "file_system.read_file",
                json!({"path": "picture.png"}),
            )],
        )
        .only_action();
    let read_result = json!({
        "type": "tool_succeeded",
        "action_id": read["action_id"],
        "call_id": read["call_id"],
        "result": {"type": "success", "content": [text("picture.png"), source_image(IMAGE_URI)]},
    });
    let returned = json!([source_image(IMAGE_URI)]);
    let program_content = json!([
        text(&serde_json::to_string(&returned).unwrap()),
        text("Additional content from `tools.file_system.read_file` (call 1):"),
        source_image(IMAGE_URI),
    ]);

    // Do
    let final_completion = runtime
        .apply(
            read_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&read, &read_result, 1)
                .observe_tool_execution_finished(
                    call_id,
                    json!({
                        "type": "success",
                        "content": program_content,
                        "structured_content": returned,
                    }),
                ),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &final_completion, "a picture");

    // Assert
    assert_eq!(
        last_model_content(&final_completion, "tool"),
        &program_content
    );
}

/// *Prepare*: A turn waits for its first completion.
/// *Do*: The Runtime reports model output that holds a source image.
/// *Assert*: Core rejects the command and keeps its state.
#[test]
fn model_output_cannot_hold_a_source_image() {
    // Prepare
    let turn_id = "turn-model-source-output";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "show me the picture");

    // Do / Assert
    runtime.reject(
        completion(
            action_id(&first_completion),
            json!([text("here it is"), source_image(IMAGE_URI)]),
        ),
        invalid_command("assistant content cannot hold a source image"),
    );
    runtime.finish_turn_with_text(turn_id, &first_completion, "I cannot show it");
}

/// *Prepare*: A post-agent Hook reviews the model's final text answer.
/// *Do*: The Hook replaces the assistant content with a text block and a
/// source image, then with text alone.
/// *Assert*: Core rejects the first result and keeps its state; the text
/// replacement completes the Turn.
#[test]
fn a_post_agent_hook_cannot_put_a_source_image_in_assistant_content() {
    // Prepare
    let turn_id = "turn-post-agent-source-output";
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": "source-post-agent", "point": "post_agent_turn", "order": 0, "selector": {"type": "always"},
    }]))
    .expect("post-agent hook config deserializes");
    let mut runtime = SynchronousRuntime::new(config);
    let first_completion = runtime.start_turn(turn_id, "show me the picture");
    let hook = runtime
        .apply(
            text_completion(&first_completion, "here it is"),
            running(turn_id).dispatch(hook_call(
                "post_agent_turn",
                &["source-post-agent"],
                json!({"candidate": text_candidate("here it is")}),
            )),
        )
        .only_action();
    let replace = |content: Value| {
        hook_completed(
            &hook,
            "post_agent_turn",
            json!({"type": "accept", "acceptance": {
                "type": "replace_assistant_content",
                "content": content,
            }}),
        )
    };

    // Do / Assert
    runtime.reject(
        replace(json!([text("here it is"), source_image(IMAGE_URI)])),
        invalid_command("assistant content cannot hold a source image"),
    );
    runtime.apply(
        replace(json!([text("a red square")])),
        completed(turn_id, vec![text("a red square")])
            .observe(assistant_text_committed(
                turn_id,
                &first_completion,
                "a red square",
            ))
            .observe(turn_completed(turn_id, "a red square")),
    );
}

/// *Prepare*: A post-tool Hook reviews every tool result.
/// *Do*: A tool returns a source image, and the Hook hands the result back.
/// *Assert*: The Hook sees the image, and Core commits it and sends it to the
/// model.
#[test]
fn a_post_tool_hook_sees_and_passes_a_source_image() {
    // Prepare
    let turn_id = "turn-hook-source-tool";
    let call_id = "call-hook-source";
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": "source-post-tool", "point": "post_tool_call", "order": 0, "selector": {"type": "always"},
    }]))
    .expect("post-tool hook config deserializes");
    let mut runtime = SynchronousRuntime::new(config);
    let first_completion = runtime.start_turn(turn_id, "look at the picture");
    let calls = vec![tool_call(
        call_id,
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
    let result = json!({"type": "success", "content": [source_image(IMAGE_URI)]});
    let post_tool = runtime
        .apply(
            json!({
                "type": "tool_succeeded",
                "action_id": read["action_id"],
                "call_id": read["call_id"],
                "result": result,
            }),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["source-post-tool"],
                json!({
                    "tool_call": {
                        "call_id": call_id,
                        "call": {
                            "type": "runtime_builtin",
                            "name": "file_system.read_file",
                            "arguments": {"path": "picture.png"},
                        },
                    },
                    "tool_result": result,
                }),
            )),
        )
        .only_action();

    // Do
    let next_completion = runtime
        .apply(
            hook_completed(&post_tool, "post_tool_call", json!({"tool_result": result})),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(with_duration(
                    tool_result_committed(turn_id, &read, result.clone()),
                    1,
                ))
                .observe(tool_execution_finished(turn_id, call_id, result.clone())),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &next_completion, "a picture");

    // Assert
    assert_eq!(
        last_model_content(&next_completion, "tool"),
        &json!([source_image(IMAGE_URI)])
    );
}

/// *Prepare*: A model that reads images, and an embedded image resource whose
/// `_meta` and whose resource's `_meta` each carry the source key next to
/// another key.
/// *Do*: Queue a user message that holds it.
/// *Assert*: The model gets an image with the resource's bytes and the other
/// `_meta` keys, without the source key: an image that holds its bytes is not
/// a source image.
#[test]
fn an_embedded_image_reaches_the_model_without_a_source_key() {
    // Prepare
    let turn_id = "turn-embedded-source";
    let source = json!({"version": 1, "type": "uri", "uri": IMAGE_URI});
    let content = json!([{
        "type": "resource",
        "resource": {
            "uri": "file:///picture.png",
            "mimeType": "image/png",
            "blob": "aGVsbG8=",
            "_meta": {"ai.mistral.agents/source": source, "inner": 1},
        },
        "_meta": {"ai.mistral.agents/source": source, "outer": 2},
    }]);
    let mut runtime = SynchronousRuntime::new(config());

    // Do
    let completion = runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &completion, "a picture");

    // Assert
    assert_eq!(
        last_model_content(&completion, "user"),
        &json!([{
            "type": "image",
            "data": "aGVsbG8=",
            "mimeType": "image/png",
            "_meta": {"inner": 1, "outer": 2},
        }])
    );
}

/// *Prepare*: A model that reads images, and an embedded image resource whose
/// only `_meta` key, on it and on its resource, is the source key.
/// *Do*: Queue a user message that holds it.
/// *Assert*: The model gets an image with no `_meta`, not an empty one.
#[test]
fn an_embedded_image_with_only_a_source_key_reaches_the_model_without_meta() {
    // Prepare
    let turn_id = "turn-embedded-source-only";
    let source = json!({"version": 1, "type": "uri", "uri": IMAGE_URI});
    let content = json!([{
        "type": "resource",
        "resource": {
            "uri": "file:///picture.png",
            "mimeType": "image/png",
            "blob": "aGVsbG8=",
            "_meta": {"ai.mistral.agents/source": source},
        },
        "_meta": {"ai.mistral.agents/source": source},
    }]);
    let mut runtime = SynchronousRuntime::new(config());

    // Do
    let completion = runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &completion, "a picture");

    // Assert
    assert_eq!(
        last_model_content(&completion, "user"),
        &json!([{"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"}])
    );
}

/// *Prepare*: Imported history whose assistant message holds a text block,
/// then a source image.
/// *Do*: Create a Session with it.
/// *Assert*: Core refuses the history.
#[test]
fn imported_assistant_content_cannot_hold_a_source_image() {
    // Prepare
    let history = [
        json!({"role": "user", "content": [text("show me the picture")]}),
        json!({"role": "assistant", "content": [text("here it is"), source_image(IMAGE_URI)]}),
    ]
    .map(|message| serde_json::from_value(message).expect("history message decodes"));

    // Do
    let error = HarnessSession::create_with_history(config(), history.to_vec()).err();

    // Assert
    assert_eq!(
        error.as_deref(),
        Some("assistant content cannot hold a source image")
    );
}

/// *Prepare*: Two checkpoints with a text block, then a source image, in
/// assistant content: one in a history message, and one in the candidate a
/// post-LLM Hook reviews.
/// *Do*: Restore each.
/// *Assert*: Core refuses both.
#[test]
fn a_restored_checkpoint_cannot_hold_a_source_image_in_assistant_content() {
    // Prepare
    let turn_id = "turn-restore-source";
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": "source-post-llm", "point": "post_llm_call", "order": 0, "selector": {"type": "always"},
    }]))
    .expect("post-LLM hook config deserializes");
    let with_history = SynchronousRuntime::new_with_history(
        config.clone(),
        [
            json!({"role": "user", "content": [text("show me the picture")]}),
            json!({"role": "assistant", "content": [text("here it is")]}),
        ]
        .map(|message| serde_json::from_value(message).expect("history message decodes"))
        .to_vec(),
    );
    let mut in_history = with_history.checkpoint_value();
    in_history["context"]["messages"][1]["message"]["content"] =
        json!([text("here it is"), source_image(IMAGE_URI)]);
    let mut runtime = SynchronousRuntime::new(config.clone());
    let first_completion = runtime.start_turn(turn_id, "show me the picture");
    runtime.apply(
        text_completion(&first_completion, "here it is"),
        running(turn_id).dispatch(hook_call(
            "post_llm_call",
            &["source-post-llm"],
            json!({"candidate": text_candidate("here it is")}),
        )),
    );
    let mut in_candidate = runtime.checkpoint_value();
    in_candidate["turn"]["phase"]["pending"]["candidate"]["message"]["content"] =
        json!([text("here it is"), source_image(IMAGE_URI)]);

    for checkpoint in [in_history, in_candidate] {
        // Do
        let checkpoint = crate::core::decode_checkpoint(&checkpoint.to_string())
            .expect("the checkpoint decodes");
        let error = HarnessSession::restore(config.clone(), checkpoint, 0).err();

        // Assert
        assert_eq!(
            error.as_deref(),
            Some("assistant content cannot hold a source image")
        );
    }
}

/// A source image whose source names no version Core reads.
fn malformed_source_image() -> Value {
    let mut image = source_image(IMAGE_URI);
    image["_meta"]["ai.mistral.agents/source"]["version"] = json!(2);
    image
}

const NOT_VERSION_1: &str = "ai.mistral.agents/source must have the integer version 1";

/// *Prepare*: Imported history whose user message, then whose tool message,
/// holds a text block and a source image.
/// *Do*: Create a Session with it, with a well-formed and a malformed source;
/// then restore the well-formed Session's checkpoint with its source made
/// malformed.
/// *Assert*: Core takes the well-formed source and refuses the malformed one,
/// on import and on restore.
#[test]
fn user_and_tool_messages_hold_only_a_well_formed_source_image() {
    let call_id = "call-picture";
    let history = |image: Value| {
        [
            json!({"role": "user", "content": [text("show me the picture"), image.clone()]}),
            model_assistant_tool_calls(&[tool_call(call_id, "read_file", json!({}))]),
            json!({
                "role": "tool", "tool_call_id": call_id, "name": "read_file",
                "outcome": "success", "content": [text("picture.png"), image],
            }),
        ]
        .map(|message| serde_json::from_value::<Message>(message).expect("history message decodes"))
    };
    for (index, role) in [(0, "user"), (2, "tool")] {
        // Prepare
        let mut malformed = history(source_image(IMAGE_URI)).to_vec();
        malformed[index] = history(malformed_source_image())[index].clone();
        let well_formed = SynchronousRuntime::new_with_history(
            config(),
            history(source_image(IMAGE_URI)).to_vec(),
        );
        let mut checkpoint = well_formed.checkpoint_value();
        checkpoint["context"]["messages"][index]["message"]["content"][1] =
            malformed_source_image();

        // Do
        let imported = HarnessSession::create_with_history(config(), malformed).err();
        let checkpoint = crate::core::decode_checkpoint(&checkpoint.to_string())
            .expect("the checkpoint decodes");
        let restored = HarnessSession::restore(config(), checkpoint, 0).err();

        // Assert
        assert_eq!(imported.as_deref(), Some(NOT_VERSION_1), "{role} import");
        assert_eq!(restored.as_deref(), Some(NOT_VERSION_1), "{role} restore");
    }
}

/// *Prepare*: Each checkpoint fixture that holds content outside a stored
/// message or a completion candidate, with a source image added after the
/// content's first block: a malformed one where a user, a tool or a Runtime
/// gave the content, a well-formed one in a completed Turn's output, which is
/// assistant content.
/// *Do*: Restore each.
/// *Assert*: Core refuses each with the content it found the image in; a
/// well-formed source image in pending notification content restores.
#[test]
fn a_restored_checkpoint_checks_the_source_images_of_all_its_content() {
    let executions = "/turn/phase/batch/executions";
    let operations = "/turn/phase/batch/executions/5/execution/operations";
    let not_version_1 = |container: &str| Some(format!("{container}: {NOT_VERSION_1}"));
    let cases = [
        (
            "idle-history-notifications.json",
            "/pending_input/0/notification/content".to_string(),
            malformed_source_image(),
            not_version_1("pending notification content"),
        ),
        (
            "active-hook-pre-agent.json",
            "/turn/phase/pending/user_content".to_string(),
            malformed_source_image(),
            not_version_1("pre-agent hook user content"),
        ),
        (
            "active-hook-pre-agent-context.json",
            "/turn/phase/pending/context_input".to_string(),
            malformed_source_image(),
            not_version_1("pre-agent hook context input"),
        ),
        (
            "active-hook-pre-agent-empty-context.json",
            "/turn/phase/pending/context_messages/0/content".to_string(),
            malformed_source_image(),
            not_version_1("pre-agent hook context message content"),
        ),
        (
            "active-tool-batch.json",
            format!("{executions}/2/result/content"),
            malformed_source_image(),
            not_version_1("post-tool hook result content"),
        ),
        (
            "active-tool-batch.json",
            format!("{operations}/4/execution/result/content"),
            malformed_source_image(),
            not_version_1("program post-tool hook result content"),
        ),
        (
            "active-tool-batch.json",
            format!("{operations}/5/execution/content"),
            malformed_source_image(),
            not_version_1("resolved program call content"),
        ),
        (
            "active-tool-batch.json",
            format!("{operations}/6/execution/content"),
            malformed_source_image(),
            not_version_1("rejected program call content"),
        ),
        (
            "terminal-completed.json",
            "/turn/outcome/output".to_string(),
            source_image(IMAGE_URI),
            Some("completed turn output: assistant content cannot hold a source image".to_string()),
        ),
        (
            "idle-history-notifications.json",
            "/pending_input/0/notification/content".to_string(),
            source_image(IMAGE_URI),
            None,
        ),
    ];

    for (fixture, pointer, image, expected) in cases {
        // Prepare
        let path = format!(
            "{}/tests/fixtures/checkpoints/v1/{fixture}",
            env!("CARGO_MANIFEST_DIR")
        );
        let mut checkpoint: Value =
            serde_json::from_str(&std::fs::read_to_string(path).expect("the fixture reads"))
                .expect("the fixture is JSON");
        let content = checkpoint
            .pointer_mut(&pointer)
            .and_then(Value::as_array_mut)
            .unwrap_or_else(|| panic!("{fixture} holds content at {pointer}"));
        assert!(!content.is_empty(), "{fixture} {pointer} has a first block");
        content.push(image);

        // Do
        let checkpoint = crate::core::decode_checkpoint(&checkpoint.to_string())
            .expect("the checkpoint decodes");
        let error = HarnessSession::restore(config(), checkpoint, 0).err();

        // Assert
        assert_eq!(error, expected, "{fixture} {pointer}");
    }
}

/// *Prepare*: A Session that binds a Hook at every point, and content that
/// holds a text block, then a malformed source image.
/// *Do*: While idle, then at each pending Action of a tool-using Turn, send
/// every command that gives Core content, and every Hook result that does,
/// with that content.
/// *Assert*: Core rejects each before it routes the command and keeps its
/// state; the Turn then completes.
#[test]
fn every_command_that_gives_content_refuses_a_malformed_source_image() {
    // Prepare
    let turn_id = "turn-every-content";
    let call_id = "call-every-content";
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([
        {"id": "every-pre-agent", "point": "pre_agent_turn", "order": 0, "selector": {"type": "always"}},
        {"id": "every-pre-llm", "point": "pre_llm_call", "order": 1, "selector": {"type": "always"}},
        {"id": "every-post-llm", "point": "post_llm_call", "order": 2, "selector": {"type": "always"}},
        {"id": "every-pre-tool", "point": "pre_tool_call", "order": 3, "selector": {"type": "always"}},
        {"id": "every-post-tool", "point": "post_tool_call", "order": 4, "selector": {"type": "always"}},
        {"id": "every-post-agent", "point": "post_agent_turn", "order": 5, "selector": {"type": "always"}}
    ]))
    .expect("every hook point configures");
    let mut runtime = SynchronousRuntime::new(config);
    let content = json!([text("ok"), malformed_source_image()]);
    let refuse_each = |runtime: &mut SynchronousRuntime, commands: Vec<Value>| {
        for command in commands {
            runtime.reject(command, invalid_command(NOT_VERSION_1));
        }
    };
    let hook_outputs = |hook: &Value, point: &str, outputs: Vec<Value>| -> Vec<Value> {
        outputs
            .into_iter()
            .map(|output| hook_completed(hook, point, output))
            .collect()
    };
    let completion_hook_outputs = |hook: &Value, point: &str| {
        hook_outputs(
            hook,
            point,
            vec![
                json!({"type": "retry", "feedback": content}),
                json!({"type": "reject", "reason": content}),
                json!({"type": "accept", "acceptance": {
                    "type": "replace_assistant_content",
                    "content": content,
                }}),
            ],
        )
    };
    let read_call = json!({
        "type": "runtime_builtin",
        "name": "file_system.read_file",
        "arguments": {"path": "picture.png"},
    });
    let calls = vec![tool_call(
        call_id,
        "read_file",
        json!({"path": "picture.png"}),
    )];

    // Do / Assert: idle
    refuse_each(
        &mut runtime,
        vec![
            user_message_with_content(turn_id, &content),
            json!({"type": "context_message", "content": content}),
            json!({"type": "context_input", "turn_id": turn_id, "mode": "queue", "content": content}),
            json!({
                "type": "agent_message", "turn_id": turn_id, "mode": "queue",
                "message": {"kind": "task", "sender_agent_path": "/root",
                    "context": {"type": "current", "recipient_agent_path": "/root/child"},
                    "content": content},
            }),
            json!({
                "type": "agent_message", "turn_id": turn_id, "mode": "queue",
                "message": {"kind": "message", "sender_agent_path": "/root/sibling", "content": content},
            }),
            json!({"type": "notification", "notification": {
                "id": "every-content",
                "source": {
                    "type": "agent_result",
                    "sender_agent_path": "/root/research",
                    "termination": {"outcome": "completed", "output": "done"},
                },
                "level": "info",
                "message": "Research completed",
                "content": content,
            }}),
        ],
    );

    // Do / Assert: pre-agent Hook
    let pre_agent = runtime
        .apply(
            user_message(turn_id, "read the picture", "queue"),
            running(turn_id)
                .dispatch(hook_call(
                    "pre_agent_turn",
                    &["every-pre-agent"],
                    json!({"user_content": [text("read the picture")]}),
                ))
                .observe(turn_started(turn_id, "read the picture")),
        )
        .only_action();
    refuse_each(
        &mut runtime,
        hook_outputs(
            &pre_agent,
            "pre_agent_turn",
            vec![
                json!({"type": "continue", "user_content": content}),
                json!({"type": "skip", "reason": content}),
            ],
        ),
    );

    // Do / Assert: pre-LLM Hook
    let pre_llm = runtime
        .apply(
            hook_completed(
                &pre_agent,
                "pre_agent_turn",
                json!({"type": "continue", "user_content": [text("read the picture")]}),
            ),
            running(turn_id)
                .observe(turn_input_settled_committed(turn_id, "read the picture"))
                .dispatch(hook_call("pre_llm_call", &["every-pre-llm"], Value::Null)),
        )
        .only_action();
    refuse_each(
        &mut runtime,
        hook_outputs(
            &pre_llm,
            "pre_llm_call",
            vec![json!({"type": "skip", "reason": content})],
        ),
    );

    // Do / Assert: model call
    let first_completion = runtime
        .apply(
            hook_completed(&pre_llm, "pre_llm_call", json!({"type": "continue"})),
            running(turn_id).dispatch(llm_call(0)),
        )
        .only_action();
    refuse_each(
        &mut runtime,
        vec![completion(action_id(&first_completion), content.clone())],
    );

    // Do / Assert: post-LLM Hook
    let post_llm = runtime
        .apply(
            tool_call_completion(action_id(&first_completion), calls.clone()),
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &["every-post-llm"],
                json!({"candidate": tool_calls_candidate(&calls)}),
            )),
        )
        .only_action();
    refuse_each(
        &mut runtime,
        completion_hook_outputs(&post_llm, "post_llm_call"),
    );

    // Do / Assert: pre-tool Hook
    let pre_tool = runtime
        .apply(
            hook_completed(
                &post_llm,
                "post_llm_call",
                json!({"type": "accept", "acceptance": {"type": "candidate"}}),
            ),
            running(turn_id)
                .dispatch(hook_call(
                    "pre_tool_call",
                    &["every-pre-tool"],
                    json!({"tool_call": {"call_id": call_id, "call": read_call}}),
                ))
                .observe(assistant_tool_calls_committed(
                    turn_id,
                    &first_completion,
                    &calls,
                ))
                .observe(tool_execution_started(turn_id, call_id)),
        )
        .only_action();
    refuse_each(
        &mut runtime,
        hook_outputs(
            &pre_tool,
            "pre_tool_call",
            vec![json!({"type": "skip", "reason": content})],
        ),
    );

    // Do / Assert: tool call
    let read = runtime
        .apply(
            hook_completed(
                &pre_tool,
                "pre_tool_call",
                json!({"type": "continue", "effective_arguments": {"path": "picture.png"}}),
            ),
            running(turn_id).dispatch(runtime_tool(
                "file_system.read_file",
                json!({"path": "picture.png"}),
            )),
        )
        .only_action();
    let failure = json!({
        "type": "failure",
        "content": content,
        "error": {"code": "not_found", "message": "picture.png was not found", "retryable": false, "details": null},
    });
    refuse_each(
        &mut runtime,
        vec![
            json!({
                "type": "tool_succeeded", "action_id": read["action_id"], "call_id": call_id,
                "result": {"type": "success", "content": content},
            }),
            json!({
                "type": "tool_failed", "action_id": read["action_id"], "call_id": call_id,
                "result": failure,
            }),
        ],
    );

    // Do / Assert: post-tool Hook
    let read_result = text_tool_success(&read, "picture.png");
    let post_tool = runtime
        .apply(
            read_result.clone(),
            running(turn_id).dispatch(hook_call(
                "post_tool_call",
                &["every-post-tool"],
                json!({
                    "tool_call": {"call_id": call_id, "call": read_call},
                    "tool_result": read_result["result"],
                }),
            )),
        )
        .only_action();
    refuse_each(
        &mut runtime,
        hook_outputs(
            &post_tool,
            "post_tool_call",
            vec![json!({"tool_result": {"type": "success", "content": content}})],
        ),
    );

    // Do / Assert: post-agent Hook
    let second_pre_llm = runtime
        .apply(
            hook_completed(
                &post_tool,
                "post_tool_call",
                json!({"tool_result": read_result["result"]}),
            ),
            running(turn_id)
                .dispatch(hook_call("pre_llm_call", &["every-pre-llm"], Value::Null))
                .observe(with_duration(
                    tool_result_committed(turn_id, &read, read_result["result"].clone()),
                    1,
                ))
                .observe(tool_execution_finished(
                    turn_id,
                    call_id,
                    read_result["result"].clone(),
                )),
        )
        .only_action();
    let final_completion = runtime
        .apply(
            hook_completed(&second_pre_llm, "pre_llm_call", json!({"type": "continue"})),
            running(turn_id).dispatch(llm_call(1)),
        )
        .only_action();
    let final_post_llm = runtime
        .apply(
            text_completion(&final_completion, "a picture"),
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &["every-post-llm"],
                json!({"candidate": text_candidate("a picture")}),
            )),
        )
        .only_action();
    let post_agent = runtime
        .apply(
            hook_completed(
                &final_post_llm,
                "post_llm_call",
                json!({"type": "accept", "acceptance": {"type": "candidate"}}),
            ),
            running(turn_id).dispatch(hook_call(
                "post_agent_turn",
                &["every-post-agent"],
                json!({"candidate": text_candidate("a picture")}),
            )),
        )
        .only_action();
    refuse_each(
        &mut runtime,
        completion_hook_outputs(&post_agent, "post_agent_turn"),
    );
    runtime.apply(
        hook_completed(
            &post_agent,
            "post_agent_turn",
            json!({"type": "accept", "acceptance": {"type": "candidate"}}),
        ),
        completed(turn_id, vec![text("a picture")])
            .observe(assistant_text_committed(
                turn_id,
                &final_completion,
                "a picture",
            ))
            .observe(turn_completed(turn_id, "a picture")),
    );
}
