//! The approval answers a prompt offers, in display order.

use crate::app::App;
use crate::server::{ApprovalDecisionType, ApprovalDetail, GrantScope};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ApprovalOption {
    pub label: String,
    pub decision: ApprovalDecisionType,
}

const ANSWERS: [(&str, &str, ApprovalDecisionType); 4] = [
    ("approve", "Allow once", ApprovalDecisionType::Approve),
    (
        "approve_for_session",
        "Allow for remainder of this session",
        ApprovalDecisionType::ApproveForSession,
    ),
    (
        "approve_permanently",
        "Always allow",
        ApprovalDecisionType::ApprovePermanently,
    ),
    ("deny", "Deny", ApprovalDecisionType::Deny),
];

/// Older servers send no `choices`: they offer every answer.
pub fn options(detail: &ApprovalDetail) -> Vec<ApprovalOption> {
    let outside = detail.is_outside_default_scope();
    let outside_has_path = detail.resolved_path().is_some();
    ANSWERS
        .iter()
        .filter(|(wire, _, decision)| {
            if outside {
                let allowed = match decision {
                    ApprovalDecisionType::Deny => true,
                    ApprovalDecisionType::Approve => outside_has_path,
                    _ => false,
                };
                if !allowed {
                    return false;
                }
            }
            detail.choices.is_empty() || detail.choices.iter().any(|c| c == wire)
        })
        .map(|&(wire, label, decision)| {
            let scope = if outside {
                String::new()
            } else {
                detail
                    .grant_scopes
                    .get(wire)
                    .map(|scopes| scope_text(scopes))
                    .unwrap_or_default()
            };
            let label = if scope.is_empty() {
                label.to_owned()
            } else {
                format!("{label} ({scope})")
            };
            ApprovalOption { label, decision }
        })
        .collect()
}

fn scope_text(scopes: &[GrantScope]) -> String {
    scopes
        .iter()
        .filter_map(|scope| {
            let subject = scope.subject.as_deref();
            match (scope.kind.as_str(), subject) {
                ("reads_under", Some(s)) => Some(format!("reading files under {s}")),
                ("paths_under", Some(s)) => Some(format!("files under {s}")),
                ("command_prefix", Some(s)) => Some(format!("commands starting with \"{s}\"")),
                ("exact_command", _) => Some("this exact command".to_owned()),
                ("exact_call", Some(s)) => Some(format!("this exact change to {s}")),
                ("workspace_edits", _) => Some("edits inside this workspace".to_owned()),
                ("tool", Some(s)) => Some(format!("every {s} call")),
                (_, s) => s.map(str::to_owned),
            }
        })
        .collect::<Vec<_>>()
        .join(", ")
}

pub fn active_options(app: &App) -> Vec<ApprovalOption> {
    app.approval
        .active
        .as_ref()
        .map(|callback| {
            let mut opts = options(&callback.detail);
            if !app.approval.can_approve(&callback.detail) {
                opts.retain(|option| option.decision == ApprovalDecisionType::Deny);
            }
            opts
        })
        .unwrap_or_default()
}
