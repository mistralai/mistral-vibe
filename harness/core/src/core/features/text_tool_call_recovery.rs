//! Recovery from tool calls a model wrote as text.
//!
//! A model asks for a tool by writing its chat template's tool-call syntax, and
//! the inference server parses that syntax into structured tool calls. When the
//! server cannot parse it, for example because the arguments are not valid
//! JSON, many servers return the syntax as ordinary text with a normal stop.
//! Such a reply has no tool call, so accepting it would end the turn on a
//! request the model expected to run. Core discards a reply whose visible text
//! holds a tool call written this way, tells the model that no tool ran, and
//! asks again, at most `MAX_CONSECUTIVE_RETRIES` times in a row.

use std::collections::BTreeSet;

use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::{AssistantPart, AssistantSemanticPart, CandidateMessage};
use crate::core::wire::tool::echoed_tool_name;

/// Replies discarded in a row before Core accepts the next one as it is. A
/// reply that Core accepts resets the count, so a long turn can recover each
/// time the model slips.
pub(crate) const MAX_CONSECUTIVE_RETRIES: u32 = 3;

/// How the feedback opens; hosts that tell Core's messages from the user's
/// match on it.
const DISCARDED: &str = "Your previous response was discarded because it contained ";

/// Tool-call syntax that model chat templates use and that a server leaves in
/// the text when it cannot parse the call.
const TOOL_CALL_MARKERS: &[&str] = &[
    "<tool_call>",
    "</tool_call>",
    "<function=",
    "[TOOL_CALLS]",
    "<|tool_call",
    "<\u{ff5c}tool\u{2581}calls\u{2581}begin\u{ff5c}>",
    "<\u{ff5c}tool\u{2581}call\u{2581}begin\u{ff5c}>",
    "<function_calls>",
    "<invoke name=",
];

/// A tool call found in the text of a reply that has no structured tool call.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum TextToolCall {
    /// The text names one of the model's tools.
    Named(String),
    /// The text holds tool-call syntax but names no known tool.
    Unnamed,
}

/// The tool call written as text in `message`, if any. A reply with
/// structured tool calls has none: its calls run. A model offered no tool has
/// none either. Reasoning, fenced code blocks and inline code spans are not
/// read, so a reply that shows tool-call syntax as code is an answer.
///
/// The text holds a tool call when it contains tool-call syntax
/// (`TOOL_CALL_MARKERS`), a JSON object whose `"name"` is one of `tool_names`
/// and that has an `"arguments"` or `"parameters"` key, or one of `tool_names`
/// directly followed by its JSON arguments (`read_file{"path": ...}`), the form
/// a server leaves when it strips the tool-call tokens before giving up.
pub(crate) fn find<'a>(
    message: &CandidateMessage,
    tool_names: impl IntoIterator<Item = &'a str>,
) -> Option<TextToolCall> {
    if !message.tool_calls().is_empty() {
        return None;
    }
    let text = prose(message);
    if text.is_empty() {
        return None;
    }
    let tool_names: BTreeSet<&str> = tool_names
        .into_iter()
        .filter(|name| !name.is_empty())
        .collect();
    if tool_names.is_empty() {
        return None;
    }
    if let Some(name) = json_named_tool(&text, &tool_names)
        .or_else(|| tool_name_before_arguments(&text, &tool_names))
    {
        return Some(TextToolCall::Named(name.to_string()));
    }
    TOOL_CALL_MARKERS
        .iter()
        .any(|marker| text.contains(marker))
        .then_some(TextToolCall::Unnamed)
}

/// The user message that asks the model to try again after Core discarded a
/// reply holding a tool call written as text.
pub(crate) fn feedback(found: &TextToolCall) -> Vec<ContentBlock> {
    vec![ContentBlock::text(feedback_text(found))]
}

fn feedback_text(found: &TextToolCall) -> String {
    let call = match found {
        TextToolCall::Named(name) => format!("a `{}` tool call", echoed_tool_name(name)),
        TextToolCall::Unnamed => "a tool call".to_string(),
    };
    format!(
        "{DISCARDED}{call} written as text, which could not be read, so no tool ran. If you meant to call a tool, call it with its arguments as one valid JSON object that matches its input schema. If you meant to show tool-call syntax, put it in a code block."
    )
}

/// The reply's visible text without code. A fence of three or more backticks
/// or tildes starts a line (backticks only when no backtick follows on that
/// line) and closes on a line of at least as many, with nothing but spaces
/// after them; an unclosed fence runs to the end of the text. Any other run of
/// backticks opens an inline code span that closes on a run of the same
/// length, and is text when nothing closes it.
fn prose(message: &CandidateMessage) -> String {
    let mut text = String::new();
    for part in &message.content {
        match part {
            AssistantPart::Content(block) => {
                if let Some(block) = block.block().as_text() {
                    text.push_str(&block.text);
                }
            }
            AssistantPart::Semantic(
                AssistantSemanticPart::Reasoning { .. } | AssistantSemanticPart::ToolCall { .. },
            ) => {}
        }
    }
    let bytes = text.as_bytes();
    let mut prose = String::with_capacity(text.len());
    let mut kept_from = 0;
    let mut at = 0;
    // Only spaces since the last line break, so a tilde here opens a fence.
    let mut line_start = true;
    while at < bytes.len() {
        let code_end = match bytes[at] {
            b'`' => {
                let run = run_length(bytes, at, b'`');
                if line_start && run >= 3 && !rest_of_line(bytes, at + run).contains(&b'`') {
                    Some(closing_fence(bytes, at + run, b'`', run).unwrap_or(bytes.len()))
                } else if let Some(end) = closing_backticks(bytes, at + run, run) {
                    Some(end)
                } else {
                    at += run;
                    line_start = false;
                    continue;
                }
            }
            b'~' if line_start && run_length(bytes, at, b'~') >= 3 => {
                let run = run_length(bytes, at, b'~');
                Some(closing_fence(bytes, at + run, b'~', run).unwrap_or(bytes.len()))
            }
            _ => None,
        };
        match code_end {
            Some(end) => {
                prose.push_str(&text[kept_from..at]);
                at = end;
                kept_from = end;
                line_start = false;
            }
            None => {
                line_start = bytes[at] == b'\n' || (line_start && bytes[at] == b' ');
                at += 1;
            }
        }
    }
    prose.push_str(&text[kept_from..]);
    prose
}

fn run_length(bytes: &[u8], from: usize, byte: u8) -> usize {
    bytes[from..]
        .iter()
        .take_while(|&&next| next == byte)
        .count()
}

/// The end of the first run of exactly `length` backticks from `from`.
fn closing_backticks(bytes: &[u8], from: usize, length: usize) -> Option<usize> {
    let mut at = from;
    while at < bytes.len() {
        if bytes[at] != b'`' {
            at += 1;
            continue;
        }
        let run = run_length(bytes, at, b'`');
        if run == length {
            return Some(at + run);
        }
        at += run;
    }
    None
}

/// The end of the first line after `from` that closes a fence of `length`
/// `fence` bytes: at least as many after optional spaces, then only spaces.
fn closing_fence(bytes: &[u8], from: usize, fence: u8, length: usize) -> Option<usize> {
    let mut at = from;
    while let Some(line_break) = bytes[at..].iter().position(|&byte| byte == b'\n') {
        let line = at + line_break + 1;
        let indent = run_length(bytes, line, b' ');
        let run = run_length(bytes, line + indent, fence);
        let rest = rest_of_line(bytes, line + indent + run);
        if run >= length && rest.iter().all(u8::is_ascii_whitespace) {
            return Some(line + indent + run + rest.len());
        }
        at = line;
    }
    None
}

/// The bytes from `from` to the next line break or the end of the text.
fn rest_of_line(bytes: &[u8], from: usize) -> &[u8] {
    let rest = &bytes[from..];
    &rest[..rest
        .iter()
        .position(|&byte| byte == b'\n')
        .unwrap_or(rest.len())]
}

/// A known tool named by the `"name"` key of a JSON object that also has an
/// `"arguments"` or `"parameters"` key.
fn json_named_tool<'n>(text: &str, tool_names: &BTreeSet<&'n str>) -> Option<&'n str> {
    text.match_indices("\"name\"").find_map(|(at, key)| {
        let value = json_value_after(&text[at + key.len()..])?.strip_prefix('"')?;
        let name = tool_names.get(&value[..value.find('"')?]).copied()?;
        let start = object_start(text.as_bytes(), at)?;
        object_has_arguments(text, start).then_some(name)
    })
}

/// The text after the colon that follows a JSON key, whitespace skipped.
fn json_value_after(after_key: &str) -> Option<&str> {
    Some(after_key.trim_start().strip_prefix(':')?.trim_start())
}

/// The `{` that opens the JSON object holding the byte at `at`. Strings are
/// skipped, so a brace inside one is not counted.
fn object_start(bytes: &[u8], at: usize) -> Option<usize> {
    let mut depth = 0usize;
    let mut index = at;
    while index > 0 {
        index -= 1;
        match bytes[index] {
            b'"' if !is_escaped(bytes, index) => {
                index = (0..index)
                    .rev()
                    .find(|&quote| bytes[quote] == b'"' && !is_escaped(bytes, quote))?;
            }
            b'}' => depth += 1,
            b'{' if depth == 0 => return Some(index),
            b'{' => depth -= 1,
            _ => {}
        }
    }
    None
}

/// Whether the byte at `at` follows an odd number of backslashes.
fn is_escaped(bytes: &[u8], at: usize) -> bool {
    bytes[..at]
        .iter()
        .rev()
        .take_while(|&&byte| byte == b'\\')
        .count()
        % 2
        == 1
}

/// Whether the object opened at `start` has an `"arguments"` or
/// `"parameters"` key of its own. It is read up to its closing brace or the
/// end of the text, since a call written as text is often broken.
fn object_has_arguments(text: &str, start: usize) -> bool {
    let bytes = text.as_bytes();
    let mut depth = 0usize;
    let mut at = start + 1;
    while at < bytes.len() {
        match bytes[at] {
            b'"' => {
                let is_arguments_key = ["\"arguments\"", "\"parameters\""].iter().any(|key| {
                    text[at..].starts_with(key)
                        && json_value_after(&text[at + key.len()..]).is_some()
                });
                if depth == 0 && is_arguments_key {
                    return true;
                }
                at = string_end(bytes, at);
                continue;
            }
            b'{' | b'[' => depth += 1,
            b'}' | b']' if depth == 0 => return false,
            b'}' | b']' => depth -= 1,
            _ => {}
        }
        at += 1;
    }
    false
}

/// The index after the JSON string that opens at `at`, or the end of the text.
fn string_end(bytes: &[u8], at: usize) -> usize {
    let mut index = at + 1;
    while index < bytes.len() {
        match bytes[index] {
            b'\\' => index += 2,
            b'"' => return index + 1,
            _ => index += 1,
        }
    }
    bytes.len()
}

/// A known tool whose name is directly followed by JSON arguments, optionally
/// after an `[ARGS]` separator, and is not the end of a longer name.
fn tool_name_before_arguments<'n>(text: &str, tool_names: &BTreeSet<&'n str>) -> Option<&'n str> {
    tool_names.iter().copied().find(|name| {
        text.match_indices(name).any(|(at, _)| {
            let starts_name = text[..at]
                .chars()
                .next_back()
                .is_none_or(|before| !is_name_char(before));
            let after = &text[at + name.len()..];
            let after = after.strip_prefix("[ARGS]").unwrap_or(after);
            starts_name
                && after
                    .strip_prefix('{')
                    .is_some_and(|object| object.trim_start().starts_with('"'))
        })
    })
}

/// A character that continues a tool name. A period does not: a sentence's
/// last period often sits right before a call written as text.
fn is_name_char(character: char) -> bool {
    character.is_alphanumeric() || matches!(character, '_' | '-')
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    const TOOLS: [&str; 3] = ["todo", "bash", "read_file"];

    fn reply(parts: serde_json::Value) -> CandidateMessage {
        serde_json::from_value(json!({"role": "assistant", "content": parts}))
            .expect("candidate message deserializes")
    }

    fn text_reply(text: &str) -> CandidateMessage {
        reply(json!([{"type": "text", "text": text}]))
    }

    fn found(text: &str) -> Option<TextToolCall> {
        find(&text_reply(text), TOOLS)
    }

    #[test]
    fn a_tool_call_tag_with_broken_json_names_its_tool() {
        let text = "Let me set up a task list.\n<tool_call>\n{\"name\": \"todo\", \"arguments\": {\"todos\": [{\"id\": \"1\", \"content\": \"Read\"}, {\"id\": \"2\", \"Write tests\", \"status\": \"pending\"}]}}\n</tool_call>";
        assert_eq!(found(text), Some(TextToolCall::Named("todo".to_string())));
    }

    #[test]
    fn tool_call_syntax_without_a_known_tool_is_unnamed() {
        assert_eq!(
            found("<tool_call>\n{\"name\": \"ls /app/src\", \"workdir\": \"/app\"}}\n</tool_call>"),
            Some(TextToolCall::Unnamed)
        );
        assert_eq!(
            found("Checking.<tool_call>\n<function=bash>\n<parameter=command>\nls\n"),
            Some(TextToolCall::Unnamed)
        );
        assert_eq!(found("[TOOL_CALLS]"), Some(TextToolCall::Unnamed));
    }

    #[test]
    fn a_tool_name_glued_to_its_arguments_is_a_call() {
        assert_eq!(
            found("Let me look.bash{\"command\": \"ls /app\", \"timeout\"}"),
            Some(TextToolCall::Named("bash".to_string()))
        );
        assert_eq!(
            found("read_file[ARGS]{ \"path\": \"a.txt\"}"),
            Some(TextToolCall::Named("read_file".to_string()))
        );
        assert_eq!(found("Use my_bash{\"command\": \"ls\"}"), None);
        assert_eq!(found("The bash {\"command\"} form"), None);
    }

    #[test]
    fn a_json_name_needs_an_arguments_key() {
        assert_eq!(
            found("{\"name\": \"bash\", \"parameters\": {\"command\": \"ls\"}}"),
            Some(TextToolCall::Named("bash".to_string()))
        );
        assert_eq!(
            found("The record is {\"name\": \"bash\", \"size\": 3}."),
            None
        );
    }

    #[test]
    fn a_json_name_and_its_arguments_key_share_one_object() {
        for text in [
            "{\"arguments\": {\"command\": \"ls\"}, \"name\": \"bash\"}",
            "{\"function\": {\"name\": \"bash\", \"arguments\": \"{}\"}}",
            "{\"name\": \"bash\", \"arguments\": {\"command\": \"echo }\"",
            "{\"id\": \"a{b\", \"name\": \"bash\", \"arguments\": {}}",
            "{\"id\": \"say \\\"}\\\"\", \"name\": \"bash\", \"arguments\": {}}",
        ] {
            assert_eq!(
                found(text),
                Some(TextToolCall::Named("bash".to_string())),
                "{text}"
            );
        }
        for text in [
            "The \"arguments\": list is empty, and {\"name\": \"bash\"} is the entry.",
            "[{\"name\": \"bash\"}, {\"arguments\": {}}]",
            "{\"name\": \"bash\", \"input\": {\"arguments\": 1}}",
            "{\"arguments\": {}} and {\"id\": \"}\", \"name\": \"bash\"}",
            "{\"name\": \"bash\", \"note\": \"no \\\"arguments\\\": here\"}",
        ] {
            assert_eq!(found(text), None, "{text}");
        }
    }

    #[test]
    fn code_and_reasoning_are_not_read() {
        let call = "{\"name\": \"bash\", \"arguments\": {}}";
        for text in [
            "Wrap calls as `<tool_call>` tags.".to_string(),
            "Use ``<tool_call>`` tags.".to_string(),
            format!("Example:\n```json\n{call}\n```\nDone."),
            format!("Example:\n~~~json\n{call}\n~~~\nDone."),
            format!("````md\n```json\n{call}\n```\n````"),
            format!("Press the ` key, then:\n```\n<tool_call>{call}</tool_call>\n```"),
            "Unclosed:\n```\n<tool_call>".to_string(),
            format!("```md\nOpen a block with ``` then:\n{call}\n```\nDone."),
            format!("~~~\n~~~rust\n{call}\n~~~\nDone."),
            format!("```{call}``` is the shape."),
        ] {
            assert_eq!(found(&text), None, "{text}");
        }
        assert_eq!(
            found("A stray ` then <tool_call>{}"),
            Some(TextToolCall::Unnamed)
        );
        assert_eq!(found("a ~~~ b <tool_call>"), Some(TextToolCall::Unnamed));
        assert_eq!(
            found("Open a block with ``` and then <tool_call>{}"),
            Some(TextToolCall::Unnamed)
        );
        assert_eq!(
            found("```\nls\n````\n<tool_call>{}"),
            Some(TextToolCall::Unnamed)
        );
        let reasoning_only = reply(json!([
            {"type": "reasoning", "content": [{"type": "text", "text": "<tool_call>{\"name\": \"bash\"}"}]},
            {"type": "text", "text": "All tests pass."},
        ]));
        assert_eq!(find(&reasoning_only, TOOLS), None);
    }

    #[test]
    fn a_model_offered_no_tool_writes_no_tool_call() {
        assert_eq!(
            find(&text_reply("Templates use <tool_call> tags."), []),
            None
        );
    }

    #[test]
    fn a_reply_with_structured_tool_calls_has_none() {
        let with_call = reply(json!([
            {"type": "text", "text": "<tool_call>{\"name\": \"bash\", \"arguments\": {}}</tool_call>"},
            {"type": "tool_call", "id": "a", "name": "bash", "arguments": {"type": "json", "raw": "{}", "value": {}}},
        ]));
        assert_eq!(find(&with_call, TOOLS), None);
    }

    #[test]
    fn plain_answers_have_none() {
        for text in [
            "All 12 tests pass. The fix is in `src/lib.rs`.",
            "I ran bash and read_file to check; everything is done.",
            "",
        ] {
            assert_eq!(found(text), None, "{text}");
        }
    }

    #[test]
    fn feedback_without_a_known_tool_says_a_tool_call() {
        assert!(feedback_text(&TextToolCall::Unnamed).starts_with(
            "Your previous response was discarded because it contained a tool call written as text"
        ));
    }
}
