//! Wire types for `/goal`: `PublicGoal`, `goal/set` and `goal/clear`.

use serde::{Deserialize, Deserializer, Serialize};
use serde_json::Value;

/// `GoalStatus`; an unknown status from a newer server reads as `Unknown`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum GoalStatus {
    Active,
    Paused,
    Blocked,
    Complete,
    BudgetLimited,
    UsageLimited,
    #[serde(other)]
    Unknown,
}

/// `GoalBudget`: the budget that stopped a `budget_limited` goal, as the
/// server recorded it; an unknown one from a newer server reads as `Unknown`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ReachedBudget {
    Token,
    Cost,
    #[serde(other)]
    Unknown,
}

/// The subset of the server's `PublicGoal` the client renders.
#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct PublicGoal {
    pub goal_id: String,
    pub revision: u64,
    pub objective: String,
    pub status: GoalStatus,
    #[serde(default)]
    pub status_reason: Option<String>,
    #[serde(default)]
    pub token_budget: Option<u64>,
    #[serde(default)]
    pub tokens_used: u64,
    #[serde(default)]
    pub time_used_seconds: u64,
    /// Omitted while no model the goal used has configured prices.
    #[serde(default, deserialize_with = "lenient_cost")]
    pub cost: Option<GoalCost>,
    /// The spend limit in USD; omitted while the goal has none.
    #[serde(default, deserialize_with = "lenient_usd")]
    pub cost_budget_usd: Option<f64>,
    /// On a `budget_limited` goal, the budget that stopped it.
    #[serde(default)]
    pub reached_budget: Option<ReachedBudget>,
}

/// `GoalCost`: the goal's estimated USD cost from configured model rates.
#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct GoalCost {
    pub amount_usd: f64,
    /// Some model the goal used has no configured prices.
    #[serde(default)]
    pub is_partial: bool,
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    pub models: Vec<GoalModelCost>,
}

/// One model's share of a `GoalCost`; no amount when the model has no prices.
#[derive(Clone, Debug, PartialEq, Deserialize, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct GoalModelCost {
    pub model: String,
    #[serde(default)]
    pub amount_usd: Option<f64>,
}

/// `deserialize_with` reading a null or malformed cost as none (ADR 0014).
pub fn lenient_cost<'de, D: Deserializer<'de>, T: From<GoalCost>>(
    d: D,
) -> Result<Option<T>, D::Error> {
    Ok(GoalCost::deserialize(Value::deserialize(d)?)
        .ok()
        .map(T::from))
}

impl PublicGoal {
    /// Paused because the session closed while the goal was active.
    pub fn suspended(&self) -> bool {
        self.status == GoalStatus::Paused && self.status_reason.as_deref() == Some("suspended")
    }
}

/// `deserialize_with` reading a malformed goal as none rather than failing the session (ADR 0014).
pub fn lenient_goal<'de, D: Deserializer<'de>>(d: D) -> Result<Option<Box<PublicGoal>>, D::Error> {
    Ok(PublicGoal::deserialize(Value::deserialize(d)?)
        .ok()
        .map(Box::new))
}

/// `deserialize_with` reading anything but a positive finite amount as none (ADR 0014).
pub fn lenient_usd<'de, D: Deserializer<'de>>(d: D) -> Result<Option<f64>, D::Error> {
    let amount = Value::deserialize(d)?.as_f64();
    Ok(amount.filter(|amount| amount.is_finite() && *amount > 0.0))
}

/// `goal/set`: create, replace, or edit; an omitted budget keeps it, `Some(None)` removes it.
#[derive(Debug, Default, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct GoalSetParams {
    pub session_id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_goal_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub expected_revision: Option<u64>,
    #[serde(skip_serializing_if = "std::ops::Not::not")]
    pub replace: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub objective: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub status: Option<&'static str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub token_budget: Option<Option<u64>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub cost_budget_usd: Option<Option<f64>>,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct GoalClearParams {
    pub session_id: String,
    pub expected_goal_id: String,
}
