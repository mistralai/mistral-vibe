//! `/log-level` bottom-app: title, effective-source subtitle, one row per level
//! with `session` / `config` badges, and a hint. Mirrors `LogLevelPickerApp`.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::Frame;

use super::theme::on_bg;
use super::{hint_line, list_cursor, popup_box};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::log_level_picker::{draft_chain, options, BADGE_CONFIG, BADGE_SESSION};
use crate::observability::level::LogLevelChain;

/// The scope of each badge: `session` is this terminal's own logging, while
/// `config` is saved to config.toml and read by terminals that start later.
const SCOPE: &str = "session: this terminal only · config: saved for new terminals";

/// Borders + title + subtitle + scope + margin + rows + margin + help.
fn box_height() -> u16 {
    options().len() as u16 + 8
}

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let kind = super::bottom_app::Kind::LogLevel;
    let height = box_height() + hint_line::extra(HINTS, area.width);
    super::bottom_app::draw(app, f, area, height, kind, draw_box);
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect) {
    if area.height < box_height() + hint_line::extra(HINTS, area.width) {
        return;
    }
    popup_box::frame(f, area, on_bg::border());
    popup_box::title(f, area, "Log Level");
    let (bx, by) = (area.x, area.y);
    let chain = draft_chain(app);
    // Clipped inside the box: on a narrow terminal the text would otherwise
    // run over the right border.
    let text_width = usize::from(area.width.saturating_sub(4));
    f.buffer_mut()
        .set_stringn(bx + 2, by + 2, subtitle(&chain), text_width, on_bg::muted());
    f.buffer_mut()
        .set_stringn(bx + 2, by + 3, SCOPE, text_width, on_bg::muted());

    let rows = options().len() as u16;
    let list_area = Rect::new(bx + 1, by + 5, area.width.saturating_sub(2), rows);
    let option_area = Rect::new(bx + 3, by + 5, area.width.saturating_sub(6), rows);
    app.log_level_picker
        .list
        .layout_rows(options().len(), option_area);
    crate::mouse::register_region(app, list_area, crate::mouse::MouseTarget::LogLevelPicker);

    let mut badges = Vec::new();
    for (row, level) in options().iter().enumerate() {
        badges.extend(draw_row(app, f, area, by + 5 + row as u16, level, &chain));
    }
    app.log_level_picker.badges = badges;
    hint_line::draw_footer(f, area, HINTS);
}

fn subtitle(chain: &LogLevelChain) -> String {
    let source = match (&chain.session, &chain.env, &chain.config) {
        (Some(level), _, _) => format!("session override: {level}"),
        (None, Some(level), _) => format!("env LOG_LEVEL: {level}"),
        (None, None, Some(level)) => format!("config.toml: {level}"),
        _ => "default".to_owned(),
    };
    format!("Effective: {}  ({source})", chain.effective)
}

/// Paint one level row; returns the rectangles of the badges it shows.
fn draw_row(
    app: &App,
    f: &mut Frame,
    area: Rect,
    y: u16,
    level: &str,
    chain: &LogLevelChain,
) -> Vec<(Rect, &'static str)> {
    let mut badges = Vec::new();
    let x = area.x + 3;
    let highlighted = crate::log_level_picker::selected_level(app) == level;
    let row = Rect::new(x, y, area.width.saturating_sub(6), 1);
    let current = chain.effective == level;
    let (base, _, _) = list_cursor::marked_row(f, row, highlighted, current);
    f.buffer_mut()
        .set_string(x + 2, y, format!("{level:<10}"), base);

    // Badges are appended sequentially, so brackets widen the focused one and
    // an unhighlighted row leaves a bare gap for a badge it does not own.
    let mut cursor = x + 14;
    for badge in [BADGE_SESSION, BADGE_CONFIG] {
        let set = match badge {
            BADGE_SESSION => chain.session.as_deref() == Some(level),
            _ => chain.config.as_deref() == Some(level),
        };
        let focused = highlighted && app.log_level_picker.focused_badge == badge;
        if set || highlighted {
            let style = badge_style(base, set, focused);
            // The brackets stay unstyled: only the badge text turns green.
            let text_x = if focused {
                f.buffer_mut().set_string(cursor, y, "[", base);
                cursor + 1
            } else {
                cursor
            };
            f.buffer_mut().set_string(text_x, y, badge, style);
            let width = badge.chars().count() as u16 + if focused { 2 } else { 0 };
            badges.push((Rect::new(cursor, y, width, 1), badge));
            if focused {
                f.buffer_mut()
                    .set_string(text_x + badge.chars().count() as u16, y, "]", base);
            }
        }
        cursor += badge.chars().count() as u16 + if focused { 2 } else { 0 } + 2;
    }
    badges
}

/// Green when the badge holds this level; dim when it is neither set nor the
/// one Enter would toggle.
fn badge_style(base: Style, set: bool, focused: bool) -> Style {
    if set {
        return list_cursor::accent(base, list_cursor::current_color());
    }
    if focused {
        base
    } else {
        base.add_modifier(Modifier::DIM)
    }
}

const HINTS: &[Hint] = &[
    hints::NAVIGATE,
    (key::LEFT_RIGHT, action::SWITCH_BADGE),
    (key::ENTER, action::TOGGLE),
    hints::CLOSE,
];
