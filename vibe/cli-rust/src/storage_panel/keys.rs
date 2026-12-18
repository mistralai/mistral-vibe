//! Keys of the panel, the details, the review and the confirmation.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use super::{actions, bulk, clean_progress, review, suggestions, ReviewKind, Target, View};
use crate::app::App;
use crate::server::{Client, StorageRefreshParams};

pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if key
        .modifiers
        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
    {
        return;
    }
    if app.storage.busy.is_some() {
        return busy_key(app, client, key);
    }
    if app.storage.confirm.is_some() {
        return confirm_key(app, client, key);
    }
    match app.storage.view {
        View::Panel => panel_key(app, client, key),
        View::Details => details_key(app, client, key),
        View::Review => review_key(app, client, key),
    }
}

/// While an action runs, Esc closes the panel and the action keeps running; `c` cancels an active
/// leftover cleanup; while a bulk archive waits for its scan, Esc stops waiting and writes the result.
fn busy_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if key.code == KeyCode::Char('c') && clean_progress::cancellable(app) {
        clean_progress::cancel(app, client);
        return;
    }
    if key.code != KeyCode::Esc {
        return;
    }
    match bulk::waiting_for_scan(app) {
        true => bulk::stop_waiting(app),
        false => super::close(app),
    }
}

/// `y` confirms; Enter too, unless the action removes something for good.
fn confirm_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let destructive = app
        .storage
        .confirm
        .as_ref()
        .is_some_and(|c| c.destructive());
    match key.code {
        KeyCode::Char('y') => actions::confirm(app, client),
        KeyCode::Enter if !destructive => actions::confirm(app, client),
        KeyCode::Char('n') | KeyCode::Esc => app.storage.confirm = None,
        _ => {}
    }
}

fn panel_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => super::close(app),
        KeyCode::Up | KeyCode::Char('k') => step(app, false),
        KeyCode::Down | KeyCode::Char('j') => step(app, true),
        KeyCode::Enter => match super::target(app) {
            Some(Target::Suggestion(kind)) => open_review(app, kind),
            Some(Target::Session(_)) => app.storage.view = View::Details,
            None => {}
        },
        KeyCode::Char('a') => actions::ask(app, true),
        KeyCode::Char('d') => actions::ask(app, false),
        KeyCode::Char('r') => {
            let params = StorageRefreshParams {
                full: true,
                ..Default::default()
            };
            super::refresh(app, client, params);
        }
        _ => {}
    }
}

fn details_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    match key.code {
        KeyCode::Esc => app.storage.view = View::Panel,
        KeyCode::Char('a') => actions::ask(app, true),
        KeyCode::Char('d') => actions::ask(app, false),
        KeyCode::Char('r') => panel_key(app, client, key),
        _ => {}
    }
}

fn review_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let review = &mut app.storage.review;
    let len = review.order.len();
    match key.code {
        KeyCode::Esc => app.storage.view = View::Panel,
        KeyCode::Up | KeyCode::Char('k') => {
            review.list.step(false, len, true, |_| true);
        }
        KeyCode::Down | KeyCode::Char('j') => {
            review.list.step(true, len, true, |_| true);
        }
        KeyCode::Char(' ') => {
            let Some(id) = review.order.get(review.list.selected()).cloned() else {
                return;
            };
            if !review.selected.remove(&id) {
                review.selected.insert(id);
            }
        }
        KeyCode::Char('a') => select_all(app),
        KeyCode::Char('s') if review.kind != ReviewKind::Cleanup => sort(app),
        KeyCode::Enter => bulk::start_bulk(app, client),
        _ => {}
    }
}

fn step(app: &mut App, down: bool) {
    let Some(snapshot) = app.storage.usage.snapshot.as_ref() else {
        return;
    };
    let len = snapshot.sessions.len() + suggestions(app).len();
    app.storage.list.step(down, len, true, |_| true);
}

/// Enter on a suggestion: every offered item selected, sessions largest first.
fn open_review(app: &mut App, kind: ReviewKind) {
    let Some(snapshot) = app.storage.usage.snapshot.as_ref() else {
        return;
    };
    let current = app.session.session_id.as_deref();
    let order = review::review_order(snapshot, kind, current, false);
    let review = &mut app.storage.review;
    review.kind = kind;
    review.selected = review::default_selection(snapshot, kind, &order);
    review.order = order;
    review.by_date = false;
    review.list.reset();
    app.storage.view = View::Review;
}

/// `a`: check every offered item except broken worktrees, or clear once they all are.
fn select_all(app: &mut App) {
    let Some(snapshot) = app.storage.usage.snapshot.as_ref() else {
        return;
    };
    let review = &mut app.storage.review;
    let all = review::default_selection(snapshot, review.kind, &review.order);
    review.selected = match all.is_subset(&review.selected) {
        true => Default::default(),
        false => all,
    };
}

/// `s`: switch between size and date, keeping the highlighted session.
fn sort(app: &mut App) {
    let Some(snapshot) = app.storage.usage.snapshot.as_ref() else {
        return;
    };
    let review = &mut app.storage.review;
    let kept = review.order.get(review.list.selected()).cloned();
    review.by_date = !review.by_date;
    let current = app.session.session_id.as_deref();
    review.order = review::review_order(snapshot, review.kind, current, review.by_date);
    let index = kept
        .and_then(|id| review.order.iter().position(|other| *other == id))
        .unwrap_or(0);
    review.list.select(index);
}
