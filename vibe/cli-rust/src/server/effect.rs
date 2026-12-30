//! Effect (tool call) wire types: the server's `PublicEffectEntry` and its results.

use std::sync::OnceLock;

use serde::Deserialize;
use serde_json::Value;

use super::answered_questions;
use super::connector_web;
use super::effect_output::*;
use crate::utils::clean::clean_output;
use crate::utils::text::bounded_message;

/// A header worded by the client: verb, message, suffix.
pub type Header = (&'static str, String, &'static str);

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffectEntry {
    #[serde(default)]
    pub generation_status: Option<String>,
    #[serde(default)]
    pub detail: Option<EffectSide>,
    #[serde(default)]
    pub state: Option<EffectState>,
    #[serde(default)]
    pub tool_call_id: Option<String>,
    #[serde(skip)]
    derived_header: OnceLock<Option<Header>>,
}

impl EffectEntry {
    /// Settled `state.display`, else the in-progress `detail.display`.
    pub fn display(&self) -> Option<&EffectDisplay> {
        self.state
            .as_ref()
            .and_then(|s| s.display.as_ref())
            .or_else(|| self.detail.as_ref().and_then(|d| d.display.as_ref()))
    }

    pub fn success(&self) -> bool {
        self.display().and_then(|d| d.success).unwrap_or(true)
    }

    pub fn status(&self) -> Option<&str> {
        self.state
            .as_ref()
            .and_then(|state| state.status.as_deref())
    }

    /// Header verb, message, and suffix for the effect's state.
    pub fn summary(&self) -> (&str, &str, &str) {
        let (verb, message, suffix) = self.base_summary();
        if self.is_denied() {
            return ("Denied", message, suffix);
        }
        (verb, message, suffix)
    }

    fn base_summary(&self) -> (&str, &str, &str) {
        if let Some((verb, message, suffix)) = self.derived_header() {
            return (verb, message.as_str(), suffix);
        }
        let detail = self.detail.as_ref().and_then(|side| side.display.as_ref());
        if self.status() == Some("failed") {
            if let Some(display) = detail {
                if let Some(message) = display.settled_message.as_deref() {
                    return (
                        display.settled_verb.as_deref().unwrap_or(&display.verb),
                        message,
                        &display.suffix,
                    );
                }
            }
        }

        let display = self.display().or(detail);
        let Some(display) = display else {
            return ("", "", "");
        };
        if matches!(self.status(), Some("cancelled" | "skipped")) {
            return ("", &display.message, &display.suffix);
        }
        (&display.verb, &display.message, &display.suffix)
    }

    /// A header worded from the call's input and output (web connectors,
    /// answered questions), computed once per entry revision.
    fn derived_header(&self) -> Option<&Header> {
        // Muted calls and error results keep the server's own message.
        let completed = self.status() == Some("completed");
        if self.is_muted() || (completed && !self.success()) {
            return None;
        }
        let call = connector_web::Call {
            tool_name: self.connector_tool(),
            input: self.input(),
            output: self.output(),
            completed,
            terminal: self.is_terminal(),
        };
        self.derived_header
            .get_or_init(|| match self.is_question() {
                true => answered_questions::header(call.input, call.output.filter(|_| completed)),
                false => connector_web::header(&call),
            })
            .as_ref()
    }

    pub fn is_muted(&self) -> bool {
        matches!(self.status(), Some("cancelled" | "skipped"))
    }

    pub fn is_subagent(&self) -> bool {
        self.kind() == Some("subagent")
            || self
                .detail
                .as_ref()
                .and_then(|detail| detail.tool_name.as_deref())
                .is_some_and(|name| {
                    // Deprecated: `subagent.` is the pre-rename prefix of
                    // `agents.`, kept only for persisted sessions.
                    name.starts_with("agents.") || name.starts_with("subagent.")
                })
    }

    /// Result body lines shown on expand.
    pub fn body(&self) -> Vec<BodyLine> {
        let lines = match self.status() {
            Some("failed") => {
                let error = clean_output(&bounded_message(self.error_message()));
                format!("Error: {error}")
                    .lines()
                    .map(str::to_owned)
                    .collect()
            }
            Some("cancelled" | "skipped") => vec![format!("Skipped: {}", self.reason())],
            Some("completed") if self.output().is_some() && self.is_subagent() => {
                python_json_lines(self.output())
            }
            Some("completed") if self.is_question() => {
                answered_questions::body(self.input(), self.output())
            }
            Some("completed") if self.output().is_some() => {
                let web = self.output().and_then(|out| {
                    connector_web::output(self.connector_tool(), self.input(), out)
                });
                return match web {
                    Some(web) => format_effect_output(self.kind(), Some(&web)),
                    None => format_effect_output(self.detail_kind(), self.output()),
                };
            }
            // A hook replacing a tool result leaves no structured output, a running call only its stream: show outputText.
            status if status == Some("completed") || !self.is_terminal() => {
                let fallback = clean_output(self.output_text());
                fallback
                    .trim_end()
                    .lines()
                    .skip_while(|line| line.trim().is_empty())
                    .map(str::to_owned)
                    .collect()
            }
            _ => Vec::new(),
        };
        lines.into_iter().map(BodyLine::from).collect()
    }

    /// The standalone `wait` the model calls for its background work. A program
    /// `sleep` is not one: its program still runs around it.
    pub fn is_model_wait(&self) -> bool {
        self.tool_name() == Some("self.wait")
    }

    /// The deprecated `subagent.wait` for one subagent, kept only for persisted sessions.
    pub fn is_subagent_wait(&self) -> bool {
        self.tool_name() == Some("subagent.wait")
    }

    /// The state carries a settled verdict.
    pub fn is_terminal(&self) -> bool {
        matches!(
            self.status(),
            Some("completed" | "failed" | "cancelled" | "skipped")
        )
    }

    /// An `ask_user_question` call.
    pub fn is_question(&self) -> bool {
        self.kind() == Some("user_question")
    }

    /// An `ask_user_question` call the user answered: not dismissed, skipped or failed.
    pub fn is_answered(&self) -> bool {
        self.is_question()
            && self.status() == Some("completed")
            && answered_questions::is_answered(self.output())
    }

    /// Whether the folded result section has anything to
    /// unfold; a running call unfolds the output it has streamed so far.
    pub fn has_body(&self) -> bool {
        if !self.is_terminal() {
            return !clean_output(self.output_text()).trim().is_empty();
        }
        if self.status() != Some("completed") {
            return true;
        }
        if self.is_question() {
            return answered_questions::is_answered(self.output());
        }
        self.output().is_some()
            || !clean_output(self.output_text()).trim().is_empty()
            || !self.warnings().is_empty()
    }

    /// `state.outputText`: a running call's output so far, shown in its
    /// unfolded body, or a settled call's output.
    pub fn output_text(&self) -> &str {
        self.state
            .as_ref()
            .map(|state| state.output_text.as_str())
            .unwrap_or("")
    }

    /// `display.warnings`: the settled result display's warnings.
    pub fn warnings(&self) -> &[String] {
        self.state
            .as_ref()
            .and_then(|state| state.display.as_ref())
            .map_or(&[], |display| display.warnings.as_slice())
    }

    /// The warnings a result paints above its body: Read and Edit render them
    /// with the output, Grep ahead of its null guard.
    pub fn result_warnings(&self) -> &[String] {
        if !matches!(self.kind(), Some("file_read" | "file_edit" | "file_search")) {
            return &[];
        }
        if self.kind() != Some("file_search") && self.output().is_none() {
            return &[];
        }
        self.warnings()
    }

    /// The call display's `statusText`, which steers the loading label.
    pub fn status_text(&self) -> &str {
        if let Some(text) = connector_web::status_text(self.connector_tool()) {
            return text;
        }
        self.detail
            .as_ref()
            .and_then(|side| side.display.as_ref())
            .map_or("", |display| display.status_text.as_str())
    }

    /// The settled `edit` output, parsed as the server's `FileEditEffectOutput`.
    pub fn file_edit_output(&self) -> Option<FileEditEffectOutput> {
        if self.kind() != Some("file_edit") {
            return None;
        }
        FileEditEffectOutput::deserialize(self.output()?).ok()
    }

    /// The settled todo rows, or none when the effect is not a todo.
    pub fn todo_rows(&self) -> Option<Vec<TodoRow<'_>>> {
        if self.kind() != Some("todo") {
            return None;
        }
        self.output().map(todo_rows)
    }

    /// The effect's call category (the server's `ToolEffectKind`); web connectors read as built-ins.
    pub fn kind(&self) -> Option<&str> {
        connector_web::kind(self.connector_tool()).or(self.detail_kind())
    }

    /// The category the server sent, before any connector reinterpretation.
    fn detail_kind(&self) -> Option<&str> {
        self.detail
            .as_ref()
            .and_then(|detail| detail.kind.as_deref())
    }

    fn connector_tool(&self) -> Option<&str> {
        self.tool_name()
            .filter(|_| self.detail_kind() == Some("tool"))
    }

    pub fn tool_name(&self) -> Option<&str> {
        self.detail
            .as_ref()
            .and_then(|detail| detail.tool_name.as_deref())
    }

    /// The call's structured input (the wire `detail.input`), parsed by
    /// the kind-specific consumers (e.g. `worktree::WorktreeInfo`).
    pub fn input(&self) -> Option<&Value> {
        self.detail.as_ref()?.input.as_ref()
    }

    /// The read, written, or scratchpad note path whose content is the body;
    /// its extension picks the body's highlight language.
    pub fn code_path(&self) -> Option<&str> {
        let output = self.output()?;
        let key = match self.kind()? {
            "file_read" | "file_write" => "filePath",
            "scratchpad" if output.get("content")?.is_string() => "path",
            _ => return None,
        };
        output.get(key)?.as_str()
    }

    fn output(&self) -> Option<&Value> {
        self.state
            .as_ref()
            .and_then(|state| state.output.as_deref())
    }

    fn is_denied(&self) -> bool {
        self.status() == Some("failed") && self.error_code() == Some("tool_denied")
    }

    fn error_code(&self) -> Option<&str> {
        self.state
            .as_ref()
            .and_then(|state| state.error.as_ref())
            .and_then(|error| error.code.as_deref())
    }

    pub fn error_message(&self) -> &str {
        self.state
            .as_ref()
            .and_then(|state| state.error.as_ref())
            .map_or("", |error| error.message.as_str())
    }

    fn reason(&self) -> &str {
        self.state
            .as_ref()
            .and_then(|state| state.reason.as_deref())
            .unwrap_or("")
    }
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffectSide {
    #[serde(default)]
    pub display: Option<EffectDisplay>,
    #[serde(default)]
    pub kind: Option<String>,
    #[serde(default)]
    pub tool_name: Option<String>,
    /// The call's structured input (the wire `detail.input`).
    #[serde(default)]
    pub input: Option<Value>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffectState {
    #[serde(default)]
    pub status: Option<String>,
    #[serde(default)]
    pub display: Option<EffectDisplay>,
    #[serde(default)]
    pub output: Option<Box<Value>>,
    /// The stream a running call appends its incremental output to.
    #[serde(default)]
    pub output_text: String,
    #[serde(default)]
    pub error: Option<EffectError>,
    #[serde(default)]
    pub reason: Option<String>,
}

/// The server's `PublicError`: the code and message behind a failed effect.
#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffectError {
    #[serde(default)]
    pub code: Option<String>,
    #[serde(default)]
    pub message: String,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EffectDisplay {
    #[serde(default)]
    pub verb: String,
    #[serde(default)]
    pub message: String,
    #[serde(default)]
    pub settled_verb: Option<String>,
    #[serde(default)]
    pub settled_message: Option<String>,
    #[serde(default)]
    pub success: Option<bool>,
    #[serde(default)]
    pub suffix: String,
    #[serde(default)]
    pub warnings: Vec<String>,
    #[serde(default)]
    pub status_text: String,
}
