//! `/usage` bottom app: the Vibe plan's gauge, reset date and pay-as-you-go, then the agent statistics.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::Paragraph;
use ratatui::Frame;

use super::bottom_bar_parts::spans;
use super::footer_gauge::{bar, usage_tone, Usage};
use super::theme::on_bg;
use super::{bottom_app, hint_line};
use crate::app::App;
use crate::hints;
use crate::usage_app::{self, Stat};
use crate::utils::text::{format_compact_count, thousands, wrap_hard};

const CLOSE_HINTS: &[hints::Hint] = &[hints::CLOSE];
/// Box rows: border, three plan rows, blank, statistics title, six statistics, blank, hint, border.
const BOX_HEIGHT: u16 = 15;
/// The plan's week adds its gauge and its note.
const WINDOW_ROWS: u16 = 2;
/// The label column before each gauge once the plan has a week: `Month`, `Week`.
const GAUGE_LABEL_WIDTH: usize = 9;
/// The statistics' label column.
const LABEL_WIDTH: usize = 27;
/// The plan gauge never grows past this many cells.
const MAX_BAR_CELLS: u16 = 40;

/// Draw the whole screen with the usage app replacing the input box.
pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let windows = usage_app::account(app).map_or(0, |account| usage_app::windows(account).len());
    let box_height = BOX_HEIGHT + WINDOW_ROWS * windows as u16;
    let height = box_height.min(area.height.saturating_sub(2)).max(5);
    bottom_app::draw(app, f, area, height, bottom_app::Kind::Usage, draw_box);
}

fn strong() -> Style {
    on_bg::text().add_modifier(Modifier::BOLD)
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect) {
    super::popup_box::frame(f, area, on_bg::popup_border());
    let inner = bottom_app::content(area);
    if inner.height < 3 || inner.width < 10 {
        return;
    }
    let hint_y = inner.bottom() - 1;
    hint_line::draw_above(f, inner.x, hint_y, inner.width, CLOSE_HINTS);
    let rows = plan_rows(app, inner.width)
        .into_iter()
        .chain([Line::default(), title("Agent Statistics", None)])
        .chain(usage_app::agent_statistics(app).map(stat_row));
    for (y, row) in (inner.y..hint_y.saturating_sub(1)).zip(rows) {
        let rect = Rect {
            y,
            height: 1,
            ..inner
        };
        f.render_widget(Paragraph::new(row).style(on_bg::plain()), rect);
    }
}

fn title(text: &'static str, detail: Option<String>) -> Line<'static> {
    let detail = detail.map(|detail| Span::styled(format!("  {detail}"), on_bg::muted()));
    Line::from_iter(
        [Some(Span::styled(text, on_bg::title())), detail]
            .into_iter()
            .flatten(),
    )
}

/// The title with the plan, then the month's gauge and its note, or why there is none; then
/// the week's gauge and note.
fn plan_rows(app: &App, width: u16) -> Vec<Line<'static>> {
    let account = usage_app::account(app);
    let plan = account.and_then(crate::post_ready::plan_title);
    let muted = |text: &str| Line::styled(text.to_owned(), on_bg::muted());
    let head = title("Vibe plan", plan);
    let Some(account) = account else {
        let [first, second] = two_rows(usage_app::pending_text(app), width);
        return vec![head, first, second];
    };
    let Some(usage) = crate::usage_gauge::usage(account) else {
        let [first, second] = two_rows(usage_app::no_budget_reason(account), width);
        return vec![head, first, second];
    };
    let windows = usage_app::windows(account);
    // Labels only once there is more than the month to tell apart.
    let label = |text: &str| (!windows.is_empty()).then(|| text.to_owned());
    let mut rows = vec![
        head,
        gauge_row(label("Month"), usage, width),
        muted(&usage_app::budget_note(account)),
    ];
    for window in &windows {
        let window_usage = Usage {
            percent: window.percent,
            payg: usage.payg,
        };
        rows.push(gauge_row(label(&window.label), window_usage, width));
        rows.push(muted(&window.note));
    }
    rows
}

/// `Week     ████████        70% used`: the label when there is one, the gauge, the percentage.
fn gauge_row(label: Option<String>, usage: Usage, width: u16) -> Line<'static> {
    let label_width = label.as_ref().map_or(0, |_| GAUGE_LABEL_WIDTH);
    let cells = (width as usize)
        .saturating_sub(12 + label_width)
        .min(MAX_BAR_CELLS as usize);
    let (gauge, _) = bar(usage.percent, cells);
    let mut row: Vec<Span<'static>> = label
        .map(|label| Span::styled(format!("{label:<GAUGE_LABEL_WIDTH$}"), on_bg::text()))
        .into_iter()
        .collect();
    row.extend(spans(vec![(gauge, usage_tone(usage))]));
    row.push(Span::styled(
        format!("  {}%", usage.percent.max(0.0).floor() as u64),
        strong(),
    ));
    row.push(Span::styled(" used", on_bg::muted()));
    Line::from(row)
}

/// Muted `text` wrapped over the two rows a gauge would take.
fn two_rows(text: &str, width: u16) -> [Line<'static>; 2] {
    let mut rows = wrap_hard(text, width.into())
        .into_iter()
        .map(|row| Line::styled(row, on_bg::muted()));
    [(); 2].map(|()| rows.next().unwrap_or_default())
}

/// `Session Prompt Tokens      12.3k (12,345), including 2k cached`, or the cost.
fn stat_row((label, stat): (&'static str, Stat)) -> Line<'static> {
    let mut row = vec![Span::styled(
        format!("{label:<LABEL_WIDTH$}"),
        on_bg::text(),
    )];
    match stat {
        Stat::Cost(cost) => row.push(Span::styled(format!("${cost:.4}"), strong())),
        Stat::Count { tokens, cached } => {
            row.push(Span::styled(format_compact_count(tokens), strong()));
            if tokens >= 1_000 {
                row.push(Span::styled(
                    format!(" ({})", thousands(tokens)),
                    on_bg::muted(),
                ));
            }
            if cached > 0 {
                let cached = format_compact_count(cached);
                row.push(Span::styled(
                    format!(", including {cached} cached"),
                    on_bg::muted(),
                ));
            }
        }
    }
    Line::from(row)
}
