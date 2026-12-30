//! Colors for the user message band and the navigation cursor that must stand apart from it.

use ratatui::style::Color;

use super::{ansi_background, auto_contrast, blend, block_hover_bg, is_ansi, is_dark};

/// The gray behind a user message: a step fainter than the navigation cursor, `$ansi-background` on ANSI themes.
pub fn band_bg() -> Color {
    match is_ansi() {
        true => ansi_background(),
        false => blend(super::background(), auto_contrast(), band_alpha()),
    }
}

/// Navigation mode's cursor over `base`: the block hover, a step above a user message's band; bright black on ANSI themes.
pub fn nav_cursor_bg(base: Color) -> Color {
    match is_ansi() {
        true => Color::DarkGray,
        false => block_hover_bg(base),
    }
}

/// How far the band moves the background toward the contrast text, under the cursor's 10%.
fn band_alpha() -> f32 {
    if is_dark() {
        0.06
    } else {
        0.05
    }
}
