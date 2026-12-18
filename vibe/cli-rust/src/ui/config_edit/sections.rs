//! The editor's text around the value: title, description, and the Save to and Where it's set sections.

use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use unicode_width::UnicodeWidthStr;

use super::super::{list_cursor, theme};
use crate::app::App;
use crate::config::origin_label;
use crate::config_edit::{self, ConfigEdit};
use crate::config_fields::ConfigField;
use crate::hints::{self, action, key, Hint};
use crate::utils::text::{capitalize, ellipsize, wrap_hard};

type Lines = Vec<Line<'static>>;

/// The lines above and below the value control; a higher `level` trades detail for room.
pub(super) fn build(
    app: &App,
    edit: &ConfigEdit,
    level: u8,
    width: u16,
    crumb: Option<&str>,
) -> (Lines, Lines, Option<usize>) {
    let field = &edit.field;
    let dim = theme::dim(theme::muted());
    let mut before = Vec::new();
    if let Some(crumb) = crumb {
        before.extend([Line::styled(format!("‹ {crumb}"), dim), Line::default()]);
    }
    let strong = Style::default()
        .fg(theme::foreground())
        .add_modifier(Modifier::BOLD);
    before.push(Line::styled(field.title().to_owned(), strong));
    if !field.description.is_empty() {
        let text = wrapped(
            &field.description,
            width,
            Style::default().fg(theme::muted()),
        );
        before.push(Line::default());
        before.extend(if level < 2 { text } else { clip(text, 2) });
    }
    let choose = edit.field.writable && !config_edit::choices(&edit.field).is_empty();
    let choose = choose.then_some((key::NAV, action::CHOOSE));
    before.extend([Line::default(), heading("Value", width, choose)]);
    let mut after = caption(edit, width);
    let mut save_rows = None;
    let targets = &app.config_screen.targets;
    if field.writable && !targets.is_empty() {
        let change = (targets.len() > 1).then_some((key::TAB, action::CHANGE));
        after.extend([Line::default(), heading("Save to", width, change)]);
        save_rows = Some(after.len());
        after.extend(save_to(targets, edit.target, width));
        if let Some(layer) = config_edit::shadowed_by(app) {
            let text = format!(
                "{} also sets this and wins, so saving here won't change it.",
                capitalize(&origin_label(&layer))
            );
            after.extend(wrapped(&text, width, Style::default().fg(theme::warning())));
        }
    }
    if !field.layers.is_empty() {
        after.extend([Line::default(), heading("Where it's set", width, None)]);
        after.extend(if level == 0 {
            layers(field, width)
        } else {
            summary(field, width)
        });
    }
    (before, after, save_rows)
}

/// The footer keys while editing.
pub(super) fn hints(edit: &ConfigEdit, overflows: bool) -> Vec<Hint> {
    if !edit.field.writable {
        return match overflows {
            true => vec![(key::NAV, action::SCROLL), hints::BACK],
            false => vec![hints::BACK],
        };
    }
    // ↑↓ and Tab sit beside the Value and Save to sections they act on.
    let save = match config_edit::choices(&edit.field).is_empty()
        && config_edit::is_multiline(&edit.field)
    {
        true => (key::CTRL_S, action::SAVE),
        false => (key::ENTER, action::SAVE),
    };
    vec![save, hints::CANCEL]
}

/// A section rule with its title and the key that acts on it: `── Value  ↑↓/jk choose ───`.
fn heading(text: &str, width: u16, hint: Option<Hint>) -> Line<'static> {
    let rule = super::super::pane_rule::style();
    let title = Style::default()
        .fg(theme::foreground())
        .add_modifier(Modifier::BOLD);
    let mut spans = vec![
        Span::styled("── ", rule),
        Span::styled(text.to_owned(), title),
    ];
    let bare = Line::from(spans.clone()).width();
    let hint = hint.map(|hint| super::super::hint_line::spans(&[hint]));
    // A pane too narrow for the hint drops it whole instead of cutting it.
    if let Some(hint) =
        hint.filter(|hint| bare + 2 + Line::from(hint.clone()).width() + 2 <= usize::from(width))
    {
        spans.push(Span::raw("  "));
        spans.extend(hint);
    }
    let used = Line::from(spans.clone()).width();
    let tail = usize::from(width).saturating_sub(used + 1);
    spans.push(Span::styled(format!(" {}", "─".repeat(tail)), rule));
    Line::from(spans)
}

fn wrapped(text: &str, width: u16, style: Style) -> Lines {
    wrap_hard(text, usize::from(width))
        .into_iter()
        .map(|row| Line::styled(row, style))
        .collect()
}

fn clip(mut lines: Lines, rows: usize) -> Lines {
    if lines.len() > rows {
        lines.truncate(rows);
        if let Some(last) = lines.last_mut() {
            last.spans.push(Span::raw("…"));
        }
    }
    lines
}

/// The line under the control: the parse error, why a locked value can't change, or how to type the value.
fn caption(edit: &ConfigEdit, width: u16) -> Lines {
    let field = &edit.field;
    let mut lines = match &edit.error {
        Some(error) => wrapped(error, width, Style::default().fg(theme::error())),
        None => Vec::new(),
    };
    if !field.writable {
        let warning = Style::default().fg(theme::warning());
        let by = format!("Set by {}.", origin_label("admin"));
        lines.extend(wrapped(&by, width, warning));
        lines.extend(wrapped("You can't change it here.", width, warning));
        return lines;
    }
    let hint = match field.default_value() {
        _ if field.kind == "list" => "One item per line.".to_owned(),
        _ if config_edit::is_multiline(field) => "Edit as JSON.".to_owned(),
        Some(default) if config_edit::choices(field).is_empty() && field.origin() != "default" => {
            format!("Default: {}", field.labeled(default))
        }
        _ => return lines,
    };
    lines.extend(wrapped(&hint, width, theme::dim(theme::muted())));
    lines
}

/// One radio row per writable layer: `● User config   every project`, the chosen one bright.
fn save_to(targets: &[String], selected: usize, width: u16) -> Lines {
    let names: Vec<String> = targets.iter().map(|target| layer_name(target)).collect();
    let name_width = names.iter().map(|name| name.width()).max().unwrap_or(0);
    let room = usize::from(width).saturating_sub(name_width + 4);
    let meanings_fit = targets.iter().all(|target| meaning(target).width() <= room);
    let dim = theme::dim(theme::muted());
    let bright = Style::default().fg(theme::foreground());
    let rows = targets.iter().zip(&names).enumerate();
    rows.map(|(index, (target, name))| {
        let chosen = index == selected;
        let (radio, style) = match chosen {
            true => ("● ", bright.add_modifier(Modifier::BOLD)),
            false => ("○ ", dim),
        };
        let mut spans = vec![
            Span::styled(radio, list_cursor::accent(style, theme::primary())),
            Span::styled(format!("{name:<name_width$}"), style),
        ];
        if meanings_fit {
            spans.push(Span::styled(format!("  {}", meaning(target)), dim));
        }
        Line::from(spans)
    })
    .collect()
}

fn meaning(target: &str) -> &'static str {
    match target {
        "project-toml" => "this project only",
        "overrides" => "until restart",
        _ => "every project",
    }
}

/// A layer as the editor names it.
fn layer_name(layer: &str) -> String {
    match layer {
        "overrides" => "This session".to_owned(),
        layer => capitalize(&origin_label(layer)),
    }
}

/// A table of every layer that sets the value: the one in effect bright and tagged when it fits, the others dim.
fn layers(field: &ConfigField, width: u16) -> Lines {
    const TAG: &str = "  in effect";
    let dim = theme::dim(theme::muted());
    let names: Vec<String> = field
        .layers
        .iter()
        .map(|(layer, _)| layer_name(layer))
        .collect();
    let name_width = names.iter().map(|name| name.width()).max().unwrap_or(0);
    let budget = usize::from(width).saturating_sub(name_width + 2);
    let rows = field.layers.iter().zip(names).enumerate();
    rows.map(|(index, ((_, value), name))| {
        let value = ellipsize(&field.labeled(value), budget);
        if index > 0 {
            return Line::styled(format!("{name:<name_width$}  {value}"), dim);
        }
        let bright = Style::default().fg(theme::foreground());
        let mut spans = vec![
            Span::styled(format!("{name:<name_width$}  "), bright),
            Span::styled(value.clone(), bright.add_modifier(Modifier::BOLD)),
        ];
        if value.width() + TAG.width() <= budget {
            spans.push(Span::styled(TAG, Style::default().fg(theme::success())));
        }
        Line::from(spans)
    })
    .collect()
}

/// The layers as one sentence, for a short pane.
fn summary(field: &ConfigField, width: u16) -> Lines {
    let (origin, value) = &field.layers[0];
    let mut text = match origin.as_str() {
        "default" => format!("Default value ({})", field.labeled(value)),
        layer => format!("Set in {} ({})", origin_label(layer), field.labeled(value)),
    };
    let rest: Vec<String> = field.layers[1..]
        .iter()
        .map(|(layer, value)| format!("{} {}", origin_label(layer), field.labeled(value)))
        .collect();
    if !rest.is_empty() {
        text.push_str(&format!(" · overrides {}", rest.join(", ")));
    }
    wrapped(&text, width, theme::dim(theme::muted()))
}
