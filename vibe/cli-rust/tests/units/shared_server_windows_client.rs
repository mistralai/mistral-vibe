//! The Windows client's decisions, on every OS: the key, the published name, the server checks,
//! the launcher walk, the elevated gate, the breakaway fallback and what `vibe stop --force` ends. The Win32 calls themselves run
//! in `tests/shared_server_windows.rs`, on Windows.

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use vibe_rs::shared_server::endpoint::{
    is_local_pipe_name, owner_only_dir_sddl, parse_published, published_path, realpath_nonstrict,
    registered_pipe_key, server_problem, strip_verbatim, PublishedPipe,
};
use vibe_rs::shared_server::gates::refuse_elevated;
use vibe_rs::shared_server::key::{logon_session_hex, rendezvous_key, KeyFields};
use vibe_rs::shared_server::registry::LockState;
use vibe_rs::shared_server::run_dir::Rendezvous;
use vibe_rs::shared_server::spawn::{
    after_suspended_start, spawn_failure_on, still_in_job, StillInJob, SuspendedStart,
};
use vibe_rs::shared_server::terminate::{filetime_to_unix_ms, force_check, ForceCheck};
use vibe_rs::shared_server::{descends_from, FallbackReason, SharedEndpoint, SpawnError};

// Made-up SIDs: never a real account's.
const USER: &str = "S-1-5-21-1111111111-2222222222-3333333333-1001";
const OTHER: &str = "S-1-5-21-1111111111-2222222222-3333333333-1002";

/// P9a's Windows vector (`test_shared_pipe.py`, and the reference): the server computes the same
/// key. The mount namespace is the logon session.
#[test]
fn the_windows_rendezvous_key_matches_the_servers_test_vector() {
    let session = logon_session_hex(0, 0xA1B2C);
    let rendezvous = rendezvous_key(&KeyFields {
        user: USER,
        vibe_home: r"C:\Users\ada\.vibe",
        build: "3.2.0+r.3fa9c1d2e4b5",
        machine_id: "6f1e2d3c-4b5a-4968-8778-695a4b3c2d1e",
        boot_id: "",
        mount_namespace: &session,
    });
    assert_eq!(rendezvous, "6db6d83e8cbe1213");
}

/// As the server writes it (`logon_session_hex` in P9a): high part first, each part unsigned.
#[test]
fn a_logon_session_is_written_as_16_hex_digits_high_part_first() {
    assert_eq!(logon_session_hex(0, 0xA1B2C), "00000000000a1b2c");
    assert_eq!(logon_session_hex(0, 0x3E7), "00000000000003e7");
    assert_eq!(logon_session_hex(1, u32::MAX), "00000001ffffffff");
    assert_eq!(logon_session_hex(-1, 0), "ffffffff00000000");
}

/// A name as a server of `key` publishes it.
fn local_name(user: &str, key: &str, random: &str) -> String {
    format!(r"\\.\pipe\vibe-{user}-{key}-{random}")
}

#[test]
fn the_published_name_is_read_with_unknown_fields_ignored() {
    let pipe = local_name(USER, "k", &"0f".repeat(16));
    let content = serde_json::json!({"pipe": pipe, "pid": 5151, "later": true}).to_string();
    assert_eq!(
        parse_published(content.as_bytes(), USER, "k"),
        Some(PublishedPipe { pipe, pid: 5151 })
    );
    for invalid in [
        &br#"{"pipe": "p"}"#[..],
        br#"{"pipe": "p", "pid": "5151"}"#,
        br#"{"pipe": "p", "pid": -1}"#,
        br#"{"pipe": "p", "pid": true}"#,
        br#"["p", 5151]"#,
        b"{\"pipe\": \"p\", \"pid\": 51",
    ] {
        assert_eq!(parse_published(invalid, USER, "k"), None, "{invalid:?}");
    }
    let zero = serde_json::json!({"pipe": local_name(USER, "k", &"0".repeat(32)), "pid": 0});
    assert_eq!(
        parse_published(zero.to_string().as_bytes(), USER, "k"),
        None
    );
}

/// Only the exact local name of this user and key, as P9a's `read_published` reads it: never a
/// pipe of another host, which opening would authenticate the user to.
#[test]
fn only_a_local_pipe_of_this_user_and_key_is_read() {
    let random = "2".repeat(32);
    let ours = local_name(USER, "abc", &random);
    assert!(is_local_pipe_name(&ours, USER, "abc"));
    for pipe in [
        ours.replacen(r"\\.\", r"\\evil-host\", 1),
        r"\\evil-host\pipe\x".to_owned(),
        ours.replacen(r"\\.\", r"\\localhost\", 1),
        ours.replacen(r"\\.\", r"\\127.0.0.1\", 1),
        ours.replacen(r"\\.\", r"\\?\", 1),
        r"\\.\pipe\a".to_owned(),
        local_name(OTHER, "abc", &random),
        local_name(USER, "abd", &random),
        local_name(USER, "abc", &"A".repeat(32)),
        ours.replace("pipe", "PIPE"),
        ours[..ours.len() - 1].to_owned(),
        format!("{ours}0"),
        format!("{ours}\n"),
        r"C:\Users\ada\file".to_owned(),
        String::new(),
    ] {
        assert!(!is_local_pipe_name(&pipe, USER, "abc"), "{pipe:?}");
        let content = serde_json::json!({"pipe": pipe, "pid": 1}).to_string();
        assert_eq!(
            parse_published(content.as_bytes(), USER, "abc"),
            None,
            "{pipe:?}"
        );
    }
}

/// `vibe status` and `vibe stop` reach every build's server through the pipe its registration
/// names: only a local name of this user with a 16-hex key, as the server gives it.
#[test]
fn a_registered_pipe_is_a_local_name_of_this_user_whatever_its_key() {
    let random = "2".repeat(32);
    let ours = local_name(USER, "0123456789abcdef", &random);
    assert_eq!(registered_pipe_key(&ours, USER), Some("0123456789abcdef"));
    for pipe in [
        ours.replacen(r"\\.\", r"\\evil-host\", 1),
        ours.replacen(r"\\.\", r"\\localhost\", 1),
        local_name(OTHER, "0123456789abcdef", &random),
        local_name(USER, "0123456789ABCDEF", &random),
        local_name(USER, "0123456789abcde", &random),
        local_name(USER, "0123456789abcdef0", &random),
        local_name(USER, "abc", &random),
        local_name(USER, "0123456789abcdef", &"A".repeat(32)),
        format!("{ours}0"),
        ours[..ours.len() - 1].to_owned(),
        String::new(),
    ] {
        assert_eq!(registered_pipe_key(&pipe, USER), None, "{pipe:?}");
    }
}

#[test]
fn the_published_name_lives_in_the_homes_active_folder() {
    assert_eq!(
        published_path(Path::new("home"), "k"),
        PathBuf::from("home")
            .join("active")
            .join("shared-app-server")
            .join("k.json")
    );
}

#[test]
fn the_endpoint_is_the_socket_on_posix_and_the_published_name_on_windows() {
    let rendezvous = Rendezvous {
        run_dir: PathBuf::from("run"),
        key: "k".into(),
    };
    let address = rendezvous.address(Path::new("home"));
    if cfg!(windows) {
        assert_eq!(
            address,
            SharedEndpoint::Published(published_path(Path::new("home"), "k"))
        );
    } else {
        assert_eq!(address, SharedEndpoint::Socket(PathBuf::from("run/k.sock")));
    }
}

#[test]
fn only_the_published_server_of_this_user_is_trusted() {
    assert_eq!(server_problem(5151, USER, 5151, USER), None);
    // Another process of the user made an instance of the published name.
    assert!(server_problem(6262, USER, 5151, USER)
        .unwrap()
        .contains("not by the published pid 5151"));
    assert!(server_problem(5151, OTHER, 5151, USER)
        .unwrap()
        .contains(OTHER));
}

#[test]
fn the_vibe_home_loses_its_verbatim_prefix_as_python_resolves_it() {
    assert_eq!(
        strip_verbatim(r"\\?\C:\Users\ada\.vibe"),
        r"C:\Users\ada\.vibe"
    );
    assert_eq!(
        strip_verbatim(r"\\?\UNC\host\share\.vibe"),
        r"\\host\share\.vibe"
    );
    assert_eq!(strip_verbatim(r"C:\Users\ada\.vibe"), r"C:\Users\ada\.vibe");
}

#[test]
fn a_vibe_home_not_made_yet_keeps_its_existing_parent_as_python_resolves_it() {
    // The parent exists, spelled on disk with another case and behind the verbatim prefix.
    let final_path = |path: &Path| match path.to_str() {
        Some("/users/ada") => Ok(PathBuf::from(r"\\?\C:\Users\Ada")),
        _ => Err(std::io::Error::from(std::io::ErrorKind::NotFound)),
    };

    assert_eq!(
        realpath_nonstrict(Path::new("/users/ada/.vibe/home"), final_path),
        PathBuf::from(r"C:\Users\Ada").join(".vibe").join("home")
    );
    assert_eq!(
        realpath_nonstrict(Path::new("/users/ada"), final_path),
        PathBuf::from(r"C:\Users\Ada")
    );
    assert_eq!(
        realpath_nonstrict(Path::new("/elsewhere/.vibe"), final_path),
        PathBuf::from("/elsewhere/.vibe")
    );
}

#[test]
fn the_run_dir_is_created_with_p9as_owner_only_descriptor() {
    assert_eq!(
        owner_only_dir_sddl(USER),
        format!("O:{USER}D:P(A;OICI;FA;;;{USER})(A;OICI;FA;;;SY)")
    );
}

#[test]
fn the_server_is_ours_through_up_to_three_launchers() {
    // 40 (the CLI's child, a trampoline) -> 41 (a venv's python.exe) -> 42 (the server).
    let parents = HashMap::from([(42, 41), (41, 40), (40, 1), (1, 0), (99, 98)]);
    let parent_of = |pid: u32| parents.get(&pid).copied();
    assert!(descends_from(40, 40, 3, parent_of));
    assert!(descends_from(42, 40, 3, parent_of));
    assert!(!descends_from(42, 40, 1, parent_of));
    assert!(!descends_from(99, 40, 3, parent_of));
    // The idle process ends the walk: pid 0 is nobody's child.
    assert!(!descends_from(42, 0, 10, parent_of));
    // A process that is its own parent does not loop.
    assert!(!descends_from(7, 40, 3, |_| Some(7)));
}

#[test]
fn an_elevated_cli_or_one_whose_elevation_is_unknown_stays_private() {
    assert_eq!(refuse_elevated(Ok(false)), Ok(()));
    assert_eq!(refuse_elevated(Ok(true)), Err("elevated"));
    assert_eq!(
        refuse_elevated(Err(std::io::Error::other("no token"))),
        Err("elevated")
    );
}

#[test]
fn access_denied_names_the_job_only_when_the_job_refuses_breakaway() {
    let denied = std::io::Error::from_raw_os_error(5);
    let FallbackReason::SpawnFailed(refused, SpawnError::BreakawayDenied(5)) =
        spawn_failure_on(&denied, true)
    else {
        panic!("a job that refuses breakaway is the cause");
    };
    assert!(refused.contains("job"));
    // Not the job: a server binary this user cannot run keeps the system's message and code.
    assert_eq!(
        spawn_failure_on(&denied, false),
        FallbackReason::SpawnFailed(denied.to_string(), SpawnError::Os(5))
    );
    let missing = std::io::Error::from_raw_os_error(2);
    assert_eq!(
        spawn_failure_on(&missing, true),
        FallbackReason::SpawnFailed(missing.to_string(), SpawnError::Os(2))
    );
    assert_eq!(
        FallbackReason::SpawnFailed(refused, SpawnError::BreakawayDenied(5)).code(),
        "spawn_failed"
    );
}

#[test]
fn a_server_still_in_a_job_after_its_start_never_runs() {
    // Nested jobs: the immediate job let it break away, an outer one kept it.
    assert_eq!(
        after_suspended_start(Ok(true)),
        SuspendedStart::Abandon(StillInJob::Held)
    );
    assert_eq!(
        after_suspended_start(Err(std::io::Error::from_raw_os_error(6))),
        SuspendedStart::Abandon(StillInJob::Unknown(Some(6)))
    );
    assert_eq!(after_suspended_start(Ok(false)), SuspendedStart::Resume);
    // Reported with D16's line, whatever this CLI's own job allows, each with its own cause.
    let held = spawn_failure_on(&still_in_job(StillInJob::Held), false);
    let unknown = spawn_failure_on(&still_in_job(StillInJob::Unknown(Some(6))), false);
    let denied = spawn_failure_on(&std::io::Error::from_raw_os_error(5), true);
    assert_eq!(held.line(), denied.line());
    assert_eq!(unknown.line(), denied.line());
    let FallbackReason::SpawnFailed(line, SpawnError::HeldByJob) = held else {
        panic!("an outer job held the server");
    };
    assert!(line.contains("break away"), "{line}");
    assert!(matches!(
        unknown,
        FallbackReason::SpawnFailed(_, SpawnError::JobUnknown(Some(6)))
    ));
}

/// Registered at 1 000 000 ms; the process opened for its pid started at `created`.
const REGISTERED_MS: i64 = 1_000_000;

fn check(user: &str, created: i64, lock: LockState) -> ForceCheck {
    force_check(USER, Ok(user), Ok(created), Some(REGISTERED_MS), &lock)
}

#[test]
fn force_ends_this_users_process_that_started_before_its_held_registration() {
    assert_eq!(
        check(USER, REGISTERED_MS - 400, LockState::Held),
        ForceCheck::End
    );
    // Clock rounding: a start within a second after the registration is still the server.
    assert_eq!(
        check(USER, REGISTERED_MS + 900, LockState::Held),
        ForceCheck::End
    );
}

#[test]
fn force_ends_nothing_for_a_registration_without_a_start_time() {
    // Every shared server writes `startedAt`: without it, the pid could name any process of the
    // user, such as one a registration planted on Windows names.
    assert_eq!(
        force_check(USER, Ok(USER), Ok(REGISTERED_MS), None, &LockState::Held),
        ForceCheck::Refuse("its registration gives no start time to compare".to_owned())
    );
}

#[test]
fn force_ends_nothing_once_the_registration_lock_is_free() {
    // The server exited: the pid may be another process, whoever runs it.
    assert_eq!(check(OTHER, 0, LockState::Free), ForceCheck::Exited);
    assert_eq!(
        check(USER, REGISTERED_MS, LockState::Free),
        ForceCheck::Exited
    );
}

#[test]
fn force_refuses_what_it_cannot_vouch_for() {
    let refused = |result: ForceCheck, says: &str| match result {
        ForceCheck::Refuse(reason) => assert!(reason.contains(says), "{reason}"),
        other => panic!("{other:?}"),
    };
    let denied = std::io::Error::from(std::io::ErrorKind::PermissionDenied);
    refused(
        check(
            USER,
            REGISTERED_MS,
            LockState::Unknown(std::io::Error::other("busy")),
        ),
        "cannot tell whether it still holds its server lock",
    );
    refused(check(OTHER, REGISTERED_MS, LockState::Held), "another user");
    refused(
        force_check(
            USER,
            Err(&denied),
            Ok(REGISTERED_MS),
            Some(REGISTERED_MS),
            &LockState::Held,
        ),
        "its user cannot be read",
    );
    refused(
        force_check(
            USER,
            Ok(USER),
            Err(&denied),
            Some(REGISTERED_MS),
            &LockState::Held,
        ),
        "its start time cannot be read",
    );
    // Started well after its pid was registered: a reused pid.
    refused(
        check(USER, REGISTERED_MS + 5_000, LockState::Held),
        "started after its server registered",
    );
}

#[test]
fn a_filetime_counts_from_1601() {
    // 2026-01-01T00:00:00Z.
    assert_eq!(
        filetime_to_unix_ms(134_116_992_000_000_000),
        1_767_225_600_000
    );
    assert_eq!(filetime_to_unix_ms(116_444_736_000_000_000), 0);
}
