//! Styled blocks to padded, wrapped ratatui lines.

use ratatui::style::Style;
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::text::{cell_width, pad, pad_line, wrap_chars_folded};
use super::{Block, Frame, Item, Out, Profile, Sc};
use crate::selection::Fold;
use crate::ui::{styled_text, theme};

pub(super) fn render_block(b: &Block, width: u16, frame: Frame, out: &mut Out) {
    match b {
        Block::Heading(1, inline) => {
            let inner = frame.body(width);
            push_wrapped(out, inline, inner, |_, row| match frame.center_h1 {
                true => vec![pad(frame.pad + inner.saturating_sub(cell_width(row)) / 2)],
                false => vec![pad(frame.pad)],
            });
        }
        Block::Heading(_, inline) | Block::Paragraph(inline) => {
            let body = frame.body(width);
            push_wrapped(out, inline, body, |_, _| vec![pad(frame.pad)]);
        }
        Block::Rule => {
            let inner = frame.body(width);
            let rule = |out: &mut Out| {
                out.lines.push(Line::from(vec![
                    pad(frame.pad),
                    Span::styled("─".repeat(inner), theme::md_keyline()),
                ]));
            };
            // The widget's `padding-top: 1` renders inside the block.
            if frame.profile == Profile::Widget {
                out.lines.push(Line::from(""));
            }
            rule(out);
        }
        Block::Code(lang, lines) => render_code(lang, lines, width, frame, out),
        Block::List { start, items } => render_list(*start, items, (0, 0), width, frame, out),
        Block::Table { headers, rows } => {
            super::table::render_table(headers, rows, frame.body(width), frame.pad, out);
            out.table += 1;
        }
        Block::Quote(inline) => render_quote(inline, 0, width, frame, out),
        Block::Quoted(depth, inner) => render_quoted(*depth, inner, 0, width, frame, out),
    }
}

/// Push the rows `inline` wraps into after their `lead`, folding continuation rows; a row a hard break opens keeps a blank lead (an indent, not a quote bar) out of selections too.
fn push_wrapped(
    out: &mut Out,
    inline: &[Sc],
    width: usize,
    lead: impl Fn(usize, &[Sc]) -> Vec<Span<'static>>,
) {
    for (index, (row, gap)) in wrap_chars_folded(inline, width).into_iter().enumerate() {
        let lead = lead(index, &row);
        let hang = lead.iter().map(Span::width).sum::<usize>() as u16;
        let blank = lead.iter().all(|span| span.content.trim().is_empty());
        out.lines.push_row(lead, &row);
        let broken = (index > 0 && blank).then(|| Fold::indented(hang));
        out.lines.fold_last(Fold::hung(gap, hang).or(broken));
    }
}

/// A fence body. A standalone widget keeps the `MarkdownFence > Label`
/// padding (one blank row above and below, two indent columns on truecolor)
/// and washes the label box in the fence background; the chat tcss zeroes it.
/// A chat fence sits inside a keyline box, like a table: one rule row above
/// and below, one rail column either side.
fn render_code(lang: &str, lines: &[Vec<Span<'static>>], width: u16, frame: Frame, out: &mut Out) {
    let content = frame.body(width);
    // Below five content columns the box cannot fit its rails and text: bare fence.
    if frame.profile == Profile::Assistant && content >= 5 {
        boxed_code(lang, lines, content, frame, out);
        return;
    }
    let (wrap, indent, bg) = match frame.profile {
        Profile::Assistant => (content, 0, None),
        Profile::Widget => {
            let label = if theme::is_ansi() { 0 } else { 2 };
            (
                content.saturating_sub(2 * label),
                label,
                theme::md_widget_fence_bg(),
            )
        }
    };
    let widget = frame.profile == Profile::Widget;
    let wash = |spans: &mut Vec<Span<'static>>, fill: usize| {
        spans.push(Span::styled(" ".repeat(fill), bg_style(bg)));
    };
    if widget {
        let mut row = Vec::new();
        wash(&mut row, content);
        out.lines.push(pad_line(row, frame.pad));
    }
    let hang = (frame.pad + indent) as u16;
    for line in lines {
        if line.iter().all(|span| span.content.trim().is_empty()) {
            out.lines.push(Line::default());
            continue;
        }
        for (row, gap) in styled_text::wrap_hard_folded(line, wrap) {
            let mut spans = Vec::new();
            if indent > 0 {
                wash(&mut spans, indent);
            }
            let mut used = indent;
            for mut span in row {
                if let Some(bg) = bg {
                    span.style = span.style.bg(bg);
                }
                used += span.content.width();
                spans.push(span);
            }
            if widget {
                wash(&mut spans, content.saturating_sub(used));
            }
            out.lines
                .push_folded(pad_line(spans, frame.pad), Fold::hung(gap, hang));
        }
    }
    if widget {
        let mut row = Vec::new();
        wash(&mut row, content);
        out.lines.push(pad_line(row, frame.pad));
    }
}

fn bg_style(bg: Option<ratatui::style::Color>) -> Style {
    match bg {
        Some(bg) => Style::default().bg(bg),
        None => Style::default(),
    }
}

/// A chat fence's keyline box: `rule (with the language label), content rows, rule`.
fn boxed_code(
    lang: &str,
    lines: &[Vec<Span<'static>>],
    content: usize,
    frame: Frame,
    out: &mut Out,
) {
    let border = Style::default().fg(theme::md_fence_border());
    let rule = |left: char, label: &str, right: char| {
        let fill = content.saturating_sub(2 + label.width());
        Line::from(vec![
            pad(frame.pad),
            Span::styled(format!("{left}{label}{}{right}", "─".repeat(fill)), border),
        ])
    };
    let inner = content.saturating_sub(4);
    let hang = (frame.pad + 2) as u16;
    out.lines.push(rule('┌', &fence_label(lang, content), '┐'));
    for line in lines {
        if line.iter().all(|span| span.content.trim().is_empty()) {
            out.lines.push(Line::from(vec![
                pad(frame.pad),
                Span::styled("│", border),
                Span::raw(" ".repeat(inner + 2)),
                Span::styled("│", border),
            ]));
            continue;
        }
        for (row, gap) in styled_text::wrap_hard_folded(line, inner) {
            let mut spans = vec![pad(frame.pad), Span::styled("│ ", border)];
            let mut used = 0;
            for span in row {
                used += span.content.width();
                spans.push(span);
            }
            spans.push(pad(inner.saturating_sub(used)));
            spans.push(Span::styled(" │", border));
            out.lines
                .push_folded(Line::from(spans), Fold::hung(gap, hang));
        }
    }
    out.lines.push(rule('└', "", '┘'));
}

/// `─ lang ` after the top-left corner, dropped when it would crowd the rule.
fn fence_label(lang: &str, content: usize) -> String {
    let label = format!("─ {lang} ");
    match lang.is_empty() || label.width() + 4 > content {
        true => String::new(),
        false => label,
    }
}

/// Render a list at nesting `depth`, its markers offset by `indent` cells.
fn render_list(
    start: Option<u64>,
    items: &[Item],
    nesting: (usize, usize),
    width: u16,
    frame: Frame,
    out: &mut Out,
) {
    let (depth, indent) = nesting;
    let marker_color = match frame.profile {
        Profile::Assistant => theme::foreground(),
        Profile::Widget => theme::md_widget_marker(),
    };
    let fg = Style::default().fg(marker_color);
    for (marker, item) in markers(start, items.len(), depth).iter().zip(items) {
        let marker_len = marker.width();
        let avail = frame.body(width).saturating_sub(indent + marker_len);
        push_wrapped(out, &item.inline, avail, |i, _| {
            let marker = match i {
                0 => Span::styled(marker.clone(), fg),
                _ => pad(marker_len),
            };
            vec![pad(frame.pad), pad(indent), marker]
        });
        let child_indent = indent + marker_len;
        for child in &item.children {
            match child {
                Block::List { start, items } => {
                    render_list(*start, items, (depth + 1, child_indent), width, frame, out)
                }
                Block::Paragraph(inline) | Block::Heading(_, inline) => {
                    let avail = frame.body(width).saturating_sub(child_indent);
                    push_wrapped(out, inline, avail, |_, _| {
                        vec![pad(frame.pad), pad(child_indent)]
                    });
                }
                Block::Quote(inline) => render_quote(inline, child_indent, width, frame, out),
                Block::Quoted(depth, inner) => {
                    render_quoted(*depth, inner, child_indent, width, frame, out)
                }
                other => render_block(other, width, frame, out),
            }
        }
    }
}

/// A blank row inside a quote, `depth` levels deep: its padding and bars only.
pub(super) fn quote_gap(depth: usize, frame: Frame) -> Line<'static> {
    let bars = "▌ ".repeat(depth);
    let lead = format!("{}{}", " ".repeat(frame.pad), bars.trim_end());
    Line::from(Span::styled(lead, quote_bar(frame)))
}

/// The style of a quote's `▌` bar.
fn quote_bar(frame: Frame) -> Style {
    match frame.profile {
        Profile::Assistant => theme::md_keyline(),
        Profile::Widget => Style::default().fg(theme::md_widget_quote_bar()),
    }
}

/// A block a quote holds, `indent` columns in: rendered unpadded and narrower, then each row led by the padding and `depth` bars.
fn render_quoted(
    depth: usize,
    inner: &Block,
    indent: usize,
    width: u16,
    frame: Frame,
    out: &mut Out,
) {
    let start = out.lines.len();
    let first_cell = out.cells.len();
    let bars = "▌ ".repeat(depth);
    let lead = format!("{}{bars}", " ".repeat(frame.pad + indent));
    let narrow = usize::from(width).saturating_sub(frame.pad + indent + 2 * depth);
    let unpadded = Frame {
        pad: 0,
        center_h1: false,
        ..frame
    };
    render_block(inner, narrow as u16, unpadded, out);
    let bar = quote_bar(frame);
    let shift = lead.width() as u16;
    out.lines
        .prefix_from(start, |_| Span::styled(lead.clone(), bar));
    // A table the quoted block holds (inside a list) moves right with its rows.
    for cell in &mut out.cells[first_cell..] {
        cell.area.x += shift;
        for span in &mut cell.spans {
            span.x0 += shift;
            span.x1 += shift;
        }
    }
}

/// A quote's rows behind its `▌` bar, `indent` columns in (under a list item's text).
fn render_quote(inline: &[Sc], indent: usize, width: u16, frame: Frame, out: &mut Out) {
    let inner = frame.body(width).saturating_sub(indent + 2);
    let bar = quote_bar(frame);
    push_wrapped(out, inline, inner, |_, _| {
        vec![
            pad(frame.pad),
            pad(indent),
            Span::styled("▌", bar),
            Span::raw(" "),
        ]
    });
}

/// The per-item marker column: bullets cycle by depth, ordered items are `n. `.
fn markers(start: Option<u64>, count: usize, depth: usize) -> Vec<String> {
    const BULLETS: [&str; 5] = ["• ", "▪ ", "‣ ", "⭑ ", "◦ "];
    let Some(start) = start else {
        return vec![BULLETS[depth % BULLETS.len()].to_string(); count];
    };
    let nums: Vec<u64> = (0..count as u64).map(|i| start + i).collect();
    let symbol_size = nums
        .iter()
        .map(|n| format!("{n}. ").len())
        .max()
        .unwrap_or(0);
    nums.iter()
        .map(|n| format!("{:>width$}", format!("{n}. "), width = symbol_size + 1))
        .collect()
}
