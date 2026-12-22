//! Markdown color roles stay readable and distinct on every built-in theme.

use ratatui::style::{Color, Modifier};
use vibe_rs::ui::theme;

fn luminance(color: Color) -> f64 {
    let Color::Rgb(r, g, b) = color else {
        panic!("expected an RGB color, got {color:?}");
    };
    let channel = |c: u8| {
        let c = c as f64 / 255.0;
        if c <= 0.03928 {
            c / 12.92
        } else {
            ((c + 0.055) / 1.055).powf(2.4)
        }
    };
    0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)
}

fn contrast(a: Color, b: Color) -> f64 {
    let (a, b) = (luminance(a), luminance(b));
    (a.max(b) + 0.05) / (a.min(b) + 0.05)
}

#[test]
fn truecolor_text_roles_meet_wcag_aa_contrast() {
    for name in theme::ALL
        .iter()
        .map(|t| t.name)
        .filter(|n| !n.starts_with("ansi"))
    {
        theme::set_active(name);
        let bg = theme::background();
        for (role, color) in [
            ("heading", theme::md_accent()),
            ("heading_sub", theme::md_heading_sub()),
            ("strong", theme::md_strong()),
            ("code", theme::md_code_inline()),
            ("link", theme::md_link()),
            ("list_marker", theme::md_list_marker()),
        ] {
            assert!(
                contrast(color, bg) >= 4.5,
                "{name} {role}: {:.2}",
                contrast(color, bg)
            );
        }
        assert_ne!(theme::md_strong(), theme::md_accent(), "{name}");
        assert_ne!(theme::md_heading_sub(), theme::md_accent(), "{name}");
        assert!(
            contrast(theme::md_keyline().fg.unwrap(), bg) >= 1.5,
            "{name} keyline"
        );
        assert_ne!(
            theme::md_keyline().fg,
            Some(theme::md_fence_border()),
            "{name}"
        );
    }
}

#[test]
fn answer_emphasis_preserves_typography_and_contrast_on_every_theme() {
    for t in theme::ALL {
        theme::set_active(t.name);
        let lines = vibe_rs::ui::markdown::render(
            "**bold** *italic* <u>underline</u> ~~deleted~~ ***both*** [**link**](https://example.com) *`code`*",
            80,
        );
        let style = |word: &str| {
            lines
                .iter()
                .flat_map(|line| &line.spans)
                .find(|span| span.content == word)
                .unwrap_or_else(|| panic!("missing {word} on {}", t.name))
                .style
        };
        for (word, modifier) in [
            ("bold", Modifier::BOLD),
            ("italic", Modifier::ITALIC),
            ("underline", Modifier::UNDERLINED),
            ("deleted", Modifier::CROSSED_OUT),
            ("both", Modifier::BOLD | Modifier::ITALIC),
            ("link", Modifier::BOLD | Modifier::UNDERLINED),
            ("code", Modifier::BOLD | Modifier::ITALIC),
        ] {
            let span = style(word);
            assert!(span.add_modifier.contains(modifier), "{} {word}", t.name);
            if !theme::is_ansi() {
                assert!(
                    contrast(span.fg.unwrap(), theme::background()) >= 4.5,
                    "{} {word}",
                    t.name
                );
            }
        }
        assert_eq!(style("bold").fg, Some(theme::md_strong()));
        assert_eq!(style("both").fg, style("bold").fg);
        assert_eq!(style("underline").fg, style("italic").fg);
        assert_ne!(style("italic").fg, Some(theme::foreground()));
        assert_eq!(style("deleted").fg, Some(theme::muted()));
        assert_eq!(style("link").fg, Some(theme::md_link()));
        assert_eq!(style("code").fg, Some(theme::md_code_inline()));
    }
}

#[test]
fn ansi_roles_follow_the_terminal_brightness() {
    theme::set_active("ansi-dark");
    assert_eq!(theme::md_accent(), Color::LightMagenta);
    assert_eq!(theme::md_heading_sub(), Color::Magenta);
    assert_eq!(theme::md_strong(), Color::Yellow);
    assert_eq!(theme::md_link(), Color::LightBlue);
    assert_eq!(theme::md_code_inline(), Color::Green);
    assert_eq!(theme::md_list_marker(), Color::Cyan);
    assert!(theme::md_keyline().add_modifier.contains(Modifier::DIM));

    theme::set_active("ansi-light");
    assert_eq!(theme::md_accent(), Color::Magenta);
    assert_eq!(theme::md_heading_sub(), Color::Blue);
    assert_eq!(theme::md_strong(), Color::Red);
    assert_eq!(theme::md_link(), Color::Blue);
    assert_eq!(theme::md_code_inline(), Color::Green);
    assert_eq!(theme::md_list_marker(), Color::Cyan);
    assert!(theme::md_keyline().add_modifier.contains(Modifier::DIM));
}

#[test]
fn headings_rank_by_style() {
    theme::set_active("textual-dark");
    let h1 = theme::md_heading(1);
    let h2 = theme::md_heading(2);
    assert!(h1
        .add_modifier
        .contains(Modifier::BOLD | Modifier::UNDERLINED));
    assert!(!h2.add_modifier.contains(Modifier::UNDERLINED));
    assert_eq!(h1.fg, h2.fg);
    assert_eq!(theme::md_heading(3).fg, Some(theme::md_heading_sub()));
    assert_ne!(theme::md_heading(3).fg, h2.fg);
    assert_eq!(theme::md_heading(4).fg, Some(theme::muted()));
    assert_eq!(theme::md_heading(6), theme::md_heading(4));
}

#[test]
fn list_markers_use_distinct_color_on_every_theme() {
    for t in theme::ALL {
        theme::set_active(t.name);
        let lines = vibe_rs::ui::markdown::render("- first item", 80);
        let bullet = lines
            .iter()
            .flat_map(|line| &line.spans)
            .find(|span| span.content.contains('•'))
            .unwrap_or_else(|| panic!("missing bullet on {}", t.name));
        assert_eq!(bullet.style.fg, Some(theme::md_list_marker()), "{}", t.name);
        assert_ne!(bullet.style.fg, Some(theme::foreground()), "{}", t.name);
    }
}

#[test]
fn highlighted_code_tokens_meet_wcag_aa_contrast() {
    let code = "import os\n@cache\nclass G:\n    def f(self, n: int = 2) -> str:\n        return f\"hi {n}\" if n else None\n";
    for name in theme::ALL
        .iter()
        .map(|t| t.name)
        .filter(|n| !n.starts_with("ansi"))
    {
        theme::set_active(name);
        let bg = theme::background();
        let lines = vibe_rs::ui::highlight::code(code, "python").unwrap();
        for span in lines
            .iter()
            .flatten()
            .filter(|s| !s.content.trim().is_empty())
        {
            let fg = span.style.fg.unwrap();
            assert!(
                contrast(fg, bg) >= 4.5,
                "{name} {:?}: {:.2}",
                span.content,
                contrast(fg, bg)
            );
        }
    }
}

#[test]
fn rust_strings_take_the_string_tint_on_truecolor_and_stay_plain_on_ansi() {
    let code = "fn f() { let s = \"a & u8\"; }";
    let string_fg = || {
        let lines = vibe_rs::ui::highlight::code(code, "rust").unwrap();
        let spans = &lines[0];
        let open = spans
            .iter()
            .position(|s| s.content.starts_with('"'))
            .unwrap();
        let close = open
            + spans[open..]
                .iter()
                .position(|s| s.content.ends_with('"'))
                .unwrap();
        let fgs: Vec<_> = spans[open..=close].iter().map(|s| s.style.fg).collect();
        assert!(fgs.windows(2).all(|w| w[0] == w[1]), "{fgs:?}");
        fgs[0]
    };
    theme::set_active("textual-dark");
    assert_ne!(string_fg(), Some(theme::code_plain()));
    theme::set_active("ansi-dark");
    assert_eq!(string_fg(), Some(theme::code_plain()));
}

#[test]
fn hovered_links_keep_their_color_over_a_readable_tint() {
    for name in theme::ALL
        .iter()
        .map(|t| t.name)
        .filter(|n| !n.starts_with("ansi"))
    {
        theme::set_active(name);
        let link = theme::md_link();
        let tint = theme::link_hover_bg(theme::background(), link);
        assert_ne!(tint, theme::background(), "{name}");
        assert!(
            contrast(link, tint) >= 3.0,
            "{name}: {:.2}",
            contrast(link, tint)
        );
    }
}

#[test]
fn emphasis_in_a_heading_keeps_the_heading_color() {
    for t in theme::ALL {
        theme::set_active(t.name);
        for (level, source) in [
            (3, "### Step *one* and <u>two</u>"),
            (4, "#### Note **bold** and ~~gone~~"),
        ] {
            let lines = vibe_rs::ui::markdown::render(source, 80);
            let heading = theme::md_heading(level).fg;
            for span in lines
                .iter()
                .flat_map(|line| &line.spans)
                .filter(|span| !span.content.trim().is_empty())
            {
                assert_eq!(span.style.fg, heading, "{} {:?}", t.name, span.content);
            }
        }
    }
}
