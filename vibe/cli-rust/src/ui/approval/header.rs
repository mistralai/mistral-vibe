//! Approval headings and contextual shortcuts.

use crate::approval::ShellPermissions;
use crate::hints::{self, action, key};
use crate::server::ApprovalDetail;
use crate::utils::text::wrap_ranges;
use ratatui::text::Line;

const HELP: &[hints::Hint] = &[hints::NAVIGATE, hints::SELECT, (key::ESC, action::REJECT)];

pub(super) fn help(
    shell: &ShellPermissions,
    nav: Option<&[hints::Hint]>,
    width: u16,
) -> Vec<Line<'static>> {
    let toggle = if shell.expanded {
        action::HIDE_PATHS
    } else {
        action::SHOW_PATHS
    };
    let paths_help = [
        hints::NAVIGATE,
        hints::SELECT,
        ("p", toggle),
        (key::ESC, action::REJECT),
    ];
    let help = if shell.groups.is_empty() {
        HELP
    } else {
        &paths_help
    };
    crate::ui::hint_line::lines(nav.unwrap_or(help), width)
}

pub(super) fn notice(shell: &ShellPermissions, width: u16, rows: usize) -> &'static str {
    let (full, short) = if shell.has_sensitive {
        ("Run this command? Sensitive files ↓", "Sensitive files ↓")
    } else {
        (
            "Run this command? Review permissions ↓",
            "Review permissions ↓",
        )
    };
    if wrap_ranges(full, width.into()).len() <= rows {
        full
    } else {
        short
    }
}

pub(super) fn title(detail: &ApprovalDetail) -> String {
    if detail.effect.kind == "shell" {
        return "Allow Vibe to run this command?".to_owned();
    }
    let outside = detail.is_outside_default_scope();
    let read = detail.effect.kind == "file_read";
    let mut title = match (read, outside) {
        (true, true) => "Allow Vibe to read a file outside this workspace?".to_owned(),
        (true, false) => "Allow Vibe to read this file?".to_owned(),
        _ => format!("Permission for the {} tool", detail.effect.tool_name),
    };
    let resolved = detail.resolved_path().filter(|_| read && outside);
    let redundant = resolved.map(|path| format!("outside workdir ({path})"));
    let labels = detail
        .required_permissions
        .iter()
        .map(|permission| permission.label.as_str())
        .filter(|&label| {
            !label.is_empty() && Some(label) != redundant.as_deref() && Some(label) != resolved
        })
        .collect::<Vec<_>>();
    if !labels.is_empty() {
        title.push_str(&format!(" ({})", labels.join(", ")));
    }
    title
}
