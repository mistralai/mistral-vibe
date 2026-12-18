//! `p` and `P`: put the unnamed register (the kill buffer) after or before the caret, or over a Visual selection.

use super::motion::right;
use super::plan::{Land, Plan};
use super::{count, VisualKind};
use crate::app::ChatInput;
use crate::utils::input_edit::line_bounds;

/// The register text, `n` times over, each copy on its own line when it holds lines or `as_lines`, and whether it
/// holds whole lines.
fn register(chat: &ChatInput, n: usize, as_lines: bool) -> (String, bool) {
    let (text, lines) = (chat.kill_buffer.as_str(), chat.kill_linewise);
    let sep = if lines || as_lines { "\n" } else { "" };
    (vec![text; n].join(sep), lines)
}

/// Where the caret lands on put characters: their last one, or their start when they span lines.
fn land(text: &str) -> Land {
    match text.contains('\n') {
        true => Land::Start,
        false => Land::Last,
    }
}

/// Normal-mode `p` (`after` the caret) or `P`, `n` times; lines go below or above the caret's line.
pub(super) fn put(chat: &ChatInput, after: bool, n: usize) -> Plan {
    // A put too large for the composer fails, like Vim's on a full buffer.
    if !count::fits(chat.kill_buffer.len() + 1, n) {
        return Plan::default();
    }
    let (text, lines) = register(chat, n, false);
    if text.is_empty() && !lines {
        return Plan::default();
    }
    let (input, cursor) = (chat.input.as_str(), chat.cursor);
    let (start, end) = line_bounds(input, cursor);
    let plan = match (lines, after) {
        (true, true) => Plan::insert(end, format!("\n{text}"), Land::Line(end + 1)),
        (true, false) => Plan::insert(start, format!("{text}\n"), Land::Line(start)),
        (false, _) => {
            let at = match after && cursor < end {
                true => right(input, cursor),
                false => cursor,
            };
            let land = land(&text);
            Plan::insert(at, text, land)
        }
    };
    Plan {
        undo_at: Some(cursor),
        ..plan
    }
}

/// Visual `p` (the register then takes the selection `start..end`) or `P` (it keeps its text), `n` times; a linewise
/// selection takes each copy as a line. An empty register deletes the selection.
pub(super) fn put_over(
    chat: &ChatInput,
    kind: VisualKind,
    (start, end): (usize, usize),
    keep: bool,
    n: usize,
) -> Plan {
    if !count::fits(chat.kill_buffer.len() + 1, n) {
        return Plan::default();
    }
    // An empty charwise register puts nothing however many times: the selection is deleted once.
    let n = match chat.kill_buffer.is_empty() && !chat.kill_linewise {
        true => 1,
        false => n,
    };
    let (text, lines) = register(chat, n, kind == VisualKind::Line);
    let plan = match (kind, lines) {
        (VisualKind::Line, _) => Plan::edit(start, end, text, Land::Line(start)),
        (VisualKind::Char, true) => {
            Plan::edit(start, end, format!("\n{text}\n"), Land::Line(start + 1))
        }
        (VisualKind::Char, false) => {
            let land = land(&text);
            Plan::edit(start, end, text, land)
        }
    };
    Plan {
        register: (!keep && (start < end || kind == VisualKind::Line)).then_some((
            start,
            end,
            kind == VisualKind::Line,
        )),
        ..plan
    }
}
