//! `/goal edit`: a multi-line objective, a token budget and a cost budget field.

use crossterm::event::{KeyCode, KeyEvent};

use super::format;
use crate::chat_input::{self, Action};
use crate::proxy_setup::Field;
use crate::server::{GoalSetParams, PublicGoal};
use crate::ui::composer_layout::ComposerLayout;

/// Objective rows shown before the field scrolls.
pub const OBJECTIVE_ROWS: usize = 5;
const EMPTY_OBJECTIVE: &str = "Enter an objective.";

/// The field Tab moves between.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Focus {
    #[default]
    Objective,
    Tokens,
    Cost,
}

pub struct EditForm {
    pub goal_id: String,
    pub revision: u64,
    pub objective: String,
    pub cursor: usize,
    pub anchor: Option<usize>,
    /// First visible objective row and the row width of the last frame.
    pub scroll: usize,
    pub width: u16,
    pub budget: Field,
    pub cost_budget: Field,
    /// The goal's cost budget, so only a change is sent.
    pub cost_budget_usd: Option<f64>,
    /// The session's model has no configured prices and the goal has no cost
    /// budget to remove: Tab skips the cost budget field, which says why.
    pub cost_budget_disabled: bool,
    pub focus: Focus,
    pub error: Option<&'static str>,
}

impl EditForm {
    /// `cost_budget_available`: the session's model has configured prices.
    pub fn new(goal: &PublicGoal, cost_budget_available: bool) -> Self {
        Self {
            goal_id: goal.goal_id.clone(),
            revision: goal.revision,
            cursor: goal.objective.len(),
            objective: goal.objective.clone(),
            anchor: None,
            scroll: 0,
            width: 1,
            budget: Field::new(format::budget_text(goal.token_budget)),
            cost_budget: Field::new(format::cost_budget_text(goal.cost_budget_usd)),
            cost_budget_usd: goal.cost_budget_usd,
            cost_budget_disabled: !cost_budget_available && goal.cost_budget_usd.is_none(),
            focus: Focus::Objective,
            error: None,
        }
    }

    pub fn layout(&self) -> ComposerLayout<'_> {
        ComposerLayout::hard_wrapped(&self.objective, self.cursor, self.width)
    }

    /// Edit the focused field with `key`; Tab, Enter and Esc are the caller's.
    pub fn edit(&mut self, key: &KeyEvent) {
        if self.focus == Focus::Objective && matches!(key.code, KeyCode::Up | KeyCode::Down) {
            let (cursor, _) = self.layout().vertical_offset(key.code == KeyCode::Down);
            self.cursor = cursor;
            self.anchor = None;
            return;
        }
        if let Some(action) = crate::keymap::action_for(key) {
            self.apply(action);
        }
    }

    pub fn apply(&mut self, action: Action) {
        self.error = None;
        let field = match self.focus {
            Focus::Objective => None,
            Focus::Tokens => Some(&mut self.budget),
            Focus::Cost => Some(&mut self.cost_budget),
        };
        if let Some(field) = field {
            if action != Action::Insert('\n') {
                field.edit(action);
            }
            return;
        }
        chat_input::apply(
            &action,
            &mut self.objective,
            &mut self.cursor,
            &mut self.anchor,
        );
    }

    /// Tab moves to the next field, Shift+Tab (`back`) to the previous one, wrapping
    /// past a disabled cost budget field.
    pub fn switch_field(&mut self, back: bool) {
        let next = |focus| match (focus, back) {
            (Focus::Objective, false) | (Focus::Cost, true) => Focus::Tokens,
            (Focus::Tokens, false) | (Focus::Objective, true) => Focus::Cost,
            (Focus::Cost, false) | (Focus::Tokens, true) => Focus::Objective,
        };
        self.focus = next(self.focus);
        if self.focus == Focus::Cost && self.cost_budget_disabled {
            self.focus = next(self.focus);
        }
        match self.focus {
            Focus::Objective => {}
            Focus::Tokens => self.budget.edit(Action::SelectAll),
            Focus::Cost => self.cost_budget.edit(Action::SelectAll),
        }
    }

    /// The `goal/set` edit, or why the form cannot be saved.
    pub fn params(&self) -> Result<GoalSetParams, &'static str> {
        let objective = self.objective.trim();
        if objective.is_empty() {
            return Err(EMPTY_OBJECTIVE);
        }
        let budget = format::parse_budget(&self.budget.text)?;
        let cost_budget = format::parse_cost_budget(&self.cost_budget.text)?;
        // Compared as shown, so an untouched field never sends the budget back.
        let shown = format::cost_budget_text;
        let cost_changed = shown(cost_budget) != shown(self.cost_budget_usd);
        Ok(GoalSetParams {
            expected_goal_id: Some(self.goal_id.clone()),
            expected_revision: Some(self.revision),
            objective: Some(objective.to_owned()),
            token_budget: Some(budget),
            cost_budget_usd: cost_changed.then_some(cost_budget),
            ..Default::default()
        })
    }
}
