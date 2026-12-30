//! Semantic color bindings for both ANSI themes.

use ratatui::style::Color;
use vibe_rs::terminal_probe::{replace_palette, Palette};
use vibe_rs::ui::copy_light::gradient::gradient;
use vibe_rs::ui::theme;

#[test]
fn semantic_colors_match_theme_bindings() {
    theme::prepare_active("ansi-dark", "ansi-dark");
    assert_eq!(theme::chip_background(), Color::Black);
    assert_eq!(theme::selection_bg(), Color::LightBlue);
    assert_eq!(theme::selection_fg(), Color::Black);
    assert_eq!(
        theme::link_hover_bg(Color::Reset, Color::LightBlue),
        Color::Black
    );
    assert_eq!(theme::block_hover_bg(Color::Reset), Color::Black);
    assert_eq!(theme::user::band_bg(), Color::Black);
    assert_eq!(theme::user::nav_cursor_bg(Color::Reset), Color::DarkGray);
    assert_eq!(theme::block_hover_bg(Color::Black), Color::DarkGray);

    theme::prepare_active("ansi-light", "ansi-light");
    assert_eq!(theme::chip_background(), Color::Gray);
    assert_eq!(theme::selection_bg(), Color::Cyan);
    assert_eq!(theme::selection_fg(), Color::Black);
    assert_eq!(theme::link_hover_bg(Color::Reset, Color::Blue), Color::Gray);
    assert_eq!(theme::block_hover_bg(Color::Reset), Color::Gray);
    assert_eq!(theme::user::band_bg(), Color::Gray);
    assert_eq!(theme::user::nav_cursor_bg(Color::Reset), Color::DarkGray);
    assert_eq!(theme::block_hover_bg(Color::Gray), Color::DarkGray);

    theme::prepare_active("textual-dark", "textual-dark");
    let textual_dark_bg = Color::Rgb(0x12, 0x12, 0x12);
    assert_eq!(
        theme::block_hover_bg(textual_dark_bg),
        Color::Rgb(0x29, 0x29, 0x29)
    );

    for (name, expected) in [
        ("atom-one-dark", Color::Rgb(0x61, 0x68, 0x78)),
        ("atom-one-light", Color::Rgb(0xE1, 0xE1, 0xE1)),
        ("catppuccin-frappe", Color::Rgb(0x63, 0x69, 0x7F)),
        ("catppuccin-latte", Color::Rgb(0xE1, 0xE5, 0xEF)),
        ("catppuccin-macchiato", Color::Rgb(0x5A, 0x5E, 0x76)),
        ("catppuccin-mocha", Color::Rgb(0x56, 0x58, 0x6C)),
        ("dracula", Color::Rgb(0x41, 0x44, 0x53)),
        ("flexoki", Color::Rgb(0x38, 0x37, 0x36)),
        ("gruvbox", Color::Rgb(0x61, 0x5A, 0x56)),
        ("mistral-dark", Color::Rgb(0x51, 0x51, 0x66)),
        ("mistral-light", Color::Rgb(0xF1, 0xF1, 0xFD)),
        ("monokai", Color::Rgb(0x4F, 0x4E, 0x42)),
        ("nord", Color::Rgb(0x54, 0x5D, 0x70)),
        ("rose-pine", Color::Rgb(0x36, 0x32, 0x4B)),
        ("rose-pine-dawn", Color::Rgb(0xFF, 0xFE, 0xF6)),
        ("rose-pine-moon", Color::Rgb(0x4A, 0x45, 0x64)),
        ("solarized-dark", Color::Rgb(0x1D, 0x46, 0x53)),
        ("solarized-light", Color::Rgb(0xFF, 0xFD, 0xEA)),
        ("textual-dark", Color::Rgb(0x34, 0x3F, 0x49)),
        ("textual-light", Color::Rgb(0xE5, 0xE5, 0xE5)),
        ("tokyo-night", Color::Rgb(0x53, 0x59, 0x7A)),
    ] {
        theme::prepare_active(name, "ansi-dark");
        assert_eq!(theme::chip_background(), expected, "{name}");
    }
}

#[test]
fn a_missing_palette_disables_the_copy_light_on_both_ansi_themes() {
    for name in ["ansi-dark", "ansi-light"] {
        theme::prepare_active(name, name);
        assert_eq!(gradient(), None, "{name}");
    }
}

const REX_PALETTE: &[u8] = b"\x1b]4;0;rgb:1d/1f/21\x07\x1b]4;4;rgb:81/a2/be\x07\x1b]4;6;rgb:8a/be/b7\x07\x1b]4;12;rgb:7a/a6/da\x07";

#[test]
fn changing_theme_uses_its_own_selection_color_without_flashing_the_text() {
    std::env::set_var("COLORTERM", "truecolor");
    replace_palette(Palette::from_response(REX_PALETTE));
    for (name, selection, base) in [
        ("ansi-dark", Color::LightBlue, [122, 166, 218]),
        ("ansi-light", Color::Cyan, [138, 190, 183]),
    ] {
        theme::set_active(name);
        let light = gradient().unwrap();
        assert_eq!(theme::selection_fg(), Color::Black);
        assert_eq!(light.at(0.0), selection);
        assert_eq!(light.at(0.001), selection);
        let shades: std::collections::HashSet<_> = (1..=100)
            .map(|step| light.at(step as f32 / 100.0))
            .collect();
        assert!(shades.len() > 10, "{name}: {shades:?}");
        for shade in shades.into_iter().filter_map(theme::channels) {
            assert!(
                theme::oklab::luminance(shade) >= theme::oklab::luminance(base),
                "{name}: {shade:?}"
            );
        }
    }
}

#[test]
#[cfg(not(windows))]
fn a_palette_reply_does_not_make_a_256_color_terminal_truecolor() {
    std::env::remove_var("COLORTERM");
    replace_palette(Palette::from_response(REX_PALETTE));
    theme::set_active("ansi-light");
    assert_eq!(gradient(), None);
}
