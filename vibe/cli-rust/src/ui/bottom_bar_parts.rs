//! The bottom bar's styled parts: each tone's style, and where its links land.

use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::text::{Line, Span};

use super::bottom_bar::{BarLink, BarLinkAction};
use super::footer_fit::{Form, Tone, GAUGE_SEP};
use super::theme;

/// The `← sessions · ` hint leading the footer cwd when Left opens Sessions.
pub fn sessions_hint() -> Vec<Span<'static>> {
    let mut spans =
        super::hint_line::spans(&[(crate::hints::key::LEFT, crate::hints::action::SESSIONS)]);
    spans.push(Span::styled(GAUGE_SEP, theme::muted_style()));
    spans
}

pub fn spans(form: Form) -> Vec<Span<'static>> {
    form.into_iter()
        .map(|(text, tone)| Span::styled(text, style(tone)))
        .collect()
}

fn style(tone: Tone) -> Style {
    match tone {
        Tone::Muted => theme::muted_style(),
        Tone::Text => theme::text(theme::foreground()),
        Tone::Gauge => gauge(theme::gauge_fill()),
        Tone::GaugeWarn => gauge(theme::warning()),
        Tone::GaugeAlarm => gauge(theme::error()),
    }
}

fn gauge(fill: ratatui::style::Color) -> Style {
    theme::text(fill).bg(theme::gauge_track())
}

/// Each link's screen area in a bar drawn at `area`, from its `(from, to)` span range in `left`.
pub fn link_areas(
    left: &Line,
    area: Rect,
    links: Vec<(usize, usize, BarLinkAction, bool)>,
) -> Vec<BarLink> {
    let x_at =
        |span: usize| area.x + left.spans[..span].iter().map(Span::width).sum::<usize>() as u16;
    links
        .into_iter()
        .map(|(from, to, action, icon)| {
            let x = x_at(from);
            // Many fonts draw the copy icon over the blank cell after it, so that cell clicks too.
            let width = x_at(to) - x + u16::from(icon);
            BarLink {
                area: Rect {
                    x,
                    width: width.min(area.right().saturating_sub(x)),
                    height: 1,
                    ..area
                },
                action,
            }
        })
        .collect()
}
