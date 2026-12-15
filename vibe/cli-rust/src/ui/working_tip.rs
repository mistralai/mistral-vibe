//! The working tip fills only rows the transcript leaves free, one blank row below the document.

use ratatui::layout::Rect;
use ratatui::Frame;

use super::{jump_to_bottom, transcript, user_hint, MIN_TRANSCRIPT_ROWS};
use crate::app::App;
use crate::selection::{Fold, Folds};

/// The requested transcript tail, including the separator, and the tip rows it holds.
pub(crate) fn layout(app: &App, chat: Rect, screen_height: u16) -> (u16, user_hint::TipLines) {
    let width = chat.width.saturating_sub(transcript::GUTTER);
    if let Some(lines) = user_hint::lines(app, width, screen_height) {
        let tail = 1 + lines.len() as u16;
        if tail + MIN_TRANSCRIPT_ROWS <= chat.height {
            return (tail, lines);
        }
    }
    (0, Vec::new())
}

/// Paint and register the whole tip only if the transcript reserved its tail.
pub(crate) fn draw(
    app: &mut App,
    f: &mut Frame,
    chat: Rect,
    end: Option<i32>,
    lines: user_hint::TipLines,
) -> Rect {
    let height = lines.len() as u16;
    let y = end.map(|end| (end + 1).max(i32::from(chat.y)));
    let area = match y {
        Some(y)
            if height > 0
                && y + i32::from(height) <= i32::from(chat.bottom())
                && app.user_hints.mark_rendered() =>
        {
            Rect {
                y: y as u16,
                height,
                width: chat.width.saturating_sub(transcript::GUTTER),
                ..chat
            }
        }
        _ => Rect::default(),
    };
    if area.is_empty() {
        if app.user_hints.active().is_some_and(|tip| !tip.rendered) {
            app.user_hints.dismiss_active();
        }
    } else {
        // Overlays registered later take the pointer over the tip.
        crate::mouse::register_region(app, area, crate::mouse::MouseTarget::Loading);
        let mut folds = Folds {
            x: area.x,
            rows: Vec::new(),
        };
        for (index, (line, gap)) in lines.into_iter().enumerate() {
            let y = area.y + index as u16;
            f.render_widget(
                line,
                Rect {
                    y,
                    height: 1,
                    ..area
                },
            );
            if let Some(fold) = Fold::hung(gap, 0) {
                folds.rows.push((y, fold));
            }
        }
        app.view.loading_selection_folds = folds;
    }
    jump_to_bottom::draw(app, f, chat);
    area
}
