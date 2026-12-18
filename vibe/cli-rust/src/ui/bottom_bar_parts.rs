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
        Tone::Gauge => gauge(theme::gauge_fill()),
        Tone::GaugeWarn => gauge(theme::warning()),
        Tone::GaugeAlarm => gauge(theme::error()),
    }
}

fn gauge(fill: ratatui::style::Color) -> Style {
    theme::text(fill).bg(theme::gauge_track())
}

/// The cells a `(from, to)` span range of a line drawn from `x` on `area`'s row covers; empty for `None`.
pub fn span_area(spans: &[Span], x: u16, area: Rect, range: Option<(usize, usize)>) -> Rect {
    let Some((from, to)) = range else {
        return Rect::default();
    };
    let x_at = |span: usize| {
        let x = x + spans[..span].iter().map(Span::width).sum::<usize>() as u16;
        x.min(area.right())
    };
    Rect {
        x: x_at(from),
        width: x_at(to) - x_at(from),
        height: 1,
        ..area
    }
}

/// Each link's screen area in a bar drawn at `area`, from its `(from, to)` span range in `left`.
pub fn link_areas(
    left: &Line,
    area: Rect,
    links: Vec<(usize, usize, BarLinkAction)>,
) -> Vec<BarLink> {
    let x_at =
        |span: usize| area.x + left.spans[..span].iter().map(Span::width).sum::<usize>() as u16;
    links
        .into_iter()
        .map(|(from, to, action)| {
            let x = x_at(from);
            BarLink {
                area: Rect {
                    x,
                    width: (x_at(to) - x).min(area.right().saturating_sub(x)),
                    height: 1,
                    ..area
                },
                action,
            }
        })
        .collect()
}
