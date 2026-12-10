//! The update prompt's frames.

use ratatui::layout::Rect;
use ratatui::style::{Modifier, Style};
use ratatui::text::{Line, Span};
use ratatui::widgets::{Block, Padding, Paragraph};

use super::{progress_view, UpdateChoice, UpdatePromptState};
use crate::hints::{self, action, key};
use crate::ui::banner::petit_chat::PetitChat;
use crate::ui::{hint_line, list_cursor, theme};
use crate::update_notifier::progress::UpdateProgress;

const TITLE: &str = "A new Vibe release is available";
const HELP: &[hints::Hint] = &[(key::LEFT_RIGHT, action::NAVIGATE), hints::SELECT];
/// Gap between the two option spans.
const OPTION_GAP: &str = "    ";
/// The updating dialog's rows with the cat, border and padding included; a shorter terminal drops the cat.
const UPDATING_ROWS: u16 = 16;

pub fn draw<B: ratatui::backend::Backend>(
    terminal: &mut ratatui::Terminal<B>,
    state: &UpdatePromptState,
    chat: &mut PetitChat,
    progress: &UpdateProgress,
) {
    let _ = terminal.draw(|frame| {
        let area = frame.area();
        frame.buffer_mut().set_style(area, theme::screen_style());
        // `#update-dialog`: square `$border-blurred`, transparent inside,
        // padding 1 vertical / 5 horizontal.
        let dialog = centered(area, state.updating);
        let block = Block::bordered()
            .border_style(Style::default().fg(theme::border_blurred()))
            .padding(Padding::new(5, 5, 1, 1));
        let inner = block.inner(dialog);
        frame.render_widget(block, dialog);
        let mut lines = vec![title(), version_line(state), Line::from("").centered()];
        if state.updating {
            // While updating, the spinner replaces the options and help.
            // The grid is newline-joined rows; ratatui drops a `\n` inside one
            // `Line`, so each row needs its own.
            if area.height >= UPDATING_ROWS {
                lines.extend(chat.render().lines().map(|row| {
                    Line::from(Span::styled(
                        row.to_owned(),
                        theme::text(theme::foreground()),
                    ))
                    .centered()
                }));
                lines.push(Line::from("").centered());
            }
            lines.extend(progress_view::lines(progress, inner.width));
        } else {
            lines.push(options(state));
            lines.push(Line::from("").centered());
            lines.extend(
                hint_line::lines(HELP, inner.width)
                    .into_iter()
                    .map(Line::centered),
            );
        }
        frame.render_widget(Paragraph::new(lines).centered(), inner);
    });
}

/// A dialog-sized centered rect, at most 70 wide, of `UPDATING_ROWS` while updating and 11 for the options.
fn centered(area: Rect, updating: bool) -> Rect {
    let width = 70.min(area.width);
    let content_rows = if updating { UPDATING_ROWS } else { 11 };
    let height = content_rows.min(area.height);
    Rect {
        x: area.x + (area.width - width) / 2,
        y: area.y + area.height.saturating_sub(height) / 2,
        width,
        height,
    }
}

fn title() -> Line<'static> {
    Line::from(Span::styled(
        TITLE,
        Style::default()
            .fg(theme::primary())
            .add_modifier(Modifier::BOLD),
    ))
    .centered()
}

fn version_line(state: &UpdatePromptState) -> Line<'static> {
    Line::from(Span::styled(
        format!("{} → {}", state.current_version, state.latest_version),
        theme::text(theme::foreground()),
    ))
    .centered()
}

/// The two options on one row, the selected one on the list-cursor bar.
fn options(state: &UpdatePromptState) -> Line<'static> {
    let mut spans = Vec::new();
    for (index, choice) in state.choices().into_iter().enumerate() {
        if index > 0 {
            spans.push(Span::raw(OPTION_GAP));
        }
        spans.push(option_span(choice, state));
    }
    Line::from(spans).centered()
}

/// One option as a padded chip, styled as the cursor bar when selected.
pub fn option_span(choice: UpdateChoice, state: &UpdatePromptState) -> Span<'static> {
    let text = format!(" {} ", choice.label(state.mode));
    match choice == state.selected {
        true => Span::styled(text, list_cursor::style()),
        false => Span::styled(text, theme::text(theme::foreground())),
    }
}
