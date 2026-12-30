//! `vibe status` and `vibe stop` against fake shared app servers.

use std::time::Duration;

use serde_json::{json, Value};
use vibe_rs::shared_server::hello::SharedSession;
use vibe_rs::shared_server::report::now_ms;
use vibe_rs::shared_server::status::status;
use vibe_rs::shared_server::stop::{stop, StopOptions, StopTimings};

use crate::shared_server_support::{answer_each, session, Fixture};

const TIMINGS: StopTimings = StopTimings {
    exit: Duration::from_millis(500),
    term: Duration::from_millis(10),
    kill: Duration::from_millis(10),
};

fn printed(out: Vec<u8>) -> String {
    String::from_utf8(out).unwrap()
}

async fn run_stop(
    fixture: &Fixture,
    options: StopOptions,
    agree: bool,
    server: impl std::future::Future<Output = Vec<Value>>,
) -> (bool, String, Vec<Value>, usize) {
    let mut asked = 0;
    let mut confirm = |_: &[SharedSession]| {
        asked += 1;
        agree
    };
    let mut out = Vec::new();
    let (stopped, heard) = tokio::join!(
        stop(&fixture.scope, options, TIMINGS, &mut confirm, &mut out),
        server
    );
    (stopped.unwrap(), printed(out), heard, asked)
}

#[tokio::test]
async fn status_and_stop_report_a_registry_that_cannot_be_read() {
    // Saying that no server runs could hide running ones.
    let fixture = Fixture::new();
    std::fs::remove_dir(&fixture.scope.registry).unwrap();
    std::fs::write(&fixture.scope.registry, "").unwrap();

    let mut out = Vec::new();
    let error = status(&fixture.scope, &mut out).await.unwrap_err();
    assert!(error
        .to_string()
        .starts_with("cannot read the shared app servers' registry "));
    let mut confirm = |_: &[SharedSession]| true;
    let stopped = stop(
        &fixture.scope,
        StopOptions::default(),
        TIMINGS,
        &mut confirm,
        &mut out,
    )
    .await;
    assert!(stopped.unwrap_err().to_string().contains("cannot read"));
    assert_eq!(printed(out), "");
}

#[tokio::test]
async fn status_lists_each_server_and_its_sessions() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let answer = json!({"vibeHello": 1, "ok": true, "build": "3.2.0+r.abc", "pid": 5151,
        "startedAt": 0, "clients": 2, "sessions": [session("s1", "working"), session("s2", "idle")]});
    let mut out = Vec::new();

    let (shown, heard) = tokio::join!(
        status(&fixture.scope, &mut out),
        answer_each(fixture.listen("a"), vec![answer], lock)
    );

    assert!(shown.unwrap());
    assert_eq!(heard[0]["intent"], "status");
    assert_eq!(heard[0]["build"], "");
    let out = printed(out);
    assert!(
        out.starts_with("Shared app server 3.2.0+r.abc (pid 5151), up "),
        "{out}"
    );
    assert!(out.contains(", 2 clients\n"), "{out}");
    assert!(
        out.contains("  working           s1  Title s1  /work\n"),
        "{out}"
    );
    assert!(
        out.contains("  idle              s2  Title s2  /work\n"),
        "{out}"
    );
}

#[tokio::test]
async fn status_lists_the_sessions_of_a_server_draining_after_an_update() {
    let fixture = Fixture::new();
    let lock = fixture.register("old", 4040, 0);
    let answer = json!({"vibeHello": 1, "ok": true, "build": "3.2.0+r.abc", "pid": 4040,
        "startedAt": 0, "clients": 1, "draining": "install_changed",
        "sessions": [session("s1", "working")]});
    let mut out = Vec::new();

    let (shown, _) = tokio::join!(
        status(&fixture.scope, &mut out),
        answer_each(fixture.listen("old"), vec![answer], lock)
    );

    assert!(shown.unwrap());
    let out = printed(out);
    assert!(
        out.contains(
            ", 1 client, draining after an update: takes no new client, stops once idle\n"
        ),
        "{out}"
    );
    assert!(
        out.contains("  working           s1  Title s1  /work\n"),
        "{out}"
    );
}

#[tokio::test]
async fn status_says_when_none_runs_or_one_does_not_answer() {
    let fixture = Fixture::new();
    let mut out = Vec::new();
    assert!(status(&fixture.scope, &mut out).await.unwrap());
    assert_eq!(printed(out), "No shared app server is running.\n");

    let closed = fixture.register("closed", 4242, now_ms());
    let mut out = Vec::new();
    status(&fixture.scope, &mut out).await.unwrap();
    let out = printed(out);
    assert!(
        out.contains("(pid 4242) is not taking connections: it is starting or stopping."),
        "{out}"
    );
    assert!(!out.contains("--force"), "{out}");
    drop(closed);

    let draining = fixture.register("draining", 4141, 0);
    let mut out = Vec::new();
    status(&fixture.scope, &mut out).await.unwrap();
    let out = printed(out);
    assert!(
        out.contains("(pid 4141), up ") && out.contains("Its sessions cannot be listed."),
        "{out}"
    );
    assert!(!out.contains("--force"), "{out}");
    drop(draining);

    let _silent = fixture.register("silent", 4343, 0);
    let listener = fixture.listen("silent");
    let mut out = Vec::new();
    let (shown, _) = tokio::join!(status(&fixture.scope, &mut out), hang_up(listener));
    shown.unwrap();
    let out = printed(out);
    assert!(out.contains("(pid 4343) is not answering ("), "{out}");
    assert!(out.contains("Run `vibe stop --force` to end it."), "{out}");
}

#[tokio::test]
async fn status_lists_a_healthy_server_and_names_a_registration_it_cannot_read() {
    // A corrupt registration whose lock is held may be a running server: say so, exit nonzero,
    // and still show the servers that can be read.
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let _torn = fixture.write("torn", &json!({}));
    std::fs::write(fixture.scope.registry.join("torn.json"), "{").unwrap();
    let answer = json!({"vibeHello": 1, "ok": true, "pid": 5151, "sessions": []});
    let mut out = Vec::new();

    let (shown, _) = tokio::join!(
        status(&fixture.scope, &mut out),
        answer_each(fixture.listen("a"), vec![answer], lock)
    );

    assert!(!shown.unwrap());
    let out = printed(out);
    assert!(out.starts_with("Shared app server "), "{out}");
    assert!(out.contains("(pid 5151)"), "{out}");
    assert!(
        out.contains("Cannot read the shared app server registration "),
        "{out}"
    );
    assert!(out.contains("torn.json"), "{out}");
    assert!(out.ends_with(": its server may be running.\n"), "{out}");
}

#[tokio::test]
async fn stop_stops_a_healthy_server_and_names_a_registration_it_cannot_read() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let _torn = fixture.write("torn", &json!({}));
    std::fs::write(fixture.scope.registry.join("torn.json"), "{").unwrap();
    let stopping = json!({"vibeHello": 1, "ok": true, "stopping": true, "sessions": []});

    let (stopped, out, heard, _) = run_stop(
        &fixture,
        StopOptions::default(),
        false,
        answer_each(fixture.listen("a"), vec![stopping], lock),
    )
    .await;

    assert!(!stopped, "{out}");
    assert_eq!(heard[0]["intent"], "stop");
    assert!(out.contains("Stopped. Shared app server "), "{out}");
    assert!(
        out.contains("Cannot read the shared app server registration "),
        "{out}"
    );
    assert!(out.contains("torn.json"), "{out}");
}

/// A server that takes one connection and closes it without a word.
async fn hang_up(listener: tokio::net::UnixListener) {
    drop(listener.accept().await.unwrap());
}

#[tokio::test]
async fn stop_asks_before_stopping_a_turn_and_leaves_it_on_no() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let busy = json!({"vibeHello": 1, "ok": false, "error": "busy",
        "sessions": [session("s1", "working")]});

    let (stopped, out, heard, asked) = run_stop(
        &fixture,
        StopOptions::default(),
        false,
        answer_each(fixture.listen("a"), vec![busy], lock),
    )
    .await;

    assert!(!stopped);
    assert_eq!(asked, 1);
    assert_eq!(heard[0]["intent"], "stop");
    assert!(heard[0].get("force").is_none());
    assert!(
        out.contains("has sessions in a turn:\n  working           s1"),
        "{out}"
    );
    assert!(out.contains("Left it running. `vibe stop --yes`"), "{out}");
    assert!(!out.contains("vibe --resume"), "{out}");
}

#[tokio::test]
async fn stop_on_yes_forces_the_stop_and_prints_how_to_resume() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let turns = vec![session("s1", "working"), session("s2", "waiting_for_user")];
    let busy = json!({"vibeHello": 1, "ok": false, "error": "busy", "sessions": turns});
    let stopping = json!({"vibeHello": 1, "ok": true, "stopping": true, "sessions": turns});

    let (stopped, out, heard, asked) = run_stop(
        &fixture,
        StopOptions::default(),
        true,
        answer_each(fixture.listen("a"), vec![busy, stopping], lock),
    )
    .await;

    assert!(stopped, "{out}");
    assert_eq!(asked, 1);
    assert_eq!(heard[1]["force"], true);
    assert!(
        out.contains("Stopped. Shared app server 3.2.0+r.abc (pid 5151) has exited.\n"),
        "{out}"
    );
    assert!(
        out.ends_with("To resume one:\n  vibe --resume s1\n  vibe --resume s2\n"),
        "{out}"
    );
}

#[tokio::test]
async fn a_turn_that_ends_before_the_confirmed_stop_gets_no_resume_line() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let busy = json!({"vibeHello": 1, "ok": false, "error": "busy",
        "sessions": [session("s1", "working")]});
    // s1's turn ended while the user answered: the forced stop ends no turn.
    let stopping = json!({"vibeHello": 1, "ok": true, "stopping": true, "sessions": []});

    let (stopped, out, _, asked) = run_stop(
        &fixture,
        StopOptions::default(),
        true,
        answer_each(fixture.listen("a"), vec![busy, stopping], lock),
    )
    .await;

    assert!(stopped, "{out}");
    assert_eq!(asked, 1);
    assert!(
        out.ends_with("Stopped. Shared app server 3.2.0+r.abc (pid 5151) has exited.\n"),
        "{out}"
    );
    assert!(!out.contains("vibe --resume"), "{out}");
}

#[tokio::test]
async fn stop_with_yes_asks_nothing_and_an_idle_server_just_stops() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let stopping = json!({"vibeHello": 1, "ok": true, "stopping": true, "sessions": []});
    let options = StopOptions {
        yes: true,
        force: false,
    };

    let (stopped, out, heard, asked) = run_stop(
        &fixture,
        options,
        false,
        answer_each(fixture.listen("a"), vec![stopping], lock),
    )
    .await;

    assert!(stopped, "{out}");
    assert_eq!(asked, 0);
    assert_eq!(heard[0]["force"], true);
    assert!(!out.contains("vibe --resume"), "{out}");
}

#[tokio::test]
async fn stop_reports_a_refusal_and_a_server_that_does_not_answer() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let _silent = fixture.register("b", 4242, now_ms());
    let refused =
        json!({"vibeHello": 1, "ok": false, "error": "not_allowed", "reason": "not_vibe_cli"});

    let (stopped, out, _, _) = run_stop(
        &fixture,
        StopOptions::default(),
        true,
        answer_each(fixture.listen("a"), vec![refused], lock),
    )
    .await;

    assert!(!stopped);
    assert!(
        out.contains("(pid 5151) refused to stop (not_allowed: not_vibe_cli)."),
        "{out}"
    );
    assert!(
        out.contains("(pid 4242) is not taking connections"),
        "{out}"
    );
    assert!(
        out.contains("`vibe stop --force` ends its process."),
        "{out}"
    );
}

const OVERLOADED: &str = r#"{"vibeHello":1,"ok":false,"error":"overloaded"}"#;

#[tokio::test]
async fn status_says_a_server_too_busy_to_check_it_is_busy_not_refusing() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let overloaded: Value = serde_json::from_str(OVERLOADED).unwrap();
    let mut out = Vec::new();

    let (shown, _) = tokio::join!(
        status(&fixture.scope, &mut out),
        answer_each(fixture.listen("a"), vec![overloaded], lock)
    );

    assert!(shown.unwrap());
    assert_eq!(
        printed(out),
        "Shared app server 3.2.0+r.abc (pid 5151) is too busy to check this CLI right now (too \
         many connections waiting to be checked). Try again in a moment.\n"
    );
}

#[tokio::test]
async fn stop_says_a_server_too_busy_to_check_it_did_not_stop_and_ends_nothing() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let overloaded: Value = serde_json::from_str(OVERLOADED).unwrap();

    // It answered: even `--force` leaves it running.
    let (stopped, out, heard, asked) = run_stop(
        &fixture,
        StopOptions {
            yes: true,
            force: true,
        },
        true,
        answer_each(fixture.listen("a"), vec![overloaded], lock),
    )
    .await;

    assert!(!stopped);
    assert_eq!(asked, 0);
    assert_eq!(heard.len(), 1);
    assert_eq!(
        out,
        "Shared app server 3.2.0+r.abc (pid 5151) is too busy to check this CLI right now (too \
         many connections waiting to be checked), so it did not stop. Run `vibe stop` again in a \
         moment.\n"
    );
}

const CHECK_FAILED: &str = r#"{"vibeHello":1,"ok":false,"error":"check_failed"}"#;

#[tokio::test]
async fn status_says_a_server_whose_check_failed_has_a_bug_not_a_refusal() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let check_failed: Value = serde_json::from_str(CHECK_FAILED).unwrap();
    let mut out = Vec::new();

    let (shown, _) = tokio::join!(
        status(&fixture.scope, &mut out),
        answer_each(fixture.listen("a"), vec![check_failed], lock)
    );

    assert!(shown.unwrap());
    assert_eq!(
        printed(out),
        "Shared app server 3.2.0+r.abc (pid 5151) failed while checking this CLI, a bug in the \
         server (see vibe.log).\n"
    );
}

#[tokio::test]
async fn stop_says_a_server_whose_check_failed_did_not_stop_and_ends_nothing() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let check_failed: Value = serde_json::from_str(CHECK_FAILED).unwrap();

    // It answered: even `--force` leaves it running.
    let (stopped, out, heard, asked) = run_stop(
        &fixture,
        StopOptions {
            yes: true,
            force: true,
        },
        true,
        answer_each(fixture.listen("a"), vec![check_failed], lock),
    )
    .await;

    assert!(!stopped);
    assert_eq!(asked, 0);
    assert_eq!(heard.len(), 1);
    assert_eq!(
        out,
        "Shared app server 3.2.0+r.abc (pid 5151) failed while checking this CLI, a bug in the \
         server (see vibe.log), so it did not stop.\n"
    );
}

const CHECK_TIMED_OUT: &str = r#"{"vibeHello":1,"ok":false,"error":"check_timed_out"}"#;

#[tokio::test]
async fn status_says_a_server_whose_check_timed_out_took_too_long_not_a_refusal() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let timed_out: Value = serde_json::from_str(CHECK_TIMED_OUT).unwrap();
    let mut out = Vec::new();

    let (shown, _) = tokio::join!(
        status(&fixture.scope, &mut out),
        answer_each(fixture.listen("a"), vec![timed_out], lock)
    );

    assert!(shown.unwrap());
    assert_eq!(
        printed(out),
        "Shared app server 3.2.0+r.abc (pid 5151) took too long to check this CLI (see \
         vibe.log). Try again in a moment.\n"
    );
}

#[tokio::test]
async fn stop_says_a_server_whose_check_timed_out_did_not_stop_and_ends_nothing() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let timed_out: Value = serde_json::from_str(CHECK_TIMED_OUT).unwrap();

    // It answered: even `--force` leaves it running.
    let (stopped, out, heard, asked) = run_stop(
        &fixture,
        StopOptions {
            yes: true,
            force: true,
        },
        true,
        answer_each(fixture.listen("a"), vec![timed_out], lock),
    )
    .await;

    assert!(!stopped);
    assert_eq!(asked, 0);
    assert_eq!(heard.len(), 1);
    assert_eq!(
        out,
        "Shared app server 3.2.0+r.abc (pid 5151) took too long to check this CLI (see \
         vibe.log), so it did not stop. Run `vibe stop` again in a moment.\n"
    );
}

#[tokio::test]
async fn stop_asks_again_a_server_that_binds_its_socket_while_waited_for() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let stopping = json!({"vibeHello": 1, "ok": true, "stopping": true, "sessions": []});
    let server = async {
        // No socket at first: the server binds it while `vibe stop` waits for its lock.
        tokio::time::sleep(Duration::from_millis(100)).await;
        answer_each(fixture.listen("a"), vec![stopping], lock).await
    };

    let (stopped, out, heard, _) = run_stop(&fixture, StopOptions::default(), false, server).await;

    assert!(stopped, "{out}");
    assert_eq!(heard[0]["intent"], "stop");
    assert!(out.contains("is not taking connections"), "{out}");
    assert!(
        out.ends_with("Stopped. Shared app server 3.2.0+r.abc (pid 5151) has exited.\n"),
        "{out}"
    );
}

#[tokio::test]
async fn a_second_hello_that_fails_is_the_one_reported() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let server = async {
        // The socket appears while `vibe stop` waits, then the server hangs up on the hello.
        tokio::time::sleep(Duration::from_millis(100)).await;
        hang_up(fixture.listen("a")).await;
        // Still running well after `vibe stop` checked its lock.
        tokio::time::sleep(Duration::from_millis(300)).await;
        drop(lock);
    };

    let (stopped, out, _, _) = run_stop(&fixture, StopOptions::default(), false, async {
        server.await;
        Vec::new()
    })
    .await;

    assert!(!stopped, "{out}");
    assert!(out.contains("is not taking connections"), "{out}");
    assert!(out.contains("(pid 5151) is not answering ("), "{out}");
    assert!(
        out.ends_with("`vibe stop --force` ends its process.\n"),
        "{out}"
    );
}

/// Output that counts its flushes, shared with the confirmation that reads the count.
struct Flushes(std::rc::Rc<std::cell::Cell<usize>>);

impl std::io::Write for Flushes {
    fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
        Ok(buf.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        self.0.set(self.0.get() + 1);
        Ok(())
    }
}

#[tokio::test]
async fn the_turns_are_flushed_before_the_stop_question() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let busy = json!({"vibeHello": 1, "ok": false, "error": "busy",
        "sessions": [session("s1", "working")]});
    let flushes = std::rc::Rc::new(std::cell::Cell::new(0));
    let mut out = Flushes(flushes.clone());
    let mut flushed_before_asking = None;
    let mut confirm = |_: &[SharedSession]| {
        flushed_before_asking = Some(flushes.get());
        false
    };

    let (stopped, _) = tokio::join!(
        stop(
            &fixture.scope,
            StopOptions::default(),
            TIMINGS,
            &mut confirm,
            &mut out
        ),
        answer_each(fixture.listen("a"), vec![busy], lock)
    );

    assert!(!stopped.unwrap());
    assert!(flushed_before_asking.is_some_and(|count| count > 0));
}

#[test]
fn status_and_stop_are_commands_while_the_shared_app_server_applies() {
    use vibe_rs::cli::{try_parse, CliCommand};

    let parse = |args: &[&str]| try_parse(args.iter().map(|arg| arg.into()).collect(), true);
    let status = parse(&["vibe", "status"]).unwrap();
    assert!(matches!(status.command, Some(CliCommand::Status { .. })));
    assert!(status.initial_prompt.is_none());
    let stop = parse(&["vibe", "stop", "--yes", "--force"]).unwrap();
    assert!(matches!(
        stop.command,
        Some(CliCommand::Stop {
            yes: true,
            force: true,
            ..
        })
    ));
    let prompt = parse(&["vibe", "--", "status"]).unwrap();
    assert_eq!(prompt.initial_prompt.as_deref(), Some("status"));
}

#[test]
fn status_and_stop_stay_prompts_while_it_does_not() {
    use vibe_rs::cli::{may_name_shared_command, try_parse};

    let parse = |args: &[&str]| try_parse(args.iter().map(|arg| arg.into()).collect(), false);
    for args in [
        &["vibe", "status"][..],
        &["vibe", "--model", "x", "status"],
        &["vibe", "status", "--model", "x"],
    ] {
        let cli = parse(args).unwrap();
        assert!(cli.command.is_none(), "{args:?}");
        assert_eq!(cli.initial_prompt.as_deref(), Some("status"), "{args:?}");
    }
    let stop = parse(&["vibe", "--yolo", "stop"]).unwrap();
    assert!(stop.command.is_none());
    assert_eq!(stop.initial_prompt.as_deref(), Some("stop"));
    assert!(parse(&["vibe", "mcp", "remove", "x"])
        .unwrap()
        .command
        .is_some());

    let named = |args: &[&str]| {
        may_name_shared_command(&args.iter().map(|arg| arg.into()).collect::<Vec<_>>())
    };
    assert!(named(&["vibe", "--model", "x", "stop"]));
    assert!(!named(&["vibe", "fix the status bar"]));
    assert!(!named(&["status"]), "the program name is not an argument");
}

#[tokio::test]
async fn a_server_that_exits_after_the_busy_answer_still_gets_its_resume_lines() {
    let fixture = Fixture::new();
    let lock = fixture.register("a", 5151, 0);
    let listener = fixture.listen("a");
    let busy = json!({"vibeHello": 1, "ok": false, "error": "busy",
        "sessions": [session("s1", "working")]});
    let endpoint = fixture.endpoint("a");
    let server = async move {
        let heard = answer_each(listener, vec![busy], lock).await;
        // Gone before the forced stop: no socket, lock released.
        std::fs::remove_file(endpoint).unwrap();
        heard
    };

    let (stopped, out, _, asked) = run_stop(&fixture, StopOptions::default(), true, server).await;

    assert!(stopped, "{out}");
    assert_eq!(asked, 1);
    assert!(out.contains("has exited.\n"), "{out}");
    assert!(
        out.ends_with("To resume one:\n  vibe --resume s1\n"),
        "{out}"
    );
}

/// The refusal `try_parse` gives `args` while the commands apply, if it is one.
fn session_option_refusal(args: &[&str]) -> Option<String> {
    let error = vibe_rs::cli::try_parse(args.iter().map(|arg| arg.into()).collect(), true).err()?;
    let message = error.to_string();
    message
        .contains("takes no session option")
        .then(|| message.lines().next().unwrap_or_default().to_owned())
}

#[test]
fn session_options_with_status_or_stop_are_refused_with_the_prompt_hint() {
    let refusal = session_option_refusal;

    assert_eq!(refusal(&["vibe", "status"]), None);
    assert_eq!(refusal(&["vibe", "stop", "--yes", "--force"]), None);
    assert_eq!(refusal(&["vibe", "-c", "mcp", "list"]), None);
    let message = refusal(&["vibe", "-c", "--yolo", "stop"]).unwrap();
    assert!(
        message.starts_with(
            "error: `vibe stop` takes no session option (--continue, --auto-approve)."
        ),
        "{message}"
    );
    assert!(message.ends_with("`vibe [options] -- stop`."), "{message}");
    assert!(refusal(&["vibe", "--model", "m", "status"])
        .unwrap()
        .contains("(--model)"));
}

#[test]
fn a_session_option_after_status_or_stop_gets_the_prompt_hint_too() {
    let refusal = session_option_refusal;

    let message = refusal(&["vibe", "status", "--model", "m"]).unwrap();
    assert!(
        message.starts_with("error: `vibe status` takes no session option (--model)."),
        "{message}"
    );
    assert!(
        message.ends_with("`vibe [options] -- status`."),
        "{message}"
    );
    // As typed after the command.
    assert!(refusal(&["vibe", "stop", "--yes", "-c"])
        .unwrap()
        .contains("`vibe stop` takes no session option (-c)."));
    assert!(refusal(&["vibe", "stop", "-c", "--yes"])
        .unwrap()
        .contains("(-c)."));
    assert!(refusal(&["vibe", "stop", "--model=m"])
        .unwrap()
        .contains("(--model=m)"));
    // Named once, before and after the command.
    assert!(refusal(&["vibe", "--model", "m", "status", "--model", "n"])
        .unwrap()
        .contains("`vibe status` takes no session option (--model)."));
    // Anything after the command is refused, with the same way to send the prompt.
    assert!(refusal(&["vibe", "status", "--nope"])
        .unwrap()
        .contains("(--nope)"));
    assert!(refusal(&["vibe", "status", "extra"])
        .unwrap()
        .contains("(extra)"));
}

#[test]
fn words_after_a_double_dash_are_the_prompt_not_status_or_stop() {
    let refusal = session_option_refusal;

    assert_eq!(refusal(&["vibe", "--", "status", "--model", "m"]), None);
    assert_eq!(refusal(&["vibe", "--model", "m", "--", "stop"]), None);
}

#[test]
fn update_before_status_is_refused_as_its_check_upgrade_rewrite() {
    use vibe_rs::cli::rewrite_update_argv;

    let args = rewrite_update_argv(["vibe", "update", "status"].map(Into::into).to_vec());
    let args: Vec<String> = args
        .iter()
        .map(|arg| arg.to_string_lossy().into_owned())
        .collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    assert!(session_option_refusal(&args)
        .unwrap()
        .contains("`vibe status` takes no session option (--check-upgrade)."));
}

#[test]
fn help_still_shows_for_status_and_stop() {
    let help = |args: &[&str]| {
        vibe_rs::cli::try_parse(args.iter().map(|arg| arg.into()).collect(), true)
            .unwrap_err()
            .kind()
    };
    assert_eq!(
        help(&["vibe", "status", "--help"]),
        clap::error::ErrorKind::DisplayHelp
    );
    assert_eq!(
        help(&["vibe", "stop", "--help"]),
        clap::error::ErrorKind::DisplayHelp
    );
}

#[test]
fn status_and_stop_are_hidden_from_help() {
    use clap::CommandFactory;

    let help = vibe_rs::cli::Cli::command().render_help().to_string();
    assert!(help.contains("mcp"), "{help}");
    assert!(
        !help.contains("Show the shared") && !help.contains("Stop the shared"),
        "{help}"
    );
}
