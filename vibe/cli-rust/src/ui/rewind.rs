//! Rewind bottom-app: a bordered box with the message preview, the numbered
//! options of the current step, and a hint.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;

use super::theme::{self, on_bg};
use super::{list_cursor, popup_box};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::rewind::summary;
use crate::rewind::{options, Step};

/// Preview characters kept in the title.
const PREVIEW_LIMIT: usize = 80;
const TITLE_PREFIX: &str = "Rewind to: ";
/// Running processes listed before the rest are summed up in one row.
const PROCESS_LIMIT: usize = 5;

/// One rendered row: `(text, style)` runs starting at the content column.
type Row = Vec<(String, Style)>;

/// Draw the whole screen with the panel replacing the input box.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let rows = rows(app, area.width.saturating_sub(4));
    let box_height = (rows.len() as u16 + 2).min(area.height);
    let kind = super::bottom_app::Kind::Rewind;
    super::bottom_app::draw(app, f, area, box_height, kind, |_, f, area| {
        draw_box(f, area, &rows)
    });
}

fn draw_box(f: &mut Frame, area: Rect, rows: &[Row]) {
    if area.height < 3 {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    let bg = theme::background();
    // One border column plus the `padding: 0 1` of `#rewind-app`.
    let x = area.x + 2;
    let visible = area.height.saturating_sub(2) as usize;
    for (index, row) in rows.iter().take(visible).enumerate() {
        let y = area.y + 1 + index as u16;
        if list_cursor::is_bar(row) {
            let bar = Rect::new(x, y, area.width.saturating_sub(4), 1);
            f.buffer_mut().set_style(bar, list_cursor::style());
        }
        let mut cursor = x;
        for (text, style) in row {
            let style = style.bg.map_or(style.bg(bg), |_| *style);
            f.buffer_mut().set_string(cursor, y, text, style);
            cursor += text.chars().count() as u16;
        }
    }
}

/// Every content row, in order: title, gap, options, gap, hint.
fn rows(app: &App, width: u16) -> Vec<Row> {
    let title = Style::default()
        .fg(theme::primary())
        .add_modifier(Modifier::BOLD);
    // A collapsed paste keeps its placeholder, set apart from the title color.
    let placeholder = title.fg(theme::secondary());
    let mut rows: Vec<Row> = app
        .rewind
        .preview
        .truncated(TITLE_PREFIX, PREVIEW_LIMIT)
        .lines()
        .map(|runs| {
            runs.into_iter()
                .map(|run| {
                    let style = if run.marked { placeholder } else { title };
                    (run.text.to_owned(), style)
                })
                .collect()
        })
        .collect();
    let scope = summary::highlighted(app);
    if let Some(scope) = scope {
        rows.push(Vec::new());
        rows.push(vec![(scope.description().to_owned(), theme::muted_style())]);
    }
    rows.push(Vec::new());
    if matches!(app.rewind.step, Step::StopProcesses(_)) {
        rows.extend(processes(&app.rewind.processes, width));
    }
    for (index, label) in options(app).iter().enumerate() {
        if index == app.rewind.list.selected() && scope.is_some() {
            rows.push(instructions_row(index, label, &app.rewind.instructions));
            continue;
        }
        let style = if index == app.rewind.list.selected() {
            list_cursor::style()
        } else {
            Style::default().fg(theme::foreground())
        };
        rows.push(vec![(format!("  {}. {label}", index + 1), style)]);
    }
    rows.push(Vec::new());
    rows.extend(super::hint_line::styled_rows(help(app), width));
    rows
}

/// The highlighted summarize option: the bar on its label only, its instructions field on the panel background.
fn instructions_row(index: usize, label: &str, instructions: &str) -> Row {
    let field = Style::default().fg(theme::foreground());
    let caret = field.add_modifier(Modifier::REVERSED);
    let mut row = vec![
        (format!("  {}. {label}", index + 1), list_cursor::style()),
        ("  ".to_owned(), field),
    ];
    if instructions.is_empty() {
        row.push((" ".to_owned(), caret));
        row.push(("add context (optional)".to_owned(), theme::muted_style()));
    } else {
        row.push((instructions.to_owned(), field));
        row.push((" ".to_owned(), caret));
    }
    row
}

/// The stop step's explanation: the running commands, one per row, then a gap.
fn processes(commands: &[String], width: u16) -> Vec<Row> {
    let text = Style::default().fg(theme::foreground());
    let mut rows = vec![vec![(
        "These background processes are still running:".to_owned(),
        text,
    )]];
    let width = usize::from(width.saturating_sub(2));
    for command in commands.iter().take(PROCESS_LIMIT) {
        let line = command.lines().next().unwrap_or_default();
        let line = crate::utils::text::ellipsize(line, width);
        rows.push(vec![(format!("  {line}"), theme::muted_style())]);
    }
    if commands.len() > PROCESS_LIMIT {
        let more = format!("  and {} more", commands.len() - PROCESS_LIMIT);
        rows.push(vec![(more, theme::muted_style())]);
    }
    rows.push(Vec::new());
    rows
}

/// The hints for the current step.
fn help(app: &App) -> &'static [Hint] {
    const PICK: Hint = (key::NAV, action::PICK_OPTION);
    const CONFIRM: Hint = (key::ENTER, action::CONFIRM);
    const QUIT: Hint = ("q", action::QUIT);
    if summary::highlighted(app).is_some() {
        return &[
            (key::LEFT_ESC, action::PREVIOUS),
            (key::RIGHT, action::NEXT),
            (key::ARROWS, action::PICK_OPTION),
            (key::TYPE, action::ADD_CONTEXT),
            CONFIRM,
        ];
    }
    match app.rewind.step {
        Step::Persistence => &[PICK, CONFIRM, hints::BACK, QUIT],
        Step::StopProcesses(_) => &[CONFIRM, hints::BACK, QUIT],
        Step::Action => &[
            (key::LEFT_ESC, action::PREVIOUS),
            (key::RIGHT, action::NEXT),
            PICK,
            CONFIRM,
            QUIT,
        ],
    }
}
