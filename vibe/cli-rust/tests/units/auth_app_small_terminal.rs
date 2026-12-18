//! Regression (VIBE-7540): the sign-in box clipped by a short terminal paints only inside its border.

use crossterm::event::MouseEventKind;
use ratatui::backend::TestBackend;
use ratatui::Terminal;
use vibe_rs::app::App;

fn signing_in() -> App {
    let mut app = App::default();
    app.mcp_oauth.open = true;
    app.mcp_oauth.server_name = "weather".to_owned();
    app.mcp_oauth.auth_url = Some(format!("https://auth.example.com/?{}", "x".repeat(300)));
    app.mcp_oauth.auth_url_visible = true;
    app
}

#[test]
fn a_clipped_sign_in_box_keeps_its_bottom_border() {
    let mut app = signing_in();
    for width in [12, 69, 120] {
        for height in 1..=40 {
            let mut terminal = Terminal::new(TestBackend::new(width, height)).expect("terminal");
            terminal
                .draw(|frame| vibe_rs::ui::draw(&mut app, frame))
                .expect("draw");
            let Some((_, area)) = app.view.bottom_app else {
                continue;
            };
            if area.height < 5 {
                continue;
            }
            let buffer = terminal.backend().buffer();
            let border = area.bottom() - 1;
            assert!(
                (area.x + 1..area.right() - 1).all(|x| buffer[(x, border)].symbol() == "─"),
                "{width}x{height}: {buffer:?}"
            );
        }
    }
}

#[test]
fn a_clipped_sign_in_box_scrolls_the_selected_option_into_view() {
    let mut app = signing_in();
    app.mcp_oauth.list.select(2);
    let sizes = [30, 69]
        .into_iter()
        .flat_map(|width| (1..=40).map(move |h| (width, h)));
    for (width, height) in sizes {
        let mut terminal = Terminal::new(TestBackend::new(width, height)).expect("terminal");
        terminal
            .draw(|frame| vibe_rs::ui::draw(&mut app, frame))
            .expect("draw");
        let Some((_, area)) = app.view.bottom_app else {
            continue;
        };
        if area.height < 5 {
            continue;
        }
        let buffer = terminal.backend().buffer();
        let text: String = (area.y..area.bottom())
            .map(|y| {
                (area.x..area.right())
                    .map(|x| buffer[(x, y)].symbol())
                    .collect::<String>()
                    + "\n"
            })
            .collect();
        // The help comes first, then the selected option, as rows allow.
        if area.height >= 8 {
            assert!(text.contains("Esc"), "{width}x{height}:\n{text}");
        }
        if area.height >= 9 {
            assert!(
                text.contains("Manually show the URL"),
                "{width}x{height}:\n{text}"
            );
        }
    }
}

#[test]
fn the_wheel_scrolls_a_clipped_sign_in_list_up_to_its_leading_lines() {
    let mut app = signing_in();
    let visible = |app: &App| {
        (0..3)
            .filter(|&option| app.mcp_oauth.list.rows_of(option).next().is_some())
            .count()
    };
    let height = (10..40)
        .find(|&height| {
            let mut terminal = Terminal::new(TestBackend::new(69, height)).expect("terminal");
            terminal
                .draw(|frame| vibe_rs::ui::draw(&mut app, frame))
                .expect("draw");
            (1..3).contains(&visible(&app))
        })
        .expect("a height that shows part of the list");
    let row = app
        .mcp_oauth
        .list
        .rows_of(0)
        .next()
        .expect("the first option");

    // The highlight keeps the first option in view, below the list's leading lines.
    let before = app.mcp_oauth.list.scroll();
    assert!(before > 0, "height {height}");
    let wheel = crate::support::mouse(MouseEventKind::ScrollUp, row.x, row.y);
    vibe_rs::mouse::route(&mut app, wheel);
    assert!(app.mcp_oauth.list.scroll() < before, "height {height}");
}

#[test]
fn only_a_cut_sign_in_url_ends_on_an_ellipsis() {
    let mut app = signing_in();
    let url = app.mcp_oauth.auth_url.clone().expect("a URL");
    let (mut whole_seen, mut cut_seen) = (false, false);
    for height in 1..=40 {
        let mut terminal = Terminal::new(TestBackend::new(69, height)).expect("terminal");
        terminal
            .draw(|frame| vibe_rs::ui::draw(&mut app, frame))
            .expect("draw");
        let Some((_, area)) = app.view.bottom_app else {
            continue;
        };
        let buffer = terminal.backend().buffer();
        let text: String = (area.y..area.bottom())
            .map(|y| {
                (area.x..area.right())
                    .map(|x| buffer[(x, y)].symbol())
                    .collect::<String>()
                    + "\n"
            })
            .collect();
        let flat: String = text
            .chars()
            .filter(|c| !c.is_whitespace() && !"│┌┐└┘─█".contains(*c))
            .collect();
        let whole = flat.contains(&url);
        let cut = !whole && flat.contains("https://auth.example.com");
        assert_eq!(text.contains('…'), cut, "height {height}:\n{text}");
        whole_seen |= whole;
        cut_seen |= cut;
    }
    assert!(whole_seen && cut_seen);
}
