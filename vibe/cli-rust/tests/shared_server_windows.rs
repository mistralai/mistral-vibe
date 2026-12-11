//! The shared app server's Windows client, on native Windows: the Win32 queries, the owner-only
//! run directory, the spawn lock, the pipe checks against an in-test pipe server, and one real
//! P9a server started by the election. CI runs this file alone (`vibe-rust-windows-shared.sh`);
//! it holds nothing on other OSes.
#![cfg(windows)]
#![allow(clippy::disallowed_methods)] // Tests drive tasks and real time directly; replay acks never run here.

use std::path::{Path, PathBuf};
use std::time::Duration;

use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::windows::named_pipe::{NamedPipeServer, ServerOptions};
use vibe_rs::server::Launch;
use vibe_rs::shared_server::endpoint::{self, owner_only_dir_sddl, published_path};
use vibe_rs::shared_server::hello::{HelloFailure, HelloRequest, Intent, SharedSession};
use vibe_rs::shared_server::registry::{registry_dir, Host};
use vibe_rs::shared_server::report::endpoint_closed;
use vibe_rs::shared_server::run_dir::{try_spawn_lock, windows_run_dir};
use vibe_rs::shared_server::spawn::command_args;
use vibe_rs::shared_server::status::{status, Scope};
use vibe_rs::shared_server::stop::{stop, StopOptions, StopTimings};
use vibe_rs::shared_server::{
    connect, rendezvous_for, resolved_vibe_home, win, FallbackReason, Outcome, SharedEndpoint,
};

// The cross-OS client units, so they also run on Windows.
#[path = "units/shared_server_windows_client.rs"]
mod shared_server_windows_client;

/// The 64-bit `reg.exe`'s answer for `MachineGuid`.
fn reg_machine_guid() -> String {
    let output = std::process::Command::new("reg.exe")
        .args([
            "query",
            r"HKLM\SOFTWARE\Microsoft\Cryptography",
            "/v",
            "MachineGuid",
            "/reg:64",
        ])
        .output()
        .unwrap();
    let text = String::from_utf8_lossy(&output.stdout);
    let line = text
        .lines()
        .find(|line| line.contains("MachineGuid"))
        .unwrap();
    line.split_whitespace().last().unwrap().to_owned()
}

#[test]
fn the_machine_id_is_the_machine_guid_as_reg_shows_it() {
    let guid = win::machine_guid();
    assert!(!guid.is_empty());
    assert_eq!(guid, reg_machine_guid());
    assert_eq!(vibe_rs::shared_server::host_ids::machine_id(), guid);
    assert_eq!(vibe_rs::shared_server::host_ids::boot_id(), "");
    assert!(!win::dns_host_name().is_empty());
}

#[test]
fn the_token_queries_answer() {
    let sid = win::current_user_sid().unwrap();
    assert!(sid.starts_with("S-1-5-"), "{sid}");
    assert_eq!(win::process_user_sid(std::process::id()).unwrap(), sid);
    // The size Windows checks: a wrong one fails with ERROR_BAD_LENGTH.
    win::token_is_elevated().unwrap();
    assert_ne!(win::parent_pid(std::process::id()), None);
    // The key's mount namespace field: this process's logon session, as the server writes it.
    let session = win::current_logon_session().unwrap();
    assert_eq!(session.len(), 16, "{session}");
    assert!(
        session
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f')),
        "{session}"
    );
    assert_ne!(session, "0".repeat(16));
    assert_eq!(vibe_rs::shared_server::key::mount_namespace(), session);
}

/// `icacls`' listing of `path`.
fn icacls(path: &Path) -> String {
    let output = std::process::Command::new("icacls.exe")
        .arg(path)
        .output()
        .unwrap();
    String::from_utf8_lossy(&output.stdout).into_owned()
}

#[test]
fn the_run_dir_is_created_owner_only_and_an_existing_one_is_kept() {
    let parent = tempfile::tempdir().unwrap();
    let run_dir = parent.path().join("run");
    let sid = win::current_user_sid().unwrap();

    win::create_directory(&run_dir, &owner_only_dir_sddl(&sid)).unwrap();

    let listing = icacls(&run_dir);
    assert!(listing.contains("NT AUTHORITY\\SYSTEM"), "{listing}");
    for wider in ["Everyone", "BUILTIN\\Users", "BUILTIN\\Administrators"] {
        assert!(!listing.contains(wider), "{listing}");
    }
    let again = win::create_directory(&run_dir, &owner_only_dir_sddl(&sid)).unwrap_err();
    assert_eq!(again.kind(), std::io::ErrorKind::AlreadyExists);
}

#[test]
fn only_one_cli_takes_the_spawn_lock() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("k.spawn.lock");
    let held = try_spawn_lock(&path).unwrap();
    assert!(held.is_some());
    assert!(try_spawn_lock(&path).unwrap().is_none());
    drop(held);
    assert!(try_spawn_lock(&path).unwrap().is_some());
}

/// A pipe name nobody else uses.
/// A pipe name as the server of key `k` gives it, which the client reads only in that form.
fn test_pipe_name() -> String {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let random = (u128::from(std::process::id()) << 96) ^ nanos;
    let sid = win::current_user_sid().unwrap();
    format!(r"\\.\pipe\vibe-{sid}-k-{random:032x}")
}

fn publish(home: &Path, pipe: &str, pid: u32) -> PathBuf {
    let path = published_path(home, "k");
    std::fs::create_dir_all(path.parent().unwrap()).unwrap();
    let content = serde_json::json!({"pipe": pipe, "pid": pid, "later": 1});
    std::fs::write(&path, content.to_string()).unwrap();
    path
}

/// Answer one hello line with a `status` answer naming this process.
async fn answer_one_hello(mut server: NamedPipeServer) -> String {
    server.connect().await.unwrap();
    let mut line = String::new();
    BufReader::new(&mut server)
        .read_line(&mut line)
        .await
        .unwrap();
    let answer = serde_json::json!({
        "vibeHello": 1, "ok": true, "pid": std::process::id(), "sessions": []
    });
    server
        .write_all(format!("{answer}\n").as_bytes())
        .await
        .unwrap();
    line
}

#[tokio::test]
async fn the_published_servers_pipe_is_asked_once_checked() {
    let home = tempfile::tempdir().unwrap();
    let pipe = test_pipe_name();
    let server = ServerOptions::new()
        .first_pipe_instance(true)
        .reject_remote_clients(true)
        .create(&pipe)
        .unwrap();
    let published = publish(home.path(), &pipe, std::process::id());
    let serving = tokio::spawn(answer_one_hello(server));

    let answer = endpoint::ask(
        &SharedEndpoint::Published(published),
        &HelloRequest::new(Intent::Status, "b"),
    )
    .await
    .unwrap();

    assert!(answer.ok);
    assert_eq!(answer.pid, Some(std::process::id()));
    let hello = serving.await.unwrap();
    assert!(hello.contains("\"intent\":\"status\""), "{hello}");
}

#[tokio::test]
async fn a_pipe_served_by_another_process_than_the_published_one_gets_nothing() {
    let home = tempfile::tempdir().unwrap();
    let pipe = test_pipe_name();
    let mut server = ServerOptions::new()
        .first_pipe_instance(true)
        .create(&pipe)
        .unwrap();
    // A squatter's instance: the publication names another process.
    let published = publish(home.path(), &pipe, std::process::id() + 4);
    let accepting = tokio::spawn(async move {
        server.connect().await.unwrap();
        let mut line = String::new();
        let read = BufReader::new(&mut server).read_line(&mut line).await;
        (read.ok(), line)
    });

    let failure = endpoint::connect_checked(&SharedEndpoint::Published(published))
        .await
        .err()
        .unwrap();

    assert!(
        matches!(&failure, HelloFailure::NotOurServer(problem) if problem.contains("published pid")),
        "{failure}"
    );
    // The client went away without sending a byte.
    let (_, line) = tokio::time::timeout(Duration::from_secs(10), accepting)
        .await
        .unwrap()
        .unwrap();
    assert_eq!(line, "");
}

/// A draining server's connected clients keep its pipe's name alive with no free instance: a
/// new client waits its bound for one, then fails `Busy`, which `vibe stop` reads as closed (it
/// waits for the server to exit) and the election as not answering.
#[tokio::test]
async fn a_pipe_whose_instances_stay_busy_takes_no_connection() {
    let home = tempfile::tempdir().unwrap();
    let pipe = test_pipe_name();
    let server = ServerOptions::new()
        .first_pipe_instance(true)
        .create(&pipe)
        .unwrap();
    let published = publish(home.path(), &pipe, std::process::id());
    // The only instance is taken by a client that stays connected.
    let taken = tokio::net::windows::named_pipe::ClientOptions::new()
        .open(&pipe)
        .unwrap();
    server.connect().await.unwrap();

    let started = std::time::Instant::now();
    let failure = endpoint::connect_checked_within(
        &SharedEndpoint::Published(published),
        Duration::from_millis(500),
    )
    .await
    .err()
    .unwrap();

    assert!(matches!(failure, HelloFailure::Busy), "{failure}");
    assert!(started.elapsed() < Duration::from_secs(5));
    assert!(endpoint_closed(&failure));
    drop((taken, server));
}

#[tokio::test]
async fn a_missing_or_invalid_publication_is_no_server_yet() {
    let home = tempfile::tempdir().unwrap();
    let missing = SharedEndpoint::Published(published_path(home.path(), "k"));
    assert!(matches!(
        endpoint::connect_checked(&missing).await.err().unwrap(),
        HelloFailure::Io(_)
    ));
    let invalid = publish(home.path(), &test_pipe_name(), 1);
    std::fs::write(&invalid, b"[1, 2]").unwrap();
    assert!(matches!(
        endpoint::connect_checked(&SharedEndpoint::Published(invalid))
            .await
            .err()
            .unwrap(),
        HelloFailure::Io(_)
    ));
    // Another host's pipe is never opened: no network logon as this user.
    let remote = test_pipe_name().replacen(r"\\.\", r"\\localhost\", 1);
    let elsewhere = publish(home.path(), &remote, std::process::id());
    assert!(matches!(
        endpoint::connect_checked(&SharedEndpoint::Published(elsewhere))
            .await
            .err()
            .unwrap(),
        HelloFailure::Io(error) if error.kind() == std::io::ErrorKind::InvalidData
    ));
}

/// Whether this process's job lets a child break away, as the election's start asks.
fn breakaway_allowed() -> bool {
    !win::job_refuses_breakaway().unwrap()
}

/// The P9a server, started by the election through `vibe-app-server.exe` (a launcher), serves
/// `initialize` over its published pipe, then stops on hello `stop`, with its access checks on:
/// this test process started the server, so it is not in the server's job. CI sets the two
/// variables; without them the test has nothing to start.
#[tokio::test]
async fn the_election_starts_the_real_server_and_connects_over_its_pipe() {
    let (Ok(program), Ok(build)) = (
        std::env::var("VIBE_TEST_WINDOWS_APP_SERVER"),
        std::env::var("VIBE_TEST_WINDOWS_APP_SERVER_BUILD"),
    ) else {
        eprintln!("VIBE_TEST_WINDOWS_APP_SERVER(_BUILD) unset: no server to start");
        return;
    };
    let parent = tempfile::tempdir().unwrap();
    // Owned by the user even on an elevated runner, whose files Administrators would own.
    let home = parent.path().join("home");
    let sid = win::current_user_sid().unwrap();
    win::create_directory(&home, &owner_only_dir_sddl(&sid)).unwrap();
    // This test is the only one of this binary that touches the environment.
    std::env::set_var("VIBE_HOME", &home);
    std::env::set_var("VIBE_TEST_DISABLE_KEYRING", "1");
    std::env::set_var("VIBE_SHARED_APP_SERVER_TEST_ALLOW_ELEVATED", "1");
    // The server takes `connect`, `status` and `stop` from this build's `vibe-rs.exe` only;
    // here this test binary is the CLI (taken from a source checkout's build only).
    std::env::set_var(
        "VIBE_SHARED_APP_SERVER_TEST_CLI",
        std::env::current_exe().unwrap(),
    );
    let launch = Launch {
        program,
        args: Vec::new(),
        cwd: None,
    };

    let mut attempted = connect(&launch, &build, &home.to_string_lossy()).await;

    let logs = home.join("logs").join("app-server");
    let server_logs = || {
        std::fs::read_dir(&logs).map(|dir| {
            dir.filter_map(Result::ok)
                .map(|entry| std::fs::read_to_string(entry.path()).unwrap_or_default())
                .collect::<Vec<_>>()
        })
    };
    // The home as the key and the server see it (`%TEMP%` can be an 8.3 short path).
    let resolved = resolved_vibe_home().unwrap();
    let address = SharedEndpoint::Published(published_path(
        &resolved,
        &rendezvous_key(&build, &resolved),
    ));
    // The process this test started, when it started the server itself.
    let mut launched: Option<std::process::Child> = None;
    let expected = if breakaway_allowed() {
        Outcome::Spawned
    } else {
        // D16: never started inside a job that would end it with this process.
        assert!(
            matches!(&attempted.report.outcome,
                Outcome::Fallback(FallbackReason::SpawnFailed(detail)) if detail.contains("job")),
            "{:?}",
            attempted.report
        );
        eprintln!("this runner's job refuses breakaway: the D16 fallback ran");
        // The rest still runs against a real server: started here inside the runner's job, as
        // the CLI would start it but without the breakaway, then found by a second attempt.
        // Under the spawn lock, as a starting CLI holds it: the second attempt then waits for a
        // cold first start up to its deadline, not the plain hello timeout of a server already
        // running.
        let spawn_lock = try_spawn_lock(
            &rendezvous_for(&build, &resolved, &win::current_user_sid().unwrap()).spawn_lock(),
        )
        .unwrap()
        .expect("no other CLI starts this server");
        let mut server = start_in_this_job(&launch, &build, &resolved);
        let deadline = std::time::Instant::now() + Duration::from_secs(120);
        while !address.path().exists() {
            if let Some(status) = server.try_wait().unwrap() {
                panic!("the server exited with {status}; logs: {:?}", server_logs());
            }
            assert!(
                std::time::Instant::now() < deadline,
                "not published; logs: {:?}",
                server_logs()
            );
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
        launched = Some(server);
        attempted = connect(&launch, &build, &home.to_string_lossy()).await;
        drop(spawn_lock);
        Outcome::Connected
    };
    assert_eq!(
        attempted.report.outcome,
        expected,
        "{:?}; logs: {:?}",
        attempted.report,
        server_logs()
    );
    let connection = attempted.connection.take().unwrap();
    assert!(!connection.server_version.is_empty());
    assert_eq!(attempted.endpoint.as_ref(), Some(&address));
    drop(connection);
    // Through the launcher, the pid that serves (and that the client checked against
    // `GetNamedPipeServerProcessId`) is not the one started.
    let sid = win::current_user_sid().unwrap();
    let key = address.path().file_stem().unwrap().to_str().unwrap();
    let published =
        endpoint::parse_published(&std::fs::read(address.path()).unwrap(), &sid, key).unwrap();
    assert_ne!(published.pid, 0);
    if let Some(launched) = &launched {
        assert_ne!(published.pid, launched.id(), "the launcher does not serve");
    }

    // `vibe status` and `vibe stop` find it in the registry and reach it over its pipe.
    let scope = Scope {
        registry: registry_dir(&home),
        host: Host::current(),
        build: build.clone(),
    };
    let mut shown = Vec::new();
    assert!(status(&scope, &mut shown).await.unwrap());
    let shown = String::from_utf8(shown).unwrap();
    assert!(
        shown.starts_with("Shared app server ")
            && shown.contains(&format!("(pid {})", published.pid)),
        "{shown}"
    );
    let mut said = Vec::new();
    let options = StopOptions {
        yes: true,
        force: false,
    };
    let timings = StopTimings {
        exit: Duration::from_secs(60),
        ..StopTimings::default()
    };
    let mut confirm = |_: &[SharedSession]| false;
    let stopped = stop(&scope, options, timings, &mut confirm, &mut said)
        .await
        .unwrap();
    let said = String::from_utf8(said).unwrap();
    assert!(stopped, "{said}");
    assert!(said.contains("has exited."), "{said}");
    let deadline = std::time::Instant::now() + Duration::from_secs(60);
    while address.path().exists() {
        assert!(std::time::Instant::now() < deadline, "still published");
        tokio::time::sleep(Duration::from_millis(100)).await;
    }
    let mut after = Vec::new();
    assert!(status(&scope, &mut after).await.unwrap());
    assert_eq!(
        String::from_utf8(after).unwrap(),
        "No shared app server is running.\n"
    );
    // The launcher this test started ends with its server.
    if let Some(mut launched) = launched {
        let deadline = std::time::Instant::now() + Duration::from_secs(60);
        while launched.try_wait().unwrap().is_none() {
            if std::time::Instant::now() >= deadline {
                let _ = launched.kill();
                let _ = launched.wait();
                panic!("the launcher outlived its stopped server");
            }
            tokio::time::sleep(Duration::from_millis(100)).await;
        }
    }
}

/// The server as `spawn_detached` starts it, minus `CREATE_BREAKAWAY_FROM_JOB`, which this
/// runner's job refuses. Test only: the CLI never does this (D16).
fn start_in_this_job(launch: &Launch, build: &str, home: &Path) -> std::process::Child {
    use std::os::windows::process::CommandExt;
    use windows_sys::Win32::System::Threading::{CREATE_NEW_PROCESS_GROUP, CREATE_NO_WINDOW};

    let run_dir = windows_run_dir(home);
    std::process::Command::new(&launch.program)
        .args(command_args(launch, build, &run_dir))
        .current_dir(&run_dir)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .creation_flags(CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)
        .spawn()
        .unwrap()
}

/// The rendezvous key the election used for this home and build.
fn rendezvous_key(build: &str, home: &Path) -> String {
    let sid = win::current_user_sid().unwrap();
    rendezvous_for(build, home, &sid).key
}
