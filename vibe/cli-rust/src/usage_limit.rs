//! The text of a `usage_limit` turn failure (a 402 from billing), by what refused the turn.

use std::cell::Cell;

use serde_json::Value;
use time::format_description;
use time::{Duration, OffsetDateTime, PrimitiveDateTime};

use crate::utils::text::bounded_message;

/// An API-key account's refusal: its wallet has no credit left.
pub const NO_CREDIT_MESSAGE: &str =
    "Your account has no credit left. Add credit, then run /goal resume or retry.";

/// The tail of every Vibe plan line: what to do now.
const ENABLE_PAYG: &str =
    "Enable pay-as-you-go at admin.mistral.ai to keep going, then run /goal resume or retry.";
/// The same for a Team plan, where only an admin can turn pay-as-you-go on.
const ASK_ADMIN_PAYG: &str =
    "Ask an admin to enable pay-as-you-go at admin.mistral.ai to keep going, \
     then run /goal resume or retry.";

thread_local! {
    /// Whether the active account is a Vibe plan (`plan.kind` `chat`), as of the
    /// last frame drawn: the screen's text about a goal billing stopped follows it.
    static VIBE_PLAN: Cell<bool> = const { Cell::new(false) };
}

/// Record the active account's plan for the goal texts below; `ui::draw` sets it each frame.
pub fn set_vibe_plan(vibe_plan: bool) {
    VIBE_PLAN.with(|cell| cell.set(vibe_plan));
}

/// The titles of a goal billing stopped: a Vibe plan's, then an API-key
/// account's. The server sends the first whatever the plan; older sessions
/// stored the second.
pub const GOAL_STOP_TITLES: [&str; 2] =
    ["Goal stopped: out of usage", "Goal stopped: no credit left"];

/// The title of a goal billing stopped: a Vibe plan ran out of its included
/// usage; an API-key account, or one not read yet, has no credit left, as its
/// turn error says.
pub fn goal_stop_title_for(vibe_plan: bool) -> &'static str {
    GOAL_STOP_TITLES[usize::from(!vibe_plan)]
}

/// [`goal_stop_title_for`] the active account, as of the last frame drawn.
pub fn goal_stop_title() -> &'static str {
    goal_stop_title_for(VIBE_PLAN.with(Cell::get))
}

/// [`goal_stop_title`] without "Goal stopped: ", for the goal's status row.
pub fn goal_stop_words() -> &'static str {
    let title = goal_stop_title();
    title.strip_prefix("Goal stopped: ").unwrap_or(title)
}

/// The current time, frozen in replays.
pub fn now() -> OffsetDateTime {
    OffsetDateTime::from_unix_timestamp(crate::clock::unix_now_seconds() as i64)
        .unwrap_or(OffsetDateTime::UNIX_EPOCH)
}

/// Billing's spent-budget sentence as one line, Billing's other refusals as they are, else by plan kind.
pub fn message(account: &Value, server_message: Option<&str>, now: OffsetDateTime) -> String {
    let server_message = server_message.map(str::trim).unwrap_or_default();
    let team = is_team_plan(account);
    if let Some(spent) = Spent::parse(server_message) {
        return spent.line(now, team);
    }
    if OTHER_REFUSALS
        .iter()
        .any(|marker| server_message.contains(marker))
    {
        return bounded_message(without_runtime_prefix(server_message)).into_owned();
    }
    if account.pointer("/plan/kind").and_then(Value::as_str) != Some("chat") {
        return NO_CREDIT_MESSAGE.to_owned();
    }
    Spent::default().line(now, team)
}

/// A Team plan's members can't turn pay-as-you-go on themselves. The title follows
/// Billing's subscription; the name, from whoami, can lag behind it.
fn is_team_plan(account: &Value) -> bool {
    ["/plan/title", "/plan/name"]
        .iter()
        .find_map(|pointer| {
            account
                .pointer(pointer)
                .and_then(Value::as_str)
                .filter(|value| !value.trim().is_empty())
        })
        .is_some_and(|value| value.trim().eq_ignore_ascii_case("team"))
}

/// Billing's text without the runtime's "… failed with HTTP status 402: " in front of it.
fn without_runtime_prefix(message: &str) -> &str {
    message
        .split_once("HTTP status ")
        .and_then(|(_, rest)| rest.split_once(": "))
        .map_or(message, |(_, billing)| billing.trim())
}

/// Words of Billing's refusals that aren't a spent Vibe budget (kazekit `_SPEND_DENIAL_DETAILS`), which show as
/// they are. A spent API budget is one of them: the Vibe line would misname it.
const OTHER_REFUSALS: [&str; 8] = [
    "API budget exhausted",
    "included API usage",
    "spending limit",
    "payment failure",
    "Out of credits",
    "need a subscription",
    "needs a plan",
    "is inactive",
];

/// A spent-budget sentence's window (none when Billing names none), whether it is the plan's, and its reset.
#[derive(Default)]
struct Spent<'a> {
    window: Option<&'a str>,
    is_plans: bool,
    resets_at: Option<OffsetDateTime>,
}

impl<'a> Spent<'a> {
    /// Billing's sentence in any of its wordings, wherever it starts: the runtime may put its own text first.
    fn parse(message: &'a str) -> Option<Self> {
        let start = SUBJECT_STARTS
            .iter()
            .filter_map(|start| message.find(start))
            .min()?;
        let (first, rest) = message[start..].split_once('.')?;
        let (subject, resets_at) = match first.split_once(" · resets ") {
            Some((subject, at)) => (subject, at.strip_suffix(" UTC")),
            None => (
                first,
                rest.trim_start()
                    .strip_prefix("It resets at ")
                    .and_then(|rest| rest.split_once(" UTC."))
                    .map(|(at, _)| at),
            ),
        };
        let (window, is_plans) = subject_window(subject)?;
        let resets_at = resets_at
            .and_then(parse_billing_time)
            .map(PrimitiveDateTime::assume_utc);
        Some(Self {
            window,
            is_plans,
            resets_at,
        })
    }

    fn line(&self, now: OffsetDateTime, team: bool) -> String {
        let window = self
            .window
            .map(|window| format!("{window} "))
            .unwrap_or_default();
        let resets = self
            .resets_at
            .map(|at| format!(" · resets {}", reset_label(at, now)))
            .unwrap_or_default();
        let subject = if self.is_plans {
            format!("Your plan's {window}included Vibe usage is used up")
        } else {
            format!("You've used your {window}included Vibe usage")
        };
        let action = if team { ASK_ADMIN_PAYG } else { ENABLE_PAYG };
        format!("{subject}{resets}. {action}")
    }
}

/// How Billing's spent-budget sentence starts, in its wordings since BILL-1892 and before it
/// (only the month's and the week's of the older wording).
const SUBJECT_STARTS: [&str; 5] = [
    "You've used your ",
    "Your plan's ",
    "Vibe budget exhausted",
    "Monthly Vibe limit reached",
    "Weekly Vibe limit reached",
];

/// The window a spent-budget sentence's subject names, and whether it is the plan's. Only the
/// month and the week are named; another window reads as included usage, unnamed.
fn subject_window(subject: &str) -> Option<(Option<&str>, bool)> {
    match subject {
        "Vibe budget exhausted" | "You've used your included Vibe usage" => {
            return Some((None, false))
        }
        "Your plan's included Vibe usage is used up" => return Some((None, true)),
        _ => {}
    }
    let one_word = |window: &str| !window.is_empty() && !window.contains(' ');
    if let Some(window) = subject
        .strip_prefix("You've used your ")
        .and_then(|rest| rest.strip_suffix(" included Vibe usage"))
    {
        return one_word(window).then_some((known_window(window), false));
    }
    if let Some(window) = subject
        .strip_prefix("Your plan's ")
        .and_then(|rest| rest.strip_suffix(" included Vibe usage is used up"))
    {
        return one_word(window).then_some((known_window(window), true));
    }
    let window = match subject.strip_suffix(" Vibe limit reached")? {
        "Monthly" => "monthly",
        "Weekly" => "weekly",
        _ => return None,
    };
    Some((Some(window), false))
}

/// The window's own word for the month or the week; none for any other window.
fn known_window(window: &str) -> Option<&str> {
    matches!(window, "monthly" | "weekly").then_some(window)
}

/// Billing's reset time, `2026-12-21 09:00`.
fn parse_billing_time(text: &str) -> Option<PrimitiveDateTime> {
    let shape =
        format_description::parse_borrowed::<2>("[year]-[month]-[day] [hour]:[minute]").ok()?;
    PrimitiveDateTime::parse(text, &shape).ok()
}

/// `14:30 UTC` the same day, `Mon 09:00 UTC` within 6 days, `21 Dec 09:00 UTC` further out.
fn reset_label(at: OffsetDateTime, now: OffsetDateTime) -> String {
    let shape = if at.date() == now.date() {
        "[hour]:[minute] UTC"
    } else if at > now && at - now < Duration::days(6) {
        "[weekday repr:short] [hour]:[minute] UTC"
    } else {
        "[day padding:none] [month repr:short] [hour]:[minute] UTC"
    };
    format_description::parse_borrowed::<2>(shape)
        .ok()
        .and_then(|shape| at.format(&shape).ok())
        .unwrap_or_default()
}
