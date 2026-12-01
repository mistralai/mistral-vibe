//! The add or edit form: a label and a wrapped input or choice per field, the focused label in the primary color, then the focused field's hint.

use ratatui::layout::Rect;
use ratatui::text::{Line, Span};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::super::tab_cells::cells;
use crate::app::App;
use crate::hooks::form::{Form, FormField, MAX_ROWS};
use crate::hooks::kinds::{self, KINDS};
use crate::server::HooksList;
use crate::ui::theme;
use crate::ui::visual_lines::{merge, text, wrap_folded};
use crate::utils::paths::collapse_home;

/// The hint's marker; the hint wraps under itself after it.
const HINT_MARK: &str = "› ";

/// Rows the form takes: each field wrapped, a blank, and the hint area sized for the longest hint, so the box never grows as focus moves.
pub(super) fn height(form: &Form, hooks: &HooksList, width: u16) -> u16 {
    let input = input_width(width);
    let fields: u16 = form
        .visible()
        .into_iter()
        .map(|which| field_rows(form, hooks, which, input))
        .sum();
    fields + 1 + hint_rows(width)
}

pub(super) fn draw(app: &mut App, f: &mut Frame, body: Rect) {
    crate::mouse::register_region(app, body, crate::mouse::MouseTarget::HooksForm);
    let cursor_on = app.view.cursor_on;
    let hooks = &app.hooks.hooks;
    let Some(form) = app.hooks.form.as_mut() else {
        return;
    };
    let muted = theme::on_bg::muted();
    let width = input_width(body.width);
    form.width = width;
    let focused_field = form.focused_field();
    let mut areas = Vec::new();
    let mut y = body.y;
    for which in form.visible() {
        let focused = which == focused_field;
        let label = match focused {
            true => theme::text(theme::primary()).bg(theme::background()),
            false => muted,
        };
        f.buffer_mut().set_string(body.x, y, which.label(), label);
        let rows = field_rows(form, hooks, which, width);
        let input = Rect::new(body.right() - width, y, width, rows);
        match form.field(which).is_some() {
            true => draw_text(f, form, which, input, focused && cursor_on),
            false => draw_choice(f, &choice_lines(form, hooks, which, focused, width), input),
        }
        areas.push((which, Rect::new(body.x, y, body.width, rows), input));
        y += rows;
    }
    form.areas = areas;
    let area = Rect::new(
        body.x,
        y + 1,
        body.width,
        body.bottom().saturating_sub(y + 1),
    );
    draw_hint(f, &hint(form, hooks), area);
}

/// The input's width once the widest label and its gap are drawn.
fn input_width(width: u16) -> u16 {
    let label = FormField::ALL
        .iter()
        .map(|field| field.label().width())
        .max()
        .unwrap_or(0)
        + 2;
    width.saturating_sub(label as u16).max(2)
}

/// Rows a field takes: a text field's wrapped rows up to `MAX_ROWS`, a choice's wrapped value.
fn field_rows(form: &Form, hooks: &HooksList, which: FormField, width: u16) -> u16 {
    match form.layout(which, width) {
        Some(layout) => layout.height().clamp(1, MAX_ROWS as u16),
        None => choice_lines(form, hooks, which, true, width).len().max(1) as u16,
    }
}

/// A text field's wrapped rows from its scroll, keeping the caret in view; the placeholder while empty.
fn draw_text(f: &mut Frame, form: &mut Form, which: FormField, area: Rect, caret: bool) {
    let style = theme::on_bg::text();
    let muted = theme::on_bg::muted();
    let caret_style = theme::fixed::input_caret(style);
    let Some(layout) = form.layout(which, area.width) else {
        return;
    };
    if form.field(which).is_some_and(|field| field.text.is_empty()) {
        let lines = wrap(placeholder(which), area.width);
        for (row, line) in lines.iter().take(usize::from(area.height)).enumerate() {
            let y = area.y + row as u16;
            f.buffer_mut().set_string(area.x, y, line, muted);
        }
        if caret {
            let cell = Rect::new(area.x, area.y, 1, 1);
            f.buffer_mut()
                .set_style(cell, theme::fixed::input_caret(muted));
        }
        return;
    }
    let scroll = form.field(which).map_or(0, |field| field.scroll);
    let top = layout.viewport_top(scroll, usize::from(area.height));
    for (index, row) in layout
        .rows()
        .skip(top)
        .take(usize::from(area.height))
        .enumerate()
    {
        let at = caret.then(|| layout.caret_in(row)).flatten();
        let mut spans = Vec::new();
        let mut drawn = false;
        for cell in cells(row.text, row.column) {
            let on_caret = at == Some(cell.byte);
            drawn |= on_caret;
            spans.push(Span::styled(
                cell.shown(),
                if on_caret { caret_style } else { style },
            ));
        }
        if at.is_some() && !drawn {
            spans.push(Span::styled(" ", caret_style));
        }
        let y = area.y + index as u16;
        f.buffer_mut()
            .set_line(area.x, y, &Line::from(spans), area.width);
    }
    let total = usize::from(layout.height());
    if total > usize::from(area.height) {
        let mut arrow =
            |y: u16, glyph: &str| f.buffer_mut().set_string(area.right() - 1, y, glyph, muted);
        if top > 0 {
            arrow(area.y, "↑");
        }
        if top + usize::from(area.height) < total {
            arrow(area.bottom() - 1, "↓");
        }
    }
    if let Some(field) = form.text_field(which) {
        field.scroll = top;
    }
}

fn draw_choice(f: &mut Frame, lines: &[String], area: Rect) {
    let style = theme::on_bg::text();
    for (row, line) in lines.iter().enumerate() {
        f.buffer_mut()
            .set_string(area.x, area.y + row as u16, line, style);
    }
}

/// `› hint` from the left edge, the marker in the primary color and the hint in the secondary text color, wrapped under itself.
fn draw_hint(f: &mut Frame, hint: &str, area: Rect) {
    let mark = theme::text(theme::primary()).bg(theme::background());
    let style = theme::text(theme::text_secondary()).bg(theme::background());
    let indent = HINT_MARK.width() as u16;
    for (row, line) in wrap(hint, area.width.saturating_sub(indent))
        .iter()
        .enumerate()
    {
        let y = area.y + row as u16;
        if y >= area.bottom() {
            return;
        }
        if row == 0 {
            f.buffer_mut().set_string(area.x, y, HINT_MARK, mark);
        }
        f.buffer_mut().set_string(area.x + indent, y, line, style);
    }
}

/// Rows the longest hint any field or event can show takes at `width`.
fn hint_rows(width: u16) -> u16 {
    let room = width.saturating_sub(HINT_MARK.width() as u16);
    let hints = FormField::ALL.into_iter().flat_map(|which| {
        KINDS.iter().flat_map(move |kind| {
            [true, false].map(|project| field_hint(which, kind.name, project))
        })
    });
    hints.map(|hint| wrap(&hint, room).len()).max().unwrap_or(1) as u16
}

/// `text` word-wrapped to `width`, folding a word longer than a line such as a path.
fn wrap(value: &str, width: u16) -> Vec<String> {
    let style = theme::text(theme::foreground());
    wrap_folded(&text(value, style), usize::from(width.max(1)))
        .iter()
        .map(|line| {
            merge(line)
                .iter()
                .map(|span| span.content.as_ref())
                .collect()
        })
        .collect()
}

fn placeholder(which: FormField) -> &'static str {
    match which {
        FormField::Name => "A short unique name, such as lint",
        FormField::Match => "Empty for all; a glob such as read_*, or re:<regex>",
        FormField::Command => "The shell command it runs, such as make lint",
        FormField::Timeout => "Empty for the default, 60 seconds",
        FormField::Description => "Optional: what it is for",
        _ => "",
    }
}

/// A choice's value at `width`: the file's path folds by character so it starts beside its scope; the others word-wrap.
fn choice_lines(
    form: &Form,
    hooks: &HooksList,
    which: FormField,
    focused: bool,
    width: u16,
) -> Vec<String> {
    let value = choice(form, hooks, which, focused);
    if which != FormField::File {
        return wrap(&value, width);
    }
    let chars: Vec<char> = value.chars().collect();
    let mut lines = Vec::new();
    let mut line = String::new();
    for ch in chars {
        if line.width() + ch.to_string().width() > usize::from(width.max(1)) {
            lines.push(std::mem::take(&mut line));
        }
        line.push(ch);
    }
    lines.push(line);
    lines
}

/// A choice reads `‹ value ›` while focused, so the arrows show they change it.
fn choice(form: &Form, hooks: &HooksList, which: FormField, focused: bool) -> String {
    let value = match which {
        FormField::File => form.file(hooks).map_or(String::new(), |file| {
            format!(
                "{} · {}",
                kinds::scope_label(&file.scope),
                collapse_home(&file.path)
            )
        }),
        FormField::Event => form.kind().to_owned(),
        FormField::Strict => match form.strict {
            true => "yes".to_owned(),
            false => "no".to_owned(),
        },
        _ => String::new(),
    };
    let several = !(which == FormField::File && form.files.len() < 2);
    match focused && several {
        true => format!("‹ {value} ›"),
        false => value,
    }
}

fn hint(form: &Form, hooks: &HooksList) -> String {
    let project = form.file(hooks).is_some_and(|file| file.scope == "project");
    field_hint(form.focused_field(), form.kind(), project)
}

/// What the focused field means for event `kind`, saving in a `project` file or the user's.
fn field_hint(which: FormField, kind: &str, project: bool) -> String {
    let lines = "Ctrl+J or Shift+Enter adds a line.";
    match which {
        FormField::File if project => "Runs for everyone who works in this project.".to_owned(),
        FormField::File => "Runs in every project you open.".to_owned(),
        FormField::Event => format!("{} ←→ picks another event.", kinds::get(kind).when),
        FormField::Match => {
            let kind = kinds::get(kind);
            let compared = kind.compared_with;
            format!(
                "A pattern is {compared}. Empty runs it for {}.",
                kind.without_match
            )
        }
        FormField::Command => {
            format!("Gets the event as JSON on stdin and runs in the session folder. {lines}")
        }
        FormField::Timeout => {
            "Seconds before the hook is stopped. Empty keeps the default, 60.".to_owned()
        }
        FormField::Strict => {
            "When yes, a hook that fails or times out blocks instead of letting it through."
                .to_owned()
        }
        FormField::Description => format!("For you and your team; Vibe does not read it. {lines}"),
        FormField::Name => format!("Unique across your hooks files. {}", kinds::get(kind).when),
    }
}
