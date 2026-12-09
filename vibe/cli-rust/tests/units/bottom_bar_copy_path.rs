//! The footer cwd is one button that copies the whole path; once shortened, a copy icon ends it.

use crossterm::event::{MouseButton, MouseEventKind};
use tokio::sync::mpsc;

use vibe_rs::app::{App, Status};
use vibe_rs::pointer::{self, Shape};
use vibe_rs::telemetry::{self, event, TelemetryEvent};
use vibe_rs::ui::bottom_bar::{self, BarLinkAction};

use crate::support::{bottom_bar, bottom_bar_row, click, column, mouse, send_mouse};

const CWD: &str = "~/work/dashboard/vibe/cli-rust";
const WIDTH: u16 = 30;

/// A narrow footer that shortens the cwd, and the column of its copy icon.
fn footer() -> (App, u16) {
    let mut app = App::default();
    app.set_status(Status::Ready);
    app.session.cwd = Some(CWD.into());
    app.session.tokens = (0, 600_000);
    let row = bottom_bar_row(&mut app, WIDTH);
    assert!(row.starts_with("…/vibe/cli-rust ⧉ "), "{row:?}");
    let icon = column(&row, "⧉");
    (app, icon)
}

/// The text lengths of the `user_copied_text` events recorded so far.
fn copied_lengths(rx: &mut mpsc::Receiver<TelemetryEvent>) -> Vec<u64> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .filter(|event| event.name == event::USER_COPIED_TEXT)
        .filter_map(|event| event.properties["text_length"].as_u64())
        .collect()
}

#[test]
fn a_click_on_the_icon_copies_the_whole_cwd() {
    let (mut app, icon) = footer();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    click(&mut app, icon, 0);

    let notice = app.overlays.notice.as_ref().expect("copy notice");
    assert!(notice.text.starts_with("Copied"), "{:?}", notice.text);
    assert_eq!(copied_lengths(&mut rx), [CWD.chars().count() as u64]);
    assert!(app.selection.bottom_bar.is_none(), "no selection is armed");
}

#[test]
fn a_press_and_release_across_the_icon_halves_copies_the_whole_cwd() {
    let (mut app, icon) = footer();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    send_mouse(
        &mut app,
        mouse(MouseEventKind::Down(MouseButton::Left), icon, 0),
    );
    send_mouse(
        &mut app,
        mouse(MouseEventKind::Drag(MouseButton::Left), icon + 1, 0),
    );
    send_mouse(
        &mut app,
        mouse(MouseEventKind::Up(MouseButton::Left), icon + 1, 0),
    );

    assert_eq!(copied_lengths(&mut rx), [CWD.chars().count() as u64]);
    assert!(app.selection.bottom_bar.is_none(), "no selection is armed");
}

#[test]
fn a_double_click_on_the_icon_copies_the_path_twice_and_selects_nothing() {
    let (mut app, icon) = footer();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);
    let length = CWD.chars().count() as u64;

    click(&mut app, icon, 0);
    bottom_bar_row(&mut app, WIDTH);
    click(&mut app, icon, 0);

    assert_eq!(copied_lengths(&mut rx), [length, length]);
    assert!(
        app.selection.bottom_bar.is_none(),
        "no word is armed to copy"
    );
}

#[test]
fn a_click_on_the_path_text_copies_the_whole_cwd() {
    let (mut app, _) = footer();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    click(&mut app, 2, 0);

    assert_eq!(copied_lengths(&mut rx), [CWD.chars().count() as u64]);
    assert!(app.selection.bottom_bar.is_none(), "no selection is armed");
}

#[test]
fn the_path_its_icon_and_the_cell_the_glyph_overflows_are_one_hit_area_carrying_the_whole_path() {
    let (app, icon) = footer();

    let link = bottom_bar::link_at(&app, (0, 0)).expect("path link");
    assert!(matches!(&link.action, BarLinkAction::CopyPath(path) if path == CWD));
    assert_eq!((link.area.x, link.area.width), (0, icon + 2));
    for x in [icon - 2, icon, icon + 1] {
        let same = bottom_bar::link_at(&app, (x, 0)).map(|other| other.area);
        assert_eq!(same, Some(link.area), "column {x}");
    }
    assert!(bottom_bar::link_at(&app, (icon + 2, 0)).is_none());
}

#[test]
fn a_click_on_the_right_half_of_the_icon_copies_the_whole_cwd() {
    let (mut app, icon) = footer();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    click(&mut app, icon + 1, 0);

    assert_eq!(copied_lengths(&mut rx), [CWD.chars().count() as u64]);
    assert!(app.selection.bottom_bar.is_none(), "no selection is armed");
}

#[test]
fn hovering_the_path_or_its_icon_shows_the_hand_and_hovers_the_whole_button() {
    let (mut app, icon) = footer();
    bottom_bar(&mut app, WIDTH);

    for x in [2, icon] {
        send_mouse(&mut app, mouse(MouseEventKind::Moved, x, 0));

        assert_eq!(pointer::shape(&mut app), Shape::Pointer, "column {x}");
        let hovered = vibe_rs::hover::at(&mut app, (x, 0)).expect("hover");
        assert_eq!(hovered.look, vibe_rs::hover::Look::Button);
        assert_eq!(hovered.rows[0].width, icon + 2, "column {x}");
    }
}

#[test]
fn a_drag_from_beside_the_button_onto_the_path_selects_instead_of_copying_it() {
    let (mut app, icon) = footer();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    send_mouse(
        &mut app,
        mouse(MouseEventKind::Down(MouseButton::Left), icon + 2, 0),
    );
    send_mouse(
        &mut app,
        mouse(MouseEventKind::Drag(MouseButton::Left), 2, 0),
    );
    send_mouse(&mut app, mouse(MouseEventKind::Up(MouseButton::Left), 2, 0));

    assert!(copied_lengths(&mut rx).is_empty());
    assert!(
        app.selection.bottom_bar.is_some(),
        "the drag keeps its selection"
    );
}

#[test]
fn the_icon_is_inert_under_an_overlay_drawn_over_the_footer() {
    let (mut app, icon) = footer();
    app.config_screen.open = true;

    assert!(bottom_bar::link_at(&app, (icon, 0)).is_none());
}

#[test]
fn a_cwd_shown_in_full_has_no_icon_and_its_text_is_the_button() {
    let mut app = App::default();
    app.session.cwd = Some(CWD.into());
    app.session.tokens = (0, 600_000);

    let row = bottom_bar_row(&mut app, 120);

    assert!(row.starts_with(&format!("← sessions · {CWD} ")), "{row:?}");
    assert!(!row.contains('⧉'));
    let start = column(&row, CWD);
    let link = bottom_bar::link_at(&app, (start, 0)).expect("path link");
    assert!(matches!(&link.action, BarLinkAction::CopyPath(path) if path == CWD));
    assert_eq!(
        (link.area.x, link.area.width),
        (start, CWD.chars().count() as u16)
    );
}

#[test]
fn at_every_width_the_icon_shows_exactly_when_the_cwd_is_shortened_and_stays_in_the_row() {
    let mut app = App::default();
    app.session.cwd = Some(CWD.into());
    app.session.tokens = (0, 600_000);

    for width in 1..=60 {
        let row = bottom_bar_row(&mut app, width);
        let links = &app.view.bottom_bar_links;
        assert!(
            links.iter().all(|link| link.area.right() <= width),
            "{width}: {row:?}"
        );
        assert_eq!(row.contains('⧉'), row.contains('…'), "{width}: {row:?}");
    }
}

#[test]
fn without_a_cwd_there_is_no_icon() {
    let mut app = App::default();
    app.session.tokens = (0, 600_000);

    let row = bottom_bar_row(&mut app, WIDTH);

    assert!(row.starts_with("- "), "{row:?}");
    assert!(!row.contains('⧉'));
    assert!(app.view.bottom_bar_links.is_empty());
}

#[test]
fn in_navigation_mode_a_focused_cwd_shown_in_full_keeps_its_focus_paint_under_the_mouse() {
    use crossterm::event::KeyCode;
    use vibe_rs::rail::nav::{self, Chrome};

    let mut app = crate::navigation_mode::ready(App::default());
    crate::support::send_key(&mut app, crate::support::ctrl('x'));
    crate::support::press(&mut app, KeyCode::Down);
    crate::support::press(&mut app, KeyCode::Tab);
    assert_eq!(nav::focused(&app), Some(Chrome::Cwd));
    let buffer = crate::support::redraw(&mut app);
    let y = buffer.area.height - 1;
    let row = crate::support::row(&buffer, y);
    assert!(!row.contains('⧉'), "{row:?}");
    let x = column(&row, "/tmp/project");

    let hovered = vibe_rs::hover::at(&mut app, (x + 1, y)).expect("hover");
    assert_eq!(hovered.look, vibe_rs::hover::Look::Own);
    assert!(hovered.rows.is_empty());
    app.view.mouse_position = Some((x + 1, y));
    assert_eq!(pointer::shape(&mut app), Shape::Pointer);
}

#[test]
fn in_navigation_mode_the_focused_cwd_keeps_its_focus_paint_and_only_its_icon_takes_the_hover() {
    use crossterm::event::KeyCode;
    use vibe_rs::rail::nav::{self, Chrome};

    let mut app = crate::navigation_mode::ready(App::default());
    let long = format!("/tmp/{}", "deep/".repeat(20));
    app.session.cwd = Some(long.trim_end_matches('/').into());
    crate::support::send_key(&mut app, crate::support::ctrl('x'));
    crate::support::press(&mut app, KeyCode::Down);
    crate::support::press(&mut app, KeyCode::Tab);
    assert_eq!(nav::focused(&app), Some(Chrome::Cwd));
    let buffer = crate::support::redraw(&mut app);
    let y = buffer.area.height - 1;
    let row = crate::support::row(&buffer, y);
    let icon = column(&row, "⧉");
    let text = app.view.footer_cwd_area;

    for x in [text.right() - 1, icon] {
        let hovered = vibe_rs::hover::at(&mut app, (x, y)).expect("hover");
        assert_eq!(hovered.look, vibe_rs::hover::Look::Button, "column {x}");
        assert_eq!(hovered.rows.len(), 1, "column {x}");
        let rows = hovered.rows[0];
        assert_eq!(rows.x, text.right(), "the focus paint keeps the text");
        assert!(rows.contains((icon, y).into()), "the icon takes the hover");
        app.view.mouse_position = Some((x, y));
        assert_eq!(pointer::shape(&mut app), Shape::Pointer);
    }
}
