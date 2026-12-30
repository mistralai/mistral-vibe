//! Which entries render, and the summary of each packed tool group.

use std::collections::HashSet;

use serde_json::Value;

use super::StoredEntry;
use crate::server::{CheckpointEntry, EffectEntry, HistoryEntry, NoticeDetail};

pub(crate) const KEY_PREFIX: &str = "tool-group:";

/// Calls per kind in first-seen order.
pub type KindCounts<'a> = Vec<(&'a str, usize)>;

pub struct Group<'a> {
    pub key: String,
    pub first: bool,
    pub last: bool,
    pub finalized: bool,
    /// Settled calls, and every call of a finalized group; empty except on the group's first entry.
    pub kinds: KindCounts<'a>,
    /// Calls of a live group still running; empty except on the group's first entry.
    pub running: KindCounts<'a>,
    pub reasoning: bool,
    /// A reasoning row of the live group is still streaming.
    pub thinking: bool,
    /// Hook lines in the group: the header counts them when it has nothing else.
    pub hooks: usize,
    /// How long the settled group took; `None` while a call has no result, off its first entry, under a second,
    /// or without a real end (no timestamps, or history rebuilt with each entry stamped once).
    pub elapsed_ms: Option<u64>,
}

impl Group<'_> {
    /// Running calls, then settled ones, then reasoning, then the settled duration: `Called 2 tools, thought · 12s`.
    pub fn label(&self) -> String {
        let label = self.summary();
        match self.elapsed_ms {
            Some(ms) => format!("{label} · {}", crate::utils::datetime::elapsed(ms)),
            None => label,
        }
    }

    fn summary(&self) -> String {
        let mut labels = segments(&self.running, true);
        labels.extend(segments(&self.kinds, false));
        if self.reasoning {
            labels.push(if self.thinking { "thinking" } else { "thought" }.to_owned());
        }
        // Model-call hooks can line up with no tool between them.
        if labels.is_empty() && self.hooks > 0 {
            let noun = if self.hooks == 1 { "hook" } else { "hooks" };
            let verb = if self.finalized { "ran" } else { "running" };
            labels.push(format!("{verb} {} {noun}", self.hooks));
        }
        let mut label = labels.join(", ");
        if let Some(first) = label.get_mut(0..1) {
            first.make_ascii_uppercase();
        }
        label
    }
}

/// Kinds sharing a verb merge into one segment: `ran 2 commands and 1 search`.
/// A wait reads as what the agent does, not as a counted call. The main view
/// hides a running one behind the waiting status line; a subagent's view
/// shows it, so it reads as still waiting there.
fn segments(kinds: &[(&str, usize)], running: bool) -> Vec<String> {
    let mut verbs: Vec<(String, Vec<String>)> = Vec::new();
    for &(kind, count) in kinds {
        if let Some(phrase) = uncounted(kind, running) {
            verbs.push((phrase.to_owned(), Vec::new()));
            continue;
        }
        let (verb, noun) = category_terms(kind, count, running);
        let counted = format!("{count} {noun}");
        match verbs.iter_mut().find(|(seen, _)| seen == verb) {
            Some((_, nouns)) => nouns.push(counted),
            None => verbs.push((verb.to_owned(), vec![counted])),
        }
    }
    verbs
        .into_iter()
        .map(|(verb, nouns)| match nouns.is_empty() {
            true => verb,
            false => format!("{verb} {}", join_and(&nouns)),
        })
        .collect()
}

/// The whole segment of a kind that reads without a count.
fn uncounted(kind: &str, running: bool) -> Option<&'static str> {
    (kind == "wait").then_some(match running {
        true => "waiting for background work",
        false => "waited for background work",
    })
}

/// Reasoning, hook notices, and agent effects share one group. A user's `!`
/// command uses the same effect kind as an agent shell call but stays standalone.
pub fn groups_with_tools(entry: &HistoryEntry) -> bool {
    match entry {
        HistoryEntry::Reasoning(_) => true,
        HistoryEntry::Notice(notice) => notice
            .detail
            .as_ref()
            .and_then(|detail| detail.kind.as_deref())
            .is_some_and(|kind| kind.starts_with("hook_")),
        HistoryEntry::Effect(effect) => {
            let Some(detail) = effect.detail.as_ref() else {
                return true;
            };
            detail.tool_name.as_deref() != Some("shell") && !effect.is_question()
        }
        _ => false,
    }
}

/// An `ask_user_question` call, which shows open by default.
pub fn is_question(entry: &HistoryEntry) -> bool {
    matches!(entry, HistoryEntry::Effect(effect) if effect.is_question())
}

/// Entries that show open until the user folds them: a question, and the user's
/// own `!` command, whose output is what they asked to see.
pub fn opens_unfolded(entry: &HistoryEntry) -> bool {
    is_question(entry) || is_manual_shell(entry)
}

/// A user's `!` command: the standalone `shell` tool, not an agent's bash call.
pub(crate) fn is_manual_shell(entry: &HistoryEntry) -> bool {
    let HistoryEntry::Effect(effect) = entry else {
        return false;
    };
    effect
        .detail
        .as_ref()
        .is_some_and(|detail| detail.tool_name.as_deref() == Some("shell"))
}

/// Answered questions: the user's input, which sits outside `Worked for` groups like a steer.
pub fn is_answered_question(entry: &HistoryEntry) -> bool {
    matches!(entry, HistoryEntry::Effect(effect) if effect.is_answered())
}

pub fn effect_kind(entry: &HistoryEntry) -> Option<&str> {
    let HistoryEntry::Effect(effect) = entry else {
        return None;
    };
    effect.kind()
}

/// Whether the entry paints no transcript row: a callback (the approval panel
/// is transient), a server notice that only drives side effects (`push_notice`
/// in `ui/transcript/entry/notice.rs` is the dispatch this must mirror), a
/// server checkpoint other than a painted compaction, resume, summary or model change, or an
/// unrecognized type. Such rows must not break a run of tool calls into
/// consecutive blocks: all calls between them collapse into one block.
pub fn renders_nothing(entry: &HistoryEntry, local: bool) -> bool {
    if groups_with_tools(entry) {
        return false;
    }
    match entry {
        HistoryEntry::Callback(_) | HistoryEntry::Unknown => true,
        HistoryEntry::Checkpoint(checkpoint) => {
            !local
                && !(checkpoint.kind == "model_change"
                    || checkpoint.kind == RELOCATION
                    || checkpoint.kind == SUMMARY
                    || paints_compaction(checkpoint)
                    || paints_resumed(checkpoint))
        }
        // A fired loop paints on its prompt; goal notices are the only server notices with a row.
        HistoryEntry::Notice(_) => !local && !super::goal_notice::is_goal(entry),
        // A subagent's answer attaches to its effect; only a Turn that ended early has a row.
        HistoryEntry::AgentResult(result) => !result.ended_early(),
        _ => false,
    }
}

/// The checkpoint a session's move to another folder (`/cd`) leaves in its history.
pub const RELOCATION: &str = "relocation";

/// The checkpoint standing for a summarized part of the history; its details hold the summary.
pub const SUMMARY: &str = "summary";

/// Whether a server checkpoint paints as a compaction row. `/compact` paints its
/// own local row, so a manual compaction paints none, live or resumed.
pub fn paints_compaction(checkpoint: &CheckpointEntry) -> bool {
    checkpoint.kind == "compaction"
        && checkpoint.details.get("trigger").and_then(Value::as_str) != Some("manual")
}

/// Whether a server checkpoint marks a turn carried on after a restart.
pub fn paints_resumed(checkpoint: &CheckpointEntry) -> bool {
    checkpoint.kind == "resumed"
}

/// Whether a settled compaction checkpoint records a failed attempt.
pub fn compaction_failed(checkpoint: &CheckpointEntry) -> bool {
    checkpoint
        .details
        .get("error")
        .is_some_and(|error| !error.is_null())
}

/// Milliseconds from the earliest member's creation to the latest member's last update.
/// `None` unless a member was updated after its creation: history rebuilt from stored
/// messages stamps every entry once, with no real end.
pub(super) fn span_ms<'a>(members: impl Iterator<Item = &'a StoredEntry>) -> Option<u64> {
    let (mut start, mut end, mut updated) = (u64::MAX, 0, false);
    for stored in members {
        let (Some(created), Some(last)) = (
            stored.raw["createdAt"].as_u64(),
            stored.raw["updatedAt"].as_u64(),
        ) else {
            continue;
        };
        (start, end, updated) = (start.min(created), end.max(last), updated || last > created);
    }
    updated.then(|| end.saturating_sub(start))
}

/// The kind a group counts an effect under: unknown or missing kinds share `tool`.
pub fn label_kind(kind: Option<&str>) -> &str {
    match kind {
        Some(kind) if category(kind).is_some() => kind,
        _ => "tool",
    }
}

/// Kinds in first-seen order, as `(running, settled)`: a live group's call runs until it settles.
pub(super) fn count_kinds<'a>(
    effects: impl Iterator<Item = &'a EffectEntry>,
    live: bool,
) -> (KindCounts<'a>, KindCounts<'a>) {
    let mut running = KindCounts::new();
    let mut settled = KindCounts::new();
    let mut paths = HashSet::new();
    for effect in effects {
        let kind = match effect.is_model_wait() {
            true => "wait",
            false => label_kind(effect.kind()),
        };
        let kinds = match live && !effect.is_terminal() {
            true => &mut running,
            false => &mut settled,
        };
        let repeat = file_path(kind, effect).is_some_and(|path| !paths.insert((kind, path)));
        match kinds.iter_mut().find(|(seen, _)| *seen == kind) {
            Some((_, count)) => *count += usize::from(!repeat),
            None => kinds.push((kind, 1)),
        }
    }
    (running, settled)
}

/// The target of a call whose kind counts files (`read 2 files`).
fn file_path<'a>(kind: &str, effect: &'a EffectEntry) -> Option<&'a str> {
    if !matches!(kind, "file_read" | "file_edit" | "file_write") {
        return None;
    }
    effect.input()?.get("filePath")?.as_str()
}

/// The verb and noun of `{verb} {count} {noun}`, e.g. `read 10 files`.
fn category_terms(kind: &str, count: usize, running: bool) -> (&'static str, &'static str) {
    let (done, active, one, many) =
        category(kind).unwrap_or(("called", "calling", "tool", "tools"));
    let verb = if running { active } else { done };
    let noun = if count == 1 { one } else { many };
    (verb, noun)
}

/// `a`, `a and b`, `a, b and c`.
fn join_and(items: &[String]) -> String {
    match items.split_last() {
        Some((last, rest)) if !rest.is_empty() => format!("{} and {last}", rest.join(", ")),
        _ => items.join(""),
    }
}

/// Past verb, running verb, and singular and plural nouns of a known kind.
fn category(kind: &str) -> Option<(&'static str, &'static str, &'static str, &'static str)> {
    Some(match kind {
        "file_read" => ("read", "reading", "file", "files"),
        "file_edit" => ("edited", "editing", "file", "files"),
        "file_write" => ("wrote", "writing", "file", "files"),
        "file_search" => ("ran", "running", "search", "searches"),
        "shell" => ("ran", "running", "command", "commands"),
        "web_search" => ("ran", "running", "web search", "web searches"),
        "web_fetch" => ("fetched", "fetching", "page", "pages"),
        "todo" => ("updated todos", "updating todos", "time", "times"),
        "user_question" => ("asked", "asking", "question", "questions"),
        "skill" => ("loaded", "loading", "skill", "skills"),
        "subagent" => ("ran", "running", "subagent", "subagents"),
        "worktree" => ("created", "creating", "worktree", "worktrees"),
        _ => return None,
    })
}

/// Hook lifecycle notices are not rendered inline, except a completed hook with
/// content and a name whose `(scope, toolCallId)` container is still open.
pub(super) fn is_hidden_hook_notice(entry: &HistoryEntry, prior: &[StoredEntry]) -> bool {
    let HistoryEntry::Notice(notice) = entry else {
        return false;
    };
    match notice.detail.as_ref().and_then(|d| d.kind.as_deref()) {
        Some("hook_run_started" | "hook_run_completed" | "hook_started") => true,
        Some("hook_completed") => notice
            .detail
            .as_ref()
            .is_none_or(|d| !hook_line_mounts(d, prior)),
        _ => false,
    }
}

/// A completed hook mounts its system message line only when the
/// content and hook name are set and the `(scope, toolCallId)` container a
/// `hook_run_started` opened is still registered.
fn hook_line_mounts(detail: &NoticeDetail, prior: &[StoredEntry]) -> bool {
    let content = detail.content.as_deref().is_some_and(|c| !c.is_empty());
    let name = detail.hook_name.is_some();
    content && name && container_open(detail, prior)
}

/// The hook container key: a turn-level run keys its scope for the whole
/// turn, the tool-scoped runs key on the tool call id.
fn container_key(detail: &NoticeDetail) -> String {
    match detail.scope.as_deref() {
        Some("post_agent") => "agent_turn".to_owned(),
        Some("pre_agent") => "agent_turn_start".to_owned(),
        Some(scope @ ("pre_llm" | "post_llm")) => scope.to_owned(),
        scope => format!(
            "{}:{}",
            scope.unwrap_or(""),
            detail.tool_call_id.as_deref().unwrap_or("")
        ),
    }
}

/// Whether the key's latest run event is a `hook_run_started`, not a
/// `hook_run_completed` (`_hook_containers` is popped by the run's completion).
fn container_open(detail: &NoticeDetail, prior: &[StoredEntry]) -> bool {
    let key = container_key(detail);
    prior
        .iter()
        .rev()
        .find_map(|stored| {
            let HistoryEntry::Notice(notice) = &stored.typed else {
                return None;
            };
            let prior_detail = notice.detail.as_ref()?;
            let open = match prior_detail.kind.as_deref() {
                Some("hook_run_started") => true,
                Some("hook_run_completed") => false,
                _ => return None,
            };
            (container_key(prior_detail) == key).then_some(open)
        })
        .unwrap_or(false)
}
