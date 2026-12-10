//! Fake servers that re-run the test binary on one ignored helper test, and their stdout frames.

use std::io::Write;
use std::process::Command;

use serde_json::{json, Value};
use vibe_rs::cli::{HeadlessOptions, HeadlessSession, OutputFormat};
use vibe_rs::server::Launch;

fn helper_args(test: &str) -> Vec<String> {
    ["--ignored", "--exact", test, "--nocapture"]
        .map(str::to_owned)
        .to_vec()
}

fn current_exe() -> String {
    std::env::current_exe()
        .expect("test executable")
        .to_string_lossy()
        .into_owned()
}

/// Launch this test binary running only the ignored helper test `test`.
pub fn self_launch(test: &str) -> Launch {
    Launch {
        program: current_exe(),
        args: helper_args(test),
        cwd: None,
    }
}

/// A command running this test binary on only the ignored helper test `test`.
pub fn self_command(test: &str) -> Command {
    let mut command = Command::new(current_exe());
    command.args(helper_args(test));
    command
}

/// Write one JSON-RPC frame to stdout, as a fake app-server does.
pub fn send(frame: Value) {
    let mut stdout = std::io::stdout().lock();
    writeln!(stdout, "{frame}").unwrap();
    stdout.flush().unwrap();
}

pub fn reply(id: &Value, result: Value) {
    send(json!({"jsonrpc": "2.0", "id": id, "result": result}));
}

pub fn reply_error(id: &Value, error: Value) {
    send(json!({"jsonrpc": "2.0", "id": id, "error": error}));
}

pub fn notify(method: &str, params: Value) {
    send(json!({"jsonrpc": "2.0", "method": method, "params": params}));
}

/// A silent new-session headless run of "say hi" with every other flag unset.
pub fn headless_options() -> HeadlessOptions {
    HeadlessOptions {
        prompt: "say hi".to_owned(),
        session: HeadlessSession::New,
        session_id: None,
        output: OutputFormat::Silent,
        max_turns: None,
        max_price: None,
        max_tokens: None,
        time_limit: None,
        output_dir: None,
        system_prompt: None,
        model: None,
        thinking: None,
        agent: None,
        approval_policy: None,
        auto_approve: false,
        enabled_tools: Vec::new(),
        disabled_tools: Vec::new(),
        trust: false,
        add_dir: Vec::new(),
        worktree: None,
        agent_socket: None,
    }
}
