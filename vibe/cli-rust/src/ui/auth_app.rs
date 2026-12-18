//! Shared box of the MCP OAuth and connector auth bottom-apps.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;

use super::popup_box;
use super::theme::{self, on_bg};
use crate::app::App;
use crate::utils::text::{ellipsize, wrap_hard};

/// Columns the option list loses to the border, the padding and its own gutter.
const GUTTER: u16 = 6;

/// A run of text; `key` marks a `shortcut()` span (bold `$primary`).
pub type Span = (String, bool);

/// One option row; only selectable rows can take the highlight.
pub struct Row {
    pub spans: Vec<Span>,
    pub selectable: bool,
}

impl Row {
    pub fn note(text: &str) -> Self {
        Self {
            spans: vec![(text.to_owned(), false)],
            selectable: false,
        }
    }

    pub fn blank() -> Self {
        Self {
            spans: Vec::new(),
            selectable: false,
        }
    }

    pub fn action(spans: Vec<Span>) -> Self {
        Self {
            spans,
            selectable: true,
        }
    }
}

/// Everything one auth bottom-app paints: title, options, detail, help.
pub struct View {
    pub title: String,
    pub rows: Vec<Row>,
    /// Index of the highlighted row among the selectable ones.
    pub selected: usize,
    pub detail: Vec<Span>,
    pub help: Vec<Span>,
}

/// Draw the whole screen with the auth app replacing the input box. `layout`
/// lays the option list out on its visible viewport and returns its scroll.
pub fn draw(
    app: &mut App,
    f: &mut Frame,
    area: Rect,
    view: &View,
    target: crate::mouse::MouseTarget,
) {
    let detail = detail_lines(&view.detail, area.width);
    let help = help_lines(&view.help, area.width.saturating_sub(4) as usize);
    // The detail and help keep their rows; a short terminal shrinks the option list.
    let fixed = box_height(0, detail.len()) + help.len().saturating_sub(1) as u16;
    let rows = view.rows.len() as u16;
    let room = super::bottom_app::room(app, area);
    let list_rows = rows.min(room.saturating_sub(fixed)).max(rows.min(1));
    let kind = if target == crate::mouse::MouseTarget::McpOAuth {
        super::bottom_app::Kind::McpOAuth
    } else {
        super::bottom_app::Kind::ConnectorAuth
    };
    super::bottom_app::draw(app, f, area, fixed + list_rows, kind, |app, f, area| {
        let (list_area, options) = list_rects(area, list_rows, help.len() as u16);
        let lines = option_lines(&view.rows);
        let scroll =
            crate::mouse::option_list(app, target).map_or(0, |list| list.layout(&lines, options));
        if area.height >= 5 {
            draw_box(f, area, view, options, scroll, &detail, &help);
        }
        crate::mouse::register_region(app, list_area, target);
        let total = view.rows.len();
        super::scrollbar::column(app, f, target, options.right(), options, total, scroll);
    });
}

/// Total box height: 2 borders + title + blank + options + the detail static
/// with its `margin: 1 0` + help.
fn box_height(options: usize, detail: usize) -> u16 {
    (options + detail) as u16 + 7
}

/// One painted detail line; `continues` when the next line is the rest of its logical line.
struct DetailLine {
    spans: Vec<Span>,
    continues: bool,
}

/// Fold the detail static, whose spans are one logical line each.
fn detail_lines(detail: &[Span], width: u16) -> Vec<DetailLine> {
    let inner = width.saturating_sub(4) as usize;
    let mut lines: Vec<Vec<Span>> = vec![Vec::new()];
    for (text, key) in detail {
        for (index, part) in text.split('\n').enumerate() {
            if index > 0 {
                lines.push(Vec::new());
            }
            if let Some(line) = lines.last_mut() {
                line.push((part.to_owned(), *key));
            }
        }
    }
    lines
        .into_iter()
        .flat_map(|line| {
            let parts = fold(line, inner);
            let last = parts.len().saturating_sub(1);
            parts
                .into_iter()
                .enumerate()
                .map(move |(index, spans)| DetailLine {
                    spans,
                    continues: index < last,
                })
        })
        .collect()
}

/// The help line wrapped to `width`: breaks fall only after the status or between `key action` pairs, two spaces apart.
fn help_lines(help: &[Span], width: usize) -> Vec<Vec<Span>> {
    let mut units: Vec<Vec<Span>> = vec![Vec::new()];
    for span in help {
        match span {
            (_, true) => units.push(vec![span.clone()]),
            (text, false) if text == "  " => {}
            _ => units
                .last_mut()
                .into_iter()
                .for_each(|unit| unit.push(span.clone())),
        }
    }
    let wide = |unit: &[Span]| -> usize { unit.iter().map(|(text, _)| text.chars().count()).sum() };
    let mut lines: Vec<Vec<Span>> = Vec::new();
    let (mut used, mut after_pair) = (0, false);
    for unit in units.into_iter().filter(|unit| !unit.is_empty()) {
        let paired = unit.first().is_some_and(|(_, key)| *key);
        let gap = if used > 0 && after_pair { 2 } else { 0 };
        after_pair = paired;
        match lines.last_mut() {
            Some(line) if used + gap + wide(&unit) <= width || used == 0 => {
                if gap > 0 {
                    line.push(("  ".to_owned(), false));
                }
                used += gap + wide(&unit);
                line.extend(unit);
            }
            _ => {
                used = wide(&unit);
                lines.push(unit);
            }
        }
    }
    lines
}

/// Wrap one logical line, keeping the span a fragment came from.
fn fold(line: Vec<Span>, width: usize) -> Vec<Vec<Span>> {
    let text: String = line.iter().map(|(text, _)| text.as_str()).collect();
    if line.len() > 1 || text.chars().count() <= width {
        return vec![line];
    }
    let key = line.first().is_some_and(|(_, key)| *key);
    wrap_hard(&text, width)
        .into_iter()
        .map(|part| vec![(part, key)])
        .collect()
}

/// The selectable option on each list line, counted among selectable rows.
pub fn option_lines(rows: &[Row]) -> Vec<Option<usize>> {
    let mut next = 0;
    rows.iter()
        .map(|row| {
            row.selectable.then(|| {
                next += 1;
                next - 1
            })
        })
        .collect()
}

/// The mouse capture rect (inside the border) and the option-bar rect, cut to
/// the rows inside the box: empty when the box is too short to paint.
fn list_rects(area: Rect, rows: u16, help: u16) -> (Rect, Rect) {
    if area.height < 5 {
        return (Rect::default(), Rect::default());
    }
    let top = area.y + 3;
    // Hints are never cut: the list leaves the help and the blank row above it.
    let below = super::bottom_app::content(area)
        .bottom()
        .saturating_sub(top)
        .saturating_sub(help + 1);
    let visible = rows.min(below);
    (
        Rect::new(area.x + 1, top, area.width.saturating_sub(2), visible),
        Rect::new(area.x + 3, top, area.width.saturating_sub(GUTTER), visible),
    )
}

fn draw_box(
    f: &mut Frame,
    area: Rect,
    view: &View,
    options: Rect,
    scroll: usize,
    detail: &[DetailLine],
    help: &[Vec<Span>],
) {
    popup_box::frame(f, area, on_bg::border());
    popup_box::title(f, area, &view.title);
    // A box taller than its area is clipped: paint only what fits inside its border.
    let clip = super::bottom_app::content(area);
    let highlighted = view
        .rows
        .iter()
        .enumerate()
        .filter(|(_, row)| row.selectable)
        .nth(view.selected)
        .map(|(index, _)| index);
    let lines = options.y..options.bottom();
    for (y, (index, row)) in lines.zip(view.rows.iter().enumerate().skip(scroll)) {
        draw_row(f, options, y, row, highlighted == Some(index));
    }

    // `margin: 1 0` on the detail static leaves a blank row on each side.
    let detail_top = options.bottom() + 1;
    let natural = detail_top + detail.len() as u16 + 1;
    // Hints are never cut: a clipped box keeps the help on its last rows and cuts the detail.
    let help_top = natural.min(clip.bottom().saturating_sub(help.len() as u16));
    let detail_clip = Rect {
        height: help_top.saturating_sub(1).saturating_sub(clip.y),
        ..clip
    };
    let shown = usize::from(detail_clip.bottom().saturating_sub(detail_top));
    for (index, (y, line)) in (detail_top..).zip(detail).enumerate().take(shown) {
        if index + 1 == shown && line.continues {
            // A wrapped line cut before its end shows `…`, so a cut URL never reads as complete.
            let text: String = line.spans.iter().map(|(text, _)| text.as_str()).collect();
            let key = line.spans.first().is_some_and(|(_, key)| *key);
            let inner = usize::from(area.width.saturating_sub(4));
            let cut = vec![(ellipsize(&format!("{text}…"), inner), key)];
            draw_spans(f, detail_clip, area.x + 2, y, &cut, base_style());
        } else {
            draw_spans(f, detail_clip, area.x + 2, y, &line.spans, base_style());
        }
    }
    let muted = on_bg::muted();
    for (row, line) in (help_top.max(detail_top)..).zip(help) {
        draw_spans(f, clip, area.x + 2, row, line, muted);
    }
}

fn base_style() -> Style {
    on_bg::plain().fg(theme::foreground())
}

fn draw_row(f: &mut Frame, options: Rect, y: u16, row: &Row, highlighted: bool) {
    let mut style = base_style();
    if highlighted {
        super::list_cursor::paint(
            f,
            Rect {
                y,
                height: 1,
                ..options
            },
        );
        style = super::list_cursor::style();
    }
    draw_spans(f, options, options.x, y, &row.spans, style);
}

/// Paint one line inside `clip`, giving every `shortcut()` span the bold `$primary` style.
fn draw_spans(f: &mut Frame, clip: Rect, x: u16, y: u16, spans: &[Span], style: Style) {
    if y >= clip.bottom() {
        return;
    }
    let mut cursor = x;
    for (text, key) in spans {
        // `shortcut()` is `b not dim $primary`, so a key drops the muted dim.
        let style = if *key {
            super::list_cursor::accent(style, theme::primary())
                .add_modifier(Modifier::BOLD)
                .remove_modifier(Modifier::DIM)
        } else {
            style
        };
        let room = clip.right().saturating_sub(cursor) as usize;
        cursor = f.buffer_mut().set_stringn(cursor, y, text, room, style).0;
    }
}
