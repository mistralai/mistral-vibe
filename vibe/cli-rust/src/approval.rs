//! Tool-approval callback state and decisions.

mod input;
mod options;
mod preview;
mod request;
mod resolved;

use std::collections::VecDeque;
use std::sync::Arc;
use std::time::Duration;

use crate::clock::UiInstant;

use serde::Deserialize;
use serde_json::Value;

use crate::app::App;
use crate::server::{ApprovalCallback, ApprovalDecisionType, Client};

pub use input::{handle_key, handle_mouse, key_action, wheel, KeyAction};
pub use options::{options, ApprovalOption};
pub use resolved::{dismiss_sessions, on_history_entry_updated, reconcile_snapshot};

const DEFAULT_TYPING_DEBOUNCE_MS: u64 = 1000;
const TYPING_DEBOUNCE_ENV_VAR: &str = "VIBE_TYPING_GRACE_PERIOD_MS";
pub const MAX_PENDING_APPROVALS: usize = 64;
const RECENT_CALLBACK_CAPACITY: usize = 256;

pub enum Event {
    Responded {
        callback_id: String,
    },
    Gone {
        callback_id: String,
    },
    Failed {
        callback_id: String,
        error: String,
    },
    Preview {
        callback_id: String,
        output: Option<crate::server::FileEditEffectOutput>,
    },
}

#[derive(Default)]
pub struct State {
    pub open: bool,
    pending: VecDeque<ApprovalCallback>,
    pub active: Option<ApprovalCallback>,
    pub list: crate::option_list::OptionList<crate::option_list::SingleAction>,
    pub mount_time: Option<UiInstant>,
    pub detail_scroll: usize,
    pub detail_rows: usize,
    pub detail_viewport: usize,
    pub detail_callback_id: Option<String>,
    pub detail_width: u16,
    pub detail_preview: Option<crate::server::FileEditEffectOutput>,
    pub outside_scope_notice_visible: Option<bool>,
    responding: bool,
    recent_approvals: VecDeque<(String, String)>,
    expired_notified_ids: VecDeque<String>,
}

impl State {
    pub fn enqueue(&mut self, callback: ApprovalCallback) -> Result<bool, Box<ApprovalCallback>> {
        let callback_id = callback.address.callback_id.as_str();
        let duplicate = self
            .active
            .as_ref()
            .is_some_and(|active| active.address.callback_id == callback_id)
            || self
                .pending
                .iter()
                .any(|pending| pending.address.callback_id == callback_id)
            || self.is_closed(callback_id);
        if duplicate {
            return Ok(false);
        }
        if self.pending.len() >= MAX_PENDING_APPROVALS {
            return Err(Box::new(callback));
        }
        self.pending.push_back(callback);
        Ok(true)
    }

    pub fn pending_len(&self) -> usize {
        self.pending.len()
    }

    pub fn has_pending(&self) -> bool {
        !self.pending.is_empty()
    }

    pub fn has_capacity(&self) -> bool {
        self.pending.len() < MAX_PENDING_APPROVALS
    }

    pub(super) fn is_closed(&self, callback_id: &str) -> bool {
        self.recent_approvals
            .iter()
            .any(|(recent, _)| recent == callback_id)
    }

    pub(super) fn recent_tool_name(&self, callback_id: &str) -> Option<&str> {
        self.recent_approvals
            .iter()
            .find(|(recent, _)| recent == callback_id)
            .map(|(_, tool)| tool.as_str())
            .filter(|tool| !tool.is_empty())
    }

    pub(super) fn remember_closed(&mut self, callback_id: &str, tool_name: &str) {
        if let Some((_, existing)) = self
            .recent_approvals
            .iter_mut()
            .find(|(recent, _)| recent == callback_id)
        {
            if existing.is_empty() && !tool_name.is_empty() {
                *existing = tool_name.to_owned();
            }
            return;
        }
        self.recent_approvals
            .push_back((callback_id.to_owned(), tool_name.to_owned()));
        if self.recent_approvals.len() > RECENT_CALLBACK_CAPACITY {
            self.recent_approvals.pop_front();
        }
    }

    pub(super) fn claim_expired_notice(&mut self, callback_id: &str) -> bool {
        if self
            .expired_notified_ids
            .iter()
            .any(|seen| seen == callback_id)
        {
            return false;
        }
        self.expired_notified_ids.push_back(callback_id.to_owned());
        if self.expired_notified_ids.len() > RECENT_CALLBACK_CAPACITY {
            self.expired_notified_ids.pop_front();
        }
        true
    }

    pub(super) fn remove_pending(&mut self, callback_id: &str) -> Option<ApprovalCallback> {
        let index = self
            .pending
            .iter()
            .position(|cb| cb.address.callback_id == callback_id)?;
        self.pending.remove(index)
    }

    pub(super) fn retain_pending(&mut self, mut keep: impl FnMut(&ApprovalCallback) -> bool) {
        self.pending.retain(|cb| keep(cb));
    }

    pub(super) fn finish_active(&mut self) -> Option<ApprovalCallback> {
        let callback = self.drop_active()?;
        self.remember_closed(
            &callback.address.callback_id,
            &callback.detail.effect.tool_name,
        );
        Some(callback)
    }

    pub fn is_outside_scope_notice_visible(&self) -> bool {
        self.outside_scope_notice_visible == Some(true)
    }

    /// Close the open approval without remembering it closed, so a redelivery opens it again.
    pub(super) fn drop_active(&mut self) -> Option<ApprovalCallback> {
        let callback = self.active.take()?;
        self.open = false;
        self.mount_time = None;
        self.detail_scroll = 0;
        self.detail_rows = 0;
        self.detail_viewport = 0;
        self.detail_callback_id = None;
        self.detail_width = 0;
        self.detail_preview = None;
        self.outside_scope_notice_visible = None;
        self.responding = false;
        Some(callback)
    }
}

fn typing_debounce() -> Duration {
    let ms = std::env::var(TYPING_DEBOUNCE_ENV_VAR)
        .ok()
        .and_then(|value| value.parse().ok())
        .unwrap_or(DEFAULT_TYPING_DEBOUNCE_MS);
    Duration::from_millis(ms)
}

pub fn active_options(app: &App) -> Vec<ApprovalOption> {
    app.approval
        .active
        .as_ref()
        .map(|callback| {
            let mut opts = options(&callback.detail);
            if callback.detail.is_outside_default_scope()
                && (!app.approval.is_outside_scope_notice_visible()
                    || callback.detail.resolved_path().is_none())
            {
                opts.retain(|option| option.decision != ApprovalDecisionType::Approve);
            }
            opts
        })
        .unwrap_or_default()
}

pub fn typing_pause_deadline(app: &App) -> Option<UiInstant> {
    if !can_wake(app) {
        return None;
    }
    app.approval.pending.front()?;
    Some(app.chat_input.last_keystroke? + typing_debounce())
}

pub fn can_wake(app: &App) -> bool {
    app.approval.active.is_none() && app.approval.has_pending() && app.session.status.is_started()
}

/// The loader label while `callback` waits on the user.
pub fn waiting_label(callback: &ApprovalCallback) -> &str {
    let status = &callback.detail.effect.display.status_text;
    if status.is_empty() {
        "Waiting for approval"
    } else {
        status
    }
}

/// The open approval, else the next queued one.
pub fn waiting(app: &App) -> Option<&ApprovalCallback> {
    app.approval
        .active
        .as_ref()
        .or(app.approval.pending.front())
}

pub fn show_pending(app: &mut App) {
    if !can_wake(app) {
        return;
    }
    let Some(callback) = app.approval.pending.front() else {
        return;
    };
    app.view
        .loading
        .begin_action_required(waiting_label(callback));
    if typing_pause_deadline(app).is_some_and(|deadline| crate::clock::now() < deadline) {
        return;
    }
    let Some(callback) = app.approval.pending.pop_front() else {
        return;
    };
    app.rail.above_answer = false;
    app.approval.open = true;
    app.approval.active = Some(callback);
    crate::terminal_notifier::action_required(app);
    app.approval.list = Default::default();
    app.approval.mount_time = Some(crate::clock::now());
    app.approval.detail_scroll = 0;
    app.approval.detail_callback_id = None;
    app.approval.detail_preview = None;
    app.approval.outside_scope_notice_visible = None;
    preview::load(app);
}

/// Consume one delivered approval, or return `false` so the event loop retains it.
pub fn on_callback_call(app: &mut App, params: &Value) -> bool {
    let Some(raw) = params.get("callback") else {
        return true;
    };
    if raw.pointer("/detail/kind").and_then(Value::as_str) != Some("approval") {
        return true;
    }
    let Ok(callback) = ApprovalCallback::deserialize(raw) else {
        tracing::warn!(?params, "approval callback is malformed");
        return true;
    };
    match app.approval.enqueue(callback) {
        Ok(true) => {
            show_pending(app);
            true
        }
        Ok(false) => true,
        Err(callback) => {
            tracing::debug!(
                callback_id = callback.address.callback_id,
                capacity = MAX_PENDING_APPROVALS,
                "approval backlog full; deferring callback delivery"
            );
            false
        }
    }
}

fn respond(app: &mut App, client: &Arc<Client>, decision: ApprovalDecisionType) {
    let Some(callback) = app.approval.active.as_ref() else {
        return;
    };
    if callback.detail.is_outside_default_scope()
        && decision == ApprovalDecisionType::Approve
        && (!app.approval.is_outside_scope_notice_visible()
            || callback.detail.resolved_path().is_none())
    {
        return;
    }
    app.approval.responding = request::send(app, client, callback, decision);
}

pub fn apply_event(app: &mut App, event: Event) {
    let callback_id = match &event {
        Event::Responded { callback_id }
        | Event::Gone { callback_id }
        | Event::Failed { callback_id, .. }
        | Event::Preview { callback_id, .. } => callback_id,
    };
    if app
        .approval
        .active
        .as_ref()
        .is_none_or(|callback| callback.address.callback_id != *callback_id)
    {
        return;
    }
    match event {
        Event::Responded { .. } | Event::Gone { .. } => {
            resolved::close_active(app);
        }
        Event::Failed { error, .. } => {
            app.approval.responding = false;
            crate::notices::failed(app, &format!("Failed to answer approval: {error}"));
        }
        Event::Preview { output, .. } => {
            app.approval.detail_preview = output;
            app.approval.detail_callback_id = None;
        }
    }
}
