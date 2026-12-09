use std::io::Cursor;

use base64::Engine;
use base64::engine::general_purpose::STANDARD;
use image::{GrayImage, ImageFormat, ImageReader, RgbImage};
use rstest::rstest;

use super::*;
use crate::core::Message;

/// A base64 grayscale image of `width` by `height` pixels in `format`.
fn encoded_image(width: u32, height: u32, format: ImageFormat) -> String {
    let mut bytes = Vec::new();
    GrayImage::new(width, height)
        .write_to(&mut Cursor::new(&mut bytes), format)
        .expect("the test image encodes");
    STANDARD.encode(bytes)
}

/// `jpeg` with an EXIF segment that holds only the orientation tag.
fn with_exif_orientation(jpeg: &[u8], orientation: u16) -> Vec<u8> {
    let mut tiff = b"MM\0\x2a\0\0\0\x08\0\x01".to_vec();
    tiff.extend([0x01, 0x12, 0x00, 0x03, 0x00, 0x00, 0x00, 0x01]);
    tiff.extend(orientation.to_be_bytes());
    tiff.extend([0, 0, 0, 0, 0, 0]);
    let mut segment = b"Exif\0\0".to_vec();
    segment.extend(tiff);
    let length = u16::try_from(segment.len() + 2).expect("the EXIF segment is short");
    let mut out = jpeg[..2].to_vec();
    out.extend([0xFF, 0xE1]);
    out.extend(length.to_be_bytes());
    out.extend(segment);
    out.extend(&jpeg[2..]);
    out
}

fn image_block(data: &str, mime_type: &str) -> Value {
    json!({"type": "image", "data": data, "mimeType": mime_type})
}

/// The media type, width and height of the image `block` holds.
fn image_shape(block: &Value) -> (String, u32, u32) {
    let bytes = STANDARD
        .decode(block["data"].as_str().expect("an image block has data"))
        .expect("image data is base64");
    let (width, height) = ImageReader::new(Cursor::new(bytes))
        .with_guessed_format()
        .expect("the image format is readable")
        .into_dimensions()
        .expect("the image size is readable");
    let mime_type = block["mimeType"]
        .as_str()
        .expect("an image block has a media type");
    (mime_type.to_string(), width, height)
}

fn tool_image_history(image: Value) -> Vec<Message> {
    let call_id = "call-screenshot";
    [
        json!({"role": "user", "content": [{"type": "text", "text": "capture the page"}]}),
        model_assistant_tool_calls(&[tool_call(call_id, "screenshot", json!({}))]),
        json!({
            "role": "tool",
            "tool_call_id": call_id,
            "name": "screenshot",
            "outcome": "success",
            "content": [image],
        }),
        json!({"role": "assistant", "content": [{"type": "text", "text": "captured"}]}),
    ]
    .into_iter()
    .map(|message| serde_json::from_value(message).expect("history message is valid"))
    .collect()
}

/// The tool result blocks of the first agent completion of a Session created
/// with `image` in a tool result of its history.
fn tool_result_after_import(image: Value) -> Vec<Value> {
    let turn_id = "turn-after-tool-image";
    let mut runtime = SynchronousRuntime::new_with_history(config(), tool_image_history(image));
    let action = runtime
        .apply(
            user_message(turn_id, "what did it show?", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "what did it show?")),
        )
        .only_action();
    action["model_input"]["messages"]["messages"]
        .as_array()
        .expect("completion action has model messages")
        .iter()
        .filter(|message| message["role"] == "tool")
        .flat_map(|message| message["content"].as_array().into_iter().flatten())
        .cloned()
        .collect()
}

/// A base64 PNG of `width` by `height` pixels of noise, which compresses badly.
fn noisy_png(width: u32, height: u32) -> String {
    let mut state: u32 = 1;
    let image = RgbImage::from_fn(width, height, |_, _| {
        state = state.wrapping_mul(1_103_515_245).wrapping_add(12_345);
        let [red, green, blue, _] = state.to_be_bytes();
        image::Rgb([red, green, blue])
    });
    let mut bytes = Vec::new();
    image
        .write_to(&mut Cursor::new(&mut bytes), ImageFormat::Png)
        .expect("the test image encodes");
    STANDARD.encode(bytes)
}

const OMITTED_NOTE: &str =
    "[Image omitted: it could not be shrunk to 1540 px and 5 MB. Crop or convert it.]";
const INVALID_NOTE: &str =
    "[Image omitted: it could not be read as a PNG, JPEG, GIF or WebP image.]";

///
/// *Prepare*: A Session is created with a tool result whose image is over
/// 1540 px on a side: some providers refuse a request that holds it, and it
/// would stay in history.
/// *Do*: Queue a turn.
/// *Assert*: The model gets the image shrunk to 1540 px on its longest side,
/// with its aspect ratio: a PNG as a PNG, a JPEG photo as a JPEG.
///
#[rstest]
#[case(ImageFormat::Png, "image/png", (1000, 9000), (171, 1540))]
#[case(ImageFormat::Jpeg, "image/jpeg", (4000, 1000), (1540, 385))]
fn a_large_tool_image_is_shrunk_to_1540_px(
    #[case] format: ImageFormat,
    #[case] mime_type: &str,
    #[case] size: (u32, u32),
    #[case] sent_size: (u32, u32),
) {
    // Prepare
    let image = image_block(&encoded_image(size.0, size.1, format), mime_type);

    // Do
    let blocks = tool_result_after_import(image);

    // Assert
    let [block] = blocks.as_slice() else {
        panic!("the tool result holds one block: {blocks:?}");
    };
    assert_eq!(
        image_shape(block),
        (mime_type.to_string(), sent_size.0, sent_size.1)
    );
}

///
/// *Prepare*: A Session is created with a tool result whose 1500x1500 PNG
/// of noise holds more than 5 MB of base64 data.
/// *Do*: Queue a turn.
/// *Assert*: The model gets it as a JPEG of the same size, within 5 MB.
///
#[test]
fn an_image_over_5_mb_becomes_a_smaller_jpeg() {
    // Prepare
    let data = noisy_png(1500, 1500);
    assert!(data.len() > 5 * 1024 * 1024, "the test image is over 5 MB");

    // Do
    let blocks = tool_result_after_import(image_block(&data, "image/png"));

    // Assert
    let [block] = blocks.as_slice() else {
        panic!("the tool result holds one block: {blocks:?}");
    };
    assert_eq!(image_shape(block), ("image/jpeg".to_string(), 1500, 1500));
    let sent = block["data"].as_str().expect("the image has data");
    assert!(sent.len() <= 5 * 1024 * 1024);
}

///
/// *Prepare*: A Session is created with a tool result whose 4000x1000 JPEG
/// has an EXIF orientation that turns it a quarter clockwise, as a phone
/// photo held upright.
/// *Do*: Queue a turn.
/// *Assert*: The model gets the photo upright, 385x1540 px: the normalized
/// copy carries no orientation, so Core turns the pixels.
///
#[test]
fn a_large_jpeg_is_turned_upright() {
    // Prepare
    let jpeg = STANDARD
        .decode(encoded_image(4000, 1000, ImageFormat::Jpeg))
        .expect("the test image is base64");
    let image = image_block(
        &STANDARD.encode(with_exif_orientation(&jpeg, 6)),
        "image/jpeg",
    );

    // Do
    let blocks = tool_result_after_import(image);

    // Assert
    let [block] = blocks.as_slice() else {
        panic!("the tool result holds one block: {blocks:?}");
    };
    assert_eq!(image_shape(block), ("image/jpeg".to_string(), 385, 1540));
}

///
/// *Prepare*: A Session is created with a tool result whose 1000x1540 PNG is
/// at the limit.
/// *Do*: Queue a turn.
/// *Assert*: The model gets the image unchanged.
///
#[test]
fn an_image_at_1540_px_is_unchanged() {
    // Prepare
    let image = image_block(&encoded_image(1000, 1540, ImageFormat::Png), "image/png");

    // Do
    let blocks = tool_result_after_import(image.clone());

    // Assert
    assert_eq!(blocks, [image]);
}

///
/// *Prepare*: A Session is created with a tool result whose data starts as a
/// PNG, JPEG, GIF or WebP file, as `read_file` detects one, but whose header is
/// junk or cut off: a provider refuses every request that carries it.
/// *Do*: Queue a turn.
/// *Assert*: The model gets a note that the image could not be read, and the
/// image never reaches the provider.
///
#[rstest]
#[case::png(b"\x89PNG\r\n\x1a\njunk that no image decoder reads".as_slice())]
#[case::png_cut_off(b"\x89PNG\r\n\x1a\n".as_slice())]
#[case::jpeg(b"\xff\xd8\xffjunk that no image decoder reads".as_slice())]
#[case::gif_cut_off(b"GIF89a\x10\0".as_slice())]
#[case::webp(b"RIFF\x40\0\0\0WEBPjunk that no image decoder reads".as_slice())]
fn an_image_whose_data_is_not_valid_is_omitted(#[case] bytes: &[u8]) {
    // Prepare
    let image = image_block(&STANDARD.encode(bytes), "image/png");

    // Do
    let blocks = tool_result_after_import(image);

    // Assert
    assert_eq!(blocks, [json!({"type": "text", "text": INVALID_NOTE})]);
}

///
/// *Prepare*: A Session is created with a tool result that embeds a resource
/// whose blob starts as a PNG file but whose header is junk.
/// *Do*: Queue a turn.
/// *Assert*: The model gets the note followed by the resource, so it can still
/// open the file with a tool.
///
#[test]
fn an_embedded_image_whose_data_is_not_valid_keeps_its_resource() {
    // Prepare
    let blob = STANDARD.encode(b"\x89PNG\r\n\x1a\njunk that no image decoder reads");
    let resource = json!({
        "type": "resource",
        "resource": {"uri": "file:///workspace/bin.png", "mimeType": "image/png", "blob": blob},
    });

    // Do
    let blocks = tool_result_after_import(resource);

    // Assert
    let text = format!("{INVALID_NOTE} [resource: file:///workspace/bin.png]");
    assert_eq!(blocks, [json!({"type": "text", "text": text})]);
}

///
/// *Prepare*: A Session is created with a tool result whose PNG header gives
/// 1000x9000 px and whose pixel data is cut off, so it cannot be shrunk.
/// *Do*: Queue a turn.
/// *Assert*: The model gets a note that the image could not be read.
///
#[test]
fn a_large_image_whose_data_is_cut_off_is_omitted() {
    // Prepare
    let mut bytes = STANDARD
        .decode(encoded_image(1000, 9000, ImageFormat::Png))
        .expect("the test image is base64");
    bytes.truncate(64);
    let image = image_block(&STANDARD.encode(bytes), "image/png");

    // Do
    let blocks = tool_result_after_import(image);

    // Assert
    assert_eq!(blocks, [json!({"type": "text", "text": INVALID_NOTE})]);
}

fn with_read_file_images() -> HarnessConfig {
    let mut value = serde_json::to_value(config()).expect("config serializes");
    value["settings"]["tools"]["file_system"] =
        json!({"mode": "enabled", "read_file": {"images": "native"}});
    serde_json::from_value(value).expect("read_file support deserializes")
}

///
/// *Prepare*: A turn whose model reads a 1000x9000 PNG file with `read_file`.
/// *Do*: The Runtime returns the image.
/// *Assert*: Core commits the result as the Runtime sent it; the next model
/// input appends the tool message with the image shrunk to 171x1540 px, and
/// the exported conversation holds that normalized image.
///
#[test]
fn an_image_read_during_a_turn_enters_history_normalized() {
    // Prepare
    let turn_id = "turn-read-tall-image";
    let original = image_block(&encoded_image(1000, 9000, ImageFormat::Png), "image/png");
    let mut runtime = SynchronousRuntime::new(with_read_file_images());
    let first_completion = runtime.start_turn(turn_id, "read the capture");
    let calls = vec![tool_call(
        "call-read-tall",
        "read_file",
        json!({"path": "page.png"}),
    )];
    let read = runtime
        .complete_with_tool_calls(
            turn_id,
            &first_completion,
            &calls,
            [runtime_tool(
                "file_system.read_file",
                json!({"path": "page.png"}),
            )],
        )
        .only_action();
    let metadata =
        json!({"path": "/workspace/page.png", "mime_type": "image/png", "file_size_bytes": 11});
    let read_result = json!({
        "type": "tool_succeeded",
        "action_id": read["action_id"],
        "call_id": read["call_id"],
        "result": {
            "type": "success",
            "content": [{"type": "text", "text": metadata.to_string()}, original],
            "structured_content": metadata,
        },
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

    // Assert
    assert_eq!(next_completion["model_input"]["messages"]["type"], "append");
    let messages = next_completion["model_input"]["messages"]["messages"]
        .as_array()
        .expect("completion action has model messages");
    let sent = &messages.last().expect("the tool message is appended")["content"][1];
    assert_eq!(image_shape(sent), ("image/png".to_string(), 171, 1540));
    runtime.finish_turn_with_text(turn_id, &next_completion, "a long page");
    let conversation = runtime.export_conversation(json!({"mode": "forked", "turns": "all"}));
    let kept = conversation["messages"]
        .as_array()
        .expect("the conversation has messages")
        .iter()
        .find(|entry| entry["message"]["role"] == "tool")
        .expect("the conversation keeps the tool message");
    assert_eq!(&kept["message"]["content"][1], sent);
}

/// Adds `image` to each content array that holds the text block `marker`.
/// Returns how many it changed.
fn add_image_after_text(value: &mut Value, marker: &str, image: &Value) -> usize {
    match value {
        Value::Array(items) => {
            if items
                .iter()
                .any(|item| item["type"] == "text" && item["text"] == marker)
            {
                items.push(image.clone());
                return 1;
            }
            items
                .iter_mut()
                .map(|item| add_image_after_text(item, marker, image))
                .sum()
        }
        Value::Object(fields) => fields
            .values_mut()
            .map(|field| add_image_after_text(field, marker, image))
            .sum(),
        _ => 0,
    }
}

fn image_sizes(action: &Value) -> Vec<(String, u32, u32)> {
    action["model_input"]["messages"]["messages"]
        .as_array()
        .expect("completion action has model messages")
        .iter()
        .flat_map(|message| message["content"].as_array().into_iter().flatten())
        .filter(|block| block["type"] == "image")
        .map(image_shape)
        .collect()
}

///
/// *Prepare*: A checkpoint saved before this rule holds a 1000x9000 PNG in a
/// tool result: every request of that Session was refused.
/// *Do*: Restore it and queue a turn.
/// *Assert*: The first completion replaces the model messages with the image
/// shrunk to 171x1540 px, so the Session works again.
///
#[test]
fn a_restored_session_with_a_large_image_works_again() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        config(),
        tool_image_history(json!({"type": "text", "text": "the capture"})),
    );
    let mut checkpoint = runtime.checkpoint_value();
    let image = image_block(&encoded_image(1000, 9000, ImageFormat::Png), "image/png");
    assert_eq!(
        add_image_after_text(&mut checkpoint, "the capture", &image),
        1
    );
    runtime.restore_checkpoint_value(checkpoint, config());
    let turn_id = "turn-after-restore";

    // Do
    let action = runtime
        .apply(
            user_message(turn_id, "what did it show?", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "what did it show?")),
        )
        .only_action();

    // Assert
    assert_eq!(action["model_input"]["messages"]["type"], "replace");
    assert_eq!(image_sizes(&action), [("image/png".to_string(), 171, 1540)]);
}

///
/// *Prepare*: A checkpoint saved during a manual compaction, before this
/// rule, holds a 1000x9000 PNG in the history and in the compaction's own
/// copy of it.
/// *Do*: Restore it, and resend the pending summary request as a Runtime that
/// lost its model input does.
/// *Assert*: The summary request carries the image shrunk to 171x1540 px.
///
#[test]
fn a_compaction_restored_with_a_large_image_sends_it_normalized() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        config(),
        vec![
            serde_json::from_value(
                json!({"role": "user", "content": [{"type": "text", "text": "the capture"}]}),
            )
            .expect("user message is valid"),
            crate::core::testing::assistant_text("noted"),
        ],
    );
    let compaction = runtime
        .apply(
            json!({"type": "compact", "extra_instructions": ""}),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();
    let mut checkpoint = runtime.checkpoint_value();
    let image = image_block(&encoded_image(1000, 9000, ImageFormat::Png), "image/png");
    assert_eq!(
        add_image_after_text(&mut checkpoint, "the capture", &image),
        2
    );
    runtime.restore_checkpoint_value(checkpoint, config());

    // Do
    let mut refreshed = compaction_call("manual", 0, 1);
    refreshed["model_input"] =
        json!({"messages": {"type": "replace"}, "tool_catalog": {"type": "replace"}});
    let resent = runtime
        .apply(
            json!({
                "type": "completion_model_input_resync_requested",
                "action_id": action_id(&compaction),
            }),
            compacting("manual").refresh(refreshed),
        )
        .only_action();

    // Assert
    assert_eq!(image_sizes(&resent), [("image/png".to_string(), 171, 1540)]);
}

///
/// *Prepare*: A Session is created with a tool result whose small JPEG claims
/// 60000x60000 px in its header, over the decoding budget of 64 megapixels:
/// decoding and shrinking it would take gigabytes.
/// *Do*: Queue a turn.
/// *Assert*: Core omits it without decoding it, and the model gets the note.
///
#[test]
fn an_image_too_large_to_decode_is_omitted() {
    // Prepare
    let mut jpeg = STANDARD
        .decode(encoded_image(4000, 1000, ImageFormat::Jpeg))
        .expect("the test image is base64");
    let frame = jpeg
        .windows(2)
        .position(|marker| marker == [0xFF, 0xC0])
        .expect("the JPEG has a frame header");
    jpeg[frame + 5..frame + 9].copy_from_slice(&[0xEA, 0x60, 0xEA, 0x60]);
    let image = image_block(&STANDARD.encode(jpeg), "image/jpeg");

    // Do
    let blocks = tool_result_after_import(image);

    // Assert
    assert_eq!(blocks, [json!({"type": "text", "text": OMITTED_NOTE})]);
}
