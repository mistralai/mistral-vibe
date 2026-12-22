//! `/usage` bottom app: the Vibe plan usage, re-read from `account/read` at open, and the session's agent statistics.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::Value;
use time::format_description::well_known::Rfc3339;
use time::OffsetDateTime;

use crate::app::App;
use crate::server::Client;
use crate::usage_gauge;

const READ_FAILED: &str = "Couldn't read your Vibe plan usage. Try again in a moment.";

/// The open `/usage` app; the account it shows is the footer gauge's cached read.
#[derive(Default)]
pub struct State {
    pub open: bool,
}

/// One agent statistic: a token count with its cached share, or the session cost in dollars.
pub enum Stat {
    Count { tokens: u64, cached: u64 },
    Cost(f64),
}

/// `/usage`, the footer's usage gauge and navigation mode: open the app and re-read the account.
pub fn open(app: &mut App, client: &Arc<Client>) {
    crate::context_app::close(app);
    app.usage_app.open = true;
    usage_gauge::read(app, client);
}

pub fn close(app: &mut App) {
    app.usage_app.open = false;
}

/// The line in place of the gauge while no account is cached for the active model.
pub fn pending_text(app: &App) -> &'static str {
    if app.session.session_id.is_none() {
        return "No active session.";
    }
    match app.whoami.asked_for(usage_gauge::account_model(app)) {
        true => "Reading your Vibe plan usage…",
        false => READ_FAILED,
    }
}

/// The app owns the keyboard while open; Esc/q close it.
pub fn handle_key(app: &mut App, key: KeyEvent) {
    if key
        .modifiers
        .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER)
    {
        return;
    }
    if matches!(key.code, KeyCode::Esc | KeyCode::Char('q')) {
        close(app);
    }
}

/// The account read for the active model's credential, once one is cached.
pub fn account(app: &App) -> Option<&Value> {
    let reads = app.whoami.hit(usage_gauge::account_model(app))?;
    Some(&reads.account)
}

/// The statistics `/status` and this app show, labelled as `/status` names them.
pub fn agent_statistics(app: &App) -> [(&'static str, Stat); 6] {
    let stats = &app.session.stats;
    let count = |tokens, cached| Stat::Count { tokens, cached };
    [
        ("Steps", count(stats.steps, 0)),
        (
            "Session Prompt Tokens",
            count(stats.session_prompt_tokens, stats.session_cached_tokens),
        ),
        (
            "Session Completion Tokens",
            count(stats.session_completion_tokens, 0),
        ),
        ("Session Total LLM Tokens", count(stats.total_tokens(), 0)),
        (
            "Last Turn Tokens",
            count(
                stats.last_turn_prompt_tokens + stats.last_turn_completion_tokens,
                stats.last_turn_cached_tokens,
            ),
        ),
        ("Cost", Stat::Cost(stats.cost())),
    ]
}

/// Why an account without a budget has no Vibe plan usage, worded like `vibe-acp`'s `/usage`.
pub fn no_budget_reason(account: &Value) -> &'static str {
    let text = |pointer| account.pointer(pointer).and_then(Value::as_str);
    let status = text("/status");
    if matches!(status, Some("missing_key" | "unauthorized")) {
        return "Sign in to Mistral to see your Vibe plan usage.";
    }
    let team = [text("/plan/name"), text("/plan/title")]
        .into_iter()
        .any(|value| value.is_some_and(|value| value.trim().eq_ignore_ascii_case("team")));
    match text("/plan/kind") {
        None => "No Vibe plan usage to show. It needs a Vibe plan and a Mistral model.",
        Some("api") => "Your API key is billed per use, so there is no Vibe plan usage to show.",
        Some("mistral_code") => "Codestral keys have no Vibe plan usage to show.",
        _ if status == Some("unavailable") => {
            "Vibe plan usage only counts Mistral models. Switch to a Mistral model to see it."
        }
        _ if team => "Couldn't read your Team plan usage. Your admin can see it.",
        _ => READ_FAILED,
    }
}

/// A Vibe plan window inside the month that the app shows (#96857's `budget.windows`): the week.
pub struct Window {
    pub label: String,
    pub percent: f64,
    /// When it resets, that it starts with the next included usage, or that it has none.
    pub note: String,
    /// When a spent window resets; `None` while not spent or when Billing sends no reset.
    spent_until: Option<OffsetDateTime>,
    spent: bool,
}

/// The windows the app knows, in Billing's order: the week, or none on a plan without one.
pub fn windows(account: &Value) -> Vec<Window> {
    let listed = account.pointer("/budget/windows").and_then(Value::as_array);
    listed.into_iter().flatten().filter_map(window).collect()
}

fn window(raw: &Value) -> Option<Window> {
    // Billing's other windows are left out: not shown, and not counted for the pause.
    let label = match raw.get("name")?.as_str()? {
        "week" => "Week".to_owned(),
        _ => return None,
    };
    let percent = raw.get("usagePercentage")?.as_f64()?;
    let resets_at = raw
        .get("resetsAt")
        .and_then(Value::as_str)
        .and_then(|at| OffsetDateTime::parse(at, &Rfc3339).ok());
    // Spent only at 100% itself: Billing still serves 99.6%.
    let spent = percent >= 100.0;
    let note = match resets_at {
        Some(at) => format!("Resets {}", reset_time(at)),
        // Billing sends a window staff set to 0 as spent, with no reset: waiting won't help.
        None if spent => "No included usage here".to_owned(),
        // With another limit spent, a request alone doesn't start it.
        None if percent <= 0.0 => "Starts with your next included usage".to_owned(),
        // Started, but Billing sent no reset time yet.
        None => "Reset time not known yet".to_owned(),
    };
    Some(Window {
        label,
        percent,
        note,
        spent_until: resets_at.filter(|_| spent),
        spent,
    })
}

/// The line under the gauge: the reset date, then what happens past the allowance.
pub fn budget_note(account: &Value) -> String {
    let budget = account.get("budget");
    let field = |key| budget.and_then(|budget| budget.get(key));
    let used = field("usagePercentage")
        .and_then(Value::as_f64)
        .unwrap_or_default();
    let reset = field("resetAt")
        .and_then(Value::as_str)
        .and_then(reset_date)
        .map(|date| format!("Resets on {date}"));
    let spent_week = windows(account).into_iter().find(|w| w.spent);
    let past = match field("paygEnabled").and_then(Value::as_bool) == Some(true) {
        true => "Pay-as-you-go on: usage past 100% is billed".to_owned(),
        false if used >= 100.0 => "Vibe Code is paused until it resets".to_owned(),
        // Said once, on the month's note: Vibe Code runs again when the week resets.
        false if spent_week.is_some() => match spent_week.and_then(|week| week.spent_until) {
            Some(reset) => format!("Vibe Code is paused until {}", reset_time(reset)),
            // A spent week with no reset: no date to promise.
            None => "Vibe Code is paused".to_owned(),
        },
        false => "Pay-as-you-go off: Vibe Code pauses at 100%".to_owned(),
    };
    reset
        .into_iter()
        .chain([past])
        .collect::<Vec<_>>()
        .join(" · ")
}

/// `1 Dec 2026` from an RFC 3339 timestamp, in the timestamp's own offset.
fn reset_date(reset_at: &str) -> Option<String> {
    let reset = OffsetDateTime::parse(reset_at, &Rfc3339).ok()?;
    let month = reset.month().to_string();
    Some(format!("{} {} {}", reset.day(), &month[..3], reset.year()))
}

/// `Mon 21 Dec, 09:00 UTC`: unlike the month, the week resets at a time of day, in UTC.
fn reset_time(at: OffsetDateTime) -> String {
    let at = at.to_offset(time::UtcOffset::UTC);
    let weekday = at.weekday().to_string();
    let month = at.month().to_string();
    let (h, m, _) = at.to_hms();
    format!(
        "{} {} {}, {h:02}:{m:02} UTC",
        &weekday[..3],
        at.day(),
        &month[..3],
    )
}
