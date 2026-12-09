//! The Sessions page's lease lock: a session locks only when another process
//! holds its lease, or another client of the shared app server. The attached
//! session and this client's own app-server never lock a row, and a locked
//! row refuses to open, naming its holder when the server labels it.

use crossterm::event::KeyCode;
use serde_json::json;

use vibe_rs::app::Severity;
use vibe_rs::server::proto_holder::HolderLabel;
use vibe_rs::sessions_page::leases::{self, apply_snapshot};
use vibe_rs::sessions_page::{held, keys, lease_locked};

use crate::feedback_support::{notice, warnings};
use crate::support::{stub, with_page};

const BUSY: &str = "This session is open in another Vibe process. Close it there to continue here.";

#[test]
fn a_foreign_holder_locks_the_session() {
    let snapshot = json!({"held": [
        {"sessionId": "foreign", "leaseHolder": {"processId": 4242}},
        {"sessionId": "current", "leaseHolder": {"processId": 100}},
        {"sessionId": "free"},
        {"sessionId": "torn", "leaseHolder": {"processId": null}},
        {"sessionId": "released", "leaseHolder": null},
    ]});
    let locked = held(&snapshot, None, Some("current"));
    assert_eq!(locked, [("foreign".to_owned(), None)].into_iter().collect());
}

#[test]
fn the_current_session_never_locks() {
    let holder = json!({"processId": 4242});
    assert!(lease_locked(Some(&holder), None, false));
    assert!(!lease_locked(Some(&holder), None, true));
    assert!(!lease_locked(None, None, false));
}

#[test]
fn a_lease_held_by_the_own_app_server_never_locks() {
    let holder = json!({"processId": 4242});
    assert!(!lease_locked(Some(&holder), Some(4242), false));
    assert!(!lease_locked(Some(&holder), Some(4242), true));
    assert!(lease_locked(Some(&holder), Some(7), false));
}

#[test]
fn the_own_app_server_pid_exempts_snapshot_locks() {
    let snapshot = json!({"held": [
        {"sessionId": "swept", "leaseHolder": {"processId": 100}},
        {"sessionId": "foreign", "leaseHolder": {"processId": 4242}},
    ]});
    let locked = held(&snapshot, Some(100), Some("current"));
    assert_eq!(locked, [("foreign".to_owned(), None)].into_iter().collect());
}

#[test]
fn a_missing_snapshot_locks_nothing() {
    assert!(held(&json!({}), None, Some("current")).is_empty());
}

#[test]
fn lease_updates_keep_the_lock_set_warm() {
    let mut app = with_page();
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242}}),
    );
    assert!(app.sessions_page.locked.contains_key("busy"));
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": null}),
    );
    assert!(!app.sessions_page.locked.contains_key("busy"));
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242}}),
    );
    leases::on_ended(&mut app);
    assert!(app.sessions_page.locked.is_empty());
}

#[test]
fn a_late_lease_snapshot_keeps_newer_notifications() {
    let mut app = with_page();
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": null}),
    );
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "taken", "leaseHolder": {"processId": 7}}),
    );
    apply_snapshot(
        &mut app,
        [("busy".into(), None), ("other".into(), None)]
            .into_iter()
            .collect(),
    );
    assert!(!app.sessions_page.locked.contains_key("busy"));
    assert!(app.sessions_page.locked.contains_key("taken"));
    assert!(app.sessions_page.locked.contains_key("other"));
}

#[test]
fn a_late_lease_snapshot_does_not_restore_locks_after_the_watch_ends() {
    let mut app = with_page();
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242}}),
    );
    leases::on_ended(&mut app);
    apply_snapshot(
        &mut app,
        [("busy".into(), None), ("other".into(), None)]
            .into_iter()
            .collect(),
    );
    assert!(app.sessions_page.locked.is_empty());
}

#[test]
fn a_failed_lease_subscribe_does_not_clear_locks_already_collected() {
    let mut app = with_page();
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242}}),
    );
    apply_snapshot(&mut app, Default::default());
    assert!(app.sessions_page.locked.contains_key("busy"));
}

#[test]
fn a_lease_snapshot_still_seeds_locks_before_any_notification() {
    let mut app = with_page();
    apply_snapshot(
        &mut app,
        [("busy".into(), None), ("other".into(), None)]
            .into_iter()
            .collect(),
    );
    assert!(app.sessions_page.locked.contains_key("busy"));
    assert!(app.sessions_page.locked.contains_key("other"));
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": null}),
    );
    assert!(!app.sessions_page.locked.contains_key("busy"));
    assert!(app.sessions_page.locked.contains_key("other"));
}

#[tokio::test]
async fn enter_on_a_locked_row_warns_with_the_busy_refusal_instead_of_resuming() {
    let mut app = with_page();
    let _channels = vibe_rs::channels::connect(&mut app);
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242}}),
    );
    keys::handle_key(&mut app, &stub(), KeyCode::Enter.into());
    assert!(app.sessions_page.busy.is_none());
    assert!(app.sessions_page.open);
    assert_eq!(notice(&app), Some((Severity::Warning, BUSY)));
    assert!(warnings(&app).is_empty());
}

#[tokio::test]
async fn enter_on_an_unlocked_row_still_resumes() {
    let mut app = with_page();
    app.set_status(vibe_rs::app::Status::Ready);
    let _channels = vibe_rs::channels::connect(&mut app);
    keys::handle_key(&mut app, &stub(), KeyCode::Enter.into());
    assert_eq!(app.sessions_page.busy.as_deref(), Some("busy"));
}

fn label() -> HolderLabel {
    HolderLabel {
        client_pid: Some(41234),
        executable: Some("vibe-rs".into()),
        terminal: Some("ttys003".into()),
    }
}

#[test]
fn another_client_of_the_shared_server_locks_with_its_label() {
    let client = json!({"clientPid": 41234, "executable": "vibe-rs", "terminal": "ttys003"});
    let snapshot = json!({"held": [
        {"sessionId": "theirs", "leaseHolder": {"processId": 100, "client": client}},
        {"sessionId": "mine", "leaseHolder": {"processId": 100}},
        {"sessionId": "current", "leaseHolder": {"processId": 100, "client": client}},
    ]});
    let locked = held(&snapshot, Some(100), Some("current"));
    assert_eq!(
        locked,
        [("theirs".to_owned(), Some(label()))].into_iter().collect()
    );
}

#[test]
fn a_client_locks_on_the_own_pid_only_when_it_is_an_object() {
    let holder = json!({"processId": 100, "client": "torn"});
    assert!(!lease_locked(Some(&holder), Some(100), false));
    let holder = json!({"processId": 100, "client": {"clientPid": null}});
    assert!(lease_locked(Some(&holder), Some(100), false));
    assert!(!lease_locked(Some(&holder), Some(100), true));
}

#[test]
fn the_label_follows_lease_updates() {
    let mut app = with_page();
    let client = json!({"clientPid": 41234, "executable": "vibe-rs", "terminal": "ttys003"});
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242, "client": client}}),
    );
    assert_eq!(app.sessions_page.locked.get("busy"), Some(&Some(label())));
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242}}),
    );
    assert_eq!(app.sessions_page.locked.get("busy"), Some(&None));
}

#[tokio::test]
async fn enter_on_a_row_another_cli_holds_names_it() {
    let mut app = with_page();
    let _channels = vibe_rs::channels::connect(&mut app);
    let client = json!({"clientPid": 41234, "executable": "vibe-rs", "terminal": "ttys003"});
    leases::on_updated(
        &mut app,
        &stub(),
        &json!({"sessionId": "busy", "leaseHolder": {"processId": 4242, "client": client}}),
    );
    keys::handle_key(&mut app, &stub(), KeyCode::Enter.into());
    assert!(app.sessions_page.busy.is_none());
    assert_eq!(
        notice(&app),
        Some((
            Severity::Warning,
            "This session is open in another Vibe (ttys003 · vibe-rs · pid 41234). Close it there to continue here."
        ))
    );
}
