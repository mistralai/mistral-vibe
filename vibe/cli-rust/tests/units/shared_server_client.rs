//! Shared app server: gates, the connection environment, hello answers, refusal logs and the report.
#![cfg(unix)]

use std::collections::HashMap;
use std::ffi::OsString;
use std::path::Path;
use std::time::{Duration, SystemTime};

use serde_json::json;
use vibe_rs::server::Launch;
use vibe_rs::shared_server::gates::{shared_build, GateInputs};
use vibe_rs::shared_server::hello::{parse_answer, SharedSession};
use vibe_rs::shared_server::spawn;
use vibe_rs::shared_server::telemetry::count_working;
use vibe_rs::shared_server::{
    connection_environment, refusal, ConnectReport, FallbackReason, Outcome,
};
use vibe_rs::terminal_detect::EnvSource;

struct FakeEnv(HashMap<&'static str, &'static str>);

impl EnvSource for FakeEnv {
    fn get(&self, name: &str) -> Option<String> {
        self.0.get(name).map(|value| (*value).to_owned())
    }
}

fn gate(
    vars: &[(&'static str, &'static str)],
    requested: bool,
    ttys: bool,
) -> Result<String, &'static str> {
    let env = FakeEnv(vars.iter().copied().collect());
    shared_build(&GateInputs {
        env: &env,
        requested,
        stdin_tty: ttys,
        stdout_tty: ttys,
    })
}

#[test]
fn gates_need_the_flag_the_build_terminals_and_no_override() {
    let build = ("VIBE_APP_SERVER_BUILD", "3.2.0+r.abc");
    assert_eq!(gate(&[build], true, true), Ok("3.2.0+r.abc".into()));
    assert_eq!(gate(&[build], false, true), Err("flag_off"));
    assert_eq!(gate(&[build], true, false), Err("not_a_terminal"));
    assert_eq!(gate(&[build, ("CI", "")], true, true), Err("ci"));
    for name in [
        "VIBE_APP_SERVER_CMD",
        "VIBE_REPLAY_BIN",
        "VIBE_REPLAY_FIXTURE",
    ] {
        assert_eq!(gate(&[build, (name, "x")], true, true), Err("override"));
    }
    assert_eq!(
        gate(&[build, ("VIBE_EXTERNAL_HARNESS", "1")], true, true),
        Err("external_harness")
    );
    assert_eq!(gate(&[], true, true), Err("no_build"));
    assert_eq!(
        gate(&[("VIBE_APP_SERVER_BUILD", " ")], true, true),
        Err("no_build")
    );
}

#[test]
fn environment_leaves_out_dotenv_keys_private_and_hidden_names() {
    let vars = [
        ("PATH", "/bin"),
        ("MISTRAL_API_KEY", "from-dotenv"),
        ("=C:", "C:\\"),
        ("VIBE_APP_SERVER_BUILD", "b"),
        ("VIBE_SHARED_APP_SERVER_LINGER_MS", "1"),
        ("VIBE_HOME", "/h"),
    ]
    .map(|(name, value)| (OsString::from(name), OsString::from(value)));
    let environment = connection_environment(vars, &["MISTRAL_API_KEY".to_owned()], "/work");
    assert_eq!(
        serde_json::to_value(&environment).unwrap(),
        json!({"vars": {"PATH": "/bin", "VIBE_HOME": "/h"}, "cwd": "/work"})
    );
}

#[test]
fn hello_answers_map_to_errors_and_reasons() {
    let refused = |line: &[u8]| refusal(&parse_answer(line).expect("answer"));
    assert_eq!(
        refused(b"{\"vibeHello\":1,\"ok\":true,\"build\":\"b\",\"pid\":1}\n"),
        None
    );
    assert_eq!(
        refused(b"{\"vibeHello\":1,\"ok\":false,\"error\":\"build_mismatch\",\"build\":\"x\"}\n"),
        Some("build_mismatch".into())
    );
    assert_eq!(
        refused(b"{\"vibeHello\":1,\"ok\":false,\"error\":\"not_allowed\",\"reason\":\"not_vibe_cli\"}\n"),
        Some("not_vibe_cli".into())
    );
}

/// Spin until a probe file's birth and last write are strictly newer than `path`'s, so a file
/// created next gets strictly newer times. The newest-log lookup breaks timestamp ties by
/// directory order, which is arbitrary, so fixture logs must not share a clock tick. Bounded:
/// a file system with a coarse or frozen clock gives up instead of hanging the test.
fn tick_past(probe_dir: &Path, path: &Path) {
    let Ok(metadata) = std::fs::metadata(path) else {
        return;
    };
    let born = metadata.created().or_else(|_| metadata.modified()).ok();
    let written = metadata.modified().ok();
    let probe = probe_dir.join("tick-probe");
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    loop {
        std::fs::write(&probe, b"tick").unwrap();
        let newer = std::fs::metadata(&probe).is_ok_and(|m| {
            let probe_born = m.created().or_else(|_| m.modified()).ok();
            born.is_none_or(|b| probe_born.is_some_and(|p| p > b))
                && written.is_none_or(|w| m.modified().ok().is_some_and(|p| p > w))
        });
        let _ = std::fs::remove_file(&probe);
        if newer || std::time::Instant::now() >= deadline {
            break;
        }
        std::hint::spin_loop();
    }
}

#[test]
fn refusal_reason_reads_the_spawned_pid_log_else_the_newest_since_the_start() {
    let home = tempfile::tempdir().unwrap();
    let logs = home.path().join("logs/app-server");
    std::fs::create_dir_all(&logs).unwrap();
    let build = "3.2.0+dev.ab/c";
    assert_eq!(spawn::safe_build(build), "3.2.0+dev.ab_c");
    assert_eq!(spawn::safe_build("1.0+é"), "1.0+_");
    // The start is in the past: every file written below is newer by far, and
    // the stale file's times are pinned older by hand instead of sleeping.
    let start = SystemTime::now() - Duration::from_secs(1);
    // An older server's log, untouched since the start (a draining server).
    let older = logs.join("3.2.0+dev.ab_c-41.stderr.log");
    std::fs::write(&older, "Error: older\n").unwrap();
    let stale = std::fs::OpenOptions::new()
        .write(true)
        .open(&older)
        .unwrap();
    stale
        .set_times(
            std::fs::FileTimes::new()
                .set_accessed(start - Duration::from_secs(10))
                .set_modified(start - Duration::from_secs(10)),
        )
        .unwrap();
    drop(stale);
    // Each fixture log must be strictly newer than the previous one (see tick_past).
    tick_past(home.path(), &older);
    // A reused pid's log: the child appends to the older file of that pid.
    let reused = logs.join("3.2.0+dev.ab_c-44.stderr.log");
    std::fs::write(&reused, "Error: before\n").unwrap();
    let mut appended = std::fs::OpenOptions::new()
        .append(true)
        .open(&reused)
        .unwrap();
    std::io::Write::write_all(
        &mut appended,
        b"Error: Shared app server refused: elevated\n",
    )
    .unwrap();
    drop(appended);
    tick_past(home.path(), &reused);
    std::fs::write(
        logs.join("3.2.0+dev.ab_c-42.stderr.log"),
        "boot\nError: Run directory refused: /x has mode 755, not 700\n\n",
    )
    .unwrap();
    let reason = Some("Error: Run directory refused: /x has mode 755, not 700");
    let later = SystemTime::now() + Duration::from_secs(60);

    // The child is the server: its own log, created since the start.
    assert_eq!(
        spawn::refusal_reason(home.path(), build, 42, start).as_deref(),
        reason
    );
    // A reused pid's log the child appended to since the start: the child's reason.
    assert_eq!(
        spawn::refusal_reason(home.path(), build, 44, start).as_deref(),
        Some("Error: Shared app server refused: elevated")
    );
    // A log under the child's pid untouched since the start is stale: the newest instead.
    assert_eq!(
        spawn::refusal_reason(home.path(), build, 41, start).as_deref(),
        reason
    );
    // A launcher's server logs under its own pid: the newest log created since the start.
    assert_eq!(
        spawn::refusal_reason(home.path(), build, 43, start).as_deref(),
        reason
    );
    // Nothing created since the start: the generic reason.
    assert_eq!(spawn::refusal_reason(home.path(), build, 43, later), None);
}

#[test]
fn a_launchers_server_that_reused_a_pid_still_gives_its_reason() {
    let home = tempfile::tempdir().unwrap();
    let logs = home.path().join("logs/app-server");
    std::fs::create_dir_all(&logs).unwrap();
    let start = SystemTime::now() - Duration::from_secs(1);
    // The server's pid was reused: its log is an older file it appends to.
    let reused = logs.join("b-77.stderr.log");
    std::fs::write(&reused, "Error: before\n").unwrap();
    let mut appended = std::fs::OpenOptions::new()
        .append(true)
        .open(&reused)
        .unwrap();
    std::io::Write::write_all(
        &mut appended,
        b"Error: Shared app server refused: elevated\n",
    )
    .unwrap();
    drop(appended);

    // The child is the launcher (pid 70): no log of its own, none created since the start.
    assert_eq!(
        spawn::refusal_reason(home.path(), "b", 70, start).as_deref(),
        Some("Error: Shared app server refused: elevated")
    );
}

#[test]
fn last_line_is_bounded_and_printable() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("log");
    std::fs::write(&path, format!("{}\x1b[31mred\x07\n", "x".repeat(10_000))).unwrap();
    let line = spawn::last_line(&path).unwrap();
    assert!(line.len() <= 300);
    assert!(!line.chars().any(char::is_control));
}

#[test]
fn spawn_adds_the_shared_flags_to_the_launch() {
    let launch = Launch {
        program: "/venv/bin/vibe-app-server".into(),
        args: vec!["--cli-plugins".into()],
        cwd: None,
    };
    assert_eq!(
        spawn::command_args(&launch, "b", std::path::Path::new("/r")),
        [
            "--cli-plugins",
            "--shared",
            "--build",
            "b",
            "--run-dir",
            "/r"
        ]
    );
}

#[test]
fn fallback_line_and_event_properties() {
    let report = ConnectReport {
        outcome: Outcome::Fallback(FallbackReason::Refused(Some(
            "Error: Build mismatch: started for a".into(),
        ))),
        wait_ms: 12,
    };
    assert_eq!(
        report.fallback_line().unwrap(),
        "Using a private app server: the shared app server refused to start (Build mismatch: started for a)."
    );
    let properties = report.properties(None);
    assert_eq!(properties["status"], "error");
    assert_eq!(properties["outcome"], "fallback");
    assert_eq!(properties["reason"], "refused");
    assert!(properties["error_type"].is_null());
    assert!(properties["os_error_code"].is_null());
    assert_eq!(properties["wait_ms"], 12);
    assert!(properties["working_sessions"].is_null());

    let connected = ConnectReport {
        outcome: Outcome::Spawned,
        wait_ms: 900,
    };
    assert_eq!(connected.fallback_line(), None);
    let properties = connected.properties(Some(2));
    assert_eq!(properties["status"], "success");
    assert_eq!(properties["outcome"], "spawned");
    assert!(properties["reason"].is_null());
    assert_eq!(properties["working_sessions"], 2);
}

#[test]
fn hello_refusals_report_a_closed_set_of_reasons() {
    let code = |error: &str| FallbackReason::HelloRefused(error.into()).code();
    assert_eq!(code("not_vibe_cli"), "not_vibe_cli");
    assert_eq!(code("started_by_a_session"), "started_by_a_session");
    assert_eq!(code("build_mismatch"), "build_mismatch");
    assert_eq!(code("overloaded"), "overloaded");
    assert_eq!(code("check_failed"), "check_failed");
    assert_eq!(code("check_timed_out"), "check_timed_out");
    assert_eq!(code("something /secret/path"), "not_allowed");
}

#[test]
fn a_check_that_failed_says_so_rather_than_refusing_this_cli() {
    assert_eq!(
        FallbackReason::HelloRefused("check_failed".into()).line(),
        "Using a private app server: the shared app server failed while checking this CLI (see \
         vibe.log)."
    );
}

#[test]
fn a_check_that_timed_out_says_so_rather_than_refusing_this_cli() {
    assert_eq!(
        FallbackReason::HelloRefused("check_timed_out".into()).line(),
        "Using a private app server: the shared app server took too long to check this CLI (see \
         vibe.log)."
    );
}

#[test]
fn an_overloaded_server_says_so_rather_than_refusing_this_cli() {
    assert_eq!(
        FallbackReason::HelloRefused("overloaded".into()).line(),
        "Using a private app server: the shared app server had too many CLIs to check at once."
    );
}

#[test]
fn working_sessions_count_sessions_in_a_turn() {
    let session = |state: &str| SharedSession {
        id: "s".into(),
        title: None,
        cwd: None,
        state: state.into(),
        held: false,
    };
    let sessions = ["working", "waiting_for_user", "idle", "new_state"].map(session);
    assert_eq!(count_working(&sessions), 2);
    assert_eq!(count_working(&[]), 0);
}

#[test]
fn a_process_parent_is_found_for_telling_our_server_apart() {
    // SAFETY: getppid has no preconditions.
    let parent = unsafe { libc::getppid() } as u32;
    assert_eq!(
        vibe_rs::shared_server::parent_pid(std::process::id()),
        Some(parent)
    );
}
