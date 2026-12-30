//! Only this host's live shared app servers are found in the registry.

use serde_json::json;
use vibe_rs::shared_server::registry::{lock_is_held, shared_servers};

use crate::shared_server_support::Fixture;

#[test]
fn only_live_shared_servers_of_this_machine_and_boot_are_listed() {
    let fixture = Fixture::new();
    let _later = fixture.register("later", 30, 2_000);
    let _first = fixture.register("first", 20, 1_000);
    drop(fixture.register("dead", 40, 500));
    let shared = |machine: &str, boot: &str| {
        json!({"process_id": 50, "port": 1, "token": "t", "role": "cli-shared", "build": "b",
            "endpoint": "/x.sock", "startedAt": 1, "machineId": machine, "bootId": boot})
    };
    let _other_machine = fixture.write("machine", &shared("OTHER", "B"));
    let _other_boot = fixture.write("boot", &shared("M", "OTHER"));
    let _multiplexed = fixture.write("plain", &json!({"process_id": 60, "port": 1, "token": "t"}));
    let mut no_endpoint = shared("M", "B");
    no_endpoint.as_object_mut().unwrap().remove("endpoint");
    let _no_endpoint = fixture.write("noendpoint", &no_endpoint);
    std::fs::write(fixture.scope.registry.join("garbage.json"), "{").unwrap();

    let registry = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap();

    assert!(registry.unreadable.is_empty());
    let servers = registry.servers;
    let pids: Vec<u32> = servers.iter().map(|entry| entry.pid).collect();
    assert_eq!(pids, [20, 30]);
    assert_eq!(servers[0].endpoint, fixture.endpoint("first"));
    assert_eq!(servers[0].build, "3.2.0+r.abc");
    assert_eq!(servers[0].started_at, Some(1_000));
    assert_eq!(servers[0].lock, fixture.scope.registry.join("first.lock"));
}

#[test]
fn a_missing_registry_lists_nothing_and_a_missing_lock_is_free() {
    let fixture = Fixture::new();
    let missing = fixture.dir.path().join("nowhere");
    assert!(!shared_servers(&missing, &fixture.scope.host).unwrap().any());
    assert!(!lock_is_held(&missing.join("x.lock")));
}

#[test]
fn a_registry_that_cannot_be_read_is_an_error_not_an_empty_list() {
    // It may hide running servers.
    let fixture = Fixture::new();
    std::fs::remove_dir(&fixture.scope.registry).unwrap();
    std::fs::write(&fixture.scope.registry, "").unwrap();

    let error = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap_err();

    assert!(
        error
            .to_string()
            .starts_with("cannot read the shared app servers' registry "),
        "{error}"
    );
}

#[test]
fn a_registration_that_cannot_be_read_is_reported_while_its_lock_is_held() {
    // A running server the update check or `vibe stop` would not see; the readable ones still list.
    let fixture = Fixture::new();
    let _live = fixture.register("live", 20, 0);
    let held = fixture.write("torn", &json!({}));
    std::fs::write(fixture.scope.registry.join("torn.json"), "{").unwrap();

    let registry = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap();
    assert_eq!(registry.servers.len(), 1);
    assert_eq!(registry.unreadable.len(), 1);
    assert_eq!(
        registry.unreadable[0].path,
        fixture.scope.registry.join("torn.json")
    );
    assert!(registry.any());

    // Once its lock is free, it is a dead server's and is skipped.
    drop(held);
    let registry = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap();
    assert_eq!(registry.servers.len(), 1);
    assert!(registry.unreadable.is_empty());
}

#[test]
fn an_unreadable_registration_alone_counts_as_a_server() {
    // It may be a running server's: the commands that need none running must not run.
    let fixture = Fixture::new();
    let _held = fixture.write("torn", &json!({}));
    std::fs::write(fixture.scope.registry.join("torn.json"), "{").unwrap();

    let registry = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap();
    assert!(registry.servers.is_empty());
    assert!(registry.any());
}

#[test]
fn a_lock_that_cannot_be_probed_is_unknown_and_still_listed() {
    use std::os::unix::fs::PermissionsExt;
    use vibe_rs::shared_server::registry::{lock_state, LockState};

    // Root ignores file modes, so the lock would be probed normally.
    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } == 0 {
        return;
    }
    let fixture = Fixture::new();
    drop(fixture.register("closed", 20, 0));
    let lock = fixture.scope.registry.join("closed.lock");
    std::fs::set_permissions(&lock, std::fs::Permissions::from_mode(0o000)).unwrap();

    assert!(matches!(lock_state(&lock), LockState::Unknown(_)));
    let registry = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap();
    assert_eq!(registry.servers.len(), 1);
}

#[cfg(unix)]
#[test]
fn only_a_lock_that_is_ones_own_can_vouch_for_a_signal() {
    use std::os::fd::AsRawFd;
    use vibe_rs::shared_server::registry::LockState;
    use vibe_rs::shared_server::terminate::signal_lock_state;

    let dir = tempfile::tempdir().unwrap();
    let own = dir.path().join("a.lock");
    std::fs::write(&own, "").unwrap();
    assert!(matches!(signal_lock_state(&own), Ok(LockState::Free)));
    let holder = std::fs::File::open(&own).unwrap();
    // SAFETY: `holder` stays open until the end of the test.
    assert_eq!(unsafe { libc::flock(holder.as_raw_fd(), libc::LOCK_EX) }, 0);
    assert!(matches!(signal_lock_state(&own), Ok(LockState::Held)));
    assert!(matches!(
        signal_lock_state(&dir.path().join("missing.lock")),
        Ok(LockState::Free)
    ));

    // A link vouches for nothing, whoever owns what it points at.
    let symlink = dir.path().join("symlink.lock");
    std::os::unix::fs::symlink(&own, &symlink).unwrap();
    assert_eq!(
        signal_lock_state(&symlink).unwrap_err(),
        "its lock is a symbolic link"
    );
    let hard_link = dir.path().join("hard.lock");
    std::fs::hard_link(&own, &hard_link).unwrap();
    assert_eq!(
        signal_lock_state(&hard_link).unwrap_err(),
        "its lock has other hard links"
    );
    // A root file linked in, when the volume and the system allow it: never a state to signal on.
    let rooted = dir.path().join("rooted.lock");
    if std::fs::hard_link("/etc/hosts", &rooted).is_ok() {
        assert!(matches!(
            signal_lock_state(&rooted),
            Err(_) | Ok(LockState::Unknown(_))
        ));
    }

    // SAFETY: geteuid has no preconditions.
    if unsafe { libc::geteuid() } != 0 {
        // `/`, root's and never a link (`/etc` is one on macOS).
        let reason = signal_lock_state(std::path::Path::new("/x.lock")).unwrap_err();
        assert!(
            reason.starts_with("its registry /: it belongs to another user"),
            "{reason}"
        );
    }
}

#[cfg(unix)]
#[test]
fn a_symlinked_lock_is_not_followed() {
    use vibe_rs::shared_server::registry::{lock_state, LockState};

    let dir = tempfile::tempdir().unwrap();
    let own = dir.path().join("a.lock");
    std::fs::write(&own, "").unwrap();
    let link = dir.path().join("link.lock");
    std::os::unix::fs::symlink(&own, &link).unwrap();
    assert!(matches!(lock_state(&link), LockState::Unknown(_)));
}

#[cfg(unix)]
fn mode(path: &std::path::Path) -> u32 {
    use std::os::unix::fs::PermissionsExt;

    std::fs::symlink_metadata(path)
        .unwrap()
        .permissions()
        .mode()
        & 0o777
}

#[cfg(unix)]
fn set_mode(path: &std::path::Path, mode: u32) {
    use std::os::unix::fs::PermissionsExt;

    std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).unwrap();
}

#[cfg(unix)]
#[test]
fn a_registry_others_may_only_enter_is_made_owner_only_and_listed() {
    // As builds before the check left it.
    let fixture = Fixture::new();
    set_mode(&fixture.scope.registry, 0o755);
    let _live = fixture.register("live", 20, 0);

    let registry = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap();

    assert_eq!(registry.servers.len(), 1);
    assert_eq!(mode(&fixture.scope.registry), 0o700);
}

#[cfg(unix)]
#[test]
fn a_registry_others_may_write_in_is_refused_and_left_as_it_is() {
    let fixture = Fixture::new();
    set_mode(&fixture.scope.registry, 0o777);
    let _planted = fixture.register("planted", 20, 0);

    let error = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap_err();

    assert!(
        error.to_string().contains("others may have written in it"),
        "{error}"
    );
    assert!(
        error
            .to_string()
            .ends_with("Remove it; Vibe makes a new one when it restarts"),
        "{error}"
    );
    assert_eq!(mode(&fixture.scope.registry), 0o777);
}

#[cfg(unix)]
#[test]
fn a_registry_that_is_a_link_is_refused() {
    let fixture = Fixture::new();
    let _planted = fixture.register("planted", 20, 0);
    let elsewhere = fixture.dir.path().join("elsewhere");
    std::fs::rename(&fixture.scope.registry, &elsewhere).unwrap();
    std::os::unix::fs::symlink(&elsewhere, &fixture.scope.registry).unwrap();

    let error = shared_servers(&fixture.scope.registry, &fixture.scope.host).unwrap_err();

    assert!(error.to_string().contains("symbolic link"), "{error}");
}

#[cfg(unix)]
#[test]
fn a_registry_of_another_user_is_refused() {
    use vibe_rs::shared_server::registry::{check_registry_dir, REGISTRY_FIX};

    let fixture = Fixture::new();
    set_mode(&fixture.scope.registry, 0o700);
    // SAFETY: geteuid has no preconditions.
    let euid = unsafe { libc::geteuid() };

    let error = check_registry_dir(&fixture.scope.registry, euid + 1).unwrap_err();

    assert!(
        error.to_string().contains("it belongs to another user"),
        "{error}"
    );
    assert!(error.to_string().ends_with(REGISTRY_FIX), "{error}");
}

#[cfg(unix)]
#[test]
fn a_lock_in_a_registry_others_may_write_in_or_a_linked_one_vouches_for_nothing() {
    // The same check as the listing's, so a registry refused there never vouches for a signal.
    use vibe_rs::shared_server::terminate::signal_lock_state;

    let fixture = Fixture::new();
    let _held = fixture.register("live", 20, 0);
    let lock = fixture.scope.registry.join("live.lock");
    set_mode(&fixture.scope.registry, 0o777);
    let reason = signal_lock_state(&lock).unwrap_err();
    assert!(
        reason.ends_with("others may have written in it"),
        "{reason}"
    );

    set_mode(&fixture.scope.registry, 0o700);
    let elsewhere = fixture.dir.path().join("elsewhere");
    std::fs::rename(&fixture.scope.registry, &elsewhere).unwrap();
    std::os::unix::fs::symlink(&elsewhere, &fixture.scope.registry).unwrap();
    let reason = signal_lock_state(&lock).unwrap_err();
    assert!(reason.ends_with("it is a symbolic link"), "{reason}");
}

#[test]
fn a_registration_whose_file_is_not_the_users_is_not_trusted() {
    // Windows, where the registry directory is not checked: a registration someone else put
    // there names no server, and counts as one that cannot be read while its lock is held.
    use vibe_rs::shared_server::registry::shared_servers_owned;

    let fixture = Fixture::new();
    let _live = fixture.register("live", 20, 0);
    let _planted = fixture.register("planted", 30, 0);
    let planted = fixture.scope.registry.join("planted.json");
    let owned = |path: &std::path::Path| {
        if path == planted {
            return Err(std::io::Error::new(
                std::io::ErrorKind::PermissionDenied,
                "it belongs to S-1-5-21-2, not to S-1-5-21-1: remove it",
            ));
        }
        Ok(())
    };

    let registry =
        shared_servers_owned(&fixture.scope.registry, &fixture.scope.host, &owned).unwrap();

    let pids: Vec<u32> = registry.servers.iter().map(|entry| entry.pid).collect();
    assert_eq!(pids, [20]);
    assert_eq!(registry.unreadable.len(), 1);
    assert_eq!(registry.unreadable[0].path, planted);
}

#[test]
fn only_shared_servers_registrations_go_through_the_owner_check() {
    // Desktop's, a multiplexed server's, or another machine's registration is skipped, as
    // before, not reported as one that cannot be read.
    use std::cell::RefCell;
    use vibe_rs::shared_server::registry::shared_servers_owned;

    let fixture = Fixture::new();
    let _live = fixture.register("live", 20, 0);
    let _desktop = fixture.write(
        "desktop",
        &json!({"process_id": 50, "port": 1, "token": "t", "role": "desktop",
            "machineId": "M", "bootId": "B"}),
    );
    let _plain = fixture.write("plain", &json!({"process_id": 60, "port": 1, "token": "t"}));
    let _other_machine = fixture.write(
        "machine",
        &json!({"process_id": 70, "port": 1, "token": "t", "role": "cli-shared",
            "endpoint": "/x.sock", "startedAt": 1, "machineId": "OTHER", "bootId": "B"}),
    );
    let asked = RefCell::new(Vec::new());
    let owned = |path: &std::path::Path| {
        asked.borrow_mut().push(path.to_path_buf());
        Err(std::io::Error::new(
            std::io::ErrorKind::PermissionDenied,
            "it belongs to S-1-5-21-2, not to S-1-5-21-1: remove it",
        ))
    };

    let registry =
        shared_servers_owned(&fixture.scope.registry, &fixture.scope.host, &owned).unwrap();

    let live = fixture.scope.registry.join("live.json");
    assert_eq!(*asked.borrow(), std::slice::from_ref(&live));
    assert!(registry.servers.is_empty());
    let unreadable: Vec<_> = registry.unreadable.iter().map(|u| u.path.clone()).collect();
    assert_eq!(unreadable, [live]);
}

#[test]
fn only_a_registration_file_the_user_owns_passes_the_windows_owner_check() {
    use vibe_rs::shared_server::registry::windows_owner_check;

    const USER: &str = "S-1-5-21-1";
    assert!(windows_owner_check(Ok(USER.to_owned()), USER).is_ok());

    let error = windows_owner_check(Ok("S-1-5-32-544".to_owned()), USER).unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::PermissionDenied);
    assert_eq!(
        error.to_string(),
        "it belongs to S-1-5-32-544, not to S-1-5-21-1: remove it"
    );

    // An owner that cannot be read vouches for nothing either.
    let error = windows_owner_check(
        Err(std::io::Error::from(std::io::ErrorKind::NotFound)),
        USER,
    )
    .unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::NotFound);
}
