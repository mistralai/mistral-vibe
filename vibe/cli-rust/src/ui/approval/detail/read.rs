//! File read targets and one-based line requests.

use serde_json::Value;

use super::window::{push_header_verbatim_wrapped, Builder};
use super::{format_path, push_description};
use crate::server::ApprovalDetail;
use crate::ui::theme;
use crate::utils::paths::collapse_home;

fn path(rows: &mut Builder, width: u16, label: &str, value: &str) {
    let text = format!("{label}{}", format_path(&collapse_home(value)));
    let name = text.rfind(['/', '\\']).map_or(label.len(), |i| i + 1);
    push_header_verbatim_wrapped(
        rows,
        &text,
        width,
        theme::text(theme::foreground()),
        Some(name),
    );
}

pub(super) fn push_target(rows: &mut Builder, detail: &ApprovalDetail, width: u16) {
    let requested = detail.effect.input["filePath"].as_str();
    match (requested, detail.resolved_path()) {
        (Some(input), Some(target)) if input != target => {
            path(rows, width, "Resolved path: ", target)
        }
        (_, Some(target)) => path(rows, width, "", target),
        (Some(input), None) => path(rows, width, "", input),
        (None, None) => {}
    }
}

pub(super) fn push(rows: &mut Builder, detail: &ApprovalDetail, width: u16) {
    if !detail.is_outside_default_scope() {
        push_target(rows, detail, width);
    }
    let input = &detail.effect.input;
    if let (Some(requested), Some(target)) = (input["filePath"].as_str(), detail.resolved_path()) {
        if requested != target {
            path(rows, width, "Requested path: ", requested);
        }
    }
    let start = input.get("offset").and_then(Value::as_i64).unwrap_or(1);
    let limit = input.get("limit").and_then(Value::as_u64);
    let summary = match (start, limit) {
        (-1, _) => "the last line of text".to_owned(),
        (1, None) => return,
        (1, Some(1)) => "the first line of text".to_owned(),
        (1, Some(n)) => format!("the first {n} lines of text"),
        (_, None) => format!("text from line {start}"),
        (_, Some(1)) => format!("line {start} of text"),
        (_, Some(n)) => format!("{n} lines of text starting at line {start}"),
    };
    push_description(rows, &format!("Read {summary}, or the full image"), width);
}
