//! Stops a turn whose model keeps repeating a tool call that fails the same way.
//!
//! A model that reads the same failure for the same call can issue that call again and again
//! until the context or the session runs out. When the host sets
//! `settings.turn.max_identical_tool_failures`, Core completes the turn once that many tool calls
//! in a row failed the same call, with the same arguments and the same result.
//!
//! Each failed call counts, including identical parallel calls in one reply, so a model cannot
//! run more identical failures than the limit by sending them in fewer replies. Core checks the
//! count when a reply's tool batch finishes: every call of that reply has run, and the turn stops
//! before the model is asked again.
//!
//! A `run_typescript` call counts as the calls its program made, which never match a direct call.
//! A program stops before a call that would pass the limit, and its batch then ends the turn.
//! A failed `run_typescript` call still counts as itself too, so identical failing programs stop
//! even when their own calls succeeded first.
//!
//! The count comes from the model context and the active turn's program calls, so a checkpoint
//! restore keeps it. The turn keeps only the program calls the newest count read.

use serde_json::Value;

use crate::core::features::large_output::same_for_the_model;
use crate::core::model_context::ModelContext;
use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::{
    AssistantPart, AssistantSemanticPart, Message, ToolArguments, ToolOutcome, UnknownFields,
};

/// The Turn's output when Core stops it.
pub(crate) const STOP_MESSAGE: &str = "Stopped this turn because the same tool call failed repeatedly. Send a new message to try a different approach.";

pub(crate) const PROGRAM_STOPPED: &str = "RepeatedToolFailure";

/// The fields a newer build wrote beside a known one are kept in `unknown`, and a checkpoint
/// writes them back; the checkpoint form lives in `checkpoint::v1::program_calls`.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ProgramFailure {
    pub(crate) tool: String,
    pub(crate) arguments: Value,
    pub(crate) error: Value,
    pub(crate) content: Vec<ContentBlock>,
    pub(crate) unknown: UnknownFields,
}

impl ProgramFailure {
    /// The same failure as the model reads it. The fields a newer build wrote are not part of the
    /// call, so a saved failure that carries them still matches this build's read of it.
    fn same_for_the_model(&self, other: &Self) -> bool {
        self.tool == other.tool
            && self.arguments == other.arguments
            && self.error == other.error
            && self.content.len() == other.content.len()
            && self
                .content
                .iter()
                .zip(other.content.iter())
                .all(|(a, b)| same_for_the_model(a, b))
    }
}

pub(crate) enum ProgramCall {
    Succeeded,
    Failed(Box<ProgramFailure>),
}

/// The newest failing calls of one `run_typescript` program.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ProgramCalls {
    pub(crate) call_id: String,
    pub(crate) failing: FailingCalls,
    pub(crate) stopped: bool,
    pub(crate) unknown: UnknownFields,
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct FailingCalls {
    pub(crate) failure: ProgramFailure,
    pub(crate) count: u32,
    pub(crate) every_call: bool,
    pub(crate) unknown: UnknownFields,
}

impl ProgramCalls {
    /// `None` unless the newest call failed; the `run_typescript` call then counts as itself.
    pub(crate) fn new(call_id: &str, calls: impl IntoIterator<Item = ProgramCall>) -> Option<Self> {
        let mut made_calls = false;
        let mut failing: Option<FailingCalls> = None;
        for call in calls {
            failing = match (call, failing) {
                (ProgramCall::Succeeded, _) => None,
                (ProgramCall::Failed(failure), Some(mut run))
                    if run.failure.same_for_the_model(&failure) =>
                {
                    run.count = run.count.saturating_add(1);
                    Some(run)
                }
                (ProgramCall::Failed(failure), _) => Some(FailingCalls {
                    failure: *failure,
                    count: 1,
                    every_call: !made_calls,
                    unknown: UnknownFields::new(),
                }),
            };
            made_calls = true;
        }
        failing.map(|failing| Self {
            call_id: call_id.to_string(),
            failing,
            stopped: false,
            unknown: UnknownFields::new(),
        })
    }
}

enum Failure<'a> {
    Direct {
        tool_name: &'a str,
        arguments: Arguments<'a>,
        content: &'a [ContentBlock],
    },
    Program(&'a ProgramFailure),
}

impl Failure<'_> {
    /// The same call, with the same arguments, read back the same way.
    fn same_as(&self, other: &Self) -> bool {
        match (self, other) {
            (
                Self::Direct {
                    tool_name,
                    arguments,
                    content,
                },
                Self::Direct {
                    tool_name: other_tool_name,
                    arguments: other_arguments,
                    content: other_content,
                },
            ) => {
                tool_name == other_tool_name
                    && arguments == other_arguments
                    && content.len() == other_content.len()
                    && content
                        .iter()
                        .zip(other_content.iter())
                        .all(|(a, b)| same_for_the_model(a, b))
            }
            (Self::Program(a), Self::Program(b)) => a.same_for_the_model(b),
            _ => false,
        }
    }
}

/// Parsed arguments compare by value, so key order and spacing do not matter.
#[derive(PartialEq)]
enum Arguments<'a> {
    Json(&'a Value),
    InvalidJson(&'a str),
}

struct Run<'a> {
    newest: Option<Failure<'a>>,
    count: u32,
    programs_read: Vec<&'a str>,
}

impl<'a> Run<'a> {
    fn extend(&mut self, failure: Failure<'a>, count: u32) -> bool {
        match &self.newest {
            Some(newest) if !newest.same_as(&failure) => return false,
            Some(_) => {}
            None => self.newest = Some(failure),
        }
        self.count = self.count.saturating_add(count);
        true
    }
}

/// Whether the newest `limit` tool calls each failed the same call the same way, or a program of
/// the turn stopped at the limit.
///
/// Reads newest first, one call at a time, across replies. A success, a different failure, or
/// any message that is not a reply or a tool result, such as the turn's user message, steering, a
/// notification or a compaction summary, ends the run. A `run_typescript` call is read both as
/// the calls of its program and as itself.
pub(crate) fn limit_reached(context: &ModelContext, programs: &[ProgramCalls], limit: u32) -> bool {
    programs.iter().any(|calls| calls.stopped)
        || newest_run(context, &[], limit, false).count >= limit
        || newest_run(context, programs, limit, false).count >= limit
}

/// Keeps the program calls the newest count read; a later count stops before older ones.
pub(crate) fn retain_counted(context: &ModelContext, programs: &mut Vec<ProgramCalls>, limit: u32) {
    let read = newest_run(context, programs, limit, false)
        .programs_read
        .into_iter()
        .map(str::to_string)
        .collect::<Vec<_>>();
    programs.retain(|calls| read.contains(&calls.call_id));
    for calls in programs.iter_mut() {
        calls.stopped = false;
    }
}

/// Counts a running program's failures, before its reply's results are in the model context.
#[derive(Clone, Copy)]
pub(crate) struct ProgramLimit<'a> {
    context: &'a ModelContext,
    programs: &'a [ProgramCalls],
    limit: u32,
}

impl<'a> ProgramLimit<'a> {
    pub(crate) fn new(context: &'a ModelContext, programs: &'a [ProgramCalls], limit: u32) -> Self {
        Self {
            context,
            programs,
            limit,
        }
    }

    /// `earlier_siblings`: the reply's earlier calls in call order, `None` where one ends the run.
    pub(crate) fn reached(
        self,
        calls: Option<&ProgramCalls>,
        earlier_siblings: &[Option<ProgramCalls>],
    ) -> bool {
        let Some(failing) = calls.map(|calls| &calls.failing) else {
            return false;
        };
        let mut count = failing.count;
        let mut every_call = failing.every_call;
        for sibling in earlier_siblings.iter().rev() {
            if count >= self.limit || !every_call {
                return count >= self.limit;
            }
            match sibling {
                Some(sibling) if sibling.failing.failure.same_for_the_model(&failing.failure) => {
                    count = count.saturating_add(sibling.failing.count);
                    every_call = sibling.failing.every_call;
                }
                _ => return false,
            }
        }
        if count >= self.limit || !every_call {
            return count >= self.limit;
        }
        let earlier = newest_run(self.context, self.programs, self.limit, true);
        let same = earlier
            .newest
            .is_some_and(|newest| newest.same_as(&Failure::Program(&failing.failure)));
        same && count.saturating_add(earlier.count) >= self.limit
    }

    pub(crate) fn stored(self, call_id: &str) -> Option<&'a ProgramCalls> {
        stored_calls(self.programs, call_id)
    }
}

fn stored_calls<'a>(programs: &'a [ProgramCalls], call_id: &str) -> Option<&'a ProgramCalls> {
    programs.iter().rev().find(|calls| calls.call_id == call_id)
}

fn newest_run<'a>(
    context: &'a ModelContext,
    programs: &'a [ProgramCalls],
    limit: u32,
    skip_open_reply: bool,
) -> Run<'a> {
    let mut run = Run {
        newest: None,
        count: 0,
        programs_read: Vec::new(),
    };
    let mut results = Vec::new();
    let mut messages = context.messages().iter().rev().peekable();
    if skip_open_reply
        && messages
            .peek()
            .is_some_and(|stored| matches!(stored.message, Message::Assistant { .. }))
    {
        messages.next();
    }
    for stored in messages {
        match &stored.message {
            Message::Tool {
                tool_call_id,
                name,
                outcome,
                content,
                ..
            } => results.push((
                tool_call_id.as_str(),
                name.as_str(),
                *outcome,
                content.as_slice(),
            )),
            Message::Assistant { content, .. } if !results.is_empty() => {
                // The results of this reply's calls, newest first.
                for (call_id, tool_name, outcome, result) in results.drain(..) {
                    if let Some(program) = stored_calls(programs, call_id) {
                        run.programs_read.push(program.call_id.as_str());
                        let failing = &program.failing;
                        if !run.extend(Failure::Program(&failing.failure), failing.count)
                            || run.count >= limit
                            || !failing.every_call
                        {
                            return run;
                        }
                        continue;
                    }
                    if outcome == ToolOutcome::Success {
                        return run;
                    }
                    let Some(arguments) = call_arguments(content, call_id) else {
                        return run;
                    };
                    let failure = Failure::Direct {
                        tool_name,
                        arguments,
                        content: result,
                    };
                    if !run.extend(failure, 1) || run.count >= limit {
                        return run;
                    }
                }
            }
            _ => return run,
        }
    }
    run
}

fn call_arguments<'a>(content: &'a [AssistantPart], call_id: &str) -> Option<Arguments<'a>> {
    content.iter().find_map(|part| match part {
        AssistantPart::Semantic(AssistantSemanticPart::ToolCall { id, arguments, .. })
            if id == call_id =>
        {
            Some(match arguments {
                ToolArguments::Json { value, .. } => Arguments::Json(value),
                ToolArguments::InvalidJson { raw, .. } => Arguments::InvalidJson(raw),
            })
        }
        _ => None,
    })
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;
    use crate::core::features::large_output::{Policy, ResultDisposition, evaluate_result};
    use crate::core::wire::content::CheckpointContentBlock;
    use crate::core::wire::message::StoredMessage;
    use crate::core::wire::tool::{ProtocolError, ToolResult};

    const LIMIT: u32 = 3;

    /// What the model reads when `bash` fails with `output`, which Core saves as a large output
    /// to `saved_to`, or fails to save when `saved_to` is `None`. The excerpt keeps enough of the
    /// output to tell two outputs apart.
    fn large_failure(call_id: &str, output: &str, saved_to: Option<&str>) -> Vec<ContentBlock> {
        let policy = Policy::Filesystem {
            max_output_tokens: 100,
            model_visible_output_tokens: 100,
        };
        let failure: ToolResult = serde_json::from_value(json!({
            "type": "failure",
            "content": [{"type": "text", "text": output}],
            "error": {"code": "command_failed", "message": "Command failed. Return code: 1", "retryable": false, "details": null},
        }))
        .unwrap();
        let Some(ResultDisposition::Write(pending)) =
            evaluate_result(&policy, "bash", call_id, failure)
                .unwrap()
                .map(|evaluated| evaluated.disposition)
        else {
            panic!("the output is large enough to save");
        };
        let received = match saved_to {
            Some(path) => pending.complete(path),
            None => pending.fail(&ProtocolError {
                code: "filesystem_write_failed".to_string(),
                message: "disk full".to_string(),
                retryable: false,
                details: Value::Null,
            }),
        };
        received.content().to_vec()
    }

    /// A turn in which the model ran `pytest` once per output, oldest first, and each run failed
    /// with that output, which Core saved to a file named after the call, or failed to save.
    fn turn_with_failures(outputs: &[&str], saved: bool) -> ModelContext {
        let mut messages = vec![Message::user_text("run the tests")];
        for (attempt, output) in outputs.iter().enumerate() {
            let call_id = format!("call-{attempt}");
            let path = format!("/home/user/tool-results/bash-{call_id}.json");
            let content = large_failure(&call_id, output, saved.then_some(path.as_str()));
            messages.push(Message::assistant(vec![AssistantPart::Semantic(
                AssistantSemanticPart::ToolCall {
                    unknown: Default::default(),
                    id: call_id.clone(),
                    name: "bash".to_string(),
                    arguments: ToolArguments::Json {
                        unknown: Default::default(),
                        raw: r#"{"command":"pytest"}"#.to_string(),
                        value: json!({"command": "pytest"}),
                    },
                    meta: None,
                },
            )]));
            messages.push(Message::tool_failure(call_id, "bash".to_string(), content));
        }
        ModelContext::new(messages.into_iter().map(StoredMessage::visible).collect())
    }

    ///
    /// *Prepare*: `pytest` failed three times with a large output, which Core saved, or failed to
    /// save, to a file named after each call.
    /// *Do*: Check the limit of three.
    /// *Assert*: Receipts that differ only by their file count as the same failure. A receipt
    /// whose output differs does not, even when it is the oldest one.
    ///
    #[test]
    fn large_failures_compare_without_the_file_of_their_call() {
        let same = "x".repeat(400);
        let different = "y".repeat(400);
        let unsaved = "x".repeat(100_001);
        for (case, outputs, saved, expected) in [
            ("saved, same output", [&same, &same, &same], true, true),
            (
                "save failed, same output",
                [&unsaved, &unsaved, &unsaved],
                false,
                true,
            ),
            (
                "saved, oldest output differs",
                [&different, &same, &same],
                true,
                false,
            ),
        ] {
            // Prepare
            let context = turn_with_failures(&outputs.map(String::as_str), saved);

            // Do
            let reached = limit_reached(&context, &[], LIMIT);

            // Assert
            assert_eq!(reached, expected, "{case}");
        }
    }

    /// *Prepare*: One program's two failing calls are the same call and read the same way, but
    /// the first was saved with fields a newer build wrote, on the failure and on its content.
    /// *Do*: Count the program's failures.
    /// *Assert*: The two count as one failure repeated: the fields a build does not read are not
    /// part of the call.
    #[test]
    fn a_failure_with_fields_a_newer_build_wrote_counts_as_the_same_call() {
        // Prepare
        let newer_content = serde_json::from_value::<CheckpointContentBlock>(json!({
            "type": "text",
            "text": "boom",
            "saved_by_newer_build": 1,
        }))
        .unwrap()
        .into_block();
        let mut newer_failure = UnknownFields::new();
        newer_failure.insert("saved_by_newer_build".to_string(), json!(2));
        let failure = |content: ContentBlock, unknown: UnknownFields| {
            ProgramCall::Failed(Box::new(ProgramFailure {
                tool: "bash".to_string(),
                arguments: json!({"command": "pytest"}),
                error: json!({"code": "command_failed"}),
                content: vec![content],
                unknown,
            }))
        };

        // Do
        let calls = ProgramCalls::new(
            "program",
            [
                failure(newer_content, newer_failure),
                failure(ContentBlock::text("boom"), UnknownFields::new()),
            ],
        );

        // Assert
        assert_eq!(calls.map(|calls| calls.failing.count), Some(2));
    }

    /// *Prepare*: A program's fresh call failed twice, and an earlier sibling call failed once with
    /// the same failure as the model reads it, but the sibling was saved with a field a newer build
    /// wrote on its failure.
    /// *Do*: Check the limit of three for the fresh call.
    /// *Assert*: The sibling counts as the same failure, so the limit is reached.
    #[test]
    fn a_saved_sibling_with_fields_a_newer_build_wrote_counts_toward_the_limit() {
        // Prepare
        let failure = |unknown: UnknownFields| ProgramFailure {
            tool: "bash".to_string(),
            arguments: json!({"command": "pytest"}),
            error: json!({"code": "command_failed"}),
            content: vec![ContentBlock::text("boom")],
            unknown,
        };
        let mut newer_failure = UnknownFields::new();
        newer_failure.insert("saved_by_newer_build".to_string(), json!(2));
        let calls = |call_id: &str, failure: ProgramFailure, count: u32| ProgramCalls {
            call_id: call_id.to_string(),
            failing: FailingCalls {
                failure,
                count,
                every_call: true,
                unknown: UnknownFields::new(),
            },
            stopped: false,
            unknown: UnknownFields::new(),
        };
        let fresh = calls("program", failure(UnknownFields::new()), 2);
        let sibling = calls("sibling", failure(newer_failure), 1);
        let context = ModelContext::new(Vec::new());

        // Do
        let reached =
            ProgramLimit::new(&context, &[], LIMIT).reached(Some(&fresh), &[Some(sibling)]);

        // Assert
        assert!(reached);
    }
}
