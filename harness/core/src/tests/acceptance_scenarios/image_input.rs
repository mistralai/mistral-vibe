use std::num::NonZeroU32;

use super::*;
use crate::core::testing::{assistant_text, compaction_action_id};
use crate::core::{CompactionPolicy, InputModality, Message};

fn text_only_agent_config() -> HarnessConfig {
    let mut config = config();
    config.settings.context.model_facts.input_modalities = vec![InputModality::Text];
    config
}

fn inline_image() -> Value {
    json!({"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"})
}

/// An image with the file link an older Vibe stored in `_meta`. Core ignores
/// that key: such an image is an image like any other.
fn image_with_legacy_vibe_file_link() -> Value {
    json!({
        "type": "image",
        "data": "aGVsbG8=",
        "mimeType": "image/png",
        "_meta": {
            "mistralai.vibe.harness/file-image-resource-link": {
                "type": "resource_link",
                "uri": "file:///workspace/screenshot.png",
                "name": "screenshot.png",
                "mimeType": "image/png",
            },
        },
    })
}

/// An image the app saved to a file: a standard embedded resource whose uri
/// is the file.
fn embedded_file_image() -> Value {
    json!({
        "type": "resource",
        "resource": {"uri": "file:///workspace/shot.png", "mimeType": "image/png", "blob": "aGVsbG8="},
    })
}

/// What a model without image input receives for `embedded_file_image()`.
fn embedded_file_image_placeholder() -> Value {
    json!({"type": "text", "text": "[Image] [resource: file:///workspace/shot.png]"})
}

fn web_image_link() -> Value {
    json!({
        "type": "resource_link",
        "uri": "https://example.test/chart.png",
        "name": "chart.png",
        "mimeType": "image/png",
    })
}

fn user_message_with_content(turn_id: &str, content: &Value) -> Value {
    json!({
        "type": "user_message",
        "turn_id": turn_id,
        "mode": "queue",
        "content": content,
    })
}

fn turn_started_with_content(turn_id: &str, content: &Value) -> Value {
    json!({"type": "turn_started", "turn_id": turn_id, "content": content})
}

fn user_image_history() -> Vec<Message> {
    vec![
        serde_json::from_value(json!({
            "role": "user",
            "content": [inline_image(), {"type": "text", "text": "remember this"}],
        }))
        .expect("user image message is valid"),
        assistant_text("noted"),
    ]
}

fn model_blocks(action: &Value) -> Vec<&Value> {
    action["model_input"]["messages"]["messages"]
        .as_array()
        .expect("completion action has model messages")
        .iter()
        .flat_map(|message| message["content"].as_array().into_iter().flatten())
        .collect()
}

fn content_types(action: &Value) -> Vec<&str> {
    model_blocks(action)
        .into_iter()
        .filter_map(|block| block["type"].as_str())
        .collect()
}

fn assert_image_placeholder(action: &Value) {
    let blocks = model_blocks(action);
    assert!(
        blocks.iter().all(|block| block["type"] != "image"),
        "a text-only model receives no image block"
    );
    assert!(
        blocks.contains(&&json!({"type": "text", "text": "[Image]"})),
        "the image reaches the model as the text placeholder"
    );
}

///
/// *Prepare*: The settings accept only text.
/// *Do*: Queue a turn whose user message contains an image.
/// *Assert*: The agent completion carries the text placeholder in place of the image.
///
#[test]
fn text_only_agent_receives_a_user_image_as_a_placeholder() {
    // Prepare
    let turn_id = "turn-text-only-user-image";
    let mut runtime = SynchronousRuntime::new(text_only_agent_config());
    let content = json!([inline_image(), {"type": "text", "text": "inspect this"}]);

    // Do
    let action = runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action();

    // Assert
    assert_eq!(content_types(&action), ["text", "text", "text"]);
    assert_image_placeholder(&action);
}

///
/// *Prepare*: The settings accept text and images.
/// *Do*: Queue a turn whose user message contains an image.
/// *Assert*: The agent completion carries the image.
///
#[test]
fn vision_agent_receives_the_user_image() {
    // Prepare
    let turn_id = "turn-vision-user-image";
    let mut runtime = SynchronousRuntime::new(config());
    let content = json!([inline_image(), {"type": "text", "text": "inspect this"}]);

    // Do
    let action = runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action();

    // Assert
    assert_eq!(content_types(&action), ["text", "image", "text"]);
}

///
/// *Prepare*: The settings accept only text.
/// *Do*: Queue a turn whose user image carries an older Vibe's file link in `_meta`.
/// *Assert*: The agent completion carries the text placeholder, not the file link.
///
#[test]
fn text_only_agent_ignores_a_legacy_vibe_file_link_on_a_user_image() {
    // Prepare
    let turn_id = "turn-text-only-user-file-image";
    let mut runtime = SynchronousRuntime::new(text_only_agent_config());
    let content = json!([image_with_legacy_vibe_file_link()]);

    // Do
    let action = runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action();

    // Assert
    assert_eq!(content_types(&action), ["text", "text"]);
    assert_image_placeholder(&action);
}

///
/// *Prepare*: The settings accept only text.
/// *Do*: Queue a turn whose user message embeds an image resource and links a file.
/// *Assert*: The embedded image becomes the placeholder with its uri, and the link stays a link.
///
#[test]
fn text_only_agent_receives_an_embedded_image_as_a_placeholder_with_its_link() {
    // Prepare
    let turn_id = "turn-text-only-embedded-image";
    let mut runtime = SynchronousRuntime::new(text_only_agent_config());
    let link = json!({
        "type": "resource_link",
        "uri": "file:///workspace/notes.png",
        "name": "notes.png",
        "mimeType": "image/png",
    });
    let content = json!([embedded_file_image(), link]);

    // Do
    let action = runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action();

    // Assert
    assert_eq!(content_types(&action), ["text", "text", "resource_link"]);
    let blocks = model_blocks(&action);
    assert!(blocks.contains(&&embedded_file_image_placeholder()));
    assert!(blocks.contains(&&link));
}

///
/// *Prepare*: The settings accept text and images.
/// *Do*: Queue a turn whose user message embeds an image resource.
/// *Assert*: The agent completion carries it as an image block with the embedded data.
///
#[test]
fn vision_agent_receives_an_embedded_image_as_an_image() {
    // Prepare
    let turn_id = "turn-vision-embedded-image";
    let mut runtime = SynchronousRuntime::new(config());
    let content = json!([embedded_file_image()]);

    // Do
    let action = runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action();

    // Assert
    assert!(
        model_blocks(&action)
            .contains(&&json!({"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"}))
    );
    assert!(!content_types(&action).contains(&"resource"));
}

///
/// *Prepare*: One agent accepts only text, one accepts images.
/// *Do*: Queue a turn whose user message links a web image.
/// *Assert*: Both agents receive the link unchanged.
///
#[test]
fn a_web_image_link_stays_a_link_for_every_model() {
    for agent_config in [text_only_agent_config(), config()] {
        // Prepare
        let turn_id = "turn-web-image-link";
        let mut runtime = SynchronousRuntime::new(agent_config);
        let content = json!([web_image_link()]);

        // Do
        let action = runtime
            .apply(
                user_message_with_content(turn_id, &content),
                running(turn_id)
                    .dispatch(llm_call(0))
                    .observe(turn_started_with_content(turn_id, &content)),
            )
            .only_action();

        // Assert
        assert!(model_blocks(&action).contains(&&web_image_link()));
    }
}

///
/// *Prepare*: The agent accepts images; the compaction model accepts only text.
/// *Do*: Request manual compaction over history with an image.
/// *Assert*: The compaction request carries the placeholder, decided by the compaction model.
///
#[test]
fn a_text_only_compaction_model_receives_an_image_as_a_placeholder() {
    // Prepare
    let mut config = config();
    config.settings.context.compaction_model_input_modalities = Some(vec![InputModality::Text]);
    let mut runtime = SynchronousRuntime::new_with_history(config, user_image_history());

    // Do
    let compaction = runtime
        .apply(
            json!({"type": "compact", "extra_instructions": ""}),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();

    // Assert
    assert_image_placeholder(&compaction);
}

///
/// *Prepare*: History with an image, and a manual compaction pending over it.
/// *Do*: Omit the older images, keeping none, as a Runtime over its host's size limit does,
/// then restart from the checkpoint.
/// *Assert*: The image was replaced in the history and in what the compaction summarizes:
/// the checkpoint no longer holds its bytes, and it restores.
///
#[test]
fn omitting_older_images_reaches_a_pending_compaction() {
    // Prepare
    let png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    let history = vec![
        serde_json::from_value(json!({
            "role": "user",
            "content": [
                {"type": "image", "data": png, "mimeType": "image/png"},
                {"type": "text", "text": "remember this"},
            ],
        }))
        .expect("user image message is valid"),
        assistant_text("noted"),
    ];
    let mut runtime = SynchronousRuntime::new_with_history(config(), history);
    runtime.apply(
        json!({"type": "compact", "extra_instructions": ""}),
        compacting("manual").dispatch(compaction_call("manual", 0, 1)),
    );
    assert!(runtime.checkpoint_value().to_string().contains(png));

    // Do
    let omitted = runtime.omit_older_images(0);
    let checkpoint = runtime.checkpoint_value().to_string();
    runtime.restart_from_checkpoint();

    // Assert
    assert_eq!(omitted, 2);
    assert!(!checkpoint.contains(png));
}

///
/// *Prepare*: History with an image in each of two user messages, then a screenshot tool's
/// image in the result of the last reply's call. A manual compaction is pending: what it
/// summarizes ends at that reply, with a placeholder in place of the result. The Session is
/// restored, as a Runtime does before omitting, from its checkpoint in an older shape without
/// Turn indexes: restoring assigns them to the history alone.
/// *Do*: As the Runtime's ladder does on that one Session, omit the older images keeping the
/// newest two, then keeping the newest one, then restart from the checkpoint.
/// *Assert*: The images are chosen once per call, on the history, and the compaction keeps the
/// same ones: keeping two drops the first user message's image from both, keeping one drops
/// the second's from both. The history keeps the screenshot and the compaction, which does
/// not hold it, keeps none. The checkpoint then holds the image bytes once, and it restores.
///
#[test]
fn omitting_older_images_keeps_the_same_images_in_a_pending_compaction() {
    // Prepare
    let png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    let image = json!({"type": "image", "data": png, "mimeType": "image/png"});
    let call_id = "call-screenshot";
    let history = [
        json!({"role": "user", "content": [image, {"type": "text", "text": "remember this"}]}),
        json!({"role": "assistant", "content": [{"type": "text", "text": "noted"}]}),
        json!({"role": "user", "content": [image, {"type": "text", "text": "and this"}]}),
        model_assistant_tool_calls(&[tool_call(call_id, "screenshot", json!({}))]),
        json!({
            "role": "tool",
            "tool_call_id": call_id,
            "name": "screenshot",
            "outcome": "success",
            "content": [image],
        }),
    ]
    .into_iter()
    .map(|message| serde_json::from_value(message).expect("history message is valid"))
    .collect();
    let mut runtime = SynchronousRuntime::new_with_history(config(), history);
    runtime.apply(
        json!({"type": "compact", "extra_instructions": ""}),
        compacting("manual").dispatch(compaction_call("manual", 0, 1)),
    );
    let image_copies = |checkpoint: &str| checkpoint.matches(png).count();
    let mut checkpoint = runtime.checkpoint_value();
    assert_eq!(image_copies(&checkpoint.to_string()), 5);
    without_turn_indexes(&mut checkpoint);
    runtime.restore_checkpoint_value(checkpoint, config());

    // Do
    let omitted_keeping_two = runtime.omit_older_images(2);
    let checkpoint_keeping_two = runtime.checkpoint_value().to_string();
    let omitted_keeping_one = runtime.omit_older_images(1);
    let checkpoint_keeping_one = runtime.checkpoint_value().to_string();
    runtime.restart_from_checkpoint();

    // Assert
    assert_eq!(omitted_keeping_two, 2);
    assert_eq!(image_copies(&checkpoint_keeping_two), 3);
    assert_eq!(omitted_keeping_one, 2);
    assert_eq!(image_copies(&checkpoint_keeping_one), 1);
}

/// Removes every Turn index from `value`, as in a checkpoint from before they were recorded.
fn without_turn_indexes(value: &mut Value) {
    match value {
        Value::Object(fields) => {
            fields.remove("turn_index");
            fields.values_mut().for_each(without_turn_indexes);
        }
        Value::Array(items) => items.iter_mut().for_each(without_turn_indexes),
        _ => {}
    }
}

fn tool_image_history(image: Value) -> Vec<Message> {
    let call_id = "call-screenshot";
    [
        json!({"role": "user", "content": [{"type": "text", "text": "take a screenshot"}]}),
        model_assistant_tool_calls(&[tool_call(call_id, "screenshot", json!({}))]),
        json!({
            "role": "tool",
            "tool_call_id": call_id,
            "name": "screenshot",
            "outcome": "success",
            "content": [image],
        }),
        json!({"role": "assistant", "content": [{"type": "text", "text": "taken"}]}),
    ]
    .into_iter()
    .map(|message| serde_json::from_value(message).expect("history message is valid"))
    .collect()
}

fn tool_result_blocks(action: &Value) -> Vec<&Value> {
    action["model_input"]["messages"]["messages"]
        .as_array()
        .expect("completion action has model messages")
        .iter()
        .filter(|message| message["role"] == "tool")
        .flat_map(|message| message["content"].as_array().into_iter().flatten())
        .collect()
}

fn completion_after_tool_image(image: Value) -> Value {
    let turn_id = "turn-after-tool-image";
    let mut runtime =
        SynchronousRuntime::new_with_history(text_only_agent_config(), tool_image_history(image));
    runtime
        .apply(
            user_message(turn_id, "what did it show?", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "what did it show?")),
        )
        .only_action()
}

///
/// *Prepare*: History has a tool result with an image saved to a file (an embedded resource),
/// and the settings accept only text.
/// *Do*: Queue a turn.
/// *Assert*: The tool result reaches the model as the placeholder with the file's uri.
///
#[test]
fn text_only_agent_receives_an_embedded_tool_image_as_a_placeholder_with_its_link() {
    // Do
    let action = completion_after_tool_image(embedded_file_image());

    // Assert
    assert_eq!(
        tool_result_blocks(&action),
        [&embedded_file_image_placeholder()]
    );
}

///
/// *Prepare*: History has a tool image with an older Vibe's file link in `_meta`, and the
/// settings accept only text.
/// *Do*: Queue a turn.
/// *Assert*: The tool result reaches the model as the bare placeholder: Core ignores the key.
///
#[test]
fn text_only_agent_ignores_a_legacy_vibe_file_link_on_a_tool_image() {
    // Do
    let action = completion_after_tool_image(image_with_legacy_vibe_file_link());

    // Assert
    assert_eq!(
        tool_result_blocks(&action),
        [&json!({"type": "text", "text": "[Image]"})]
    );
}

///
/// *Prepare*: History has a tool result with an image and no file, and the settings accept only text.
/// *Do*: Queue a turn.
/// *Assert*: The tool result reaches the model as the text placeholder.
///
#[test]
fn text_only_agent_receives_a_tool_image_without_a_file_as_a_placeholder() {
    // Do
    let action = completion_after_tool_image(inline_image());

    // Assert
    assert_eq!(
        tool_result_blocks(&action),
        [&json!({"type": "text", "text": "[Image]"})]
    );
}

///
/// *Prepare*: Automatic compaction is due, history has an image, and the settings accept only text.
/// *Do*: Queue a turn.
/// *Assert*: Core requests the compaction with the text placeholder in place of the image.
///
#[test]
fn text_only_automatic_compaction_receives_an_image_as_a_placeholder() {
    // Prepare
    let turn_id = "turn-text-only-compaction";
    let mut config = text_only_agent_config();
    config.settings.context.compaction = CompactionPolicy::Automatic;
    config.settings.context.model_facts.compaction_threshold = 40_000;
    let mut history = vec![
        Message::user_text(format!("old request {}", "0123456789abcdef".repeat(12_000))),
        assistant_text("old answer"),
    ];
    history.extend(user_image_history());
    let mut runtime = SynchronousRuntime::new_with_history(config, history);

    // Do
    let compaction = runtime
        .apply(
            user_message(turn_id, "continue", "queue"),
            running(turn_id)
                .dispatch(compaction_call("automatic", 0, 1))
                .observe(turn_started(turn_id, "continue")),
        )
        .only_action();

    // Assert
    assert_image_placeholder(&compaction);
}

///
/// *Prepare*: History has an image, and the settings accept only text.
/// *Do*: Request manual compaction.
/// *Assert*: Core requests the compaction with the text placeholder in place of the image.
///
#[test]
fn text_only_manual_compaction_receives_an_image_as_a_placeholder() {
    // Prepare
    let config = text_only_agent_config();
    let compaction_id = compaction_action_id(&config.task_id, 1);
    let mut runtime = SynchronousRuntime::new_with_history(config, user_image_history());

    // Do
    let compaction = runtime
        .apply(
            json!({"type": "compact", "extra_instructions": ""}),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();

    // Assert
    assert_eq!(compaction["action_id"], compaction_id);
    assert_image_placeholder(&compaction);
}

///
/// *Prepare*: A vision agent finishes a turn that contains an image.
/// *Do*: Reconfigure the settings to accept only text, then queue a text turn.
/// *Assert*: Core replaces the Runtime's model messages, and the earlier image becomes the placeholder.
///
#[test]
fn reconfiguring_to_a_text_only_model_sends_an_earlier_image_as_a_placeholder() {
    // Prepare
    let first_turn_id = "turn-image-before-switch";
    let mut config = config();
    let mut runtime = SynchronousRuntime::new(config.clone());
    let content = json!([inline_image(), {"type": "text", "text": "inspect this"}]);
    let action = runtime
        .apply(
            user_message_with_content(first_turn_id, &content),
            running(first_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(first_turn_id, &content)),
        )
        .only_action();
    runtime.finish_turn_with_text(first_turn_id, &action, "a screenshot");
    config.settings.context.model_facts.input_modalities = vec![InputModality::Text];
    runtime.reconfigure_settings(
        config.settings,
        completed(
            first_turn_id,
            vec![json!({"type": "text", "text": "a screenshot"})],
        ),
    );
    let second_turn_id = "turn-text-after-switch";

    // Do
    let action = runtime
        .apply(
            user_message(second_turn_id, "describe it again", "queue"),
            running(second_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(second_turn_id, "describe it again")),
        )
        .only_action();

    // Assert
    assert_eq!(action["model_input"]["messages"]["type"], "replace");
    assert_image_placeholder(&action);
}

///
/// *Prepare*: The agent model has no image limit; two image turns are done.
/// *Do*: Reconfigure the model to take at most 1 image per request, then queue
/// a text turn.
/// *Assert*: Core replaces the Runtime's model messages, with the older image
/// as a note: the Runtime still holds both images.
///
#[test]
fn reconfiguring_to_an_image_limit_replaces_the_model_messages() {
    // Prepare
    let mut config = config();
    let mut runtime = SynchronousRuntime::new(config.clone());
    let first = image_turn(&mut runtime, "turn-image-1");
    runtime.finish_turn_with_text("turn-image-1", &first, "red");
    let second = image_turn(&mut runtime, "turn-image-2");
    runtime.finish_turn_with_text("turn-image-2", &second, "red");
    config.settings.context.model_facts.max_images = NonZeroU32::new(1);
    runtime.reconfigure_settings(
        config.settings,
        completed("turn-image-2", vec![json!({"type": "text", "text": "red"})]),
    );
    let turn_id = "turn-text-after-limit";

    // Do
    let action = runtime
        .apply(
            user_message(turn_id, "and now?", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "and now?")),
        )
        .only_action();

    // Assert
    assert_eq!(action["model_input"]["messages"]["type"], "replace");
    assert_eq!(image_count(&action), 1);
    assert!(model_blocks(&action).contains(&&image_omitted_note(1)));
}

fn image_omitted_note(max_images: u32) -> Value {
    json!({
        "type": "text",
        "text": format!("[Image omitted: the model reads only the newest images, at most {max_images} per request.]"),
    })
}

fn image_count(action: &Value) -> usize {
    content_types(action)
        .into_iter()
        .filter(|kind| *kind == "image")
        .count()
}

/// Queues a turn whose user message holds one image, and returns its
/// completion request.
fn image_turn(runtime: &mut SynchronousRuntime, turn_id: &str) -> Value {
    turn_with_image(runtime, turn_id, inline_image())
}

/// Queues a turn whose user message holds `image`, and returns its completion
/// request.
fn turn_with_image(runtime: &mut SynchronousRuntime, turn_id: &str, image: Value) -> Value {
    let content = json!([image, {"type": "text", "text": "and this one?"}]);
    runtime
        .apply(
            user_message_with_content(turn_id, &content),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started_with_content(turn_id, &content)),
        )
        .only_action()
}

///
/// *Prepare*: The agent model takes at most 2 images per request.
/// *Do*: Send three turns, each with one image.
/// *Assert*: The second request appends its image; the third replaces the
/// Runtime's messages, with the oldest image as a note and the 2 newest as
/// images.
///
#[test]
fn a_request_sends_only_the_newest_images_within_the_model_limit() {
    // Prepare
    let mut config = config();
    config.settings.context.model_facts.max_images = NonZeroU32::new(2);
    let mut runtime = SynchronousRuntime::new(config);
    let first = image_turn(&mut runtime, "turn-image-1");
    runtime.finish_turn_with_text("turn-image-1", &first, "red");

    // Do
    let second = image_turn(&mut runtime, "turn-image-2");
    runtime.finish_turn_with_text("turn-image-2", &second, "red");
    let third = image_turn(&mut runtime, "turn-image-3");

    // Assert
    assert_eq!(second["model_input"]["messages"]["type"], "append");
    assert_eq!(image_count(&second), 1);
    assert_eq!(third["model_input"]["messages"]["type"], "replace");
    assert_eq!(image_count(&third), 2);
    let blocks = model_blocks(&third);
    let note = blocks
        .iter()
        .position(|block| *block == &image_omitted_note(2))
        .expect("the oldest image reaches the model as a note");
    assert!(blocks[..note].iter().all(|block| block["type"] != "image"));
}

///
/// *Prepare*: The agent model takes at most 4 images per request; four image
/// turns are done.
/// *Do*: Send four more turns, each with one image.
/// *Assert*: Images leave the request two at a time: the 5th and 7th requests
/// replace the Runtime's messages, the 6th and 8th append to them.
///
#[test]
fn images_leave_the_request_in_batches_of_half_the_model_limit() {
    // Prepare
    let mut config = config();
    config.settings.context.model_facts.max_images = NonZeroU32::new(4);
    let mut runtime = SynchronousRuntime::new(config);
    for turn in 1..=4 {
        let turn_id = format!("turn-image-{turn}");
        let action = image_turn(&mut runtime, &turn_id);
        runtime.finish_turn_with_text(&turn_id, &action, "red");
    }

    // Do
    let mut updates = Vec::new();
    for turn in 5..=8 {
        let turn_id = format!("turn-image-{turn}");
        let action = image_turn(&mut runtime, &turn_id);
        updates.push(action["model_input"]["messages"]["type"].clone());
        runtime.finish_turn_with_text(&turn_id, &action, "red");
    }

    // Assert
    assert_eq!(updates, ["replace", "append", "replace", "append"]);
}

///
/// *Prepare*: The agent model takes at most 1 image per request; a turn sent
/// an image saved to a file.
/// *Do*: Send a turn with another image.
/// *Assert*: The file image reaches the model as a note that keeps its file,
/// so a tool can still open it.
///
#[test]
fn an_omitted_file_image_keeps_its_resource_in_the_note() {
    // Prepare
    let mut config = config();
    config.settings.context.model_facts.max_images = NonZeroU32::new(1);
    let mut runtime = SynchronousRuntime::new(config);
    let first = turn_with_image(&mut runtime, "turn-image-1", embedded_file_image());
    runtime.finish_turn_with_text("turn-image-1", &first, "red");

    // Do
    let second = image_turn(&mut runtime, "turn-image-2");

    // Assert
    let note = json!({
        "type": "text",
        "text": "[Image omitted: the model reads only the newest images, at most 1 per request.] [resource: file:///workspace/shot.png]",
    });
    assert!(model_blocks(&second).contains(&&note));
}

///
/// *Prepare*: A model without image input that takes at most 1 image per
/// request.
/// *Do*: Send two turns, each with one image.
/// *Assert*: The second request shows `[Image]` for its image, never an
/// omitted-image note: the model gets no image, so none is over the limit.
///
#[test]
fn a_model_without_image_input_gets_no_omitted_image_note() {
    // Prepare
    let mut config = text_only_agent_config();
    config.settings.context.model_facts.max_images = NonZeroU32::new(1);
    let mut runtime = SynchronousRuntime::new(config);
    let first = image_turn(&mut runtime, "turn-image-1");
    runtime.finish_turn_with_text("turn-image-1", &first, "red");

    // Do
    let second = image_turn(&mut runtime, "turn-image-2");

    // Assert
    assert_eq!(second["model_input"]["messages"]["type"], "append");
    assert!(model_blocks(&second).contains(&&json!({"type": "text", "text": "[Image]"})));
}

///
/// *Prepare*: History holds two images; the agent model has no image limit,
/// and the compaction model takes at most 1 image per request.
/// *Do*: Request manual compaction.
/// *Assert*: The compaction request carries the newest image and a note for
/// the older one.
///
#[test]
fn a_compaction_request_sends_only_the_newest_images_within_the_compaction_model_limit() {
    // Prepare
    let mut config = config();
    config.settings.context.compaction_model_max_images = NonZeroU32::new(1);
    let mut history = user_image_history();
    history.extend(user_image_history());
    let mut runtime = SynchronousRuntime::new_with_history(config, history);

    // Do
    let compaction = runtime
        .apply(
            json!({"type": "compact", "extra_instructions": ""}),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();

    // Assert
    assert_eq!(image_count(&compaction), 1);
    assert!(model_blocks(&compaction).contains(&&image_omitted_note(1)));
}

/// One exchange whose user message, assistant reply and tool result each hold
/// one image, in that order.
fn user_assistant_and_tool_image_history(call_id: &str) -> Vec<Message> {
    [
        json!({"role": "user", "content": [inline_image(), {"type": "text", "text": "draw one"}]}),
        json!({"role": "assistant", "content": [{"type": "text", "text": "here"}, inline_image()]}),
        json!({"role": "user", "content": [{"type": "text", "text": "now read shot.png"}]}),
        model_assistant_tool_calls(&[tool_call(call_id, "read_file", json!({}))]),
        json!({
            "role": "tool", "tool_call_id": call_id, "name": "read_file",
            "outcome": "success", "content": [{"type": "text", "text": "shot.png"}, inline_image()],
        }),
    ]
    .into_iter()
    .map(|message| serde_json::from_value(message).expect("history message decodes"))
    .chain([assistant_text("read")])
    .collect()
}

///
/// *Prepare*: History holds two exchanges whose user message, assistant reply
/// and tool result each hold one image: 6 images.
/// *Do*: Request manual compaction with a limit of 6, 5 and 3 images.
/// *Assert*: At 6 no image leaves. At 5, 2 leave (a batch of 5 / 2, rounded
/// down). At 3, the first exchange's 3 images leave, its assistant and tool
/// images included, each as a note before every image that stays.
///
#[test]
fn the_image_limit_counts_user_assistant_and_tool_images() {
    for (max_images, images, notes) in [(6, 6, 0), (5, 4, 2), (3, 3, 3)] {
        // Prepare
        let mut config = config();
        config.settings.context.model_facts.max_images = NonZeroU32::new(max_images);
        let mut history = user_assistant_and_tool_image_history("call-shot-1");
        history.extend(user_assistant_and_tool_image_history("call-shot-2"));
        let mut runtime = SynchronousRuntime::new_with_history(config, history);

        // Do
        let compaction = runtime
            .apply(
                json!({"type": "compact", "extra_instructions": ""}),
                compacting("manual").dispatch(compaction_call("manual", 0, 1)),
            )
            .only_action();

        // Assert
        let blocks = model_blocks(&compaction);
        let note = image_omitted_note(max_images);
        assert_eq!(image_count(&compaction), images, "limit {max_images}");
        assert_eq!(
            blocks.iter().filter(|block| **block == &note).count(),
            notes,
            "limit {max_images}"
        );
        let last_note = blocks.iter().rposition(|block| *block == &note);
        let first_image = blocks.iter().position(|block| block["type"] == "image");
        assert!(
            last_note < first_image,
            "limit {max_images}: the oldest images leave"
        );
    }
}
