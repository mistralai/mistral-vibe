//! Extract replayable flags from raw CLI argv while preserving order and spelling.

pub(super) enum RawFlagKind {
    Model,
    Thinking,
    Agent(String),
    ApprovalPolicy(String),
    SmartApprove,
    AutoApprove,
    EnabledTool,
    DisabledTool,
    Trust,
}

pub(super) struct RawFlag {
    pub(super) kind: RawFlagKind,
    pub(super) tokens: Vec<String>,
}

/// Extract replayable flags from the original CLI argv in their original order
/// and spelling, dropping session-selection and positional arguments.
pub(super) fn parse_raw_flags(raw_args: &[String]) -> Vec<RawFlag> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < raw_args.len() {
        let arg = &raw_args[i];
        if arg == "--" {
            break;
        }
        if let Some((flag, value)) = split_inline_flag(arg) {
            if let Some(kind) = classify_value_flag(flag, value) {
                out.push(RawFlag {
                    kind,
                    tokens: vec![arg.clone()],
                });
            }
            i += 1;
            continue;
        }
        match arg.as_str() {
            "--resume" | "--worktree" | "-p" | "--prompt" => {
                // Optional-value flags: consume the following non-flag token if present.
                i += 1;
                if raw_args.get(i).is_some_and(|next| !next.starts_with('-')) {
                    i += 1;
                }
            }
            "-c" | "--continue" | "--setup" | "--check-upgrade" => {
                i += 1;
            }
            "--output"
            | "--max-turns"
            | "--max-price"
            | "--max-tokens"
            | "--time-limit"
            | "--prompt-file"
            | "--system-prompt-file"
            | "--output-dir"
            | "--agent-socket"
            | "--workdir"
            | "--add-dir" => {
                i += 2;
            }
            "--auto-approve" | "--yolo" => {
                out.push(RawFlag {
                    kind: RawFlagKind::AutoApprove,
                    tokens: vec![arg.clone()],
                });
                i += 1;
            }
            "--smart-approve" => {
                out.push(RawFlag {
                    kind: RawFlagKind::SmartApprove,
                    tokens: vec![arg.clone()],
                });
                i += 1;
            }
            "--trust" => {
                out.push(RawFlag {
                    kind: RawFlagKind::Trust,
                    tokens: vec![arg.clone()],
                });
                i += 1;
            }
            flag => {
                if let Some(next) = raw_args.get(i + 1) {
                    if let Some(kind) = classify_value_flag(flag, next) {
                        out.push(RawFlag {
                            kind,
                            tokens: vec![arg.clone(), next.clone()],
                        });
                        i += 2;
                        continue;
                    }
                }
                i += 1;
            }
        }
    }
    out
}

fn split_inline_flag(arg: &str) -> Option<(&str, &str)> {
    if !arg.starts_with("--") {
        return None;
    }
    arg.split_once('=')
}

fn classify_value_flag(flag: &str, value: &str) -> Option<RawFlagKind> {
    match flag {
        "--model" => Some(RawFlagKind::Model),
        "--thinking" => Some(RawFlagKind::Thinking),
        "--agent" => Some(RawFlagKind::Agent(value.to_owned())),
        "--approval-policy" => Some(RawFlagKind::ApprovalPolicy(value.to_owned())),
        "--enabled-tools" => Some(RawFlagKind::EnabledTool),
        "--disabled-tools" => Some(RawFlagKind::DisabledTool),
        _ => None,
    }
}

/// Normalize a raw command string to either a bare command name or an absolute path.
pub(super) fn normalize_program(
    raw: &str,
    invocation_cwd: Option<&std::path::Path>,
) -> Option<String> {
    let path = std::path::Path::new(raw);
    if raw.contains('/') || raw.contains('\\') {
        if path.is_absolute() {
            return Some(raw.to_owned());
        }
        let cwd = invocation_cwd?;
        return Some(clean_path(&cwd.join(path)).to_string_lossy().into_owned());
    }
    if raw.starts_with('-') {
        return None;
    }
    Some(raw.to_owned())
}

/// Collapse `.` and `..` lexically without touching the filesystem or resolving symlinks.
fn clean_path(path: &std::path::Path) -> std::path::PathBuf {
    use std::path::Component;
    let mut out = std::path::PathBuf::new();
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::ParentDir => {
                out.pop();
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}
