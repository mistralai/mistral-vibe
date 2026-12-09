//! Static row builders for the question box: the option prefix, the submit row
//! and the hint row.

use ratatui::style::{Modifier, Style};
use ratatui::text::Span;

use super::question_layout::Row;
use super::{list_cursor, styled_text, theme};
use crate::app::App;
use crate::hints::{self, action, key};
use crate::question_app::{
    current_question, has_tabs, is_submit_selected, other_editing, other_locked, other_typing,
};
use crate::server::QuestionChoice;

const RECOMMENDED_TAG: &str = "(Recommended)";

/// `  1. ` / `  1. [x] `, or `› 1. ` on the last answer; the cursor is the row's bar.
pub(super) fn option_prefix(index: usize, multi: bool, selected: bool, current: bool) -> String {
    let number = index + 1;
    let marker = list_cursor::marker(current);
    if multi {
        let check = if selected { "[x]" } else { "[ ]" };
        return format!("{marker}{number}. {check} ");
    }
    format!("{marker}{number}. ")
}

/// Split the current-value marker opening `row` into its own marker-colored span.
pub(super) fn style_marker(row: &mut Row) {
    let Some((text, style)) = row.first_mut() else {
        return;
    };
    let Some(rest) = text.strip_prefix(list_cursor::CURRENT).map(str::to_owned) else {
        return;
    };
    let base = *style;
    *text = list_cursor::CURRENT.to_owned();
    *style = list_cursor::marker_style(base, true);
    row.insert(1, (rest, base));
}

/// Push a wrapped option with its `(Recommended)` tag accented when present.
pub(super) fn push_option(
    rows: &mut Vec<Row>,
    folds: &mut Vec<(u16, u16)>,
    prefix: String,
    option: &QuestionChoice,
    style: Style,
    width: usize,
) {
    let accent = list_cursor::accent(style, theme::primary()).add_modifier(Modifier::BOLD);
    let label = if option.recommended {
        strip_recommended_label(&option.label)
    } else {
        option.label.as_str()
    };
    let description = if option.recommended {
        strip_recommended_description(&option.description)
    } else {
        option.description.clone()
    };
    let mut spans = if option.recommended && label.eq_ignore_ascii_case(RECOMMENDED_TAG) {
        vec![
            Span::styled(prefix, style),
            Span::styled(label.to_owned(), accent),
        ]
    } else {
        let mut s = vec![Span::styled(format!("{prefix}{label}"), style)];
        if option.recommended {
            s.push(Span::styled(" ", style));
            s.push(Span::styled(RECOMMENDED_TAG, accent));
        }
        s
    };
    if !description.is_empty() {
        spans.push(Span::styled(format!(" - {description}"), style));
    }
    for (line, gap) in styled_text::wrap_hard_folded(&spans, width) {
        if let Some(gap) = gap {
            folds.push((rows.len() as u16, gap));
        }
        rows.push(
            line.into_iter()
                .map(|span| (span.content.into_owned(), span.style))
                .collect(),
        );
    }
}

fn strip_recommended_label(label: &str) -> &str {
    let trimmed = label.trim();
    if trimmed.len() >= RECOMMENDED_TAG.len() {
        let split = trimmed.len() - RECOMMENDED_TAG.len();
        if trimmed.is_char_boundary(split) && trimmed[split..].eq_ignore_ascii_case(RECOMMENDED_TAG)
        {
            let rest = trimmed[..split].trim_end();
            if !rest.is_empty() {
                return rest;
            }
        }
    }
    if trimmed.is_empty() {
        label
    } else {
        trimmed
    }
}

fn strip_recommended_description(description: &str) -> String {
    let trimmed = description.trim();
    if is_standalone_recommended(trimmed) {
        return String::new();
    }
    let (without_leading, changed) = strip_leading_recommended(trimmed);
    let cleaned = strip_trailing_recommended(without_leading).trim();
    if cleaned.is_empty() {
        return String::new();
    }
    if !changed {
        return cleaned.to_owned();
    }
    let mut chars = cleaned.chars();
    match (chars.next(), chars.next()) {
        (Some(first), second)
            if first.is_lowercase() && !second.is_some_and(char::is_uppercase) =>
        {
            crate::utils::text::capitalize(cleaned)
        }
        _ => cleaned.to_owned(),
    }
}

fn is_standalone_recommended(text: &str) -> bool {
    let body = text.trim_end_matches('.').trim();
    body.eq_ignore_ascii_case("recommended") || body.eq_ignore_ascii_case(RECOMMENDED_TAG)
}

fn strip_leading_recommended(text: &str) -> (&str, bool) {
    if text.len() >= RECOMMENDED_TAG.len()
        && text.is_char_boundary(RECOMMENDED_TAG.len())
        && text[..RECOMMENDED_TAG.len()].eq_ignore_ascii_case(RECOMMENDED_TAG)
    {
        let after = text[RECOMMENDED_TAG.len()..].trim_start();
        let rest = after
            .chars()
            .next()
            .filter(|c| matches!(c, ':' | ',' | '.' | '-' | '\u{2013}' | '\u{2014}'))
            .map_or(after, |sep| after[sep.len_utf8()..].trim_start());
        return (rest, true);
    }
    const PREFIX: &str = "recommended";
    if text.len() < PREFIX.len()
        || !text.is_char_boundary(PREFIX.len())
        || !text[..PREFIX.len()].eq_ignore_ascii_case(PREFIX)
    {
        return (text, false);
    }
    let after = text[PREFIX.len()..].trim_start();
    let Some(sep) = after.chars().next() else {
        return (text, false);
    };
    if !matches!(sep, ':' | ',' | '.' | '-' | '\u{2013}' | '\u{2014}') {
        return (text, false);
    }
    (after[sep.len_utf8()..].trim_start(), true)
}

fn strip_trailing_recommended(text: &str) -> &str {
    let trimmed = text.trim_end().trim_end_matches('.').trim_end();
    if trimmed.len() >= RECOMMENDED_TAG.len() {
        let split = trimmed.len() - RECOMMENDED_TAG.len();
        if trimmed.is_char_boundary(split) && trimmed[split..].eq_ignore_ascii_case(RECOMMENDED_TAG)
        {
            return trimmed[..split].trim_end();
        }
    }
    text
}

/// `     Submit →`, reading `Next` while other questions are still unanswered.
pub(super) fn submit_row(app: &App) -> Row {
    let focused = is_submit_selected(app);
    let answered: usize = (0..app.question_app.questions.len())
        .filter(|idx| {
            *idx == app.question_app.current_question_idx
                || app.question_app.answers.contains_key(idx)
        })
        .count();
    let text = if answered == app.question_app.questions.len() {
        "Submit"
    } else {
        "Next"
    };
    let style = match focused {
        true => list_cursor::style(),
        false => theme::text(theme::foreground()),
    };
    vec![(format!("     {text} →"), style)]
}

/// The hint line for the current question; an editable free-text row owns ←→ and the letters, and hides the tab hint like a focused `/skills` search.
pub(super) fn help_rows(app: &App, width: u16) -> Vec<Row> {
    // Navigation mode over the box shows its own keys instead.
    if let Some(nav) = crate::rail::nav::hints(app) {
        return super::hint_line::styled_rows(&nav, width);
    }
    let typing = other_typing(app);
    let mut list = Vec::new();
    if has_tabs(app) && !typing {
        list.push((key::TAB_LEFT_RIGHT, action::SWITCH_TAB));
    }
    list.push(match typing {
        true => (key::ARROWS, action::NAVIGATE),
        false => hints::NAVIGATE,
    });
    list.push(if current_question(app).multi_select {
        (key::SPACE_ENTER, action::TOGGLE)
    } else {
        hints::SELECT
    });
    if other_locked(app) {
        list.push(("e", action::EDIT));
    } else if typing {
        list.push((key::CTRL_J, action::NEWLINE));
    }
    list.push(match other_editing(app) {
        true => hints::BACK,
        false => hints::CANCEL,
    });
    super::hint_line::styled_rows(&list, width)
}
