//! One `/pr` row: state dot, number, title and colored status.

use ratatui::style::Color;
use ratatui::text::Span;
use unicode_width::UnicodeWidthStr;

use super::{list_cursor, theme};
use crate::artifacts;
use crate::server::{PrState, PublicSessionArtifact};
use crate::utils::text::ellipsize;

const DOT: &str = "● ";
/// Marks a PR that needs action, in the rail chip and the window row.
pub const FAILED: &str = "✗";
const GAP: usize = 2;

/// The row's state: an unsynced or unknown state reads as open.
pub fn state(pr: &PublicSessionArtifact) -> PrState {
    match artifacts::state(pr) {
        Some(PrState::Unknown) | None => PrState::Open,
        Some(state) => state,
    }
}

pub fn word(state: PrState) -> &'static str {
    match state {
        PrState::Open | PrState::Unknown => "open",
        PrState::Draft => "draft",
        PrState::Queued => "queued",
        PrState::Merged => "merged",
        PrState::Closed => "closed",
    }
}

/// The state word, then ` · ✗ CI failing` or ` · mergeable` for an open PR with a synced status.
fn parts(pr: &PublicSessionArtifact) -> (&'static str, String) {
    let state = state(pr);
    let detail = match (state, artifacts::status_label(pr)) {
        (PrState::Open, Some(status)) if artifacts::needs_action(pr) => {
            format!(" · {FAILED} {status}")
        }
        (PrState::Open, Some(status)) => format!(" · {status}"),
        _ => String::new(),
    };
    (word(state), detail)
}

/// `open · ✗ CI failing`, `merged`: the row's status column in full.
pub fn status(pr: &PublicSessionArtifact) -> String {
    let (word, detail) = parts(pr);
    format!("{word}{detail}")
}

/// GitHub's colors, shared by the rail chip's dot and the window row: open green, draft grey, queued yellow, merged purple, closed red.
pub fn color(pr: &PublicSessionArtifact) -> Color {
    match state(pr) {
        PrState::Open | PrState::Unknown => theme::text_success(),
        PrState::Draft => theme::muted(),
        PrState::Queued => theme::text_warning(),
        PrState::Merged => theme::merged(),
        PrState::Closed => theme::text_error(),
    }
}

/// The number, title and status column widths shared by every row.
#[derive(Clone, Copy, Debug)]
pub struct Columns {
    number: usize,
    title: usize,
    status: usize,
}

impl Columns {
    /// The widths fitting every row of `prs` in `max` cells, the title shrinking first, then the status.
    pub fn fit(prs: &[&PublicSessionArtifact], max: usize) -> Self {
        let widest = |text: fn(&PublicSessionArtifact) -> String| {
            prs.iter().map(|pr| text(pr).width()).max().unwrap_or(0)
        };
        let number = widest(artifacts::short_label);
        let room = max.saturating_sub(DOT.width() + number + 2 * GAP);
        let status = widest(status).min(room);
        let title = widest(title).min(room - status);
        Self {
            number,
            title,
            status,
        }
    }
}

fn title(pr: &PublicSessionArtifact) -> String {
    pr.display_title.clone().unwrap_or_default()
}

fn pad(text: String, width: usize) -> String {
    let fill = width.saturating_sub(text.width());
    format!("{text}{}", " ".repeat(fill))
}

/// `● #124  Rework the footer  open · ✗ CI failing`, on the list cursor bar when highlighted.
pub fn spans(
    pr: &PublicSessionArtifact,
    columns: Columns,
    highlighted: bool,
) -> Vec<Span<'static>> {
    let (base, dim) = list_cursor::styles(highlighted);
    let color = color(pr);
    let title = ellipsize(&title(pr), columns.title);
    // The state word takes the dot's color; a status needing action is red after it.
    let (word, detail) = parts(pr);
    let detail = ellipsize(&detail, columns.status.saturating_sub(word.width()));
    let word = ellipsize(word, columns.status);
    let detail_color = match artifacts::needs_action(pr) {
        true => list_cursor::accent(base, theme::text_error()),
        false => base,
    };
    vec![
        // The dot keeps its color on the cursor bar too, so the highlighted row still shows its state.
        Span::styled(DOT, base.fg(color)),
        Span::styled(pad(artifacts::short_label(pr), columns.number + GAP), dim),
        Span::styled(pad(title, columns.title + GAP), base),
        Span::styled(word, list_cursor::accent(base, color)),
        Span::styled(detail, detail_color),
    ]
}
