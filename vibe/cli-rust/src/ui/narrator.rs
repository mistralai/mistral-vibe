//! The narrator status row in the loading area.

use std::time::Duration;

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::Frame;

use super::interrupt_keys::stop_narrator;
use super::theme;
use crate::app::App;
use crate::turn_summary::NarratorState;

/// The glyph shrinks until the clip starts playing.
pub const SHRINK_FRAMES: [char; 8] = ['█', '▇', '▆', '▅', '▄', '▃', '▂', '▁'];
/// Equalizer bars while the summary is spoken.
pub const BAR_FRAMES: [&str; 6] = ["▂▅▇", "▃▆▅", "▅▃▇", "▇▂▅", "▅▇▃", "▃▅▆"];
/// Delay between narrator animation frames.
pub const ANIMATION_INTERVAL: Duration = Duration::from_millis(150);

const STOP: &str = " to stop";

/// The animated marker and its label; all frames of a state share one width.
fn marker(app: &App) -> Option<(String, &'static str)> {
    let frame = app.narrator.frame;
    match app.narrator.state {
        NarratorState::Idle => None,
        NarratorState::Summarizing => Some((
            SHRINK_FRAMES[frame % SHRINK_FRAMES.len()].to_string(),
            " summarizing ",
        )),
        NarratorState::Speaking => Some((
            BAR_FRAMES[frame % BAR_FRAMES.len()].to_owned(),
            " speaking ",
        )),
    }
}

/// The row's width, sized by its content, so the loading-area split can
/// reserve it.
pub fn width(app: &App) -> u16 {
    marker(app).map_or(0, |(glyph, label)| {
        let stop = stop_narrator(app).map_or(0, |keys| keys.len() + STOP.len());
        (glyph.chars().count() + label.len() + stop) as u16
    })
}

pub fn draw(app: &App, f: &mut Frame, area: Rect) {
    if area.width == 0 || area.height < 2 {
        return;
    }
    let Some((glyph, label)) = marker(app) else {
        return;
    };
    // Same top padding as the loading spinner.
    let content = Rect {
        y: area.y + 1,
        height: 1,
        ..area
    };
    let key_style = Style::default()
        .fg(theme::primary())
        .add_modifier(Modifier::BOLD);
    let mut spans = vec![
        Span::styled(
            glyph,
            Style::default()
                .fg(theme::ORANGE)
                .add_modifier(Modifier::BOLD),
        ),
        Span::raw(label),
    ];
    if let Some(keys) = stop_narrator(app) {
        spans.push(Span::styled(keys, key_style));
        spans.push(Span::styled(
            STOP,
            Style::default().add_modifier(Modifier::DIM),
        ));
    }
    f.render_widget(Line::from(spans), content);
}
