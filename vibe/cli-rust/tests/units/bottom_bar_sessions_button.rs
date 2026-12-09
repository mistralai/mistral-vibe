//! The footer's `← sessions` hint is a button: hovering it shows the hand and its tint, a click opens Sessions as Left does.

use crossterm::event::MouseEventKind;
use tokio::sync::mpsc;

use vibe_rs::app::App;
use vibe_rs::hover::{self, Look};
use vibe_rs::pointer::{self, Shape};
use vibe_rs::telemetry::{self, event};
use vibe_rs::ui::bottom_bar::{self, BarLinkAction};

use crate::support::{bottom_bar_row, click, column, mouse, send_mouse};

const HINT: &str = "← sessions";
const WIDTH: u16 = 120;

/// A footer that leads with the sessions hint, and the row it paints.
fn footer() -> (App, String) {
    let mut app = App::default();
    app.session.cwd = Some("/tmp/project".into());
    app.session.tokens = (0, 600_000);
    let row = bottom_bar_row(&mut app, WIDTH);
    assert!(row.starts_with(&format!("{HINT} · ")), "{row:?}");
    (app, row)
}

#[test]
fn the_hint_is_the_button_and_its_separator_is_not() {
    let (app, row) = footer();

    let link = bottom_bar::link_at(&app, (0, 0)).expect("sessions link");
    assert!(matches!(link.action, BarLinkAction::OpenSessions));
    assert_eq!(
        (link.area.x, link.area.width),
        (0, HINT.chars().count() as u16)
    );
    assert!(bottom_bar::link_at(&app, (column(&row, "·"), 0)).is_none());
}

#[test]
fn hovering_the_hint_shows_the_hand_and_hovers_it_like_a_button() {
    let (mut app, _) = footer();

    send_mouse(&mut app, mouse(MouseEventKind::Moved, 3, 0));

    assert_eq!(pointer::shape(&mut app), Shape::Pointer);
    let hovered = hover::at(&mut app, (3, 0)).expect("hover");
    assert_eq!(hovered.look, Look::Button);
    assert_eq!(hovered.rows[0].width, HINT.chars().count() as u16);
}

#[tokio::test]
async fn a_click_on_the_hint_opens_sessions_and_records_the_footer_as_its_trigger() {
    let (mut app, _) = footer();
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    click(&mut app, 3, 0);

    assert!(app.sessions_page.open);
    let events: Vec<_> = std::iter::from_fn(|| rx.try_recv().ok()).collect();
    let named = |name| events.iter().find(|event| event.name == name).expect(name);
    let opened = named(event::SESSION_SEARCH_OPENED);
    assert_eq!(opened.properties["trigger"], "footer");
    let used = named(event::SLASH_COMMAND_USED);
    assert_eq!(used.properties["command"], "sessions");
    assert_eq!(used.properties["entry_point"], "footer");
}

#[test]
fn a_footer_too_narrow_for_the_hint_has_no_sessions_button() {
    let mut app = App::default();
    app.session.cwd = Some("~/work/dashboard/vibe/cli-rust".into());
    app.session.tokens = (0, 600_000);

    let row = bottom_bar_row(&mut app, 30);

    assert!(!row.contains(HINT), "{row:?}");
    let links = &app.view.bottom_bar_links;
    assert!(links
        .iter()
        .all(|link| !matches!(link.action, BarLinkAction::OpenSessions)));
}

#[tokio::test]
async fn a_click_during_a_session_switch_opens_nothing_and_records_nothing() {
    use vibe_rs::sessions_page::{self, actions};
    use vibe_rs::trust_gate::Outcome;

    let (mut app, _) = footer();
    app.sessions_page.busy = Some("other".into());
    let client = crate::support::stub();
    actions::after_trust_open(&mut app, &client, "other".into(), 0, Outcome::Trusted);
    assert!(sessions_page::switching(&app));
    let (tx, mut rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);

    click(&mut app, 3, 0);

    assert!(!app.sessions_page.open);
    let names: Vec<_> = std::iter::from_fn(|| rx.try_recv().ok())
        .map(|event| event.name)
        .collect();
    assert!(!names.contains(&event::SLASH_COMMAND_USED), "{names:?}");
    assert!(!names.contains(&event::SESSION_SEARCH_OPENED), "{names:?}");
}
