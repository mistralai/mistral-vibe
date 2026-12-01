//! The answered `ask_user_question` row: the count (or the one answer) folded, one row per answer open.
//! Worded here until the server's display carries a header per answer.

use serde::Deserialize;
use serde_json::Value;
use unicode_width::UnicodeWidthStr;

use super::effect::Header;
use super::proto_questions::{UserQuestion, UserQuestionRequest, UserQuestionResult};
use crate::utils::text::{ellipsize, multi_line, single_line};

/// Widest question shown as a row label when the question has no header.
const LABEL_WIDTH: usize = 40;

struct Answered {
    header: Option<String>,
    question: String,
    answer: String,
}

impl Answered {
    /// The question's header, else the question cut to `width` columns.
    fn label(&self, width: usize) -> String {
        self.header
            .clone()
            .unwrap_or_else(|| ellipsize(&single_line(&self.question), width))
    }
}

/// The answers paired with their question's header, or `None` when there is nothing answered.
fn answered(input: Option<&Value>, output: Option<&Value>) -> Option<Vec<Answered>> {
    let result = UserQuestionResult::deserialize(output?).ok()?;
    if result.cancelled || result.answers.is_empty() {
        return None;
    }
    let questions = input
        .and_then(|input| UserQuestionRequest::deserialize(input).ok())
        .map(|request| request.questions)
        .unwrap_or_default();
    let answered = result.answers.into_iter().enumerate().map(|(at, answer)| {
        let asked = |question: &&UserQuestion| -> bool { question.question == answer.question };
        let header = (questions.get(at).filter(asked))
            .or_else(|| questions.iter().find(asked))
            .map(|question| single_line(&question.header))
            .filter(|header| !header.is_empty());
        Answered {
            header,
            question: answer.question,
            answer: single_line(&answer.answer),
        }
    });
    Some(answered.collect())
}

/// Whether the call has an answer to unfold: false once the user dismissed the questions.
pub fn is_answered(output: Option<&Value>) -> bool {
    answered(None, output).is_some()
}

/// `Answered N questions`, or `Answered label → answer` for a single question.
pub fn header(input: Option<&Value>, output: Option<&Value>) -> Option<Header> {
    let message = match answered(input, output)?.as_slice() {
        [one] => format!("{} → {}", one.label(usize::MAX), one.answer),
        many => format!("{} questions", many.len()),
    };
    Some(("Answered", message, ""))
}

/// One aligned `label → answer` row per question; a single question shows its full text instead.
pub fn body(input: Option<&Value>, output: Option<&Value>) -> Vec<String> {
    let Some(answered) = answered(input, output) else {
        return Vec::new();
    };
    if let [one] = answered.as_slice() {
        let mut lines: Vec<String> = multi_line(&one.question)
            .lines()
            .map(str::to_owned)
            .collect();
        lines.push(format!("→ {}", one.answer));
        return lines;
    }
    let labels: Vec<String> = answered.iter().map(|a| a.label(LABEL_WIDTH)).collect();
    let width = labels.iter().map(|label| label.width()).max().unwrap_or(0);
    labels
        .iter()
        .zip(&answered)
        .map(|(label, a)| {
            let pad = " ".repeat(width - label.width());
            format!("{label}{pad} → {}", a.answer)
        })
        .collect()
}
