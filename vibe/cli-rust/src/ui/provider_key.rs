//! Missing provider key prompt: title, masked key input, storage hint, error, help line.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::widgets::{Block, Borders, Clear};
use ratatui::Frame;

use super::{hint_line, theme};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::provider_key::{Then, HINT, PLACEHOLDER, SAVING};
use crate::proxy_setup::Field;
use crate::utils::text::wrap_hard;

/// The glyph each typed character shows as.
const MASK: char = '•';

/// Borders, title, input, the blank row before the help and the help row.
const CHROME: u16 = 6;

fn footer(app: &App) -> [Hint; 2] {
    let esc = match app.provider_key.then {
        Then::Pick { .. } => hints::BACK,
        Then::Chat => hints::CANCEL,
    };
    [(key::ENTER, action::SAVE), esc]
}

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    app.view.input_area = Rect::default();
    let footer = footer(app);
    let notes = notes(app, area.width.saturating_sub(4));
    let height = CHROME + notes.len() as u16 + hint_line::extra(&footer, area.width);
    let kind = super::bottom_app::Kind::ProviderKey;
    super::bottom_app::draw(app, f, area, height, kind, |app, f, area| {
        draw_box(app, f, area, &notes, &footer)
    });
}

/// The storage hint, then the save error or the saving status, wrapped to `width`.
fn notes(app: &App, width: u16) -> Vec<(String, Style)> {
    let muted = theme::muted_style().bg(theme::background());
    let state = &app.provider_key;
    let status = match (&state.error, state.saving) {
        (Some(error), _) => Some((error.as_str(), theme::text(theme::error()))),
        (None, true) => Some((SAVING, muted)),
        (None, false) => None,
    };
    std::iter::once((HINT, muted))
        .chain(status)
        .flat_map(|(text, style)| {
            wrap_hard(text, width as usize)
                .into_iter()
                .map(move |line| (line, style))
        })
        .collect()
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect, notes: &[(String, Style)], footer: &[Hint]) {
    if area.width < 8 || area.height < CHROME {
        return;
    }
    f.render_widget(Clear, area);
    f.buffer_mut()
        .set_style(area, Style::default().bg(theme::background()));
    let border = theme::border_style().bg(theme::background());
    f.render_widget(
        Block::default().borders(Borders::ALL).border_style(border),
        area,
    );
    let (x, width) = (area.x + 2, area.width - 4);
    let heading = theme::text(theme::primary())
        .bg(theme::background())
        .add_modifier(Modifier::BOLD);
    let title = &app.provider_key.title;
    f.buffer_mut()
        .set_stringn(x, area.y + 1, title, width as usize, heading);
    f.buffer_mut().set_string(
        x,
        area.y + 2,
        "▎",
        theme::border_style().bg(theme::background()),
    );
    let input = Rect::new(x + 2, area.y + 2, width.saturating_sub(2), 1);
    let mut masked = masked(&app.provider_key.field);
    let cursor_on = app.view.cursor_on;
    super::proxy_setup::draw_field_or_placeholder(
        f,
        input,
        &mut masked,
        PLACEHOLDER,
        true,
        cursor_on,
    );
    let rows = (area.y + 3)..area.bottom().saturating_sub(2);
    for (y, (line, style)) in rows.zip(notes) {
        f.buffer_mut()
            .set_stringn(x, y, line, width as usize, *style);
    }
    hint_line::draw_footer(f, area, footer);
}

/// The field with each character shown as the mask, caret and selection at the same characters.
fn masked(field: &Field) -> Field {
    let at = |byte: usize| field.text[..byte].chars().count() * MASK.len_utf8();
    Field {
        text: MASK.to_string().repeat(field.text.chars().count()),
        cursor: at(field.cursor),
        anchor: field.anchor.map(at),
        scroll: 0,
    }
}
