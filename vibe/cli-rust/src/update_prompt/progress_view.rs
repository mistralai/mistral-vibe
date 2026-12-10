//! The updating dialog's output log.

use ratatui::style::Style;
use ratatui::text::{Line, Span};

use crate::ui::theme;
use crate::update_notifier::progress::{UpdateProgress, UpdateStep, LOG_LINES};
use crate::utils::text::ellipsize;

const UPDATING: &str = "Updating mistral-vibe";
/// Columns before a log line: the ongoing marker or its blank.
const GUTTER: usize = 2;

/// The log as one left-aligned block centered in `width`, always `LOG_LINES` rows so the dialog never jumps.
pub fn lines(progress: &UpdateProgress, width: u16) -> Vec<Line<'static>> {
    let width = width as usize;
    let mut log: Vec<String> = progress.log.iter().map(|line| tidy(line)).collect();
    if log.is_empty() {
        log.push(UPDATING.to_owned());
    }
    let last = log.len() - 1;
    let mut lines: Vec<Line<'static>> = log
        .iter()
        .enumerate()
        .map(|(index, text)| match index == last {
            true => ongoing(text, progress.step, width),
            false => past(text, width),
        })
        .collect();
    // Indent the block by its widest line so it sits centered under the cat.
    let widest = lines.iter().map(Line::width).max().unwrap_or(0);
    let indent = " ".repeat(width.saturating_sub(widest) / 2);
    for line in &mut lines {
        line.spans.insert(0, Span::raw(indent.clone()));
    }
    lines.resize(LOG_LINES, Line::from(""));
    lines
}

/// A log line without brew's leading badges (`✔︎`, `🍺`), trailing ellipses, and URLs cut to `host/…/last`.
fn tidy(line: &str) -> String {
    let line = line
        .trim_start_matches(['✔', '🍺', '\u{fe0e}', '\u{fe0f}', ' '])
        .trim_end_matches(['.', ':', '…']);
    let words: Vec<String> = line.split(' ').map(short_url).collect();
    words.join(" ")
}

fn short_url(word: &str) -> String {
    let Some(path) = word.strip_prefix("https://") else {
        return word.to_owned();
    };
    let parts: Vec<&str> = path.split('/').filter(|part| !part.is_empty()).collect();
    match parts.as_slice() {
        [host, .., last] if parts.len() > 2 => format!("{host}/…/{last}"),
        _ => path.to_owned(),
    }
}

/// An earlier output line, dimmed.
fn past(text: &str, width: usize) -> Line<'static> {
    log_line(
        "  ",
        theme::muted_style(),
        text,
        theme::muted_style(),
        width,
    )
}

/// The latest line: `› line…` while the upgrade runs, `✓ line` once it is done.
fn ongoing(text: &str, step: UpdateStep, width: usize) -> Line<'static> {
    let foreground = theme::text(theme::foreground());
    match step {
        UpdateStep::Done => log_line("✓ ", theme::text(theme::success()), text, foreground, width),
        _ => log_line(
            "› ",
            theme::text(theme::ORANGE),
            &format!("{text}…"),
            foreground,
            width,
        ),
    }
}

fn log_line(
    marker: &'static str,
    marker_style: Style,
    text: &str,
    style: Style,
    width: usize,
) -> Line<'static> {
    Line::from(vec![
        Span::styled(marker, marker_style),
        Span::styled(ellipsize(text, width.saturating_sub(GUTTER)), style),
    ])
    .left_aligned()
}
