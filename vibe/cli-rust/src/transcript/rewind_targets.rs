//! What rewind goes back to: user messages, and where each goal was set.

use super::{StoredEntry, Transcript};
use crate::collapsed_pastes::Collapsed;
use crate::server::{HistoryEntry, NoticeDetail};

impl Transcript {
    /// Rewind targets as `(entry index, entry id, text)`, in transcript order: the user
    /// messages, and each goal's "Goal set" notice shown as the `/goal` that sets it again.
    pub fn rewind_targets(&self) -> Vec<(usize, String, Collapsed)> {
        let mut targets = self.user_messages();
        for (index, stored) in self.entries.iter().enumerate() {
            let Some(detail) = goal_detail(stored, "set") else {
                continue;
            };
            if !self.goal_ran(goal_id(stored)) || self.is_hidden(index) {
                continue;
            }
            let text = match detail.objective.as_deref() {
                Some(objective) => format!("/goal {objective}"),
                None => "/goal".to_owned(),
            };
            targets.push((index, stored.id.clone(), Collapsed::from(text)));
        }
        targets.sort_unstable_by_key(|(index, _, _)| *index);
        targets
    }

    /// Whether the server marked a continuation that starts the goal: it can rewind before it.
    fn goal_ran(&self, goal: &str) -> bool {
        self.entries.iter().any(|stored| {
            goal_detail(stored, "continued").is_some()
                && goal_id(stored) == goal
                && stored.raw["detail"]["startsGoal"] == true
        })
    }
}

/// Whether the entry `raw` is a "Goal set" notice: rewinding to it gives back a `/goal` command.
pub fn is_goal_start(raw: &serde_json::Value) -> bool {
    raw["type"] == "notice" && raw["detail"]["kind"] == "goal" && raw["detail"]["event"] == "set"
}

fn goal_detail<'a>(stored: &'a StoredEntry, event: &str) -> Option<&'a NoticeDetail> {
    let HistoryEntry::Notice(notice) = &stored.typed else {
        return None;
    };
    let detail = notice.detail.as_ref()?;
    (!stored.local
        && detail.kind.as_deref() == Some("goal")
        && detail.event.as_deref() == Some(event))
    .then_some(detail)
}

fn goal_id(stored: &StoredEntry) -> &str {
    stored.raw["detail"]["goalId"].as_str().unwrap_or_default()
}
