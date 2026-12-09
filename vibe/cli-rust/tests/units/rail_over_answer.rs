//! The rail over a question: Ctrl+X reaches it, Esc comes back to the question, and an approval takes the keyboard back.

use crossterm::event::KeyCode;
use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::focus::Focus;
use vibe_rs::rail::{self, Item};
use vibe_rs::server::{ApprovalCallback, CallbackAddress};

use crate::rail::with_items;
use crate::support::{ctrl, press, redraw, send_key, stub};

/// The rail's goal and plan chips over an open question, as the last frame drew them.
fn asked() -> App {
    let mut app = with_items(false);
    ask(&mut app);
    app
}

/// Open a question over whatever `app` shows, during a turn, past its input grace period, and draw it.
fn ask(app: &mut App) {
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    let params = json!({"callback": {
        "callbackId": "q",
        "detail": {"kind": "user_input", "request": {"questions": [
            {"question": "Proceed?", "options": [{"label": "Yes"}, {"label": "No"}]},
        ]}},
    }});
    assert!(vibe_rs::question_app::on_callback_call(app, &params));
    app.question_app.mount_time = None;
    redraw(app);
}

#[test]
fn ctrl_x_over_a_question_opens_a_window_and_esc_comes_back_to_the_question() {
    let mut app = asked();
    assert_eq!(app.focus(), Focus::Question);

    send_key(&mut app, ctrl('x'));
    assert_eq!(app.focus(), Focus::Rail);
    assert!(app.rail.letters);
    press(&mut app, KeyCode::Char('t'));
    assert_eq!(rail::window(&app), Some(Item::Plan));
    assert_eq!(app.focus(), Focus::RailWindow);

    press(&mut app, KeyCode::Esc);
    assert_eq!(app.focus(), Focus::Rail);
    press(&mut app, KeyCode::Esc);
    assert_eq!(app.focus(), Focus::Question);
    assert!(app.question_app.open, "Esc left the rail, not the question");
}

#[tokio::test]
async fn a_key_the_rail_does_not_own_answers_the_question() {
    let mut app = asked();
    send_key(&mut app, ctrl('x'));

    press(&mut app, KeyCode::Char('2'));

    assert!(!app.rail.focused);
    assert!(!app.question_app.open, "the digit answered the question");
}

#[test]
fn an_approval_arriving_over_the_rail_takes_the_keyboard() {
    let mut app = asked();
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Char('t'));
    let approval = ApprovalCallback {
        address: CallbackAddress {
            callback_id: "a".into(),
            ..Default::default()
        },
        ..Default::default()
    };
    app.approval.enqueue(approval).unwrap();

    vibe_rs::approval::show_pending(&mut app);

    assert_eq!(app.focus(), Focus::Approval);
}

#[test]
fn a_chip_click_over_a_question_opens_its_window() {
    let mut app = asked();
    let (_, x, _) = *app
        .rail
        .hits
        .iter()
        .find(|hit| hit.0 == Item::Plan)
        .unwrap();
    let y = app.rail.area.y;

    crate::support::click(&mut app, x, y);

    assert_eq!(rail::window(&app), Some(Item::Plan));
    assert_eq!(app.focus(), Focus::RailWindow);
    assert!(app.question_app.open);
}

#[test]
fn ctrl_x_over_a_question_closes_the_picker_it_covers() {
    let mut app = with_items(false);
    vibe_rs::theme_picker::open(&mut app);
    ask(&mut app);
    assert_eq!(app.focus(), Focus::Question);

    send_key(&mut app, ctrl('x'));

    assert!(!app.theme_picker.open);
    assert_eq!(app.focus(), Focus::Rail);
    assert!(app.question_app.open);
}

/// The rail's chips under a tool approval, during a turn, past its input grace period.
fn approving() -> App {
    let mut app = with_items(false);
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    let approval = ApprovalCallback {
        address: CallbackAddress {
            callback_id: "a".into(),
            ..Default::default()
        },
        ..Default::default()
    };
    app.approval.enqueue(approval).unwrap();
    vibe_rs::approval::show_pending(&mut app);
    app.approval.mount_time = None;
    redraw(&mut app);
    app
}

#[test]
fn a_key_leaving_the_rail_never_answers_an_approval() {
    let mut app = approving();
    send_key(&mut app, ctrl('x'));
    assert_eq!(app.focus(), Focus::Rail);

    press(&mut app, KeyCode::Char('y'));

    assert!(app.approval.open, "y only left the rail");
    assert_eq!(app.focus(), Focus::Approval);
}

#[test]
fn ctrl_x_over_a_question_closes_the_rail_window_it_covers() {
    let mut app = with_items(false);
    rail::open(&mut app, &stub(), Item::Plan);
    ask(&mut app);
    assert_eq!(app.focus(), Focus::Question);

    send_key(&mut app, ctrl('x'));

    assert_eq!(rail::window(&app), None);
    assert_eq!(app.focus(), Focus::Rail);
    assert!(app.question_app.open);
}

#[test]
fn a_paste_leaving_the_rail_over_a_question_types_its_answer() {
    let mut app = asked();
    app.question_app.list.select(2);
    send_key(&mut app, ctrl('x'));

    vibe_rs::event_loop::route_paste(&mut app, &stub(), "Maybe".into());

    assert!(!app.rail.focused);
    assert_eq!(
        app.question_app.other_texts.get(&0).map(String::as_str),
        Some("Maybe")
    );
    assert_eq!(app.chat_input.full_text(), "");
}

#[test]
fn a_paste_over_the_letters_of_an_open_window_skips_the_hidden_composer() {
    let mut app = with_items(false);
    rail::open(&mut app, &stub(), Item::Goal);
    rail::enter(&mut app);
    assert_eq!(app.focus(), Focus::Rail);

    vibe_rs::event_loop::route_paste(&mut app, &stub(), "pasted".into());

    assert_eq!(app.focus(), Focus::RailWindow);
    assert_eq!(app.chat_input.full_text(), "");
}

#[test]
fn ctrl_x_over_a_question_leaves_the_child_view_it_covers() {
    let mut app = with_items(true);
    app.subagents.status_list_enabled = true;
    vibe_rs::subagents::show_subagent_chat(&mut app, "a");
    assert!(app.subagents.viewed_subagent_id.is_some());
    ask(&mut app);

    send_key(&mut app, ctrl('x'));

    assert_eq!(app.subagents.viewed_subagent_id, None);
    assert_eq!(app.focus(), Focus::Rail);
    press(&mut app, KeyCode::Char('2'));
    assert!(!app.question_app.open, "the digit answered the question");
}

#[test]
fn ctrl_c_over_a_question_steps_back_to_it_without_cancelling_it() {
    let mut app = asked();
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Char('t'));
    assert_eq!(app.focus(), Focus::RailWindow);

    send_key(&mut app, ctrl('c'));
    assert_eq!(rail::window(&app), None);
    assert_eq!(app.focus(), Focus::Rail);
    send_key(&mut app, ctrl('c'));

    assert_eq!(app.focus(), Focus::Question);
    assert!(
        app.question_app.open,
        "Ctrl+C left the rail, not the question"
    );
}

#[test]
fn ctrl_c_over_an_approval_steps_back_to_it_without_rejecting_it() {
    let mut app = approving();
    send_key(&mut app, ctrl('x'));
    assert_eq!(app.focus(), Focus::Rail);

    send_key(&mut app, ctrl('c'));

    assert_eq!(app.focus(), Focus::Approval);
    assert!(app.approval.open, "Ctrl+C left the rail, not the approval");
}

#[tokio::test]
async fn ctrl_c_closes_the_context_screen_opened_over_a_question_without_cancelling_it() {
    let mut app = asked();
    send_key(&mut app, ctrl('x'));
    vibe_rs::context_app::open(&mut app, &stub());
    assert_eq!(app.focus(), Focus::ContextApp);

    send_key(&mut app, ctrl('c'));

    assert!(!app.context_app.open);
    assert_eq!(app.focus(), Focus::Question);
    assert!(
        app.question_app.open,
        "Ctrl+C closed /context, not the question"
    );
}

#[tokio::test]
async fn ctrl_c_closes_the_context_screen_over_a_question_before_clearing_the_hidden_draft() {
    let mut app = asked();
    app.chat_input.input = "draft".into();
    send_key(&mut app, ctrl('x'));
    vibe_rs::context_app::open(&mut app, &stub());
    assert_eq!(app.focus(), Focus::ContextApp);

    send_key(&mut app, ctrl('c'));

    assert!(!app.context_app.open);
    assert_eq!(
        app.chat_input.full_text(),
        "draft",
        "Ctrl+C cleared the hidden draft"
    );
    assert!(app.question_app.open);
}

#[test]
fn ctrl_x_on_the_rail_over_a_question_toggles_its_letters_like_the_bare_rail() {
    let mut app = asked();
    send_key(&mut app, ctrl('x'));
    assert!(app.rail.letters);

    send_key(&mut app, ctrl('x'));
    assert!(!app.rail.letters, "a second Ctrl+X hides the letters");
    assert_eq!(app.focus(), Focus::Rail);

    send_key(&mut app, ctrl('x'));
    assert!(app.rail.letters);
}

#[test]
fn ctrl_c_in_a_child_view_over_a_question_closes_its_window_then_arms_quit() {
    let mut app = with_items(true);
    app.subagents.status_list_enabled = true;
    ask(&mut app);
    send_key(&mut app, ctrl('x'));
    press(&mut app, KeyCode::Char('t'));
    vibe_rs::subagents::show_subagent_chat(&mut app, "a");
    assert_eq!(app.focus(), Focus::RailWindow);

    send_key(&mut app, ctrl('c'));
    assert_eq!(rail::window(&app), None);
    assert_eq!(app.focus(), Focus::SubagentList);
    send_key(&mut app, ctrl('c'));

    assert!(app.quit.active().is_some(), "the child view arms quit");
    assert!(app.question_app.open);
}
