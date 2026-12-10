//! Shared app server: the rendezvous key, Python-style realpath and the run directory rules.
#![cfg(unix)]

use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

use vibe_rs::shared_server::key::{py_realpath, rendezvous_key, KeyFields};
use vibe_rs::shared_server::run_dir::{self, Rendezvous};

#[test]
fn key_matches_the_contract_test_vector() {
    let key = rendezvous_key(&KeyFields {
        user: "501",
        vibe_home: "/Users/ada/.vibe",
        build: "3.2.0+r.3fa9c1d2e4b5",
        machine_id: "D3A1E5F7-2B4C-4D6E-8F0A-1B2C3D4E5F60",
        boot_id: "8C5B3A4E-6F2D-4E8B-9A1C-2D3E4F5A6B7C",
        mount_namespace: "",
    });
    assert_eq!(key, "90d976fb92f01d1c");
}

#[test]
fn realpath_resolves_links_and_keeps_case_and_missing_tails() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().canonicalize().unwrap();
    std::fs::create_dir(root.join("Real")).unwrap();
    std::os::unix::fs::symlink(root.join("Real"), root.join("link")).unwrap();
    std::os::unix::fs::symlink("Real", root.join("relative")).unwrap();
    assert_eq!(
        py_realpath(&root.join("link/.vibe"), Path::new("/")),
        root.join("Real/.vibe")
    );
    assert_eq!(
        py_realpath(&root.join("relative"), Path::new("/")),
        root.join("Real")
    );
    assert_eq!(
        py_realpath(Path::new("link/a/../b"), &root),
        root.join("Real/b")
    );
    assert_eq!(
        py_realpath(&root.join("Real/./x/"), Path::new("/")),
        root.join("Real/x")
    );
}

#[test]
fn run_dir_is_the_home_one_only_on_a_local_disk_with_a_short_socket() {
    let rendezvous = "0123456789abcdef";
    let short = Path::new("/Users/ada/.vibe");
    assert_eq!(
        run_dir::choose_run_dir(short, rendezvous, "501", true),
        short.join("run")
    );
    assert_eq!(
        run_dir::choose_run_dir(short, rendezvous, "501", false),
        PathBuf::from("/tmp/vibe-501")
    );
    let long = PathBuf::from(format!("/{}", "a".repeat(80)));
    assert_eq!(
        run_dir::choose_run_dir(&long, rendezvous, "501", true),
        PathBuf::from("/tmp/vibe-501")
    );
}

#[test]
fn network_file_systems_are_not_local() {
    assert!(run_dir::is_local_linux_fs_type(0xEF53)); // ext4
    assert!(run_dir::is_local_linux_fs_type(0x01021994)); // tmpfs
    for remote in [0x6969, 0xFF534D42, 0x0BD00BD0, 0x47504653, 0x65735546] {
        assert!(!run_dir::is_local_linux_fs_type(remote));
    }
    assert!(run_dir::is_local_fs(&std::env::temp_dir()));
}

fn euid() -> u32 {
    // SAFETY: no preconditions.
    unsafe { libc::geteuid() }
}

#[test]
fn prepare_creates_an_owner_only_run_dir() {
    let home = tempfile::tempdir().unwrap();
    let run = home.path().join("run");
    run_dir::prepare(&run, home.path(), euid()).unwrap();
    let mode = std::fs::metadata(&run).unwrap().permissions().mode() & 0o777;
    assert_eq!(mode, 0o700);
    run_dir::prepare(&run, home.path(), euid()).unwrap();
}

#[test]
fn prepare_refuses_a_loose_mode_a_symlink_a_file_and_another_owner() {
    let home = tempfile::tempdir().unwrap();
    let loose = home.path().join("loose");
    std::fs::create_dir(&loose).unwrap();
    std::fs::set_permissions(&loose, std::fs::Permissions::from_mode(0o755)).unwrap();
    let error = run_dir::prepare(&loose, home.path(), euid()).unwrap_err();
    assert!(error.ends_with("has mode 755, not 700"), "{error}");
    let mode = std::fs::metadata(&loose).unwrap().permissions().mode() & 0o777;
    assert_eq!(mode, 0o755, "a refused run dir is never fixed");

    let target = home.path().join("target");
    std::fs::create_dir(&target).unwrap();
    std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o700)).unwrap();
    let link = home.path().join("link");
    std::os::unix::fs::symlink(&target, &link).unwrap();
    let error = run_dir::prepare(&link, home.path(), euid()).unwrap_err();
    assert!(error.ends_with("is a symbolic link"), "{error}");

    let file = home.path().join("file");
    std::fs::write(&file, "").unwrap();
    let error = run_dir::prepare(&file, home.path(), euid()).unwrap_err();
    assert!(error.ends_with("is not a directory"), "{error}");

    let error = run_dir::prepare(&target, home.path(), euid() + 1).unwrap_err();
    assert!(error.contains("belongs to uid"), "{error}");
}

#[test]
fn only_one_cli_holds_the_spawn_lock() {
    let dir = tempfile::tempdir().unwrap();
    let rendezvous = Rendezvous {
        run_dir: dir.path().to_path_buf(),
        key: "k".into(),
    };
    assert_eq!(rendezvous.socket(), dir.path().join("k.sock"));
    let first = run_dir::try_spawn_lock(&rendezvous.spawn_lock()).unwrap();
    assert!(first.is_some());
    assert!(run_dir::try_spawn_lock(&rendezvous.spawn_lock())
        .unwrap()
        .is_none());
    drop(first);
    assert!(run_dir::try_spawn_lock(&rendezvous.spawn_lock())
        .unwrap()
        .is_some());
}

#[test]
fn spawn_lock_never_follows_a_symlink() {
    let dir = tempfile::tempdir().unwrap();
    let elsewhere = dir.path().join("elsewhere");
    std::os::unix::fs::symlink(&elsewhere, dir.path().join("k.spawn.lock")).unwrap();
    assert!(run_dir::try_spawn_lock(&dir.path().join("k.spawn.lock")).is_err());
    assert!(!elsewhere.exists());
}
