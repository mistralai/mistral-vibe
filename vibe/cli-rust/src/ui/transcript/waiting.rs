//! The deferred slash command on the queue header: what it waits for, and its own header when no prompt is queued.

use ratatui::layout::Rect;
use ratatui::text::Line;
use ratatui::widgets::Paragraph;
use ratatui::Frame;

use super::entry;
use crate::app::{App, Status};
use crate::hints::Hint;

/// The gap and the row of the header a deferred command waits under when no prompt is queued.
const HEADER_ROWS: u16 = 2;
const HEADER_LABEL: &str = "Waiting";

/// The header's note for the deferred slash command: what runs before it. A side-channel
/// command waits only for startup or a compaction; any other waits for turns and queued prompts too.
pub(super) fn note(app: &App) -> Option<String> {
    let value = crate::commands::waiting::next_command(app)?;
    let typed = value.split_whitespace().next()?;
    let side_channel = crate::commands::parse(value).is_some_and(crate::commands::is_side_channel);
    let starting = matches!(app.session.status, Status::Starting);
    // The startup page holds the queued and positional prompts: `apply_ready` replays the command before them.
    let held = starting
        && matches!(
            app.session.startup_resume,
            crate::cli::StartupResume::Picker
        );
    let positional = starting
        && !held
        && app
            .session
            .initial_prompt
            .as_deref()
            .is_some_and(|p| !p.is_empty());
    let ahead = if crate::operation::compacting(app) {
        Some("the compaction")
    } else if side_channel {
        None
    } else if !held && queues_prompts(app) {
        Some("these")
    } else if positional {
        Some("your prompt")
    } else if crate::commands::gate::goal_running(app) {
        Some("the goal")
    } else if matches!(app.session.status, Status::Generating { .. }) {
        Some("this turn")
    } else {
        None
    };
    Some(match (ahead, starting) {
        (Some(ahead), true) => format!("{typed} runs after {ahead}, once Vibe has started"),
        (Some(ahead), false) => format!("{typed} runs after {ahead}"),
        (None, true) => format!("{typed} runs once Vibe has started"),
        (None, false) => format!("{typed} runs next"),
    })
}

/// Whether a queued prompt or `/compact` shows in the transcript, carrying the queue header.
pub(super) fn queues_prompts(app: &App) -> bool {
    crate::commands::compact_queue::is_queued(app)
        || app
            .queue
            .items
            .iter()
            .any(|item| app.view.transcript.is_pending(&item.message_id))
}

/// Paint the `Waiting` header at the bottom of `area`, left of `gutter`; returns the area above it.
pub(super) fn draw_header(
    f: &mut Frame,
    area: Rect,
    gutter: u16,
    note: &str,
    paused: bool,
    hints: &[Hint],
) -> Rect {
    let rows = HEADER_ROWS.min(area.height);
    let header = Rect {
        y: area.bottom() - rows,
        height: rows,
        width: area.width.saturating_sub(gutter),
        ..area
    };
    let line = entry::queue_header_line(header.width, HEADER_LABEL, Some(note), paused, hints);
    // A transcript shorter than the header keeps its row and drops the gap above it.
    let mut lines = vec![Line::default(), line];
    lines.drain(..lines.len() - usize::from(rows));
    f.render_widget(Paragraph::new(lines), header);
    Rect {
        height: area.height - rows,
        ..area
    }
}
