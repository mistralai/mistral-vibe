mod settings;
mod tools;

use crate::core::features::file_system::BashDescriptions;
use crate::core::tools::command_environment::CommandEnvironmentProfile;

pub(crate) use settings::Mode;
pub(crate) use tools::{explain_write_schema_error, sandbox_names, tools};

pub(crate) const NAMESPACE: &str = "process";
pub(crate) const SEARCH_DESCRIPTION: &str =
    "Tools to start and interact with long-running background commands.";

/// `wait_offered`: the Session offers the `wait` tool, so the section tells the model to wait
/// for a process with it. Without it, `tools.process.output` already waits for output or the end.
/// `ends_wake`: a process's end starts a Turn in this idle agent, so the model may end its Turn
/// while a process runs.
pub(crate) fn prompt_section(
    profile: CommandEnvironmentProfile,
    wait_offered: bool,
    ends_wake: bool,
    descriptions: BashDescriptions,
) -> String {
    let start_line = if descriptions.is_enabled() {
        format!(
            "- `tools.process.start` takes one object, `{{ command, description?, cwd?, env? }}`: `command` accepts the same command syntax as `tools.file_system.{tool_name}`, `description` is a short 2-4 word label such as `Run dev server` that a user may see in place of the command, omit `cwd` to run in the current working directory (a relative `cwd` resolves from it), and `env` adds environment variables.",
            tool_name = profile.tool_name,
        )
    } else {
        format!(
            "- `tools.process.start` takes one object, `{{ command, cwd?, env? }}`: `command` accepts the same command syntax as `tools.file_system.{tool_name}`, omit `cwd` to run in the current working directory (a relative `cwd` resolves from it), and `env` adds environment variables.",
            tool_name = profile.tool_name,
        )
    };
    let mut section = format!(
        r#"## Background processes

Use background processes through the programmatic `tools.process` namespace when a command must keep running while you continue other work:
{start_line}
- `tools.process.start` starts a command and returns a stable process ID immediately.
- `tools.process.output` reads incremental output from a raw byte cursor: pass `cursor` set to the previous result's `nextCursor`, and set `waitMs` (at most {max_wait_ms}) to wait for new output or termination. `from: "end"` reads the current newest page without waiting. `hasMore` reports unread retained output and `truncatedBefore` reports discarded history.
- `tools.process.write` sends text, control keys, or raw bytes to an interactive process.
- `tools.process.list` reports this session's processes.
- `tools.process.stop` terminates a process and its children.

Use ordinary `tools.file_system.{tool_name}` for commands whose complete result is needed immediately. Keep each returned process ID and output cursor. The Runtime injects a metadata-only notification when a process reaches a terminal state; call `tools.process.output` to inspect remaining output before drawing conclusions and stop processes that are no longer needed."#,
        tool_name = profile.tool_name,
        max_wait_ms = tools::MAX_OUTPUT_WAIT_MS,
    );
    match (wait_offered, ends_wake) {
        (true, false) => section.push_str(
            "\n\nWhen you have nothing else to do until a process ends, call `wait`: it returns when the process's notification arrives. Then inspect its output.",
        ),
        (true, true) => section.push_str(
            "\n\nIf you need a process's end to finish your current answer, call `wait` before your final answer: it returns when the process's notification arrives. Then inspect its output. Otherwise you may end your turn while processes run: say in your final answer what you started. A process that ends after your final answer wakes you: a new turn starts with its notification, so you can then inspect its output and report.",
        ),
        (false, true) => section.push_str(
            "\n\nYou may end your turn while processes run: say in your final answer what you started. A process that ends after your final answer wakes you: a new turn starts with its notification, so you can then inspect its output and report.",
        ),
        (false, false) => {}
    }
    section
}
