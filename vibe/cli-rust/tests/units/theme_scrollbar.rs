//! Every truecolor theme's scrollbar thumb stands at least 3:1 against its background and 2:1 against its surface.

use ratatui::style::Color;
use vibe_rs::ui::theme::ALL;

/// WCAG contrast ratio between two RGB colors; `None` when either is not RGB.
fn contrast(a: Color, b: Color) -> Option<f32> {
    let (Color::Rgb(r1, g1, b1), Color::Rgb(r2, g2, b2)) = (a, b) else {
        return None;
    };
    let channel = |c: u8| {
        let c = f32::from(c) / 255.0;
        if c <= 0.03928 {
            c / 12.92
        } else {
            ((c + 0.055) / 1.055).powf(2.4)
        }
    };
    let luminance =
        |r: u8, g: u8, b: u8| 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
    let (l1, l2) = (luminance(r1, g1, b1), luminance(r2, g2, b2));
    Some((l1.max(l2) + 0.05) / (l1.min(l2) + 0.05))
}

#[test]
fn scrollbar_thumbs_stand_out_from_their_background() {
    for theme in ALL {
        // The ANSI themes leave their colors to the terminal.
        if theme.background == Color::Reset {
            continue;
        }
        let on_background = contrast(theme.scrollbar, theme.background).expect("RGB theme");
        let on_surface = contrast(theme.scrollbar, theme.surface).expect("RGB theme");
        assert!(on_background >= 3.0, "{}: {on_background}", theme.name);
        assert!(on_surface >= 2.0, "{}: {on_surface}", theme.name);
    }
}
