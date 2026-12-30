//! The prompt text of a user message, and the pinned copy drawn over the transcript top.

use ratatui::style::Style;
use ratatui::text::{Line, Span};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

use super::super::super::markdown::{self, LinkKind, LinkedLines, Sc};
use super::super::super::theme;
use crate::collapsed_pastes::{is_open, Collapsed, MAX_OPENABLE};
use crate::selection::Fold;
use crate::server::MessageEntry;
use crate::transcript::{paste_key, split_loop_prompt, FiredLoop};
use crate::utils::text;

/// The marker before a prompt's first row.
pub(super) const PROMPT_MARKER: &str = "> ";
/// The marker before a steer's first row: it continues the running turn.
pub(super) const STEER_MARKER: &str = "↳ ";

/// The prompt text behind its `marker`, cut to `max_rows` with a trailing `…`; with `paste`, the entry id a click
/// on a paste toggles and the pastes shown in full, bit `i` for the `i`th.
pub(super) fn push(
    lines: &mut LinkedLines,
    message: &MessageEntry,
    width: u16,
    (marker, (prompt, content)): (&'static str, (Style, Style)),
    padded: bool,
    max_rows: usize,
    paste: Option<(&str, u64)>,
) -> Collapsed {
    let content_width = width.saturating_sub(2) as usize;
    let open = paste.map_or(0, |(_, open)| open);
    let collapsed = crate::display_content::render(
        &super::message_text(message),
        message.user_display_content.as_ref(),
        open,
    );
    // One link per paste that can show in full, so a hover or a click reaches that paste alone.
    let links: Vec<usize> = match paste {
        Some((entry_id, _)) => (0..collapsed.pastes.len().min(MAX_OPENABLE))
            .map(|index| lines.link(paste_key(entry_id, index), LinkKind::Paste))
            .collect(),
        None => Vec::new(),
    };
    let shown = |index: usize| links.get(index).copied().filter(|_| is_open(open, index));
    let placeholder = content.fg(theme::text_primary());
    // Graphemes past the rows kept are never wrapped.
    let budget = max_rows
        .saturating_add(1)
        .saturating_mul(content_width.max(1));
    let mut rows: Vec<(Vec<Sc>, Option<u16>, bool)> = Vec::new();
    let mut cut = false;
    for (index, runs) in collapsed.lines().enumerate() {
        let line_block = runs.last().and_then(|run| run.pasted).and_then(shown);
        let mut body = String::new();
        let mut chars: Vec<Sc> = Vec::new();
        let mut cells = 0;
        for run in runs {
            let expanded = text::expand_tabs(&format!("{body}{}", run.text));
            let segment = &expanded[body.len()..];
            let style = match run.marked {
                true => placeholder,
                false => content,
            };
            let link = run.pasted.and_then(|index| links.get(index).copied());
            for grapheme in segment.graphemes(true) {
                cells += grapheme.width();
                if cells > budget {
                    cut = true;
                    break;
                }
                chars.extend(grapheme.chars().map(|c| (c, style, link)));
            }
            if cut {
                break;
            }
            body.push_str(segment);
        }
        // Continuation rows hang under the text, not under the prompt marker.
        for (row_index, (mut row, gap)) in markdown::wrap_chars_folded(&chars, content_width)
            .into_iter()
            .enumerate()
        {
            // A paste in full is one block to hover and click: its rows reach the right edge, blank ones too.
            let block = match row.last() {
                Some(&(_, _, link)) => link.filter(|link| {
                    let index = links.iter().position(|l| l == link);
                    index.and_then(shown).is_some()
                }),
                None => line_block,
            };
            if let Some(block) = block {
                let pad = content_width.saturating_sub(markdown::cell_width(&row));
                row.extend(std::iter::repeat_n((' ', content, Some(block)), pad));
            }
            rows.push((row, gap, index == 0 && row_index == 0));
        }
        if cut || rows.len() > max_rows {
            break;
        }
    }
    let cut = cut || rows.len() > max_rows;
    rows.truncate(max_rows);
    if let Some((row, _, _)) = rows.last_mut().filter(|_| cut) {
        while !row.is_empty() && markdown::cell_width(row) + 1 > content_width {
            row.pop();
        }
        row.push(('…', content, None));
    }
    for (mut row, gap, first) in rows {
        let marker = match first {
            true => marker,
            false => "  ",
        };
        if padded {
            let pad = content_width.saturating_sub(markdown::cell_width(&row));
            row.extend(std::iter::repeat_n((' ', content, None), pad));
        }
        lines.push_row(vec![Span::styled(marker, prompt)], &row);
        lines.fold_last(Fold::hung(gap, 2));
    }
    collapsed
}

/// The pinned prompt cut to one row (a loop pins as `⏵ title`), the `steer` on one row, then the separator.
pub(in crate::ui::transcript) fn sticky(
    message: &MessageEntry,
    fired_loop: Option<&FiredLoop>,
    steer: Option<&MessageEntry>,
    width: u16,
) -> LinkedLines {
    let mut lines = LinkedLines::default();
    let styles = super::user::prompt_styles(fired_loop.is_some(), false, false);
    match fired_loop {
        Some(fired) => push_loop_title(&mut lines, message, fired, width, styles, 1),
        None => {
            push(
                &mut lines,
                message,
                width,
                (PROMPT_MARKER, styles),
                false,
                1,
                None,
            );
        }
    }
    if let Some(steer) = steer {
        let styles = super::user::prompt_styles(false, false, false);
        push(
            &mut lines,
            steer,
            width,
            (STEER_MARKER, styles),
            false,
            1,
            None,
        );
    }
    super::user::apply_band(&mut lines, 0, width);
    super::user::push_separator(&mut lines);
    lines
}

/// A loop prompt's folded header, as the transcript draws it, cut to `max_rows` with a trailing `…`.
fn push_loop_title(
    lines: &mut LinkedLines,
    message: &MessageEntry,
    fired: &FiredLoop,
    width: u16,
    styles: (Style, Style),
    max_rows: usize,
) {
    let content_width = width.saturating_sub(2) as usize;
    let text = super::message_text(message);
    let (title, _) = split_loop_prompt(&text);
    // Graphemes past the rows kept are never wrapped.
    let budget = max_rows
        .saturating_add(1)
        .saturating_mul(content_width.max(1));
    let mut kept = String::new();
    let mut cells = 0;
    let mut cut = false;
    for grapheme in title.graphemes(true) {
        cells += grapheme.width();
        if cells > budget {
            cut = true;
            break;
        }
        kept.push_str(grapheme);
    }
    let mut header = LinkedLines::default();
    let title = (kept.as_str(), LinkedLines::default());
    super::loop_prompt::push_loop_prompt(&mut header, title, fired, false, styles, content_width);
    let cut = cut || header.len() > max_rows;
    header.retain(|index, _| index < max_rows);
    if cut {
        if let Some(last) = header.lines_mut().last_mut() {
            ellipsize_line(last, usize::from(width), styles.1);
        }
    }
    lines.append(header);
}

/// End `line` with `…` within `width` cells, dropping graphemes from its end to make room.
fn ellipsize_line(line: &mut Line<'static>, width: usize, style: Style) {
    while line.width() + 1 > width {
        let Some(span) = line.spans.last_mut() else {
            break;
        };
        let mut content = span.content.to_string();
        let Some((at, _)) = content.grapheme_indices(true).next_back() else {
            line.spans.pop();
            continue;
        };
        content.truncate(at);
        span.content = content.into();
    }
    line.spans.push(Span::styled("…", style));
}

#[cfg(test)]
mod tests;
