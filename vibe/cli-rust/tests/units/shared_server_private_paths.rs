//! Runs that keep a private app server ("Who uses it" in ADR 0023's protocol reference): only the
//! interactive launch may reach the shared one. The end-to-end checks are in
//! `tests/isolated/shared_server_private_paths.rs`. The scan below is a tripwire, not a proof: it
//! reads source text, so it catches a new caller that names the shared entry points (by path or
//! by import), which the end-to-end tests may not run, but not one that reaches them another way.

use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};

use vibe_rs::shared_server::gates::{shared_build, GateInputs};
use vibe_rs::terminal_detect::EnvSource;

/// What reaches the shared server, as `shared_server` exports it: the launch's one entry point,
/// and the steps behind it. `*` stands for a glob import, which would bring them all in.
const SHARED_ENTRY_POINTS: [&str; 6] = [
    "start_server",
    "connect",
    "endpoint_for",
    "spawn",
    "run_dir",
    "*",
];

/// Each private path and the private spawn that keeps it so. Moving one of them to the
/// shared server is a contract change: update the reference's list first.
const PRIVATE_SPAWNS: [(&str, &str, &str); 8] = [
    (
        "headless.rs",
        "Connect::Spawn",
        "-p, --prompt-file, --agent-socket",
    ),
    ("mcp_command.rs", "Client::spawn", "vibe mcp"),
    ("config_command.rs", "Client::spawn", "vibe config"),
    ("run_server/pool.rs", "MuxClient::spawn", "vibe run-server"),
    ("setup/rounds.rs", "Client::spawn", "--setup"),
    (
        "setup/preloop.rs",
        "Client::spawn",
        "a launch with no API key",
    ),
    (
        "setup/mod.rs",
        "Client::spawn",
        "the wizard after a missing-key answer",
    ),
    (
        "worktree_gate.rs",
        "Client::spawn",
        "--worktree (VIBE-6503)",
    ),
];

fn src() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR")).join("src")
}

/// Every `.rs` file under `src/`, by its path relative to `src/` with `/` separators, without
/// comment lines.
fn sources() -> HashMap<String, String> {
    fn visit(root: &Path, dir: &Path, files: &mut HashMap<String, String>) {
        for entry in fs::read_dir(dir).unwrap() {
            let path = entry.unwrap().path();
            if path.is_dir() {
                visit(root, &path, files);
            } else if path.extension().is_some_and(|ext| ext == "rs") {
                let name = path
                    .strip_prefix(root)
                    .unwrap()
                    .to_string_lossy()
                    .replace('\\', "/");
                let code = fs::read_to_string(&path)
                    .unwrap()
                    .lines()
                    .filter(|line| !line.trim_start().starts_with("//"))
                    .collect::<Vec<_>>()
                    .join("\n");
                files.insert(name, code);
            }
        }
    }
    let mut files = HashMap::new();
    visit(&src(), &src(), &mut files);
    files
}

/// The names a file takes from `shared_server`: each `shared_server::name` path, and each name
/// of a `shared_server::{...}` import (its first segment, as `gates` in `gates::shared_build`).
fn shared_names(code: &str) -> Vec<String> {
    let ident = |text: &str| -> String {
        text.trim()
            .chars()
            .take_while(|c| c.is_alphanumeric() || *c == '_' || *c == '*')
            .collect()
    };
    let mut names = Vec::new();
    for (at, _) in code.match_indices("shared_server::") {
        let rest = &code[at + "shared_server::".len()..];
        match rest.strip_prefix('{') {
            Some(group) => names.extend(top_level_items(group).iter().map(|item| ident(item))),
            None => names.push(ident(rest)),
        }
    }
    names.retain(|name| !name.is_empty());
    names
}

/// The comma-separated items of a `{...}` group, given the text after its `{`, up to its matching
/// `}`: a nested group stays inside its item, as `run_dir::{prepare}`, and `//` and `/* */`
/// comments are dropped, so a comment after a comma neither hides the next name nor splits it.
fn top_level_items(group: &str) -> Vec<String> {
    let mut items = Vec::new();
    let mut item = String::new();
    let mut depth = 0;
    let mut chars = group.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '/' if chars.peek() == Some(&'/') => {
                chars.by_ref().find(|&c| c == '\n');
                item.push(' ');
            }
            '/' if chars.peek() == Some(&'*') => {
                chars.next();
                let mut last = ' ';
                chars.by_ref().find(|&c| {
                    let closes = last == '*' && c == '/';
                    last = c;
                    closes
                });
                item.push(' ');
            }
            '{' => {
                depth += 1;
                item.push(c);
            }
            '}' if depth == 0 => {
                items.push(item);
                return items;
            }
            '}' => {
                depth -= 1;
                item.push(c);
            }
            ',' if depth == 0 => items.push(std::mem::take(&mut item)),
            _ => item.push(c),
        }
    }
    items.push(item);
    items
}

fn in_shared_module(name: &str) -> bool {
    name == "shared_server.rs" || name.starts_with("shared_server/")
}

#[test]
fn only_the_interactive_launch_reaches_the_shared_server() {
    let files = sources();
    let mut callers: Vec<String> = Vec::new();
    for (name, code) in &files {
        if in_shared_module(name) {
            continue;
        }
        for taken in shared_names(code) {
            if SHARED_ENTRY_POINTS.contains(&taken.as_str()) {
                callers.push(format!("src/{name}: {taken}"));
            }
        }
    }
    callers.sort();
    assert_eq!(
        callers,
        ["src/main.rs: start_server"],
        "only main.rs's interactive launch may reach the shared app server; every other run keeps \
         a private one (ADR 0023 protocol reference, \"Who uses it\")"
    );

    let main = &files["main.rs"];
    assert_eq!(
        main.matches("start_server(").count(),
        1,
        "one shared launch"
    );
    let call = main.find("start_server(").unwrap();
    // The private runs leave or branch off before the shared launch. Each
    // anchor must be unique in main.rs, so it marks the branch itself.
    for (anchor, run) in [
        ("cli.is_headless()", "-p and --prompt-file"),
        ("setup::rounds::setup_round(", "--setup"),
        ("Some(early) =>", "--worktree"),
        ("None if !keyed =>", "a launch with no API key"),
    ] {
        assert_eq!(
            main.matches(anchor).count(),
            1,
            "main.rs must have `{anchor}` exactly once ({run})"
        );
        let at = main.find(anchor).unwrap();
        assert!(
            at < call,
            "{run} must branch off before main.rs starts the shared app server"
        );
    }
}

#[test]
fn the_scan_sees_paths_and_imports() {
    assert_eq!(
        shared_names("use crate::shared_server::{connect, gates::shared_build, endpoint_for};"),
        ["connect", "gates", "endpoint_for"]
    );
    assert_eq!(
        shared_names("let s = vibe_rs::shared_server::start_server(&l).await;"),
        ["start_server"]
    );
    assert_eq!(shared_names("use crate::shared_server::*;"), ["*"]);
    assert_eq!(
        shared_names("use crate::shared_server::{run_dir::{prepare, lock}, connect};"),
        ["run_dir", "connect"]
    );
    assert_eq!(
        shared_names(
            "use crate::shared_server::{\n    gates::shared_build, // note, see {x}\n    \
             connect, /* not start_server, } */ endpoint_for,\n};"
        ),
        ["gates", "connect", "endpoint_for"]
    );
}

#[test]
fn each_private_path_keeps_its_own_spawn() {
    let files = sources();
    for (file, spawn, run) in PRIVATE_SPAWNS {
        let code = files
            .get(file)
            .unwrap_or_else(|| panic!("src/{file} is gone: where does {run} start its server?"));
        assert!(
            code.contains(spawn),
            "{run} keeps a private app server: src/{file} must start it with {spawn}"
        );
    }
}

struct Env(&'static [(&'static str, &'static str)]);

impl EnvSource for Env {
    fn get(&self, name: &str) -> Option<String> {
        self.0
            .iter()
            .find(|(key, _)| *key == name)
            .map(|(_, value)| (*value).to_owned())
    }
}

#[test]
fn windows_keeps_a_private_server_even_when_every_other_gate_holds() {
    let env = Env(&[("VIBE_APP_SERVER_BUILD", "3.2.0+r.abc")]);
    let inputs = |windows| GateInputs {
        env: &env,
        requested: true,
        stdin_tty: true,
        stdout_tty: true,
        windows,
    };
    assert_eq!(shared_build(&inputs(true)), Err("windows"));
    assert_eq!(shared_build(&inputs(false)), Ok("3.2.0+r.abc".into()));
}
