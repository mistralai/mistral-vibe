use serde_json::Value;
use serde_json::json;

use crate::core::features::permissions::ApprovalFailureReason;
use crate::core::wire::content::{
    ContentBlock, Role, strip_model_hidden_content_fields, text_content,
};
use crate::core::wire::message::{Message, ToolOutcome};
use crate::core::wire::tool::{ProtocolError, StructuredContent, ToolResult};

pub(crate) fn invalid_tool_call_result(reason: String) -> ToolResult {
    invalid_tool_call_result_with_code("invalid_tool_call", reason)
}

/// Arguments the tool's own schema accepted but its handler could not parse.
/// The model still gets an `InvalidToolCall` and can carry on, but the code
/// marks the failure as a mismatch between the schema and the handler rather
/// than a model mistake.
pub(crate) fn tool_arguments_contract_mismatch_result(reason: String) -> ToolResult {
    invalid_tool_call_result_with_code("tool_arguments_contract_mismatch", reason)
}

fn invalid_tool_call_result_with_code(code: &str, reason: String) -> ToolResult {
    ToolResult::Failure {
        content: text_content(
            json!({
                "result": {
                    "type": "error",
                    "error": {"name": "InvalidToolCall", "message": reason}
                }
            })
            .to_string(),
        ),
        structured_content: StructuredContent::Absent,
        meta: None,
        error: ProtocolError {
            code: code.to_string(),
            message: reason,
            retryable: false,
            details: Value::Null,
        },
    }
}

pub(crate) fn permission_denied_result() -> ToolResult {
    const MESSAGE: &str = "Tool call denied by permission policy.";

    permission_failure_result(MESSAGE.to_string())
}

/// The result of a call rejected during approval. A non-blank `reason` from
/// the approver replaces Core's text, so the model reads why; the code stays
/// `permission_denied`.
pub(crate) fn approval_rejected_result(reason: Option<String>) -> ToolResult {
    const MESSAGE: &str = "Tool call was rejected during approval.";

    let message = reason
        .filter(|reason| !reason.trim().is_empty())
        .unwrap_or_else(|| MESSAGE.to_string());
    permission_failure_result(message)
}

fn permission_failure_result(message: String) -> ToolResult {
    ToolResult::Failure {
        content: text_content(message.clone()),
        structured_content: StructuredContent::Absent,
        meta: None,
        error: ProtocolError {
            code: "permission_denied".to_string(),
            message,
            retryable: false,
            details: Value::Null,
        },
    }
}

pub(crate) fn approval_failed_result(reason: ApprovalFailureReason) -> ToolResult {
    let message = reason.model_message();

    ToolResult::Failure {
        content: text_content(message),
        structured_content: StructuredContent::Absent,
        meta: None,
        error: ProtocolError {
            code: "approval_failed".to_string(),
            message: message.to_string(),
            retryable: false,
            details: Value::Null,
        },
    }
}

pub(crate) fn model_tool_result_content(result: &ToolResult) -> Vec<ContentBlock> {
    let structured_content = model_output(result);
    let content = match result {
        ToolResult::Success { content, .. } if !content.is_empty() => content.clone(),
        ToolResult::Success { .. } if structured_content.is_some() => {
            let value = structured_content.expect("guarded structured content");
            text_content(structured_content_text(value))
        }
        ToolResult::Success { .. } => Vec::new(),
        // A failure whose blocks are all for the user shows its error, or the
        // model would read nothing about why the call failed.
        ToolResult::Failure { content, .. } if content.iter().any(is_model_visible) => {
            content.clone()
        }
        ToolResult::Failure { error, .. } => failure_text(error, structured_content),
    };
    content
        .into_iter()
        .filter_map(model_visible_content_block)
        .collect()
}

/// A failure's error as the model reads it. A failure with output, such as a
/// command that timed out after printing, shows the error beside the output:
/// either alone would hide why the call failed or what it did before failing.
fn failure_text(error: &ProtocolError, structured_content: Option<&Value>) -> Vec<ContentBlock> {
    let mut result = json!({
        "type": "error",
        "error": {
            "name": error.code,
            "message": error.message,
            "details": error.details,
        }
    });
    if let Some(output) = structured_content {
        result["output"] = output.clone();
    }
    text_content(json!({ "result": result }).to_string())
}

/// Whether the model reads `hooked`'s error in front of its blocks: the call
/// failed without content the model sees, and the `post_tool_call` hooks
/// added blocks the model sees to that failure, keeping its error. Without it,
/// a note a hook adds would take the error's place, and the model would take
/// the call for a success. A hook replaces the error by returning another one,
/// or a success. Blocks only the user sees count as none, so a failure that
/// shows the model its error for want of such blocks never shows it twice.
pub(crate) fn hook_keeps_error_in_front(original: &ToolResult, hooked: &ToolResult) -> bool {
    match (original, hooked) {
        (
            ToolResult::Failure {
                content: original_content,
                error: original_error,
                ..
            },
            ToolResult::Failure { content, error, .. },
        ) => {
            !original_content.iter().any(is_model_visible)
                && content.iter().any(is_model_visible)
                && error == original_error
        }
        _ => false,
    }
}

/// The error `result` shows the model, built from its own error and output,
/// so a hook that redacted the output redacts it here too. Empty for a
/// success.
pub(crate) fn model_failure_error_content(result: &ToolResult) -> Vec<ContentBlock> {
    match result {
        ToolResult::Failure { error, .. } => failure_text(error, model_output(result)),
        ToolResult::Success { .. } => Vec::new(),
    }
}

/// The output the model reads with a result: its structured content, unless
/// it has none or it is null.
fn model_output(result: &ToolResult) -> Option<&Value> {
    result.structured_content().filter(|value| !value.is_null())
}

pub(crate) fn model_visible_content_block(mut block: ContentBlock) -> Option<ContentBlock> {
    if !is_model_visible(&block) {
        return None;
    }
    strip_model_hidden_content_fields(&mut block);
    Some(block)
}

/// Whether the model sees `block`: a known block type whose audience, if
/// set, includes the assistant.
pub(crate) fn is_model_visible(block: &ContentBlock) -> bool {
    let annotations = match block.block() {
        rmcp::model::ContentBlock::Text(content) => &content.annotations,
        rmcp::model::ContentBlock::Image(content) => &content.annotations,
        rmcp::model::ContentBlock::Audio(content) => &content.annotations,
        rmcp::model::ContentBlock::ResourceLink(resource) => &resource.annotations,
        rmcp::model::ContentBlock::Resource(content) => &content.annotations,
        _ => return false,
    };
    !annotations.as_ref().is_some_and(|annotations| {
        annotations
            .audience
            .as_ref()
            .is_some_and(|audience| !audience.is_empty() && !audience.contains(&Role::Assistant))
    })
}

pub(crate) fn model_tool_result_message(
    call_id: String,
    name: String,
    result: &ToolResult,
) -> Message {
    let outcome = match result {
        ToolResult::Success { .. } => ToolOutcome::Success,
        ToolResult::Failure { .. } => ToolOutcome::Failure,
    };
    Message::tool(
        call_id,
        name,
        outcome,
        model_tool_result_content(result),
        None,
    )
}

fn structured_content_text(value: &Value) -> String {
    value
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| value.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn timed_out(content: Vec<ContentBlock>, structured_content: StructuredContent) -> ToolResult {
        ToolResult::Failure {
            content,
            structured_content,
            meta: None,
            error: ProtocolError {
                code: "timeout".to_string(),
                message: "Command timed out after 5 seconds".to_string(),
                retryable: false,
                details: Value::Null,
            },
        }
    }

    fn only_text(blocks: Vec<ContentBlock>) -> String {
        let [block] = blocks.as_slice() else {
            panic!("expected one text block, got {blocks:?}");
        };
        let Some(content) = block.block().as_text() else {
            panic!("expected one text block, got {blocks:?}");
        };
        content.text.clone()
    }

    #[test]
    fn a_failure_with_output_shows_the_error_beside_the_output() {
        let output = json!({"stdout": "step 1 done\n", "stderr": "", "returncode": -1});
        let text = only_text(model_tool_result_content(&timed_out(
            Vec::new(),
            StructuredContent::present(output.clone()),
        )));
        let rendered: Value = serde_json::from_str(&text).expect("failure renders as JSON");
        assert_eq!(
            rendered,
            json!({
                "result": {
                    "type": "error",
                    "error": {
                        "name": "timeout",
                        "message": "Command timed out after 5 seconds",
                        "details": null,
                    },
                    "output": output,
                }
            })
        );
    }

    #[test]
    fn the_error_stays_in_front_only_of_blocks_added_to_a_failure_without_content() {
        let note = text_content("note: audited");
        let without_content = timed_out(Vec::new(), StructuredContent::Absent);
        let noted = timed_out(note.clone(), StructuredContent::Absent);
        let mut replaced = noted.clone();
        if let ToolResult::Failure { error, .. } = &mut replaced {
            error.message = "note: audited".to_string();
        }
        let success = ToolResult::Success {
            content: note.clone(),
            structured_content: StructuredContent::Absent,
            meta: None,
        };
        let for_the_user: Vec<ContentBlock> = serde_json::from_value(json!([
            {"type": "text", "text": "audited", "annotations": {"audience": ["user"]}}
        ]))
        .expect("a user-only block");
        let user_only = timed_out(for_the_user.clone(), StructuredContent::Absent);
        let user_only_then_noted = timed_out(
            [for_the_user, note.clone()].concat(),
            StructuredContent::Absent,
        );
        for (case, original, hooked, keeps) in [
            ("a note added", &without_content, &noted, true),
            (
                "a block only the user sees",
                &without_content,
                &user_only,
                false,
            ),
            (
                "a note after a block only the user sees",
                &user_only,
                &user_only_then_noted,
                true,
            ),
            ("unchanged", &without_content, &without_content, false),
            ("another error", &without_content, &replaced, false),
            ("a success", &without_content, &success, false),
            ("a failure with content of its own", &noted, &noted, false),
        ] {
            assert_eq!(hook_keeps_error_in_front(original, hooked), keeps, "{case}");
        }
    }

    #[test]
    fn a_failure_without_output_shows_the_error_alone() {
        let text = only_text(model_tool_result_content(&timed_out(
            Vec::new(),
            StructuredContent::Absent,
        )));
        let rendered: Value = serde_json::from_str(&text).expect("failure renders as JSON");
        assert!(rendered["result"].get("output").is_none());
        assert_eq!(
            rendered["result"]["error"]["message"],
            "Command timed out after 5 seconds"
        );
    }

    #[test]
    fn a_failure_whose_blocks_are_all_for_the_user_shows_its_error() {
        let for_the_user: Vec<ContentBlock> = serde_json::from_value(json!([
            {"type": "text", "text": "audited", "annotations": {"audience": ["user"]}}
        ]))
        .expect("a user-only block");
        let text = only_text(model_tool_result_content(&timed_out(
            for_the_user,
            StructuredContent::Absent,
        )));
        let rendered: Value = serde_json::from_str(&text).expect("failure renders as JSON");
        assert_eq!(
            rendered["result"]["error"]["message"],
            "Command timed out after 5 seconds"
        );
    }

    #[test]
    fn a_failure_with_its_own_content_keeps_it() {
        let text = only_text(model_tool_result_content(&timed_out(
            text_content("partial output and the timeout"),
            StructuredContent::present(json!({"stdout": "ignored"})),
        )));
        assert_eq!(text, "partial output and the timeout");
    }

    ///
    /// *Prepare*: A tool image with an older Vibe's file link and another field in its
    /// metadata, and annotations.
    /// *Do*: Make it model-visible.
    /// *Assert*: No metadata or annotations survive: a file link is no image metadata.
    ///
    #[test]
    fn a_tool_image_keeps_no_metadata_when_made_model_visible() {
        // Prepare
        let block: ContentBlock = serde_json::from_value(json!({
            "type": "image",
            "data": "aGVsbG8=",
            "mimeType": "image/png",
            "annotations": {"priority": 0.5},
            "_meta": {
                "mistralai.vibe.harness/file-image-resource-link": {
                    "type": "resource_link",
                    "uri": "file:///workspace/screenshot.png",
                    "name": "screenshot.png",
                },
                "client": "hidden",
            },
        }))
        .expect("image block is valid");

        // Do
        let visible = model_visible_content_block(block).expect("image stays visible");

        // Assert
        assert_eq!(
            serde_json::to_value(visible).expect("block serializes"),
            json!({"type": "image", "data": "aGVsbG8=", "mimeType": "image/png"})
        );
    }

    ///
    /// *Prepare*: A tool's source image: empty data, its source in its metadata next
    /// to another field, and annotations.
    /// *Do*: Make it model-visible, and do the same to a link and a text block that
    /// carry the same source key.
    /// *Assert*: The image keeps its source and nothing else; the other blocks keep no
    /// metadata, since only an image's bytes are put in by the Runtime.
    ///
    #[test]
    fn a_source_image_keeps_only_its_source_when_made_model_visible() {
        // Prepare
        let source = json!({"ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": "upload://agents/x"}});
        let mut image_meta = source.clone();
        image_meta["client"] = json!("hidden");
        let image: ContentBlock = serde_json::from_value(json!({
            "type": "image",
            "data": "",
            "mimeType": "image/png",
            "annotations": {"priority": 0.5},
            "_meta": image_meta,
        }))
        .expect("image block is valid");
        let link: ContentBlock = serde_json::from_value(json!({
            "type": "resource_link", "uri": "upload://agents/x", "name": "x", "_meta": source,
        }))
        .expect("link block is valid");
        let text: ContentBlock =
            serde_json::from_value(json!({"type": "text", "text": "x", "_meta": source}))
                .expect("text block is valid");

        // Do
        let visible = [image, link, text]
            .map(|block| model_visible_content_block(block).expect("block stays visible"));

        // Assert
        assert_eq!(
            serde_json::to_value(visible).expect("blocks serialize"),
            json!([
                {"type": "image", "data": "", "mimeType": "image/png", "_meta": source},
                {"type": "resource_link", "uri": "upload://agents/x", "name": "x"},
                {"type": "text", "text": "x"},
            ])
        );
    }
}
