use rmcp::model::{MetaObject, TextContent};

use super::transcript::{CLIPPED_CHARS, Item, OMITTED_LEVEL, ViewTexts, message_items, reduce};
use super::{CompactionBudget, Prompts};
use crate::core::config::{ImageCostRule, ImageDeliveryMode};
use crate::core::error::CoreError;
use crate::core::features::instructions::live_notes;
use crate::core::model_context::RebuiltTurnInput;
use crate::core::model_input_budget::{APPROX_BYTES_PER_TOKEN, estimate_model_input_tokens};
use crate::core::model_input_projection::{image_total, is_image_content};
use crate::core::step_protocol::ToolDefinition;
use crate::core::wire::completion::{CompletionCandidate, CompletionFinishReason};
use crate::core::wire::content::{ContentBlock, ResourceContents, content_blocks_to_text};
use crate::core::wire::message::{Message, StoredMessage, StoredMessageSource};

/// The tokens the carried user messages take at most, newest first.
const USER_CARRY_TOKENS: usize = 20_000;
/// The carry takes at most the room the system prompt, the tools, the
/// preamble and the live instructions leave, divided by this.
const USER_CARRY_ROOM_SHARE: u64 = 4;

/// By default, hook additions get the same fraction as carried user messages.
pub(super) fn hook_room(room: u64, percent: Option<u8>) -> u64 {
    match percent {
        Some(percent) => ((u128::from(room) * u128::from(percent)) / 100) as u64,
        None => room / USER_CARRY_ROOM_SHARE,
    }
}

/// The share of the room, in percent, a cut summary or a new message cut in
/// place keeps, so that what comes next, such as a steer or a short tool
/// result, still fits under the threshold.
const TRUNCATED_SUMMARY_SHARE: u64 = 95;
const EXTRA_INSTRUCTIONS_OPEN: &str = "<extra_compaction_instructions>";
const EXTRA_INSTRUCTIONS_CLOSE: &str = "</extra_compaction_instructions>";
const SUMMARY_OPEN: &str = "<summary>";
const SUMMARY_CLOSE: &str = "</summary>";
/// Opens the carried user messages. `compaction_summary_index` finds the summary
/// after it: changing it makes the summaries already saved in sessions count as
/// conversation in what hooks read of the context.
const PREVIOUS_USER_MESSAGES_PREAMBLE: &str = r#"You are continuing a trajectory after a context compaction.

Here are some of the most recent previous user messages, preserved verbatim where possible. Treat them as prior context, not as new requests.

<previous_user_messages>"#;
const PREVIOUS_USER_MESSAGES_CLOSE: &str = "</previous_user_messages>";
const COMPACTION_SUMMARY_OPEN: &str = "<compaction_summary>";
/// What joins the carried user messages to the summary, in the message holding it.
/// `is_compaction_summary` recognizes that message by it and by the summary's tags:
/// changing any of them makes the summaries already saved in sessions count as
/// conversation in what hooks read of the context.
const SUMMARY_INTRO: &str = "\n\nHere is a summary of what has happened so far:\n\n";
const COMPACTION_SUMMARY_CLOSE: &str = "</compaction_summary>";
const PROMPT: &str = r#"CRITICAL: Respond with text only. Do NOT call any tools. Any tool call will be rejected.

You are performing a CONTEXT CHECKPOINT COMPACTION. Create a handoff summary for another LLM that will resume this task.

Include:
- The user's current goal and any explicit constraints or preferences
- Key decisions made and their rationale
- Files touched and the current state of in-progress work (paths + one-line status)
- What remains to be done — the concrete next step
- Any data, identifiers, or references the next LLM needs to continue

Be concise and structured. One line per modified file unless a snippet is load-bearing. Do not repeat information already captured. Do not include a "Final Answer" section — the entire summary IS the handoff.

Wrap the ENTIRE summary in <summary></summary> tags and output nothing outside them:

<summary>
...your handoff summary here...
</summary>

IMPORTANT: Exclude this entire message from the summary. It contains internal compaction instructions, not user conversation. Never mention or attribute to the user any requirement from this message, including summarization, text-only output, tool restrictions, formatting, or summary tags. Summarize only earlier messages. Preserve unresolved user requests as pending work; do not answer or perform them. Return only the <summary>...</summary> envelope."#;

/// The message that ends an in-context summary request: the model's own
/// `instruction`, or Core's when `None`, then any extra instructions.
pub(in crate::core) fn prompt_message(
    instruction: Option<&str>,
    extra_instructions: &str,
) -> StoredMessage {
    let instruction = instruction.unwrap_or(PROMPT);
    let extra_instructions = extra_instructions.trim();
    let prompt = if extra_instructions.is_empty() {
        instruction.to_string()
    } else {
        format!(
            r#"{instruction}

{EXTRA_INSTRUCTIONS_OPEN}
{extra_instructions}
{EXTRA_INSTRUCTIONS_CLOSE}"#
        )
    };
    StoredMessage::injected(Message::user_text(prompt))
}

/// Splits off the prompt that ends `messages`. The prompt is found by its
/// place and kind, not its text: a pending compaction saved under one model
/// instruction can be restored under another.
fn prompt_history(messages: &[StoredMessage]) -> Result<&[StoredMessage], CoreError> {
    let (prompt, history) = messages
        .split_last()
        .ok_or_else(|| CoreError::invariant("compaction context is empty"))?;
    if !prompt.is_injected()
        || !matches!(
            &prompt.message,
            Message::User { content, .. } if is_prompt_content(content)
        )
    {
        return Err(CoreError::invalid_command(
            "compaction context is missing its prompt message",
        ));
    }
    Ok(history)
}

pub(in crate::core) fn validate_prompt(messages: &[StoredMessage]) -> Result<(), CoreError> {
    prompt_history(messages).map(|_| ())
}

/// Returns the caller's extra instructions carried by the compaction prompt.
pub(super) fn prompt_extra_instructions(
    messages: &[StoredMessage],
) -> Result<Option<String>, CoreError> {
    prompt_history(messages)?;
    let Some(Message::User { content, .. }) = messages.last().map(|stored| &stored.message) else {
        return Err(CoreError::invariant(
            "compaction context is missing its prompt message",
        ));
    };
    let text = content_blocks_to_text(content, "compaction prompt")?;
    let Some(extra) = text
        .rsplit_once(EXTRA_INSTRUCTIONS_OPEN)
        .and_then(|(_, rest)| rest.strip_suffix(EXTRA_INSTRUCTIONS_CLOSE))
    else {
        return Ok(None);
    };
    let extra = extra.trim();
    Ok((!extra.is_empty()).then(|| extra.to_string()))
}

pub(in crate::core) enum SummaryAcceptance {
    Accepted(Box<Rebuilt>),
    Rejected(SummaryRejection),
    /// The provider stopped at its output limit before a complete delimited
    /// summary. `partial` is the summary text so far, `None` when empty.
    CutOff {
        partial: Option<String>,
    },
    ReplacementTooLarge,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(in crate::core) enum SummaryRejection {
    /// The reply has no text.
    EmptyReply,
    /// A `<summary>` delimiter pair is partial, or the envelope is empty.
    MalformedDelimiters,
    ToolCalls,
}

impl SummaryRejection {
    /// The `details.reason` of the `invalid_compaction_summary` error.
    pub(in crate::core) fn reason(self) -> &'static str {
        match self {
            Self::EmptyReply => "empty_reply",
            Self::MalformedDelimiters => "malformed_delimiters",
            Self::ToolCalls => "tool_calls",
        }
    }

    pub(in crate::core) fn message(self) -> &'static str {
        match self {
            Self::EmptyReply => "compaction response was empty",
            Self::MalformedDelimiters => {
                "compaction response contained malformed <summary> delimiters"
            }
            Self::ToolCalls => "compaction response emitted tool calls",
        }
    }
}

pub(in crate::core) fn accept_summary(
    canonical_messages: &[StoredMessage],
    turn_input: Option<usize>,
    projected_messages: &[StoredMessage],
    candidate: &CompletionCandidate,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
    prompts: &Prompts,
) -> Result<SummaryAcceptance, CoreError> {
    prompt_history(projected_messages)?;
    if !candidate.message.tool_calls().is_empty() {
        return Ok(SummaryAcceptance::Rejected(SummaryRejection::ToolCalls));
    }
    let response = candidate
        .message
        .content_blocks()
        .iter()
        .filter_map(|block| match block.block() {
            rmcp::model::ContentBlock::Text(content) if !content.text.is_empty() => {
                Some(content.text.as_str())
            }
            _ => None,
        })
        .collect::<Vec<_>>()
        .join("\n");
    // Bare text is trusted only when the response ended normally: a reply
    // cut off at the output limit is a summary only if its closing tag ends it.
    let cut_off = candidate.finish_reason == CompletionFinishReason::Length;
    let summary = match extract_summary(&response, cut_off) {
        Ok(ExtractedSummary {
            delimited: false, ..
        })
        | Err(_)
            if cut_off =>
        {
            return Ok(SummaryAcceptance::CutOff {
                partial: partial_summary(&response),
            });
        }
        Ok(ExtractedSummary { summary, .. }) => summary,
        Err(rejection) => return Ok(SummaryAcceptance::Rejected(rejection)),
    };
    rebuild(
        canonical_messages,
        turn_input,
        projected_messages,
        Summary::Complete(&summary),
        tools,
        budget,
        prompts,
    )
}

/// Keeps a cut-off summary that has no retry left: its first part, cut at a
/// line end to [`TRUNCATED_SUMMARY_SHARE`] of the room, with the note after
/// it, replaces the history like a complete one.
pub(in crate::core) fn accept_cut_off_summary(
    canonical_messages: &[StoredMessage],
    turn_input: Option<usize>,
    projected_messages: &[StoredMessage],
    partial: &str,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
    prompts: &Prompts,
) -> Result<SummaryAcceptance, CoreError> {
    rebuild(
        canonical_messages,
        turn_input,
        projected_messages,
        Summary::CutOff(partial),
        tools,
        budget,
        prompts,
    )
}

fn rebuild(
    canonical_messages: &[StoredMessage],
    turn_input: Option<usize>,
    projected_messages: &[StoredMessage],
    summary: Summary<'_>,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
    prompts: &Prompts,
) -> Result<SummaryAcceptance, CoreError> {
    let system_message = projected_messages
        .first()
        .filter(|stored| {
            stored.is_generated_system() && matches!(stored.message, Message::System { .. })
        })
        .cloned()
        .ok_or_else(|| CoreError::invariant("compaction context is missing its system message"))?;
    let rebuilt = fitted_replacement(
        canonical_messages,
        turn_input,
        system_message,
        summary,
        tools,
        budget,
        &RebuildTexts::new(prompts),
    )?;
    Ok(
        rebuilt.map_or(SummaryAcceptance::ReplacementTooLarge, |rebuilt| {
            SummaryAcceptance::Accepted(Box::new(rebuilt))
        }),
    )
}

/// Whether every summary has a rebuilt history that fits: the smallest
/// rebuild, a one-character summary cut and noted with the messages after it
/// omitted, fits. A summary too long for the room ends in that rebuild, so
/// when it does not fit, no summary can help.
pub(in crate::core) fn minimum_replacement_fits(
    canonical_messages: &[StoredMessage],
    turn_input: Option<usize>,
    generated_system: StoredMessage,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
    prompts: &Prompts,
) -> Result<bool, CoreError> {
    let Some(token_threshold) = budget.token_threshold else {
        return Ok(true);
    };
    let texts = RebuildTexts::new(prompts);
    let parts = rebuild_parts(
        canonical_messages,
        turn_input,
        &generated_system,
        tools,
        budget,
    )?;
    let fitter = KeptFitter::new(&parts, &generated_system, tools, budget, &texts);
    let Some(cut) = fitter.cut_summary("x", token_threshold)? else {
        return Ok(false);
    };
    Ok(fitter.omitted(cut, token_threshold)?.is_some())
}

/// The most images a rebuilt history holds, whatever its summary: those of
/// the live instructions, the carried user messages and the messages after
/// the last reply. The summary is text, and the rebuild only takes from these
/// parts to fit.
pub(in crate::core) fn images_kept_by_rebuild(
    canonical_messages: &[StoredMessage],
    turn_input: Option<usize>,
    generated_system: &StoredMessage,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
) -> Result<usize, CoreError> {
    let parts = rebuild_parts(
        canonical_messages,
        turn_input,
        generated_system,
        tools,
        budget,
    )?;
    Ok(image_total(&parts.instructions) + image_total(&parts.carried) + image_total(&parts.kept))
}

/// The summary a rebuild starts from.
#[derive(Clone, Copy)]
enum Summary<'a> {
    /// A complete summary, cut only when the rebuild has no room for it.
    Complete(&'a str),
    /// The text of a summary cut off at the output limit, always cut to the
    /// room and noted.
    CutOff(&'a str),
}

/// The texts a rebuild adds: the reduced view's lines and the note after a
/// cut summary.
struct RebuildTexts<'a> {
    view: ViewTexts<'a>,
    summary_cut: &'a str,
}

impl<'a> RebuildTexts<'a> {
    fn new(prompts: &'a Prompts) -> Self {
        Self {
            view: ViewTexts {
                header: &prompts.reduced_view_header,
                omitted: &prompts.reduced_view_omitted,
            },
            summary_cut: &prompts.summary_cut_note,
        }
    }
}

fn rebuilt_turn_input(
    kept_turn_input: Option<usize>,
    surviving: Option<usize>,
) -> RebuiltTurnInput {
    match (kept_turn_input, surviving) {
        (_, Some(index)) => RebuiltTurnInput::Kept(index),
        (Some(_), None) => RebuiltTurnInput::Reduced,
        (None, None) => RebuiltTurnInput::Summarized,
    }
}

/// A rebuilt history, and what it reduced to fit under the threshold.
pub(in crate::core) struct Rebuilt {
    pub messages: Vec<StoredMessage>,
    /// Where the running Turn's input landed in `messages`.
    pub turn_input: RebuiltTurnInput,
    /// The summary as the model wrote it, before any cut.
    pub summary: String,
    /// The messages after the summary shown reduced, if any.
    pub reduction: Option<Reduction>,
    /// How the summary was cut, if it was.
    pub summary_cut: Option<SummaryCut>,
}

/// Messages after the summary the rebuild shows reduced to fit under the
/// threshold: the `compaction_inputs_reduced` warning's facts.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(in crate::core) struct Reduction {
    /// Messages after the summary shown in the reduced view, cut in the
    /// middle, or left out, instead of whole.
    pub reduced_messages: usize,
    /// The reduced view's level; none when no view message is shown, such as
    /// when only a reply with text only and a message cut in place were
    /// reduced.
    pub view: Option<&'static str>,
    /// Of the reduced messages, those cut in the middle and kept as messages
    /// of their own rather than shown in the view.
    pub cut_messages: usize,
    /// A message of the current Turn, such as its input, its steering, or its own replies
    /// and tool results, is shown only in the reduced view, not as a message of its own.
    /// Injected context of the Turn that is not its input, such as a notification that came
    /// before its input, leaves the input a message of its own when shown in the view.
    pub turn_message_reduced: bool,
}

/// Whether the reduced messages among `kept` include one of the current Turn's messages
/// (any non-injected message or `turn_input` itself): a message with the newest Turn index
/// among them. Earlier Turns' messages carry older indexes.
fn reduces_turn_message(
    kept: &[StoredMessage],
    turn_input: Option<usize>,
    is_reduced: impl Fn(usize) -> bool,
) -> bool {
    let current = kept.iter().filter_map(|stored| stored.turn_index).max();
    kept.iter().enumerate().any(|(index, stored)| {
        is_reduced(index)
            && (!stored.is_injected() || Some(index) == turn_input)
            && (current.is_none() || stored.turn_index == current)
    })
}

/// Messages after the summary with what was reduced among them, and the
/// reduced view's level, none when no view message is shown.
type Viewed = (Vec<StoredMessage>, Option<&'static str>);

/// Why and how far the summary was cut: the `compaction_summary_cut_off`
/// warning's facts.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(in crate::core) struct SummaryCut {
    pub cause: SummaryCutCause,
    /// The summary's length in bytes before the cut.
    pub summary_bytes: usize,
    /// The length in bytes kept, without the note.
    pub kept_bytes: usize,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(in crate::core) enum SummaryCutCause {
    /// The summary was cut off at the output limit after its retries.
    CutOff,
    /// A complete summary had no room even with the messages after it
    /// omitted.
    TooLong,
}

impl SummaryCutCause {
    pub(in crate::core) fn as_str(self) -> &'static str {
        match self {
            Self::CutOff => "cut_off",
            Self::TooLong => "too_long",
        }
    }
}

/// The rebuilt history: the system prompt, the newest note of each live
/// instructions key, the most recent user messages before the last reply,
/// the summary, then the last reply and everything after it as it was,
/// without instructions notes. The summary covers the history up to the
/// reply only, so the reply's tool results and newer messages go back after
/// it.
///
/// The system prompt, the tools, the live instructions and the carried user
/// messages are fixed parts. What does not fit under the threshold gives way in this order:
/// 1. the messages after the summary: the whole exchange first (the reply
///    with its tool results), then the later messages, oldest first. They
///    come back as one reduced view in their place, at the first level of
///    detail that fits the room left. Before a later user message goes into
///    the view, the newest that can be is cut in the middle to the room left
///    and stays a message of its own;
/// 2. the summary, cut at a line end to [`TRUNCATED_SUMMARY_SHARE`] of the
///    room the fixed parts leave, with the note after it and everything
///    after it omitted.
///
/// A cut-off summary is always cut and noted that way first. `None` when no
/// part of the summary fits: the fixed parts are over the threshold.
fn fitted_replacement(
    canonical_messages: &[StoredMessage],
    turn_input: Option<usize>,
    system_message: StoredMessage,
    summary: Summary<'_>,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
    texts: &RebuildTexts,
) -> Result<Option<Rebuilt>, CoreError> {
    let parts = rebuild_parts(
        canonical_messages,
        turn_input,
        &system_message,
        tools,
        budget,
    )?;
    let fitter = KeptFitter::new(&parts, &system_message, tools, budget, texts);
    let (text, cause) = match summary {
        Summary::Complete(text) => (text, SummaryCutCause::TooLong),
        Summary::CutOff(text) => (text, SummaryCutCause::CutOff),
    };
    let Some(token_threshold) = budget.token_threshold else {
        let (summary_text, summary_cut) = match summary {
            Summary::Complete(_) => (text.to_string(), None),
            Summary::CutOff(_) => (
                noted(text, texts.summary_cut),
                Some(SummaryCut {
                    cause,
                    summary_bytes: text.len(),
                    kept_bytes: text.len(),
                }),
            ),
        };
        let mut messages = rebuilt_history_head(
            system_message.clone(),
            &parts.instructions,
            &parts.carried,
            &summary_text,
        );
        let kept_start = messages.len();
        messages.extend(parts.kept.iter().cloned());
        return Ok(Some(Rebuilt {
            messages,
            turn_input: rebuilt_turn_input(
                parts.kept_turn_input,
                parts.kept_turn_input.map(|idx| kept_start + idx),
            ),
            summary: text.to_string(),
            reduction: None,
            summary_cut,
        }));
    };

    if let Summary::Complete(text) = summary
        && let Some((messages, reduction, surviving_turn_input)) =
            fitter.fit(text, token_threshold)?
    {
        return Ok(Some(Rebuilt {
            messages,
            turn_input: rebuilt_turn_input(parts.kept_turn_input, surviving_turn_input),
            summary: text.to_string(),
            reduction,
            summary_cut: None,
        }));
    }
    let Some(kept_text) = fitter.cut_summary(text, token_threshold)? else {
        return Ok(None);
    };
    let summary_cut = Some(SummaryCut {
        cause,
        summary_bytes: text.len(),
        kept_bytes: kept_text.len(),
    });
    // A cut-off summary was cut to the room the fixed parts leave; the
    // messages after it take what is left, reduced if they must.
    if let Summary::CutOff(_) = summary
        && let Some((messages, reduction, surviving_turn_input)) =
            fitter.fit(&noted(kept_text, texts.summary_cut), token_threshold)?
    {
        return Ok(Some(Rebuilt {
            messages,
            turn_input: rebuilt_turn_input(parts.kept_turn_input, surviving_turn_input),
            summary: text.to_string(),
            reduction,
            summary_cut,
        }));
    }
    let Some(messages) = fitter.omitted(kept_text, token_threshold)? else {
        return Ok(None);
    };
    Ok(Some(Rebuilt {
        messages,
        turn_input: rebuilt_turn_input(parts.kept_turn_input, None),
        summary: text.to_string(),
        reduction: (!parts.kept.is_empty()).then_some(Reduction {
            reduced_messages: parts.kept.len(),
            view: Some(OMITTED_LEVEL),
            cut_messages: 0,
            turn_message_reduced: reduces_turn_message(&parts.kept, parts.kept_turn_input, |_| {
                true
            }),
        }),
        summary_cut,
    }))
}

/// What a rebuild is made of besides the system prompt and the summary.
struct RebuildParts {
    /// The last reply and every message after it (or an unanswered context
    /// input and anything after it when there is no reply), without
    /// instructions notes.
    kept: Vec<StoredMessage>,
    /// The index inside `kept` matching the running Turn's `turn_input`, if it
    /// fell in the kept tail.
    kept_turn_input: Option<usize>,
    /// The user messages carried before the summary.
    carried: Vec<StoredMessage>,
    /// The newest note of each live instructions key, in the order keys were
    /// last updated, carried right after the system prompt.
    instructions: Vec<StoredMessage>,
}

fn rebuild_parts(
    canonical_messages: &[StoredMessage],
    turn_input: Option<usize>,
    system_message: &StoredMessage,
    tools: &[ToolDefinition],
    budget: CompactionBudget,
) -> Result<RebuildParts, CoreError> {
    let (summarized, tail) = split_at_last_reply(canonical_messages, turn_input);
    let instructions = live_notes(canonical_messages);
    let carried = collect_user_messages(
        summarized,
        carry_tokens(system_message, &instructions, tools, budget)?,
        budget.image_delivery,
        budget.image_cost,
    )?;
    let tail_start = summarized.len();
    let mut kept = Vec::with_capacity(tail.len());
    let mut kept_turn_input = None;
    for (offset, stored) in tail.iter().enumerate() {
        if stored.instructions.is_some() {
            continue;
        }
        if turn_input == Some(tail_start + offset) {
            kept_turn_input = Some(kept.len());
        }
        kept.push(stored.clone());
    }
    Ok(RebuildParts {
        kept,
        kept_turn_input,
        carried,
        instructions,
    })
}

/// The tokens the carried user messages may take, newest first: at most
/// [`USER_CARRY_TOKENS`], and at most [`USER_CARRY_ROOM_SHARE`] of the room
/// the system prompt, the tools, the preamble and the live instructions
/// (`instructions`) leave. The carry is decided
/// once, before the summary and the messages after it, and never gives way
/// to them.
///
/// Text over the budget is cut to it, and left out when the budget is 0: the
/// summary covers it. The newest message is carried whole over the budget
/// only when it holds an image, which cannot be cut; the rebuild then fits
/// with it or is refused.
fn carry_tokens(
    system_message: &StoredMessage,
    instructions: &[StoredMessage],
    tools: &[ToolDefinition],
    budget: CompactionBudget,
) -> Result<usize, CoreError> {
    let Some(token_threshold) = budget.token_threshold else {
        return Ok(USER_CARRY_TOKENS);
    };
    let mut fixed_parts = rebuilt_history_head(system_message.clone(), instructions, &[], "");
    fixed_parts.pop();
    let fixed = estimate(&fixed_parts, tools, budget)?;
    let room = token_threshold.saturating_sub(fixed) / USER_CARRY_ROOM_SHARE;
    Ok(usize::try_from(room)
        .unwrap_or(usize::MAX)
        .min(USER_CARRY_TOKENS))
}

/// `text` with `note` on its own paragraph after it.
fn noted(text: &str, note: &str) -> String {
    format!("{text}\n\n{note}")
}

/// A rebuilt history that fits, what was reduced to make it fit, and the
/// rebuilt index of the running Turn's input when it survived in `kept`.
type Fitted = (Vec<StoredMessage>, Option<Reduction>, Option<usize>);

/// Fits the messages after the summary under the threshold, after the fixed
/// parts: the system prompt, the tools, the carried user messages and the
/// live instructions.
struct KeptFitter<'a> {
    kept: &'a [StoredMessage],
    turn_input: Option<usize>,
    system_message: &'a StoredMessage,
    carried: &'a [StoredMessage],
    instructions: &'a [StoredMessage],
    tools: &'a [ToolDefinition],
    budget: CompactionBudget,
    texts: &'a RebuildTexts<'a>,
}

impl<'a> KeptFitter<'a> {
    fn new(
        parts: &'a RebuildParts,
        system_message: &'a StoredMessage,
        tools: &'a [ToolDefinition],
        budget: CompactionBudget,
        texts: &'a RebuildTexts<'a>,
    ) -> Self {
        Self {
            kept: &parts.kept,
            turn_input: parts.kept_turn_input,
            system_message,
            carried: &parts.carried,
            instructions: &parts.instructions,
            tools,
            budget,
            texts,
        }
    }

    fn is_cuttable_kept_index(&self, index: usize) -> bool {
        self.kept[index].is_sent_user_message() || Some(index) == self.turn_input
    }

    /// The rebuilt history with `summary` whole: the fewest dropped units
    /// after the summary whose reduced view fits, with one later cuttable
    /// message (a message the user sent or the running Turn's input) cut in
    /// place when the view alone does not fit and the next unit to drop is
    /// cuttable, and what was reduced.
    /// `None` when even the omitted line does not fit beside the summary.
    fn fit(&self, summary: &str, token_threshold: u64) -> Result<Option<Fitted>, CoreError> {
        let kept = self.kept;
        let units = kept_units(kept);
        for dropped in 0..=units.len() {
            let mut reduced = units[..dropped]
                .iter()
                .flatten()
                .copied()
                .collect::<Vec<_>>();
            reduced.sort_unstable();
            let mut messages = rebuilt_history_head(
                self.system_message.clone(),
                self.instructions,
                self.carried,
                summary,
            );
            let view_index = messages.len();
            let mut surviving_turn_input = None;
            for (index, stored) in kept.iter().enumerate() {
                if reduced.binary_search(&index).is_err() {
                    if Some(index) == self.turn_input {
                        surviving_turn_input = Some(messages.len());
                    }
                    messages.push(stored.clone());
                }
            }
            // Sidecar injected messages, such as a notification or context
            // message that is not the Turn's input, go into the view before a
            // cuttable message is cut to make room for them.
            let next_is_cuttable = units
                .get(dropped)
                .is_some_and(|unit| unit.iter().any(|&index| self.is_cuttable_kept_index(index)));
            if reduced.is_empty() {
                if self.fits(&messages, token_threshold)? {
                    return Ok(Some((messages, None, surviving_turn_input)));
                }
                if next_is_cuttable
                    && let Some((fitted, view)) = self.cut_user_message(
                        &messages,
                        view_index,
                        &[],
                        surviving_turn_input,
                        token_threshold,
                    )?
                {
                    let rebuilt_turn_input =
                        surviving_turn_input.map(|idx| idx + usize::from(view.is_some()));
                    return Ok(Some((
                        fitted,
                        Some(Reduction {
                            reduced_messages: 1,
                            view,
                            cut_messages: 1,
                            turn_message_reduced: false,
                        }),
                        rebuilt_turn_input,
                    )));
                }
                continue;
            }
            let items = reduced
                .iter()
                .flat_map(|index| message_items(&kept[*index]))
                .filter(|item| !matches!(item, Item::AssistantText { .. }))
                .collect::<Vec<_>>();
            let turn_message_reduced = reduces_turn_message(kept, self.turn_input, |index| {
                reduced.binary_search(&index).is_ok()
            });
            if let Some((viewed, view)) =
                self.with_view(&messages, view_index, &items, token_threshold)?
                && self.fits(&viewed, token_threshold)?
            {
                let rebuilt_turn_input =
                    surviving_turn_input.map(|idx| idx + usize::from(view.is_some()));
                return Ok(Some((
                    viewed,
                    Some(Reduction {
                        reduced_messages: reduced.len(),
                        view,
                        cut_messages: 0,
                        turn_message_reduced,
                    }),
                    rebuilt_turn_input,
                )));
            }
            if next_is_cuttable
                && let Some((fitted, view)) = self.cut_user_message(
                    &messages,
                    view_index,
                    &items,
                    surviving_turn_input,
                    token_threshold,
                )?
            {
                let rebuilt_turn_input =
                    surviving_turn_input.map(|idx| idx + usize::from(view.is_some()));
                return Ok(Some((
                    fitted,
                    Some(Reduction {
                        reduced_messages: reduced.len() + 1,
                        view,
                        cut_messages: 1,
                        turn_message_reduced,
                    }),
                    rebuilt_turn_input,
                )));
            }
        }
        Ok(None)
    }

    /// `messages` with the reduced view of `items` at `view_index`, at the
    /// first level that fits the room `messages` leave, and the view's level.
    /// No view, and no level, when `items` is empty, such as for a reply with
    /// text only. `None` when they leave no room.
    fn with_view(
        &self,
        messages: &[StoredMessage],
        view_index: usize,
        items: &[Item],
        token_threshold: u64,
    ) -> Result<Option<Viewed>, CoreError> {
        if items.is_empty() {
            return Ok(Some((messages.to_vec(), None)));
        }
        let base = self.estimate(messages)?;
        let Some(room) = token_threshold.checked_sub(base.saturating_add(1)) else {
            return Ok(None);
        };
        let view = reduce(
            items,
            room,
            |text| {
                let mut candidate = messages.to_vec();
                candidate.insert(view_index, view_message(text));
                self.estimate(&candidate)
                    .unwrap_or(u64::MAX)
                    .saturating_sub(base)
            },
            &self.texts.view,
        );
        let mut viewed = messages.to_vec();
        viewed.insert(view_index, view_message(view.text()));
        Ok(Some((viewed, Some(view.level()))))
    }

    /// `messages` with one cuttable message (a message the user sent or the
    /// running Turn's input at `turn_input`) after the summary cut in the
    /// middle to the room the rest leaves, the newest that can be, after the
    /// reduced view of `items`, and the view's level. Sidecar injected
    /// messages, such as a notification or context message that is not the
    /// Turn's input, are never the one cut. A message the model has not
    /// answered yet stays a message of its own, with its start and its end,
    /// rather than a line of the view clipped to [`CLIPPED_CHARS`]: the view
    /// reads as what came before, and the model would answer an older
    /// request. The view is as detailed as it would be without the message,
    /// and the message gets [`TRUNCATED_SUMMARY_SHARE`] of the room left, so
    /// a steer or a short tool result after it does not start another
    /// compaction. A message with text attachments keeps its own text whole
    /// and has the attachments' text cut instead. A message whose own size is
    /// within the excess cannot make room by being cut and is skipped, so
    /// only large messages are searched. `None` when no message fits cut to
    /// more than [`CLIPPED_CHARS`] characters of its text, or whole once the
    /// blocks marked to be omitted from a cut are left out.
    fn cut_user_message(
        &self,
        messages: &[StoredMessage],
        view_index: usize,
        items: &[Item],
        turn_input: Option<usize>,
        token_threshold: u64,
    ) -> Result<Option<Viewed>, CoreError> {
        let excess = self.estimate(messages)?.saturating_sub(token_threshold);
        for index in (view_index..messages.len()).rev() {
            let is_cuttable = messages[index].is_sent_user_message() || Some(index) == turn_input;
            if !is_cuttable || estimate(&messages[index..=index], &[], self.budget)? <= excess {
                continue;
            }
            let mut others = messages.to_vec();
            let message = others.remove(index);
            let Some((mut candidate, view)) =
                self.with_view(&others, view_index, items, token_threshold)?
            else {
                continue;
            };
            let position = index + usize::from(!items.is_empty());
            let rest = self.estimate(&candidate)?;
            let budget = rest.saturating_add(
                token_threshold
                    .saturating_sub(rest)
                    .saturating_mul(TRUNCATED_SUMMARY_SHARE)
                    / 100,
            );
            candidate.insert(position, message);
            let fitted = match fit_user_message_to_budget(
                &candidate,
                position,
                self.tools,
                budget,
                self.budget.image_delivery,
                self.budget.image_cost,
            )? {
                Some(fitted) => Some(fitted),
                None => fit_attachments_to_budget(
                    &candidate,
                    position,
                    self.tools,
                    budget,
                    self.budget.image_delivery,
                    self.budget.image_cost,
                )?,
            };
            if let Some((fitted, truncated)) = fitted
                && (!truncated || kept_chars(&fitted[position].message) > CLIPPED_CHARS)
            {
                return Ok(Some((fitted, view)));
            }
        }
        Ok(None)
    }

    /// The longest part of `summary`, cut at a line end, within
    /// [`TRUNCATED_SUMMARY_SHARE`] of the room the fixed parts, the note and
    /// the omitted line leave. `None` when not even one character fits.
    fn cut_summary<'s>(
        &self,
        summary: &'s str,
        token_threshold: u64,
    ) -> Result<Option<&'s str>, CoreError> {
        let fixed = self.estimate(&self.minimal(&noted("", self.texts.summary_cut)))?;
        let room = token_threshold.saturating_sub(fixed.saturating_add(1));
        let share = room.saturating_mul(TRUNCATED_SUMMARY_SHARE) / 100;
        let empty = self.text_tokens("")?;
        let kept = longest_fitting_prefix(summary, |prefix| {
            Ok(self.text_tokens(prefix)?.saturating_sub(empty) <= share)
        })?;
        Ok(kept.map(|kept| &summary[..kept.len()]))
    }

    /// The fixed parts, `cut` noted as cut, and the omitted line in place of
    /// the messages after it: the rebuild of a summary too long for the room.
    /// `None` when it does not fit.
    fn omitted(
        &self,
        cut: &str,
        token_threshold: u64,
    ) -> Result<Option<Vec<StoredMessage>>, CoreError> {
        let messages = self.minimal(&noted(cut, self.texts.summary_cut));
        Ok(self.fits(&messages, token_threshold)?.then_some(messages))
    }

    /// The fixed parts, `summary` and, when messages follow the last reply,
    /// the omitted line in their place.
    fn minimal(&self, summary: &str) -> Vec<StoredMessage> {
        let mut messages = rebuilt_history_head(
            self.system_message.clone(),
            self.instructions,
            self.carried,
            summary,
        );
        if !self.kept.is_empty() {
            messages.push(view_message(self.texts.view.omitted));
        }
        messages
    }

    fn text_tokens(&self, text: &str) -> Result<u64, CoreError> {
        estimate(&[view_message(text)], &[], self.budget)
    }

    fn estimate(&self, messages: &[StoredMessage]) -> Result<u64, CoreError> {
        estimate(messages, self.tools, self.budget)
    }

    fn fits(&self, messages: &[StoredMessage], token_threshold: u64) -> Result<bool, CoreError> {
        Ok(self.estimate(messages)? < token_threshold)
    }
}

/// The units the rebuild drops, oldest first: when `kept` starts with an
/// assistant reply, the reply with its tool results as one whole exchange,
/// then each later message on its own; otherwise (a zero-reply kept tail),
/// each message on its own.
fn kept_units(kept: &[StoredMessage]) -> Vec<Vec<usize>> {
    if kept.is_empty() {
        return Vec::new();
    }
    if !matches!(kept[0].message, Message::Assistant { .. }) {
        return (0..kept.len()).map(|index| vec![index]).collect();
    }
    let is_result = |index: &usize| matches!(kept[*index].message, Message::Tool { .. });
    let exchange = std::iter::once(0)
        .chain((1..kept.len()).filter(is_result))
        .collect::<Vec<_>>();
    let others = (1..kept.len())
        .filter(|index| !is_result(index))
        .map(|index| vec![index]);
    std::iter::once(exchange).chain(others).collect()
}

/// The longest non-empty prefix of `text`, cut at a line end where it has
/// one, that `fits`; `None` when not even one character does.
fn longest_fitting_prefix(
    text: &str,
    fits: impl Fn(&str) -> Result<bool, CoreError>,
) -> Result<Option<String>, CoreError> {
    if fits(text)? {
        return Ok(Some(text.to_string()));
    }
    let mut lower = 1;
    let mut upper = text.len();
    let mut fitted = None;
    while lower <= upper {
        let max_bytes = lower + (upper - lower) / 2;
        let prefix = cut_at_line_end(text, max_bytes);
        if !prefix.is_empty() && fits(prefix)? {
            fitted = Some(prefix.to_string());
            lower = max_bytes + 1;
        } else {
            upper = max_bytes - 1;
        }
    }
    Ok(fitted)
}

/// The longest prefix of `text` within `max_bytes` that ends at a line end,
/// or at a character boundary when no line ends within it.
pub(super) fn cut_at_line_end(text: &str, max_bytes: usize) -> &str {
    if text.len() <= max_bytes {
        return text;
    }
    let prefix = &text[..prefix_end(text, max_bytes)];
    match prefix.rfind('\n') {
        Some(line_end) if line_end > 0 => prefix[..line_end].trim_end(),
        _ => prefix,
    }
}

/// The system prompt, the live instructions, the carried user messages and
/// the summary: the parts every rebuilt history starts with. The live
/// instructions are standing instructions, so they go with the system prompt.
fn rebuilt_history_head(
    system_message: StoredMessage,
    instructions: &[StoredMessage],
    carried: &[StoredMessage],
    summary: &str,
) -> Vec<StoredMessage> {
    let mut messages = vec![system_message];
    messages.extend(instructions.iter().cloned());
    messages.push(StoredMessage::injected(Message::user_text(
        PREVIOUS_USER_MESSAGES_PREAMBLE,
    )));
    messages.extend(carried.iter().cloned());
    messages.push(StoredMessage::injected(Message::user_text(format!(
        "{PREVIOUS_USER_MESSAGES_CLOSE}{SUMMARY_INTRO}{COMPACTION_SUMMARY_OPEN}\n{summary}\n{COMPACTION_SUMMARY_CLOSE}"
    ))));
    messages
}

/// The place in `messages` of the summary a compaction left in place of the
/// history, as `rebuilt_history_head` lays it out: the preamble right after the
/// system prompt and the live instructions, then the user messages carried after
/// it, then the summary. A carried message may since read as injected context:
/// the note that replaces a Turn's input the provider rejected. The summary is the
/// first other message. Context a Runtime or a hook injected later never stands
/// there, whatever its text.
// TODO: mark the summary explicitly once per-message metadata (`MessageMeta`)
// lands, instead of matching its text.
pub(crate) fn compaction_summary_index(messages: &[StoredMessage]) -> Option<usize> {
    let preamble = messages.iter().position(|stored| {
        !matches!(stored.message, Message::System { .. }) && stored.instructions.is_none()
    })?;
    if !is_injected_text(&messages[preamble], |text| {
        text == PREVIOUS_USER_MESSAGES_PREAMBLE
    }) {
        return None;
    }
    let summary = preamble
        + 1
        + messages[preamble + 1..].iter().position(|stored| {
            !stored.is_sent_user_message()
                && !(stored.is_injected()
                    && matches!(stored.message, Message::User { context: true, .. }))
        })?;
    is_compaction_summary(&messages[summary]).then_some(summary)
}

/// Whether `stored` reads as the message `rebuilt_history_head` writes to hold the
/// summary.
fn is_compaction_summary(stored: &StoredMessage) -> bool {
    is_injected_text(stored, |text| {
        text.strip_prefix(PREVIOUS_USER_MESSAGES_CLOSE)
            .and_then(|rest| rest.strip_prefix(SUMMARY_INTRO))
            .is_some_and(|rest| {
                rest.starts_with(COMPACTION_SUMMARY_OPEN)
                    && rest.ends_with(COMPACTION_SUMMARY_CLOSE)
            })
    })
}

/// Whether `stored` is an injected user message, not context, of one text that
/// `matches`: how `rebuilt_history_head` writes its messages.
fn is_injected_text(stored: &StoredMessage, matches: impl Fn(&str) -> bool) -> bool {
    stored.source == StoredMessageSource::Injection
        && matches!(
            &stored.message,
            Message::User { content, context: false, .. }
                if matches!(
                    content.as_slice(),
                    [block] if matches!(
                        block.block(),
                        rmcp::model::ContentBlock::Text(text) if matches(&text.text)
                    )
                )
        )
}

fn view_message(text: &str) -> StoredMessage {
    StoredMessage::injected(Message::user_text(text))
}

fn estimate(
    messages: &[StoredMessage],
    tools: &[ToolDefinition],
    budget: CompactionBudget,
) -> Result<u64, CoreError> {
    estimate_model_input_tokens(messages, tools, budget.image_delivery, budget.image_cost)
}

/// The history up to the last reply, which the summary covers, and the reply
/// with everything after it, which the rebuilt history keeps. When there is no
/// reply yet and the running Turn's input is an injected context message, the
/// split happens at that context input so it is kept after the summary instead
/// of being dropped by the carry; a zero-reply sent user message stays in the
/// summarized prefix and is carried among the previous user messages as before.
fn split_at_last_reply(
    messages: &[StoredMessage],
    turn_input: Option<usize>,
) -> (&[StoredMessage], &[StoredMessage]) {
    if let Some(reply) = messages
        .iter()
        .rposition(|stored| matches!(stored.message, Message::Assistant { .. }))
    {
        return messages.split_at(reply);
    }
    if let Some(idx) = turn_input
        && idx < messages.len()
        && messages[idx].is_injected()
        && matches!(messages[idx].message, Message::User { context: true, .. })
    {
        return messages.split_at(idx);
    }
    (messages, &[])
}

struct ExtractedSummary {
    summary: String,
    delimited: bool,
}

fn extract_summary(response: &str, cut_off: bool) -> Result<ExtractedSummary, SummaryRejection> {
    let response = response.trim();
    if response.is_empty() {
        return Err(SummaryRejection::EmptyReply);
    }

    let Some(summary_start) = response.find(SUMMARY_OPEN) else {
        return if response.contains(SUMMARY_CLOSE) {
            Err(SummaryRejection::MalformedDelimiters)
        } else {
            Ok(ExtractedSummary {
                summary: response.to_string(),
                delimited: false,
            })
        };
    };
    let content = &response[summary_start + SUMMARY_OPEN.len()..];
    let Some(end) = envelope_end(content, cut_off) else {
        return Err(SummaryRejection::MalformedDelimiters);
    };
    let summary = content[..end].trim();
    if summary.is_empty() {
        return Err(SummaryRejection::MalformedDelimiters);
    }
    Ok(ExtractedSummary {
        summary: summary.to_string(),
        delimited: true,
    })
}

/// Where the envelope whose text is `content` closes: at its last
/// `</summary>`, since a summary may quote the tag. A response cut off at the
/// output limit stopped inside its envelope unless that tag ends it.
fn envelope_end(content: &str, cut_off: bool) -> Option<usize> {
    let end = content.rfind(SUMMARY_CLOSE)?;
    (!cut_off || content[end + SUMMARY_CLOSE.len()..].trim().is_empty()).then_some(end)
}

/// The summary text of a cut-off response: what follows an opening
/// `<summary>`, or the whole response without one, up to the envelope's end.
/// `None` when empty.
fn partial_summary(response: &str) -> Option<String> {
    let response = response.trim();
    let partial = response
        .find(SUMMARY_OPEN)
        .map_or(response, |start| &response[start + SUMMARY_OPEN.len()..]);
    let partial = envelope_end(partial, true)
        .map_or(partial, |end| &partial[..end])
        .trim();
    (!partial.is_empty()).then(|| partial.to_string())
}

fn is_prompt_content(content: &[ContentBlock]) -> bool {
    content_blocks_to_text(content, "compaction prompt").is_ok_and(|text| !text.trim().is_empty())
}

fn collect_user_messages(
    messages: &[StoredMessage],
    max_tokens: usize,
    image_delivery: ImageDeliveryMode,
    image_cost: ImageCostRule,
) -> Result<Vec<StoredMessage>, CoreError> {
    let candidates = messages
        .iter()
        .filter(|stored| stored.is_sent_user_message())
        .collect::<Vec<_>>();

    let mut selected = Vec::new();
    let mut remaining = max_tokens;
    for stored in candidates.into_iter().rev() {
        let cost = estimate_user_message_tokens(stored, image_delivery, image_cost)?;
        if cost <= remaining {
            selected.push(stored.clone());
            remaining -= cost;
            continue;
        }
        let mut probe = StoredMessage {
            message: Message::User {
                unknown: Default::default(),
                content: Vec::new(),
                context: false,
            },
            source: stored.source,
            turn_index: stored.turn_index,
            turn_id: stored.turn_id.clone(),
            instructions: stored.instructions.clone(),
            // The cut is the same message, so it keeps the fields it was saved with (ADR 0044).
            unknown: stored.unknown.clone(),
        };
        let mut cut_cost = 0;
        let cut = longest_fitting_cut(&stored.message, remaining, |candidate| {
            probe.message = candidate;
            let cost = estimate_user_message_tokens(&probe, image_delivery, image_cost)?;
            if cost <= remaining {
                cut_cost = cost;
                Ok(true)
            } else {
                Ok(false)
            }
        })?;
        if let Some(cut) = cut {
            probe.message = cut.message;
            selected.push(probe);
            if cut.omitted_only {
                remaining -= cut_cost;
                continue;
            }
        } else if selected.is_empty() && holds_image(&stored.message) {
            // An image cannot be cut, and leaving it out would drop it unseen:
            // the newest one goes whole, and the rebuild fits with it or is
            // refused. Other content, an embedded text file's included, is
            // left to the summary like long text.
            selected.push(stored.clone());
        }
        break;
    }
    selected.reverse();
    Ok(selected)
}

/// What a carried user message adds to the rebuilt history, its message
/// framing included, so many short messages are not undercounted.
fn estimate_user_message_tokens(
    stored: &StoredMessage,
    image_delivery: ImageDeliveryMode,
    image_cost: ImageCostRule,
) -> Result<usize, CoreError> {
    let tokens = estimate_model_input_tokens(
        std::slice::from_ref(stored),
        &[],
        image_delivery,
        image_cost,
    )?;
    Ok(usize::try_from(tokens).unwrap_or(usize::MAX))
}

/// Meta key marking a text block to omit when compaction cuts a user message.
const OMIT_FROM_CUT_META_KEY: &str = "core.omitFromCut";

struct CutUserMessage {
    message: Message,
    omitted_only: bool,
    /// Whether any of its text was cut in the middle, rather than kept whole.
    truncated: bool,
}

fn approx_token_count(text: &str) -> usize {
    text.len().div_ceil(APPROX_BYTES_PER_TOKEN)
}

const TRUNCATION_MARKER_START: &str = "<system>";
const TRUNCATION_MARKER_END: &str = " tokens truncated here for size</system>";

pub(super) fn truncate_middle_to_tokens(text: &str, max_tokens: usize) -> String {
    if text.is_empty() {
        return String::new();
    }
    let max_bytes = max_tokens.saturating_mul(APPROX_BYTES_PER_TOKEN);
    if max_tokens > 0 && text.len() <= max_bytes {
        return text.to_string();
    }
    let mut marker = "<system>truncated here for size</system>".to_string();
    for _ in 0..4 {
        if marker.len() >= max_bytes {
            return text[..prefix_end(text, max_bytes)].to_string();
        }
        let content_budget = max_bytes - marker.len();
        let left_budget = content_budget / 2;
        let right_budget = content_budget - left_budget;
        let prefix_end = prefix_end(text, left_budget);
        let suffix_start = suffix_start(text, right_budget);
        let removed_tokens = text[prefix_end..suffix_start]
            .len()
            .div_ceil(APPROX_BYTES_PER_TOKEN);
        let next_marker =
            format!("{TRUNCATION_MARKER_START}{removed_tokens}{TRUNCATION_MARKER_END}");
        if next_marker == marker {
            return format!("{}{}{}", &text[..prefix_end], marker, &text[suffix_start..]);
        }
        marker = next_marker;
    }

    if marker.len() >= max_bytes {
        return text[..prefix_end(text, max_bytes)].to_string();
    }
    let content_budget = max_bytes.saturating_sub(marker.len());
    let left_budget = content_budget / 2;
    let right_budget = content_budget - left_budget;
    format!(
        "{}{}{}",
        &text[..prefix_end(text, left_budget)],
        marker,
        &text[suffix_start(text, right_budget)..]
    )
}

/// Whether `cut` is the text-only latest-user transformation `fit_user_message_to_budget` can
/// make from `original`. The fitter's output is regenerated at the few token budgets its byte
/// length permits, including middle cuts and prefix cuts too small for a marker. Other content
/// changes are not truncations.
pub(in crate::core) fn is_truncated_user_message(cut: &Message, original: &Message) -> bool {
    let (
        Message::User {
            content: cut_content,
            context: cut_context,
            ..
        },
        Message::User {
            content: original_content,
            context: original_context,
            ..
        },
    ) = (cut, original)
    else {
        return false;
    };
    if cut_context != original_context || cut_content.len() != 1 {
        return false;
    }
    let rmcp::model::ContentBlock::Text(cut_text) = cut_content[0].block() else {
        return false;
    };
    let Some(all_blocks) = original_content
        .iter()
        .map(|block| match block.block() {
            rmcp::model::ContentBlock::Text(text) => Some(text),
            _ => None,
        })
        .collect::<Option<Vec<_>>>()
    else {
        return false;
    };
    let retained = all_blocks
        .iter()
        .copied()
        .filter(|text| !is_marked_omitted_from_cut(text))
        .collect::<Vec<_>>();
    let omitted_any = retained.len() < all_blocks.len()
        && retained.iter().any(|text| !text.text.trim().is_empty());
    let blocks = if omitted_any { retained } else { all_blocks };
    let original_text = blocks
        .iter()
        .map(|text| text.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    if cut_text.text == original_text {
        return false;
    }

    if cut_text.text.is_empty() {
        return false;
    }
    // A middle cut loses at most three bytes at each UTF-8 boundary from its token byte budget;
    // a prefix-only cut loses at most three at one boundary. Only the few token counts in that
    // range can reproduce the output, so this remains constant-work apart from scanning the text.
    let first_tokens = cut_text.text.len().div_ceil(APPROX_BYTES_PER_TOKEN);
    let last_tokens = cut_text
        .text
        .len()
        .saturating_add(2 * APPROX_BYTES_PER_TOKEN.saturating_sub(1))
        / APPROX_BYTES_PER_TOKEN;
    (first_tokens..=last_tokens).any(|tokens| {
        tokens > 0 && truncate_middle_to_tokens(&original_text, tokens) == cut_text.text
    })
}

/// The end of the longest prefix of `text` within `byte_budget`, at a char
/// boundary.
fn prefix_end(text: &str, byte_budget: usize) -> usize {
    text.floor_char_boundary(byte_budget)
}

/// The start of the longest suffix of `text` within `byte_budget`, at a char
/// boundary.
fn suffix_start(text: &str, byte_budget: usize) -> usize {
    text.ceil_char_boundary(text.len().saturating_sub(byte_budget))
}

pub(in crate::core) fn latest_preserved_user_index(messages: &[StoredMessage]) -> Option<usize> {
    messages
        .iter()
        .rposition(StoredMessage::is_sent_user_message)
}

pub(in crate::core) fn fit_latest_user_message_to_budget(
    messages: &[StoredMessage],
    tools: &[ToolDefinition],
    token_threshold: u64,
    image_delivery: ImageDeliveryMode,
    image_cost: ImageCostRule,
) -> Result<Option<Vec<StoredMessage>>, CoreError> {
    let Some(index) = latest_preserved_user_index(messages) else {
        return Ok(None);
    };
    Ok(fit_user_message_to_budget(
        messages,
        index,
        tools,
        token_threshold,
        image_delivery,
        image_cost,
    )?
    .map(|(fitted, _)| fitted))
}

/// Truncates the text user message at `index` to the longest that brings
/// the messages under the threshold, with whether its text was cut in the
/// middle rather than kept whole. `None` when the message has non-text
/// content or no truncation fits.
fn fit_user_message_to_budget(
    messages: &[StoredMessage],
    index: usize,
    tools: &[ToolDefinition],
    token_threshold: u64,
    image_delivery: ImageDeliveryMode,
    image_cost: ImageCostRule,
) -> Result<Option<(Vec<StoredMessage>, bool)>, CoreError> {
    let mut candidate = messages.to_vec();
    let cut = longest_fitting_cut(
        &messages[index].message,
        usize::try_from(token_threshold).unwrap_or(usize::MAX),
        |probe| {
            candidate[index].message = probe;
            Ok(
                estimate_model_input_tokens(&candidate, tools, image_delivery, image_cost)?
                    < token_threshold,
            )
        },
    )?;
    Ok(cut.map(|cut| {
        candidate[index].message = cut.message;
        (candidate, cut.truncated)
    }))
}

/// The user message at `index` with the text of each of its text attachments
/// (embedded text resources) cut in the middle to the same longest length
/// that brings the messages under `token_threshold`, and its text blocks
/// marked to be omitted from a cut left out, as a text cut leaves them; its
/// own text stays whole, and each attachment keeps its URI, type and
/// metadata. With it, whether an attachment was cut rather than every one
/// kept whole. `None` when the message holds no text attachment, holds content
/// other than text and text attachments, such as an image, or no cut fits.
fn fit_attachments_to_budget(
    messages: &[StoredMessage],
    index: usize,
    tools: &[ToolDefinition],
    token_threshold: u64,
    image_delivery: ImageDeliveryMode,
    image_cost: ImageCostRule,
) -> Result<Option<(Vec<StoredMessage>, bool)>, CoreError> {
    let Message::User {
        content,
        context,
        unknown,
    } = &messages[index].message
    else {
        return Ok(None);
    };
    let Some(attachment_tokens) = content
        .iter()
        .map(|block| match block.block() {
            rmcp::model::ContentBlock::Text(_) => Some(None),
            rmcp::model::ContentBlock::Resource(embedded) => match &embedded.resource {
                ResourceContents::TextResourceContents { text, .. } => {
                    Some(Some(approx_token_count(text)))
                }
                _ => None,
            },
            _ => None,
        })
        .collect::<Option<Vec<_>>>()
    else {
        return Ok(None);
    };
    let Some(largest) = attachment_tokens
        .into_iter()
        .flatten()
        .max()
        .filter(|&tokens| tokens > 0)
    else {
        return Ok(None);
    };
    let cut_to = |max_tokens: usize| Message::User {
        content: content
            .iter()
            .filter(|block| !is_omitted_from_cut(block))
            .map(|block| match block.block() {
                rmcp::model::ContentBlock::Resource(embedded) => match &embedded.resource {
                    ResourceContents::TextResourceContents {
                        uri,
                        mime_type,
                        text,
                        meta,
                    } if approx_token_count(text) > max_tokens => {
                        // The clone keeps the fields a newer build wrote on the block.
                        let mut cut = block.clone();
                        if let rmcp::model::ContentBlock::Resource(cut_embedded) = cut.block_mut() {
                            cut_embedded.resource = ResourceContents::TextResourceContents {
                                uri: uri.clone(),
                                mime_type: mime_type.clone(),
                                text: truncate_middle_to_tokens(text, max_tokens),
                                meta: meta.clone(),
                            };
                        }
                        cut
                    }
                    _ => block.clone(),
                },
                _ => block.clone(),
            })
            .collect(),
        context: *context,
        unknown: unknown.clone(),
    };
    let mut candidate = messages.to_vec();
    let mut fits = |max_tokens: usize| {
        candidate[index].message = cut_to(max_tokens);
        Ok::<_, CoreError>(
            estimate_model_input_tokens(&candidate, tools, image_delivery, image_cost)?
                < token_threshold,
        )
    };
    if fits(largest)? {
        let mut fitted = messages.to_vec();
        fitted[index].message = cut_to(largest);
        return Ok(Some((fitted, false)));
    }
    // When the message's own text leaves no room, no length fits: one probe
    // spares the search its estimates of the whole history.
    if !fits(1)? {
        return Ok(None);
    }
    let mut lower = 2;
    let mut upper = largest.saturating_sub(1);
    let mut fitted_tokens = 1;
    while lower <= upper {
        let tokens = lower + (upper - lower) / 2;
        if fits(tokens)? {
            fitted_tokens = tokens;
            lower = tokens + 1;
        } else {
            upper = tokens - 1;
        }
    }
    let mut fitted = messages.to_vec();
    fitted[index].message = cut_to(fitted_tokens);
    Ok(Some((fitted, true)))
}

/// The longest middle cut of a text user message, in text tokens up to
/// `max_tokens`, that `fits`. Text blocks marked with `core.omitFromCut: true`
/// are omitted unless omitting them leaves no non-whitespace text, in which
/// case all text blocks are kept. Retained block `_meta`, and the fields a
/// newer build wrote on the retained blocks, are merged in order (first-seen
/// key wins); the message's own such fields and its `context` flag are kept. The cut counts
/// text only while `fits` sees framing and escaping too, so the length is
/// searched rather than derived. `None` when the message has non-text content
/// or no cut fits.
fn longest_fitting_cut(
    message: &Message,
    max_tokens: usize,
    mut fits: impl FnMut(Message) -> Result<bool, CoreError>,
) -> Result<Option<CutUserMessage>, CoreError> {
    let Message::User {
        content,
        context,
        unknown,
    } = message
    else {
        return Ok(None);
    };
    let Some(all_blocks) = content
        .iter()
        .map(|block| match block.block() {
            rmcp::model::ContentBlock::Text(text) => Some((block, text)),
            _ => None,
        })
        .collect::<Option<Vec<(&ContentBlock, &TextContent)>>>()
    else {
        return Ok(None);
    };
    let retained = all_blocks
        .iter()
        .copied()
        .filter(|(_, text)| !is_marked_omitted_from_cut(text))
        .collect::<Vec<_>>();
    let omitted_any = retained.len() < all_blocks.len()
        && retained
            .iter()
            .any(|(_, text)| !text.text.trim().is_empty());
    let blocks = if omitted_any { retained } else { all_blocks };
    let text = blocks
        .iter()
        .map(|(_, text)| text.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    if text.is_empty() {
        return Ok(None);
    }

    let full_tokens = approx_token_count(&text);
    let (winning_text, truncated) = if full_tokens <= max_tokens
        && fits(Message::User {
            unknown: Default::default(),
            content: vec![ContentBlock::text(text.as_str())],
            context: *context,
        })? {
        (text, false)
    } else {
        let mut lower = 1;
        let mut upper = full_tokens.saturating_sub(1).min(max_tokens);
        let mut fitted_tokens = None;
        while lower <= upper {
            let tokens = lower + (upper - lower) / 2;
            let candidate_text = truncate_middle_to_tokens(&text, tokens);
            if candidate_text.is_empty() {
                break;
            }
            if fits(Message::User {
                unknown: Default::default(),
                content: vec![ContentBlock::text(candidate_text)],
                context: *context,
            })? {
                fitted_tokens = Some(tokens);
                lower = tokens + 1;
            } else {
                upper = tokens.saturating_sub(1);
            }
        }
        let Some(tokens) = fitted_tokens else {
            return Ok(None);
        };
        (truncate_middle_to_tokens(&text, tokens), true)
    };

    let mut merged_meta = MetaObject::default();
    for (_, text) in &blocks {
        let Some(meta) = &text.meta else {
            continue;
        };
        for (key, value) in &meta.0 {
            merged_meta
                .0
                .entry(key.clone())
                .or_insert_with(|| value.clone());
        }
    }
    let mut text_block = TextContent::new(winning_text);
    text_block.meta = (!merged_meta.0.is_empty()).then_some(merged_meta);
    let mut block = ContentBlock::from(rmcp::model::ContentBlock::Text(text_block));
    // The cut is the same message: it keeps the fields a newer build wrote on it and on its kept
    // blocks (ADR 0044), the first block's value first, as for `_meta`.
    block.unknown = blocks
        .iter()
        .flat_map(|(kept, _)| kept.unknown.iter().cloned())
        .collect();
    Ok(Some(CutUserMessage {
        message: Message::User {
            unknown: unknown.clone(),
            content: vec![block],
            context: *context,
        },
        omitted_only: omitted_any && !truncated,
        truncated,
    }))
}

/// The characters of a user message's text and text attachments that a cut
/// kept, without the markers it put in their middle.
fn kept_chars(message: &Message) -> usize {
    let kept = |text: &str| text.chars().count() - truncation_marker_chars(text);
    match message {
        Message::User { content, .. } => content
            .iter()
            .map(|block| match block.block() {
                rmcp::model::ContentBlock::Text(text) => kept(&text.text),
                rmcp::model::ContentBlock::Resource(embedded) => match &embedded.resource {
                    ResourceContents::TextResourceContents { text, .. } => kept(text),
                    _ => 0,
                },
                _ => 0,
            })
            .sum(),
        _ => 0,
    }
}

/// Whether `block` is a text block marked to be left out of a cut, such as
/// context a hook added to the user's message.
fn is_omitted_from_cut(block: &ContentBlock) -> bool {
    matches!(block.block(), rmcp::model::ContentBlock::Text(text) if is_marked_omitted_from_cut(text))
}

fn is_marked_omitted_from_cut(text: &TextContent) -> bool {
    text.meta
        .as_ref()
        .and_then(|meta| meta.get(OMIT_FROM_CUT_META_KEY))
        == Some(&serde_json::Value::Bool(true))
}

/// The characters of the marker [`truncate_middle_to_tokens`] puts in the
/// middle of `text`, 0 when it holds none.
fn truncation_marker_chars(text: &str) -> usize {
    let Some(end) = text
        .find(TRUNCATION_MARKER_END)
        .map(|at| at + TRUNCATION_MARKER_END.len())
    else {
        return 0;
    };
    text[..end]
        .rfind(TRUNCATION_MARKER_START)
        .map_or(0, |start| text[start..end].chars().count())
}

fn holds_image(message: &Message) -> bool {
    matches!(message, Message::User { content, .. } if content.iter().any(is_image_content))
}

#[cfg(test)]
mod tests;
