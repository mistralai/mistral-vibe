//! The working tip: one blank row under the transcript's document, shown only in rows the document leaves free.

use ratatui::layout::Rect;
use ratatui::text::Line;
use ratatui::Frame;

use super::{jump_to_bottom, transcript, user_hint, MIN_TRANSCRIPT_ROWS};
use crate::app::App;
use crate::user_hints::Kind;

/// Rows the working tip adds under the transcript's document (its row and the blank one), with its line.
pub(crate) fn line(app: &App, chat: Rect, screen_height: u16) -> (u16, Option<Line<'static>>) {
    const ROWS: u16 = 2;
    let width = chat.width.saturating_sub(transcript::GUTTER);
    match user_hint::line(app, Kind::Working, width, screen_height) {
        Some(line) if chat.height >= ROWS + MIN_TRANSCRIPT_ROWS => (ROWS, Some(line)),
        _ => (0, None),
    }
}

/// Paint the tip one blank row under the document `end` when its rows were laid out, then the jump chip over it; return the tip's area.
pub(crate) fn draw(
    app: &mut App,
    f: &mut Frame,
    chat: Rect,
    end: Option<i32>,
    line: Option<Line<'static>>,
) -> Rect {
    let y = end.map(|end| (end + 1).max(i32::from(chat.y)));
    let line = line.filter(|_| y.is_some_and(|y| y < i32::from(chat.bottom())));
    let area = match (&line, y) {
        (Some(_), Some(y)) => Rect {
            y: y as u16,
            height: 1,
            width: chat.width.saturating_sub(transcript::GUTTER),
            ..chat
        },
        _ => Rect::default(),
    };
    // Registered before overlays such as the code preview, which then take the pointer over it.
    crate::mouse::register_region(app, area, crate::mouse::MouseTarget::Loading);
    if let Some(line) = line {
        user_hint::draw(app, f, area, line);
    }
    jump_to_bottom::draw(app, f, chat);
    area
}
