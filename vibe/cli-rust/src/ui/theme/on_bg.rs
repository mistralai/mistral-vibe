//! Style chains many screens share over the app background.

use ratatui::style::{Modifier, Style};

use super::{background, border_style, foreground, muted_style, primary};

/// The app background alone.
pub fn plain() -> Style {
    Style::default().bg(background())
}

/// Muted labels over the app background.
pub fn muted() -> Style {
    muted_style().bg(background())
}

/// Foreground text over the app background, never inheriting a dim.
pub fn text() -> Style {
    super::text(foreground()).bg(background())
}

/// Box borders over the app background.
pub fn border() -> Style {
    border_style().bg(background())
}

/// The popup border color over the app background, without the ANSI dim of `border`.
pub fn popup_border() -> Style {
    plain().fg(super::popup_border())
}

/// A box title: bold primary over the app background.
pub fn title() -> Style {
    plain().fg(primary()).add_modifier(Modifier::BOLD)
}
