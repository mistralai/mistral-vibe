//! Keyboard and mouse input for tool approvals.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, MouseEvent};

use crate::app::App;
use crate::question_app::input_grace_period;
use crate::selection::RegionId;
use crate::server::{ApprovalDecisionType, Client};

const MAX_DIGIT_OPTIONS: usize = 9;
const MOUSE_SCROLL_STEP: usize = 2;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum KeyAction {
    NavigateUp,
    NavigateDown,
    ScrollUp,
    ScrollDown,
    TogglePaths,
    Submit,
    Choose(usize),
    Decide(ApprovalDecisionType),
}

pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key_action(&key) {
        Some(KeyAction::NavigateUp) => navigate(app, false),
        Some(KeyAction::NavigateDown) => navigate(app, true),
        Some(KeyAction::ScrollUp) => scroll_detail(app, false, app.approval.detail_viewport.max(1)),
        Some(KeyAction::ScrollDown) => {
            scroll_detail(app, true, app.approval.detail_viewport.max(1))
        }
        Some(KeyAction::TogglePaths) => {
            let state = &mut app.approval;
            if state.review_visible == Some(true) && !state.shell.groups.is_empty() {
                if state.shell.expanded {
                    state.detail_scroll = state.shell.collapsed_scroll;
                } else {
                    state.shell.collapsed_scroll = state.detail_scroll;
                    state.shell.collapsed_scrollbar = state.detail_rows > state.detail_viewport;
                }
                state.shell.expanded = !state.shell.expanded;
                state.list.cancel();
                crate::telemetry::record(
                    app,
                    crate::telemetry::event::APPROVAL_PATHS_TOGGLED,
                    crate::telemetry::bmap(
                        serde_json::json!({"expanded": app.approval.shell.expanded}),
                    ),
                );
            }
        }
        Some(KeyAction::Submit) => choose(app, client, app.approval.list.selected()),
        Some(KeyAction::Choose(option)) => choose(app, client, option),
        Some(KeyAction::Decide(decision)) => {
            if let Some(option) = super::active_options(app)
                .iter()
                .position(|option| option.decision == decision)
            {
                choose(app, client, option);
            }
        }
        None => {}
    }
}

pub fn key_action(key: &KeyEvent) -> Option<KeyAction> {
    if !key.modifiers.is_empty() {
        return None;
    }
    match key.code {
        KeyCode::Up | KeyCode::Char('k') => Some(KeyAction::NavigateUp),
        KeyCode::Down | KeyCode::Char('j') => Some(KeyAction::NavigateDown),
        KeyCode::Char('p') => Some(KeyAction::TogglePaths),
        KeyCode::PageUp => Some(KeyAction::ScrollUp),
        KeyCode::PageDown => Some(KeyAction::ScrollDown),
        KeyCode::Enter => Some(KeyAction::Submit),
        KeyCode::Char('y') => Some(KeyAction::Decide(ApprovalDecisionType::Approve)),
        KeyCode::Char('n') | KeyCode::Esc => Some(KeyAction::Decide(ApprovalDecisionType::Deny)),
        _ => crate::list_nav::digit(key, MAX_DIGIT_OPTIONS).map(KeyAction::Choose),
    }
}

pub fn handle_mouse(app: &mut App, client: &Arc<Client>, event: MouseEvent) {
    if let Some(option) = crate::mouse::option_gesture(app, event, RegionId::BottomApp, |app| {
        &mut app.approval.list
    }) {
        choose(app, client, option);
    }
}

pub fn wheel(app: &mut App, down: bool) {
    scroll_detail(app, down, MOUSE_SCROLL_STEP);
}

fn scroll_detail(app: &mut App, down: bool, amount: usize) {
    let max = app
        .approval
        .detail_rows
        .saturating_sub(app.approval.detail_viewport);
    app.approval.detail_scroll = if down {
        app.approval.detail_scroll.saturating_add(amount).min(max)
    } else {
        app.approval.detail_scroll.saturating_sub(amount)
    };
}

fn navigate(app: &mut App, down: bool) {
    let count = super::active_options(app).len();
    app.approval.list.step(down, count, true, |_| true);
}

fn choose(app: &mut App, client: &Arc<Client>, option: usize) {
    if app.approval.responding
        || app
            .approval
            .mount_time
            .is_some_and(|at| crate::clock::since(at) < input_grace_period())
    {
        return;
    }
    let Some(decision) = super::active_options(app)
        .get(option)
        .map(|option| option.decision)
    else {
        return;
    };
    super::respond(app, client, decision);
    // Every deny is a rejection, whichever key sent it.
    if app.approval.responding && matches!(decision, ApprovalDecisionType::Deny) {
        crate::telemetry::user_cancelled_action(app, "reject_approval");
    }
}
