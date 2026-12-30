//! Goal transcript notices: their glyph, tone, parts and a stop's reason.

use super::format::{cost_spent, duration, stop_message, tokens};

/// `12.5K tokens` or `12.5K / 50K tokens`; nothing before the goal spent any.
fn spent(used: u64, budget: Option<u64>) -> Option<String> {
    if used == 0 {
        return None;
    }
    Some(match budget {
        Some(budget) => format!("{} / {} tokens", tokens(used), tokens(budget)),
        None => format!("{} tokens", tokens(used)),
    })
}

/// How a goal notice line is colored.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NoticeTone {
    Accent,
    Success,
    Warning,
}

/// A stop notice's title: what stopped the goal, without the server's reason.
fn stop_title(detail: &crate::server::NoticeDetail) -> Option<&'static str> {
    match detail.event.as_deref()? {
        "blocked" => Some("Goal blocked"),
        "usage_limited" => Some(crate::usage_limit::goal_stop_title()),
        "budget_limited" => Some(stop_message(detail.reached_budget)),
        _ => None,
    }
}

/// A goal notice on one line: its parts, then its stop reason, joined by ` · `.
pub fn notice_line(detail: &crate::server::NoticeDetail, message: &str) -> String {
    let (_, _, parts) = notice_parts(detail, message);
    let reason = notice_reason(detail, message);
    parts
        .into_iter()
        .chain(reason)
        .collect::<Vec<_>>()
        .join(" · ")
}

/// Why a stop notice's goal stopped and what to do next, in the server's
/// words after its title: `The turn failed: … Run /goal resume to try again.`
pub fn notice_reason(detail: &crate::server::NoticeDetail, message: &str) -> Option<String> {
    let title = stop_title(detail)?;
    // A usage stop's server text has either title, whichever the account shows.
    let past_title = if detail.event.as_deref() == Some("usage_limited") {
        crate::usage_limit::GOAL_STOP_TITLES
            .iter()
            .find_map(|stored| message.strip_prefix(stored))
    } else {
        message.strip_prefix(title)
    };
    let reason = match past_title {
        Some(rest) => rest.trim_start_matches(|c: char| c == ':' || c.is_whitespace()),
        // A budget stop says nothing past its title, whatever the server named it.
        None if detail.event.as_deref() == Some("budget_limited") => "",
        None => message.trim(),
    };
    let mut chars = reason.chars();
    let first = chars.next()?;
    Some(first.to_uppercase().chain(chars).collect())
}

/// A goal transcript notice: its glyph and tone, then its parts joined by ` · `.
/// A stop notice's reason, from [`notice_reason`], goes on its own rows.
pub fn notice_parts(
    detail: &crate::server::NoticeDetail,
    message: &str,
) -> (&'static str, NoticeTone, Vec<String>) {
    let event = detail.event.as_deref().unwrap_or_default();
    let tokens_used = detail.tokens_used.unwrap_or(0);
    let objective = detail.objective.clone().filter(|text| !text.is_empty());
    let head = |text: &str| vec![text.to_owned()];
    if let Some(title) = stop_title(detail) {
        let mut parts = head(title);
        parts.extend(spent(tokens_used, detail.token_budget));
        parts.extend(cost_spent(detail.cost.as_deref(), detail.cost_budget_usd));
        parts.push(duration(detail.time_used_seconds.unwrap_or(0)));
        return ("!", NoticeTone::Warning, parts);
    }
    match event {
        "set" => {
            let mut parts = head("Goal set");
            parts.extend(objective);
            ("◆", NoticeTone::Accent, parts)
        }
        "edited" => {
            let mut parts = head("Goal edited");
            parts.extend(objective);
            ("◆", NoticeTone::Accent, parts)
        }
        "paused" => ("◆", NoticeTone::Accent, head("Goal paused")),
        "resumed" => ("◆", NoticeTone::Accent, head("Goal resumed")),
        "cleared" => ("◆", NoticeTone::Accent, head("Goal cleared")),
        "continued" => {
            let mut parts = head("Working on the goal");
            parts.extend(detail.continuation.map(|n| format!("continuation {n}")));
            parts.extend(spent(tokens_used, detail.token_budget));
            ("◆", NoticeTone::Accent, parts)
        }
        "completed" => {
            let mut parts = head("Goal complete");
            parts.extend(spent(tokens_used, None));
            parts.extend(cost_spent(detail.cost.as_deref(), None));
            parts.push(duration(detail.time_used_seconds.unwrap_or(0)));
            // Last, so the counts stay on the first row and the objective wraps.
            parts.extend(objective);
            ("✓", NoticeTone::Success, parts)
        }
        _ => {
            let text = if message.is_empty() {
                "Goal updated"
            } else {
                message
            };
            ("!", NoticeTone::Warning, head(text))
        }
    }
}
