//! A turn's details: the steps between its prompt and its final answer, one `Worked for` group per segment between the user's rows.

mod elapsed;

use std::ops::RangeInclusive;

use super::{goal_notice, StoredEntry, Transcript};
use crate::server::{is_discarded_draft, is_steer, HistoryEntry};

/// Key prefix of a `Worked for` group in the expanded set, followed by the id of the row it follows.
pub const KEY_PREFIX: &str = "turn-details:";

/// Steps of a settled turn between two of the user's rows or its final answer, under one `Worked for` group.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TurnDetails {
    /// The group's key in the expanded set: [`KEY_PREFIX`] and the id of the prompt or user row it follows.
    pub key: String,
    /// Entry index of the first step, which carries the group header.
    pub first: usize,
    /// Entry index of the last step.
    pub last: usize,
    /// Entry index of the last step that paints a row, where the rail closes; set by the layout.
    pub close: usize,
    /// Intermediate assistant messages in the group.
    pub messages: usize,
    /// Tool calls in the group.
    pub tools: usize,
    /// Milliseconds the group worked, as `elapsed::worked_ms` counts them; `None` unless the
    /// row it follows and the row after it carry a creation time.
    pub elapsed_ms: Option<u64>,
}

impl TurnDetails {
    /// Whether the entry at `index` is one of the group's steps.
    pub fn contains(&self, index: usize) -> bool {
        (self.first..=self.last).contains(&index)
    }

    /// `Worked for 1m 12s · 2 messages · 3 tool calls`, leaving out an unknown duration and zero counts.
    pub fn label(&self) -> String {
        let counts = [(self.messages, "message"), (self.tools, "tool call")];
        let mut parts: Vec<String> = self.elapsed_ms.map(worked_for).into_iter().collect();
        parts.extend(
            counts
                .into_iter()
                .filter(|(count, _)| *count > 0)
                .map(|(count, noun)| match count {
                    1 => format!("1 {noun}"),
                    _ => format!("{count} {noun}s"),
                }),
        );
        let label = parts.join(" · ");
        match (self.elapsed_ms, label.is_empty()) {
            (Some(_), _) => label,
            (None, true) => "Worked".to_owned(),
            (None, false) => format!("Worked · {label}"),
        }
    }
}

/// `Worked for <1s`, `Worked for 12s`, `Worked for 1m 12s`, `Worked for 1h 2m 3s`.
fn worked_for(elapsed_ms: u64) -> String {
    format!("Worked for {}", crate::utils::datetime::elapsed(elapsed_ms))
}

impl Transcript {
    /// The groups of the settled turn the prompt at `index` opens, split at the user's own rows; empty while it runs.
    pub fn turn_details(&self, index: usize, running: bool) -> Vec<TurnDetails> {
        let Some(answer) = self.settled_answer(index, running) else {
            return Vec::new();
        };
        let mut groups = Vec::new();
        let mut opener = index;
        for at in index + 1..=answer {
            if at == answer || self.opens_steps(at) {
                groups.extend(self.steps_between(index..=answer, opener, at));
                opener = at;
            }
        }
        groups
    }

    /// The final answer of the settled turn the prompt at `index` opens; `None` while it runs or was interrupted.
    fn settled_answer(&self, index: usize, running: bool) -> Option<usize> {
        let stored = self.entries.get(index)?;
        if !self.is_prompt(index) || stored.pending || stored.fired_loop.is_some() {
            return None;
        }
        let next = self.next_prompt(index);
        if running && next.is_none() {
            return None;
        }
        let end = next.unwrap_or(self.entries.len());
        let answer = (index + 1..end).rev().find(|&at| self.is_answer(at))?;
        // An interrupted turn has no final answer: its last message may be a step cut short.
        let after = |at: usize| at > answer && self.is_model_step(at) || self.interrupted(at);
        (!(answer..end).any(after)).then_some(answer)
    }

    /// The group of the steps after `opener`, the prompt or a row of the user's own, and before `end`, in `turn`.
    fn steps_between(
        &self,
        turn: RangeInclusive<usize>,
        opener: usize,
        end: usize,
    ) -> Option<TurnDetails> {
        let steps: Vec<usize> = (opener + 1..end)
            .filter(|&at| self.in_details(at))
            .collect();
        let (&first, &last) = (steps.first()?, steps.last()?);
        let (mut messages, mut tools, mut thought) = (0, 0, false);
        for &at in &steps {
            match &self.entries[at].typed {
                HistoryEntry::Message(_) if self.is_shown_reply(at) => messages += 1,
                HistoryEntry::Effect(_) => tools += 1,
                HistoryEntry::Reasoning(_) => thought = true,
                _ => {}
            }
        }
        let opened = &self.entries[opener];
        (messages + tools > 0 || thought).then(|| TurnDetails {
            key: format!("{KEY_PREFIX}{}", opened.id),
            first,
            last,
            close: last,
            messages,
            tools,
            elapsed_ms: elapsed::worked_ms(
                &self.entries[turn.clone()],
                opener - turn.start(),
                end - turn.start(),
            ),
        })
    }

    /// Every `Worked for` group key a prompt or a row of the user's own opens, which Ctrl+O unfolds.
    pub fn details_keys(&self) -> Vec<String> {
        let openers = (0..self.entries.len()).filter(|&at| self.opens_steps(at));
        openers
            .map(|at| format!("{KEY_PREFIX}{}", self.entries[at].id))
            .collect()
    }

    /// The `Worked for` group key the row `id` opens, set ahead of its details while Ctrl+O expands all.
    pub fn details_key(&self, id: &str) -> Option<String> {
        let index = *self.indices.get(id)?;
        // A subagent result makes the reply it woke the model after open a group.
        let index = self.woke_after(index).unwrap_or(index);
        let id = &self.entries[index].id;
        self.opens_steps(index).then(|| format!("{KEY_PREFIX}{id}"))
    }

    /// A shown row of the user's own (a prompt, a steer, a `!` command, answers), a goal notice
    /// or a reply a subagent's result woke the model after: the steps after it form a new group.
    fn opens_steps(&self, index: usize) -> bool {
        let stands_apart = self.is_users(index)
            || goal_notice::is_server_goal(&self.entries[index])
            || self.answers_before_wake(index);
        stands_apart && !self.is_hidden(index)
    }

    /// A reply the model ended on, then only waited until a subagent's result woke it.
    fn answers_before_wake(&self, index: usize) -> bool {
        if !self.is_answer(index) {
            return false;
        }
        let next = (index + 1..self.entries.len()).find(|&at| {
            self.is_subagent_result(at)
                || self.is_users(at) && !self.is_hidden(at)
                || self.is_model_step(at) && !self.is_wait(at)
        });
        next.is_some_and(|wake| self.woke_after(wake) == Some(index))
    }

    /// The reply the subagent result at `index` woke the model after, when the user asked it
    /// something after the subagent started: that reply answered them and stays shown.
    fn woke_after(&self, index: usize) -> Option<usize> {
        if !self.is_subagent_result(index) {
            return None;
        }
        let shown_users = |at: &usize| self.is_users(*at) && !self.is_hidden(*at);
        let reply = (0..index)
            .rev()
            .take_while(|at| !shown_users(at))
            .find(|&at| self.is_model_step(at) && !self.is_wait(at))
            .filter(|&at| self.is_answer(at))?;
        // A subagent this segment started is the reply's own work: the reply is a step.
        let spawned = (0..reply)
            .rev()
            .take_while(|at| !shown_users(at))
            .any(|at| super::subagent::is_effect(&self.entries[at].typed) && !self.is_wait(at));
        (!spawned).then_some(reply)
    }

    /// A subagent's result reaching the session: a completed one attaches to its spawn row.
    fn is_subagent_result(&self, index: usize) -> bool {
        let typed = &self.entries[index].typed;
        matches!(typed, HistoryEntry::AgentResult(_))
            || super::subagent::notification(typed).is_some()
    }

    /// The model waiting for background work or a subagent.
    fn is_wait(&self, index: usize) -> bool {
        matches!(&self.entries[index].typed, HistoryEntry::Effect(effect)
            if effect.is_model_wait() || effect.is_subagent_wait())
    }

    /// The last step of `details` that paints a row: a folded tool group paints only its first call.
    pub fn closing_step(&self, details: &TurnDetails, expanded: impl Fn(&str) -> bool) -> usize {
        self.lines_from(details.first)
            .take_while(|entry| entry.index <= details.last)
            .filter(|entry| details.contains(entry.index))
            .filter(|entry| {
                (entry.group.as_ref()).is_none_or(|group| group.first || expanded(&group.key))
            })
            .last()
            .map_or(details.last, |entry| entry.index)
    }

    /// The settled prompt whose turn the entry at `index` belongs to, if any.
    pub fn turn_prompt(&self, index: usize) -> Option<usize> {
        (0..index.min(self.entries.len()))
            .rev()
            .find(|&at| self.is_prompt(at) && !self.entries[at].pending)
    }

    /// An interrupt marker, or an entry the server discarded because the turn was interrupted.
    fn interrupted(&self, index: usize) -> bool {
        let stored = &self.entries[index];
        matches!(stored.typed, HistoryEntry::Interrupt(_))
            || stored.raw["outcome"]["cause"] == "interrupt"
    }

    /// Whether the entry at `index` folds into its turn's group: a painted row not of the user's own nor a goal notice.
    fn in_details(&self, index: usize) -> bool {
        let stored = &self.entries[index];
        !self.is_users(index)
            && !goal_notice::is_server_goal(stored)
            && !self.is_hidden(index)
            && !super::grouping::renders_nothing(&stored.typed, stored.local)
    }

    /// The settled prompt opening the turn after the one `index` opens; a queued one has no turn yet.
    fn next_prompt(&self, index: usize) -> Option<usize> {
        (index + 1..self.entries.len())
            .find(|&at| self.is_prompt(at))
            .filter(|&at| !self.entries[at].pending)
    }

    /// A shown user message opening a turn: not a subagent notification, a packed prompt or a steer.
    fn is_prompt(&self, index: usize) -> bool {
        let stored = &self.entries[index];
        is_user(stored) && !self.is_hidden(index) && !stored.follows_user && !is_steer(&stored.raw)
    }

    /// A model step: a server tool call, reasoning or kept reply; not a notice, checkpoint or client row.
    fn is_model_step(&self, index: usize) -> bool {
        let stored = &self.entries[index];
        let step = matches!(
            stored.typed,
            HistoryEntry::Effect(_) | HistoryEntry::Reasoning(_)
        );
        let shown = !stored.local && !self.is_hidden(index);
        shown && !self.is_users(index) && (step || self.is_shown_reply(index))
    }

    /// The user's own row: a message, a `!` command or answered questions, which stay shown like a steer.
    fn is_users(&self, index: usize) -> bool {
        let stored = &self.entries[index];
        let manual = !super::grouping::groups_with_tools(&stored.typed)
            && super::grouping::effect_kind(&stored.typed) == Some("shell");
        // A /btw row is the user's own way back into a thread: no folded group hides it or the thread.
        let side_chat = crate::side_question::row_thread(&stored.id).is_some()
            || crate::side_question::in_thread(&stored.id);
        is_user(stored)
            || manual
            || side_chat
            || super::grouping::is_answered_question(&stored.typed)
    }

    fn is_answer(&self, index: usize) -> bool {
        !self.entries[index].local && !self.is_hidden(index) && self.is_shown_reply(index)
    }

    /// A non-empty assistant message the model kept.
    fn is_shown_reply(&self, index: usize) -> bool {
        let stored = &self.entries[index];
        match &stored.typed {
            HistoryEntry::Message(message) => {
                message.role == "assistant"
                    && !is_discarded_draft(&stored.raw)
                    && !message.text("").trim().is_empty()
            }
            _ => false,
        }
    }
}

fn is_user(stored: &StoredEntry) -> bool {
    matches!(&stored.typed, HistoryEntry::Message(message) if message.role == "user")
}
