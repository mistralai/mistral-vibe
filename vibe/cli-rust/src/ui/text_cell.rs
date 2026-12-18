//! The composer's caret and selection look for one cell of text, shared by every editable box.

use ratatui::style::{Color, Modifier, Style};

use super::theme;

/// `base` with the caret block on it, the selection's reverse video, or both.
pub fn style(base: Style, on_caret: bool, selected: bool) -> Style {
    if !on_caret {
        return match selected {
            true => base.add_modifier(Modifier::REVERSED),
            false => base,
        };
    }
    // A solid $input-cursor-background cell, or reverse video for ansi themes (terminal-default background).
    let reverse = theme::input_cursor_reverse();
    let block = match reverse {
        true => Style::default()
            .fg(Color::Reset)
            .bg(theme::input_cursor_bg())
            .add_modifier(Modifier::REVERSED),
        false => Style::default()
            .fg(theme::foreground())
            .bg(theme::input_cursor_bg()),
    };
    match reverse && selected {
        true => block
            .fg(theme::primary())
            .add_modifier(Modifier::BOLD | Modifier::UNDERLINED),
        false => block,
    }
}
