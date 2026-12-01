//! Shared input-screen pieces: the labeled input card, the validation colors,
//! and the feedback row. Used by the custom-domain and API-key screens.

use ratatui::layout::Rect;
use ratatui::style::{Color, Modifier, Style};
use ratatui::widgets::{Block, Borders, Clear};
use ratatui::Frame;

use crate::setup::wizard::{OnboardingInput, ValidationState};
use crate::ui::theme;

/// The input-card border for a validation state.
pub(super) fn validation_border(validation: &ValidationState) -> Color {
    match validation {
        ValidationState::Valid => theme::success(),
        ValidationState::Invalid(_) => theme::error(),
        ValidationState::Warning(_) => theme::warning(),
        ValidationState::None => theme::fixed::ONBOARDING_CARD_BORDER,
    }
}

/// A feedback message wraps to the panel's content width, clipped to the rows the panel left it, with soft-wrap folds recorded.
pub(super) fn draw_validation_feedback(
    app: &mut crate::app::App,
    f: &mut Frame,
    area: Rect,
    validation: &ValidationState,
) {
    match validation {
        ValidationState::Valid if area.height > 0 => {
            let submit = [(crate::hints::key::ENTER, crate::hints::action::SUBMIT)];
            crate::ui::hint_line::draw(f, area, &submit);
        }
        ValidationState::Invalid(msg) => draw_wrapped(app, f, area, msg, theme::error()),
        ValidationState::Warning(msg) => draw_wrapped(app, f, area, msg, theme::warning()),
        _ => {}
    }
}

/// A feedback message wraps to the panel's content width, clipped to the rows left, recording wrap folds.
fn draw_wrapped(
    app: &mut crate::app::App,
    f: &mut Frame,
    area: Rect,
    msg: &str,
    color: ratatui::style::Color,
) {
    let style = Style::default().fg(color);
    app.view.bottom_app_selection_folds.x = area.x;
    for (offset, (line, gap)) in crate::selection::fold::wrap_hard(msg, area.width as usize)
        .iter()
        .take(area.height as usize)
        .enumerate()
    {
        let y = area.y + offset as u16;
        if let Some(fold) = crate::selection::Fold::hung(*gap, 0) {
            app.view.bottom_app_selection_folds.rows.push((y, fold));
        }
        f.buffer_mut().set_string(area.x, y, line, style);
    }
}

/// One labeled input card: a solid border, its title, the value or the
/// placeholder, and the cursor when the card is focused. `secure` masks the
/// value, so the caret covers a bullet.
pub(super) fn draw_input_card(
    f: &mut Frame,
    area: Rect,
    input: &OnboardingInput,
    focused: bool,
    title: &str,
    placeholder: &str,
    secure: bool,
) {
    f.render_widget(Clear, area);
    // `Clear` resets cells to the terminal default; the wizard screen is
    // theme-painted, so repaint the theme background like the other overlays.
    f.buffer_mut()
        .set_style(area, Style::default().bg(theme::background()));
    let border = validation_border(&input.validation);
    f.render_widget(
        Block::default()
            .borders(Borders::ALL)
            .border_style(Style::default().fg(border)),
        area,
    );
    f.buffer_mut().set_string(
        area.x + 2,
        area.y,
        format!(" {title} "),
        Style::default()
            .fg(theme::foreground())
            .add_modifier(Modifier::BOLD),
    );
    let (value, value_style) = if secure {
        (
            "\u{2022}".repeat(input.value.chars().count()),
            Style::default().fg(theme::foreground()),
        )
    } else if input.value.is_empty() {
        (placeholder.to_owned(), theme::muted_style())
    } else {
        (
            input.value.clone(),
            Style::default().fg(theme::foreground()),
        )
    };
    f.buffer_mut()
        .set_string(area.x + 3, area.y + 1, &value, value_style);
    if focused {
        // `cursor` is a UTF-8 byte offset (the composer's edit pipeline unit);
        // the caret column and glyph are per character, so convert first. The
        // glyph under the caret comes from the displayed string, so the caret
        // covers a placeholder character when the input is empty.
        let cursor = input.cursor.min(input.value.len());
        let char_index = input.value[..cursor].chars().count();
        let offset: u16 = char_index.try_into().unwrap_or(0);
        let under = value.chars().nth(char_index).unwrap_or(' ');
        draw_caret(f, area.x + 3 + offset, area.y + 1, under);
    }
}

/// The block caret over `under` (the glyph it covers, or a blank), shared by
/// the plain and masked input cards.
pub(super) fn draw_caret(f: &mut Frame, x: u16, y: u16, under: char) {
    f.buffer_mut()
        .set_string(x, y, under.to_string(), input_cursor_style());
}

fn input_cursor_style() -> Style {
    if theme::input_cursor_reverse() {
        theme::fixed::ansi_caret()
    } else {
        let color = theme::input_cursor_bg();
        Style::default().fg(color).bg(color)
    }
}
