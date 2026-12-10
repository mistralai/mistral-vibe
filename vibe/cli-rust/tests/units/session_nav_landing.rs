//! Ctrl+X lands on the newest item on screen without scrolling, and on the nearest one when none shows.

use crossterm::event::KeyCode;
use serde_json::Value;
use vibe_rs::app::App;
use vibe_rs::session_nav::{self, Kind};

use crate::session_nav_support::{conversation, cursor, navigate};
use crate::support::{ctrl, message, press, redraw, render, row, send_key};

/// `count` turns, each a prompt and a six-paragraph answer.
fn turns(count: usize) -> Vec<Value> {
    (1..=count)
        .flat_map(|turn| {
            let answer = (1..=6)
                .map(|line| format!("answer{turn}-{line}"))
                .collect::<Vec<_>>()
                .join("\n\n");
            let prompt = format!("prompt{turn}");
            [
                message(&format!("u{turn}"), "user", &prompt),
                message(&format!("a{turn}"), "assistant", &answer),
            ]
        })
        .collect()
}

fn scroll_up(app: &mut App, rows: u16) {
    app.view.scroll = rows;
    app.view.scroll_target = rows;
}

fn screen(app: &mut App, height: u16) -> String {
    let buffer = render(80, height, |frame| app.draw(frame));
    let rows: Vec<String> = (0..height).map(|y| row(&buffer, y)).collect();
    rows.join("\n")
}

#[test]
fn scrolled_up_ctrl_x_lands_on_the_newest_item_on_screen_and_keeps_the_view() {
    let mut app = conversation(turns(6), false);
    scroll_up(&mut app, 30);
    redraw(&mut app);
    navigate(&mut app);
    assert_eq!(cursor(&app), Some(("a4".into(), Kind::Assistant)));
    assert_eq!(app.view.scroll, 30, "the view stays where it was");
}

#[test]
fn ctrl_x_during_a_glide_lands_where_the_glide_was_going() {
    for (from, to, landed) in [(30, 0, "a6"), (0, 30, "a4")] {
        let mut app = conversation(turns(6), false);
        scroll_up(&mut app, from);
        redraw(&mut app);
        app.view.scroll_target = to;
        navigate(&mut app);
        assert_eq!(cursor(&app), Some((landed.into(), Kind::Assistant)));
        assert_eq!(
            (app.view.scroll, app.view.scroll_target),
            (to, to),
            "the glide from {from} ends at {to}, so the landing stays on screen"
        );
    }
}

#[test]
fn up_from_the_input_box_lands_on_the_newest_item_on_screen() {
    let mut app = conversation(turns(6), false);
    navigate(&mut app);
    assert_eq!(cursor(&app), Some(("a6".into(), Kind::Assistant)));
    press(&mut app, KeyCode::Down);
    assert!(
        !session_nav::active(&app),
        "Down past the newest item leaves"
    );
    scroll_up(&mut app, 30);
    redraw(&mut app);
    press(&mut app, KeyCode::Up);
    redraw(&mut app);
    assert_eq!(cursor(&app), Some(("a4".into(), Kind::Assistant)));
    assert_eq!(app.view.scroll, 30, "the view stays where it was");
}

/// Ctrl+X with the view at the top of a `height`-row terminal, then the frame it owes: the screen before and after.
fn enter_at_the_top(app: &mut App, height: u16) -> (String, String) {
    scroll_up(app, u16::MAX);
    let top = screen(app, height);
    send_key(app, ctrl('x'));
    screen(app, height);
    assert!(app.session_nav.owes_frame, "the landing owes a frame");
    (top, screen(app, height))
}

#[test]
fn with_only_the_banner_on_screen_ctrl_x_scrolls_the_oldest_item_in() {
    let mut app = conversation(turns(6), false);
    let (top, landed) = enter_at_the_top(&mut app, 9);
    assert!(!top.contains("prompt1"), "only the banner shows:\n{top}");
    assert_eq!(cursor(&app), Some(("u1".into(), Kind::User)));
    assert!(
        landed.contains("prompt1"),
        "the oldest item scrolls in:\n{landed}"
    );
    assert!(
        !landed.contains("answer6"),
        "the view stays near the top:\n{landed}"
    );
}

#[test]
fn with_only_blank_rows_of_an_item_on_screen_ctrl_x_scrolls_it_in() {
    let mut app = conversation(turns(6), false);
    let (top, landed) = enter_at_the_top(&mut app, 11);
    assert!(
        !top.contains("prompt1"),
        "only the prompt's gap rows show:\n{top}"
    );
    assert_eq!(cursor(&app), Some(("u1".into(), Kind::User)));
    assert!(
        landed.contains("prompt1"),
        "the prompt scrolls in:\n{landed}"
    );
}

#[test]
fn mid_conversation_with_only_blank_rows_on_screen_ctrl_x_scrolls_their_item_in() {
    // A 6-row terminal leaves the conversation one row: find a scroll where it is a gap.
    let text = |screen: &str| -> String {
        let rows = screen.lines().take(1);
        rows.map(|row| row.chars().take(78).collect::<String>())
            .collect::<String>()
    };
    let mut app = conversation(turns(6), false);
    let scroll = (20..80)
        .find(|&rows| {
            scroll_up(&mut app, rows);
            text(&screen(&mut app, 6)).trim().is_empty()
        })
        .expect("a scroll showing only gap rows");
    send_key(&mut app, ctrl('x'));
    screen(&mut app, 6);
    assert!(app.session_nav.owes_frame, "the landing owes a frame");
    let landed = screen(&mut app, 6);
    assert_eq!(
        cursor(&app),
        Some(("a5".into(), Kind::Assistant)),
        "the item owning the blank rows takes the cursor:\n{landed}"
    );
    assert!(
        app.view.scroll >= scroll,
        "no jump to the bottom, from {scroll} to {}",
        app.view.scroll
    );
}

#[test]
fn ctrl_x_never_lands_on_an_item_hidden_under_the_pinned_prompt() {
    // A third turn: a short step, then a long answer still streaming, which no item lists.
    let streaming = (1..=40)
        .map(|line| format!("stream-{line}"))
        .collect::<Vec<_>>();
    let mut history = turns(2);
    history.push(message("u3", "user", "prompt3"));
    history.push(message("s3", "assistant", "Looking."));
    let pending = crate::common::entries::msg("p3", "assistant", &streaming.join("\n\n"));
    history.push(pending.set("pending", true).json());
    let mut pinned = 0;
    for rows in 0..120 {
        let mut app = conversation(history.clone(), false);
        scroll_up(&mut app, rows);
        redraw(&mut app);
        pinned += usize::from(app.view.sticky_prompt.is_some());
        send_key(&mut app, ctrl('x'));
        let shown = screen(&mut app, 24);
        let Some((key, _)) = cursor(&app) else {
            continue;
        };
        let text = match key.as_str() {
            "s3" => "Looking.".to_owned(),
            key if key.starts_with('u') => format!("prompt{}", &key[1..]),
            key => format!("answer{}-", &key[1..]),
        };
        let covered = app
            .view
            .sticky_prompt
            .map_or(0, |(_, rows)| usize::from(rows));
        let visible = shown.lines().skip(covered).any(|row| row.contains(&text));
        assert!(
            app.session_nav.reveal || visible,
            "scroll {rows}: landed on {key} with no row of it shown\n{shown}"
        );
    }
    assert!(pinned > 0, "some scroll pins the third prompt");
}

#[test]
fn an_arrow_scrolling_its_item_in_owes_no_extra_frame() {
    // A key's reveal waits for the next transcript draw; only a landing during a draw asks the loop for one.
    let mut app = conversation(turns(6), false);
    navigate(&mut app);
    press(&mut app, KeyCode::Up);
    assert!(
        app.session_nav.reveal,
        "the arrow scrolls on the next frame"
    );
    assert!(
        !app.session_nav.owes_frame,
        "a screen drawing no transcript must not spin the loop"
    );
}
