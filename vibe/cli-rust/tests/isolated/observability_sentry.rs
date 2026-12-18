//! Sentry lifecycle: the `SENTRY_DSN` opt-in binds the startup window, and the
//! Ready config gate rebinds or drops that client and sends or deletes the
//! reports the startup window held on disk.

use vibe_rs::observability::held_reports;
use vibe_rs::observability::sentry::{apply_ready_gate, init_pre_ready, init_sentry, is_bound};

/// Parseable but unreachable: the SDK tolerates it and sending fails quietly.
const BOGUS_DSN: &str = "http://key@127.0.0.1:9999/42";

/// Walks pre-ready hold, Ready drop, and Ready rebind in order. Owns
/// `SENTRY_DSN` and the guard; nothing else in this binary reads either.
#[test]
fn the_startup_window_holds_reports_and_the_ready_gate_reconfigures() {
    let home = tempfile::tempdir().expect("temp vibe home");
    std::env::set_var("VIBE_HOME", home.path());
    // Default run: compiled-in DSN `None` and no `SENTRY_DSN`, so no client.
    std::env::remove_var("SENTRY_DSN");
    assert!(!init_pre_ready(false, Default::default()));
    assert!(!is_bound());

    // `SENTRY_DSN` only names the project: the report still waits for Ready.
    std::env::set_var("SENTRY_DSN", BOGUS_DSN);
    assert!(init_pre_ready(false, Default::default()));
    assert!(is_bound());
    sentry::capture_message("startup failed", sentry::Level::Error);
    let dir = held_reports::dir().expect("held reports dir");
    assert_eq!(held_reports::held_files(&dir).len(), 1);

    // Ready with telemetry disabled drops the pre-ready client.
    assert!(!init_sentry(false, false, Default::default()));
    assert!(!is_bound());

    // Ready with telemetry enabled rebinds, and a second init is idempotent.
    assert!(init_sentry(true, false, Default::default()));
    assert!(is_bound());
    assert!(init_sentry(true, false, Default::default()));
    assert!(is_bound());

    std::env::remove_var("SENTRY_DSN");
}

/// Binds a client on the startup window's transport, as `init_pre_ready` does
/// with the compiled-in DSN, and captures `messages` into a fresh `VIBE_HOME`.
fn hold_reports(messages: &[String]) -> (tempfile::TempDir, std::path::PathBuf) {
    let home = tempfile::tempdir().expect("temp vibe home");
    std::env::set_var("VIBE_HOME", home.path());
    let dir = held_reports::dir().expect("held reports dir");
    let mut options = sentry::ClientOptions::default();
    options.dsn = Some(BOGUS_DSN.parse().expect("dsn"));
    options.transport = Some(held_reports::HoldTransport::factory(dir.clone()));
    let _guard = sentry::init(options);
    for message in messages {
        sentry::capture_message(message, sentry::Level::Error);
    }
    (home, dir)
}

fn hold_one_report() -> (tempfile::TempDir, std::path::PathBuf) {
    hold_reports(&["startup failed".to_owned()])
}

#[test]
fn an_enabled_gate_sends_the_held_reports() {
    let (_home, dir) = hold_one_report();
    assert_eq!(held_reports::held_files(&dir).len(), 1);

    let mut sent = Vec::new();
    held_reports::release(true, |envelope| sent.push(envelope));

    let event = sent
        .first()
        .and_then(|envelope| envelope.event())
        .expect("held event");
    assert_eq!(event.message.as_deref(), Some("startup failed"));
    assert!(held_reports::held_files(&dir).is_empty());
}

#[test]
fn a_disabled_gate_deletes_the_held_reports_unsent() {
    let (_home, dir) = hold_one_report();

    let mut sent = 0;
    held_reports::release(false, |_| sent += 1);

    assert_eq!(sent, 0);
    assert!(!dir.exists());
}

#[test]
fn the_ready_gate_sends_the_held_reports_through_the_live_client() {
    let (_home, dir) = hold_one_report();
    std::env::set_var("SENTRY_DSN", BOGUS_DSN);

    apply_ready_gate(true, Default::default());

    assert!(is_bound());
    assert!(held_reports::held_files(&dir).is_empty());
}

#[test]
fn the_ready_gate_deletes_the_held_reports_when_telemetry_is_off() {
    let (_home, dir) = hold_one_report();
    std::env::set_var("SENTRY_DSN", BOGUS_DSN);

    apply_ready_gate(false, Default::default());

    assert!(!is_bound());
    assert!(!dir.exists());
}

#[test]
fn a_full_folder_drops_its_oldest_report_for_the_newest() {
    let messages: Vec<String> = (0..21).map(|i| format!("report {i}")).collect();
    let (_home, dir) = hold_reports(&messages);
    assert_eq!(held_reports::held_files(&dir).len(), 20);

    let mut held = Vec::new();
    held_reports::release(true, |envelope| {
        held.push(envelope.event().and_then(|event| event.message.clone()));
    });

    assert_eq!(held.first().cloned().flatten().as_deref(), Some("report 1"));
    assert_eq!(held.last().cloned().flatten().as_deref(), Some("report 20"));
}

#[test]
fn a_build_without_a_dsn_keeps_the_held_reports_at_ready() {
    let (_home, dir) = hold_one_report();
    std::env::remove_var("SENTRY_DSN");

    apply_ready_gate(true, Default::default());

    assert_eq!(held_reports::held_files(&dir).len(), 1);
}

/// Opening a directory as a file to set its time is Unix-only.
#[cfg(unix)]
#[test]
fn a_release_deletes_other_folders_untouched_for_thirty_days() {
    let (_home, dir) = hold_one_report();
    let parent = dir.parent().expect("held reports root");
    let stale = parent.join("stale");
    let recent = parent.join("recent");
    std::fs::create_dir_all(&stale).unwrap();
    std::fs::create_dir_all(&recent).unwrap();
    let month_ago =
        std::time::SystemTime::now() - std::time::Duration::from_secs(31 * 24 * 60 * 60);
    std::fs::File::open(&stale)
        .unwrap()
        .set_modified(month_ago)
        .unwrap();

    held_reports::release(true, |_| {});

    assert!(!stale.exists());
    assert!(recent.exists());
}

#[test]
fn a_release_deletes_writes_cut_off_over_an_hour_ago() {
    let (_home, dir) = hold_one_report();
    let abandoned = dir.join("abandoned.partial");
    let in_flight = dir.join("in-flight.partial");
    std::fs::write(&abandoned, b"half").unwrap();
    std::fs::write(&in_flight, b"half").unwrap();
    let two_hours_ago = std::time::SystemTime::now() - std::time::Duration::from_secs(2 * 60 * 60);
    std::fs::File::options()
        .write(true)
        .open(&abandoned)
        .unwrap()
        .set_modified(two_hours_ago)
        .unwrap();

    held_reports::release(true, |_| {});

    assert!(!abandoned.exists());
    assert!(in_flight.exists());
}

#[test]
fn a_launch_with_another_agent_never_sends_what_this_one_held() {
    let (_home, default_dir) = hold_one_report();

    held_reports::set_launch_agent(held_reports::LaunchAgent::Selected(Some(
        "no-telemetry".to_owned(),
    )));

    assert_ne!(held_reports::dir().expect("agent dir"), default_dir);
}

#[test]
fn a_launch_with_another_vibe_env_never_sends_what_this_one_held() {
    let (_home, default_dir) = hold_one_report();

    std::env::set_var("VIBE_ENABLE_TELEMETRY", "false");

    assert_ne!(held_reports::dir().expect("env dir"), default_dir);
}

#[test]
fn a_resumed_session_holds_nothing() {
    held_reports::set_launch_agent(held_reports::LaunchAgent::Resumed);

    assert!(held_reports::dir().is_none());
}

#[cfg(unix)]
#[test]
fn a_variable_that_is_not_utf8_does_not_break_the_launch() {
    use std::os::unix::ffi::OsStrExt;
    let (_home, dir) = hold_one_report();

    std::env::set_var("UNRELATED", std::ffi::OsStr::from_bytes(b"\xff"));
    std::env::set_var("VIBE_LATIN1", std::ffi::OsStr::from_bytes(b"\xe9"));

    assert_ne!(held_reports::dir().expect("held reports dir"), dir);
}

#[test]
fn a_disabled_gate_deletes_the_reports_every_folder_and_surface_held() {
    let (home, other_folder) = hold_one_report();
    let acp_folder = home
        .path()
        .join("crash-reports")
        .join("vibe-acp")
        .join("key");
    std::fs::create_dir_all(&acp_folder).unwrap();
    let elsewhere = tempfile::tempdir().expect("another folder");
    std::env::set_current_dir(elsewhere.path()).unwrap();

    held_reports::release(false, |_| {});

    assert!(!other_folder.exists());
    assert!(!acp_folder.exists());
}

#[test]
fn a_launch_differing_only_by_launcher_env_sends_what_the_other_held() {
    let (_home, plain_dir) = hold_one_report();

    for (name, value) in [
        ("VIBE_SETUP_ENTRYPOINT", "acp"),
        ("VIBE_APP_SERVER_BUILD", "1.2.3"),
        ("VIBE_APP_SERVER_CMD", "/bin/vibe-acp"),
        ("VIBE_INVOCATION_BIN", "/bin/vibe"),
        ("VIBE_CRASH_REPORT_DSN", BOGUS_DSN),
    ] {
        std::env::set_var(name, value);
    }

    assert_eq!(held_reports::dir().expect("launcher dir"), plain_dir);
}

#[test]
fn a_report_held_over_thirty_days_ago_is_deleted_unsent() {
    let (_home, dir) = hold_reports(&["old".to_owned(), "new".to_owned()]);
    let month_ago =
        std::time::SystemTime::now() - std::time::Duration::from_secs(31 * 24 * 60 * 60);
    std::fs::File::options()
        .write(true)
        .open(&held_reports::held_files(&dir)[0])
        .unwrap()
        .set_modified(month_ago)
        .unwrap();

    let mut sent = Vec::new();
    held_reports::release(true, |envelope| {
        sent.push(envelope.event().and_then(|event| event.message.clone()));
    });

    assert_eq!(sent, vec![Some("new".to_owned())]);
    assert!(held_reports::held_files(&dir).is_empty());
}

#[cfg(unix)]
#[test]
fn held_reports_are_readable_by_their_owner_only() {
    use std::os::unix::fs::PermissionsExt;
    let (home, dir) = hold_one_report();

    let mode =
        |path: &std::path::Path| std::fs::metadata(path).unwrap().permissions().mode() & 0o777;
    assert_eq!(mode(&held_reports::held_files(&dir)[0]), 0o600);
    let root = home.path().join("crash-reports");
    for folder in [root.as_path(), &root.join("vibe-rs"), &dir] {
        assert_eq!(mode(folder), 0o700);
    }
}

#[cfg(unix)]
#[test]
fn two_working_directories_that_are_not_utf8_never_share_a_folder() {
    use std::os::unix::ffi::OsStrExt;
    let (_home, _dir) = hold_one_report();
    let parent = tempfile::tempdir().expect("parent");
    let mut dirs = Vec::new();
    for name in [b"\xfe".as_slice(), b"\xff"] {
        let cwd = parent.path().join(std::ffi::OsStr::from_bytes(name));
        if std::fs::create_dir(&cwd).is_err() {
            return; // A filesystem that only takes UTF-8 names, such as APFS.
        }
        std::env::set_current_dir(&cwd).unwrap();
        dirs.push(held_reports::dir().expect("held reports dir"));
    }

    assert_ne!(dirs[0], dirs[1]);
}
