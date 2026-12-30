//! Goal text: compact token counts, elapsed time, costs, status labels and budgets.

use crate::server::{GoalCost, GoalStatus, PublicGoal, ReachedBudget};
use crate::utils::text::format_compact_count;

pub use super::notice::{notice_line, notice_parts, notice_reason, NoticeTone};

/// `950`, `12.5K`, `1.2M`.
pub fn tokens(value: u64) -> String {
    format_compact_count(value).replace('k', "K")
}

/// `45s`, `4m`, `1h05m`.
pub fn duration(seconds: u64) -> String {
    match seconds {
        0..=59 => format!("{seconds}s"),
        60..=3599 => format!("{}m", seconds / 60),
        _ => format!("{}h{:02}m", seconds / 3600, seconds % 3600 / 60),
    }
}

/// `12.5K / 50K` with a budget, else `12.5K`.
pub fn usage(goal: &PublicGoal) -> String {
    match goal.token_budget {
        Some(budget) => format!("{} / {}", tokens(goal.tokens_used), tokens(budget)),
        None => tokens(goal.tokens_used),
    }
}

/// `$1.42` or `$0.00`, after `~` when unpriced models leave some usage out. Under a
/// cent reads `~$0.01`: rounded up, so always approximate.
pub fn cost_compact(cost: &GoalCost) -> String {
    usd(cost.amount_usd, cost.is_partial)
}

/// `~$0.42 / $1.00` with a cost budget (`$0.00` before any cost), else the cost alone.
pub fn cost_spent(cost: Option<&GoalCost>, budget: Option<f64>) -> Option<String> {
    let spent = cost.map(cost_compact);
    match budget {
        Some(budget) => Some(format!(
            "{} / {}",
            spent.as_deref().unwrap_or("$0.00"),
            cost_budget_text(Some(budget))
        )),
        None => spent,
    }
}

fn usd(amount: f64, approximate: bool) -> String {
    if amount > 0.0 && amount < 0.01 {
        return "~$0.01".to_owned();
    }
    let text = if amount.is_nan() || amount <= 0.0 {
        "$0.00".to_owned()
    } else {
        format!("${amount:.2}")
    };
    match approximate {
        true => format!("~{text}"),
        false => text,
    }
}

/// Whether the goal's cost budget misses some of its usage: a model without
/// prices ran it, and its usage adds nothing towards the budget.
pub fn cost_budget_misses_usage(goal: &PublicGoal) -> bool {
    goal.cost_budget_usd.is_some() && goal.cost.as_ref().is_some_and(|cost| cost.is_partial)
}

/// What the estimate counts and what it leaves out, naming the unpriced models.
/// `budgeted` says the cost budget does not count them either.
pub fn cost_basis_note(cost: &GoalCost, budgeted: bool) -> String {
    let note = match (cost.is_partial, budgeted) {
        (false, _) => "Estimated from configured model rates (input, cached input, output)",
        (true, false) => "Partial estimate from configured model rates. Excludes unpriced models",
        (true, true) => "Partial estimate. The cost budget doesn't count unpriced models",
    };
    let unpriced: Vec<&str> = cost
        .models
        .iter()
        .filter(|model| model.amount_usd.is_none())
        .map(|model| model.model.as_str())
        .collect();
    match cost.is_partial && !unpriced.is_empty() {
        true => format!("{note}: {}.", unpriced.join(", ")),
        false => format!("{note}."),
    }
}

/// `Claude Opus 5.5 $1.30`, `GLM 5.3 (unpriced)`; none for a single priced model.
pub fn cost_model_lines(cost: &GoalCost) -> Vec<String> {
    let unpriced = cost.models.iter().any(|model| model.amount_usd.is_none());
    if cost.models.len() < 2 && !unpriced {
        return Vec::new();
    }
    let line = |model: &crate::server::GoalModelCost| match model.amount_usd {
        Some(amount) => format!("{} {}", model.model, usd(amount, false)),
        None => format!("{} (unpriced)", model.model),
    };
    cost.models.iter().map(line).collect()
}

/// `token budget reached`, `cost budget reached`, or `budget reached` when the server named neither.
fn budget_reached_text(budget: Option<ReachedBudget>) -> &'static str {
    match budget {
        Some(ReachedBudget::Token) => "token budget reached",
        Some(ReachedBudget::Cost) => "cost budget reached",
        Some(ReachedBudget::Unknown) | None => "budget reached",
    }
}

/// A budget stop's title, naming the budget the server recorded.
pub fn stop_message(budget: Option<ReachedBudget>) -> &'static str {
    match budget {
        Some(ReachedBudget::Token) => "Goal stopped: token budget reached",
        Some(ReachedBudget::Cost) => "Goal stopped: cost budget reached",
        Some(ReachedBudget::Unknown) | None => "Goal stopped: budget reached",
    }
}

/// The goal's status as the panel title and row say it, naming the budget it reached.
pub fn status_label(goal: &PublicGoal) -> &'static str {
    match goal.status {
        GoalStatus::Active => "active",
        GoalStatus::Paused => "paused",
        GoalStatus::Blocked => "blocked",
        GoalStatus::Complete => "complete",
        GoalStatus::BudgetLimited => budget_reached_text(goal.reached_budget),
        GoalStatus::UsageLimited => crate::usage_limit::goal_stop_words(),
        GoalStatus::Unknown => "unknown",
    }
}

/// `12.5K / 50K tokens · ~$0.42 / $1.00 · 4m`: what the goal spent, against its
/// budgets until it is complete.
pub fn spent_summary(goal: &PublicGoal) -> String {
    let complete = goal.status == GoalStatus::Complete;
    let tokens = match complete {
        true => tokens(goal.tokens_used),
        false => usage(goal),
    };
    let budget = goal.cost_budget_usd.filter(|_| !complete);
    let cost = cost_spent(goal.cost.as_ref(), budget);
    let cost = cost.map(|cost| format!("{cost} · ")).unwrap_or_default();
    format!(
        "{tokens} tokens · {cost}{}",
        duration(goal.time_used_seconds)
    )
}

/// The goal row's right part: progress while it runs, else its status.
pub fn row_detail(goal: &PublicGoal) -> String {
    let time = duration(goal.time_used_seconds);
    let cost = |budget| {
        cost_spent(goal.cost.as_ref(), budget)
            .map(|cost| format!("{cost} · "))
            .unwrap_or_default()
    };
    match goal.status {
        GoalStatus::Active => format!("{} · {}{time}", usage(goal), cost(goal.cost_budget_usd)),
        GoalStatus::Complete => {
            format!(
                "complete · {} · {}{time}",
                tokens(goal.tokens_used),
                cost(None)
            )
        }
        GoalStatus::Unknown => String::new(),
        _ => status_label(goal).to_owned(),
    }
}

/// Whether `/goal resume` (or `p` in the panel) applies: the goal stopped and can run again.
pub fn resumable(status: GoalStatus) -> bool {
    matches!(
        status,
        GoalStatus::Paused | GoalStatus::Blocked | GoalStatus::UsageLimited
    )
}

/// A budget as the edit field shows it: `200k`, `1.5m`, or plain digits.
pub fn budget_text(budget: Option<u64>) -> String {
    match budget {
        None => String::new(),
        Some(n) if n >= 1_000_000 && n % 100_000 == 0 => {
            let text = format!("{:.1}", n as f64 / 1_000_000.0);
            format!("{}m", text.trim_end_matches(".0"))
        }
        Some(n) if n >= 1_000 && n % 1_000 == 0 => format!("{}k", n / 1_000),
        Some(n) => n.to_string(),
    }
}

/// The edit field's budget: empty is no budget; digits with an optional `k`/`m` suffix.
pub fn parse_budget(text: &str) -> Result<Option<u64>, &'static str> {
    const INVALID: &str =
        "Enter a positive token budget like 200k, 1.5m or 50000, or leave it empty.";
    let text = text.trim().to_ascii_lowercase();
    if text.is_empty() {
        return Ok(None);
    }
    let (number, scale) = match text.strip_suffix('k') {
        Some(number) => (number, 1_000.0),
        None => match text.strip_suffix('m') {
            Some(number) => (number, 1_000_000.0),
            None => (text.as_str(), 1.0),
        },
    };
    let valid = !number.is_empty()
        && number.chars().all(|c| c.is_ascii_digit() || c == '.')
        && (scale > 1.0 || !number.contains('.'));
    let value = number
        .parse::<f64>()
        .ok()
        .filter(|_| valid)
        .ok_or(INVALID)?;
    let tokens = (value * scale).round();
    if tokens < 1.0 || tokens > u64::MAX as f64 {
        return Err(INVALID);
    }
    Ok(Some(tokens as u64))
}

/// A cost budget as the edit field shows it: `$5.00`, or empty for none.
pub fn cost_budget_text(budget: Option<f64>) -> String {
    budget.map_or_else(String::new, |budget| format!("${budget:.2}"))
}

/// The edit field's cost budget: empty is none; dollars with an optional `$` and cents.
pub fn parse_cost_budget(text: &str) -> Result<Option<f64>, &'static str> {
    const INVALID: &str = "Enter a positive cost budget like 5, 5.00 or $0.50, or leave it empty.";
    let text = text.trim();
    if text.is_empty() {
        return Ok(None);
    }
    let number = text.strip_prefix('$').unwrap_or(text);
    let (whole, cents) = number.split_once('.').unwrap_or((number, "0"));
    let digits = |part: &str| !part.is_empty() && part.chars().all(|c| c.is_ascii_digit());
    let valid = digits(whole) && digits(cents) && cents.len() <= 2;
    let value = number.parse::<f64>().ok().filter(|_| valid);
    value
        .filter(|value| value.is_finite() && *value > 0.0)
        .map(Some)
        .ok_or(INVALID)
}
