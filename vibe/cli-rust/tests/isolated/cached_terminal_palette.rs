//! A refresh publishes a new palette, never a mix of terminals or probe generations.

use vibe_rs::terminal_probe::{palette, palette_color, replace_palette, Palette};

#[test]
fn a_partial_refresh_replaces_the_snapshot_instead_of_inheriting_missing_colors() {
    replace_palette(Palette::from_response(
        b"\x1b]4;4;rgb:f/0/0\x07\x1b]4;6;rgb:0/f/0\x07",
    ));
    let before = palette();
    replace_palette(Palette::from_response(b"\x1b]4;4;rgb:0/0/f\x1b\\"));

    assert_eq!(palette_color(4), Some([0, 0, 255]));
    assert_eq!(palette_color(6), None);
    assert_eq!(before.color(4), Some([255, 0, 0]));
    assert_eq!(before.color(6), Some([0, 255, 0]));
}
