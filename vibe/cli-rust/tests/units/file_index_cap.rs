//! The file index stops at its entry cap: a folder holding many repositories must not
//! grow the client by hundreds of megabytes (VIBE-7937).

use std::collections::BTreeMap;
use std::fs;
use std::path::Path;
use std::process::Command;
use std::sync::RwLock;

use notify::event::CreateKind;
use notify::{Event, EventKind};
use tokio::sync::watch;
use vibe_rs::utils::file_index::{apply_events, ignore_matcher, rebuild_index_within, MAX_ENTRIES};

fn touch(root: &Path, path: &str) {
    let path = root.join(path);
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    fs::write(path, "").unwrap();
}

#[test]
fn a_walk_stops_at_the_cap_in_name_order() {
    let directory = tempfile::tempdir().unwrap();
    for path in ["b/one", "a/two", "a/one", "c", "a/three"] {
        touch(directory.path(), path);
    }

    let (capped, git_backed) = rebuild_index_within(directory.path(), None, 3);
    let (full, _) = rebuild_index_within(directory.path(), None, 100);

    assert!(!git_backed);
    let capped: Vec<&str> = capped.keys().map(String::as_str).collect();
    assert_eq!(capped, ["a", "a/one", "a/three"]);
    assert_eq!(full.len(), 7);
}

#[test]
fn a_git_listing_stops_at_the_cap() {
    let directory = tempfile::tempdir().unwrap();
    let status = Command::new("git")
        .arg("-C")
        .arg(directory.path())
        .args(["init", "-q"])
        .status()
        .expect("git binary available");
    assert!(status.success());
    for index in 0..30 {
        touch(directory.path(), &format!("file{index:02}"));
    }

    let (capped, git_backed) = rebuild_index_within(directory.path(), None, 10);

    assert!(git_backed);
    assert_eq!(capped.len(), 10);
}

#[test]
fn a_created_file_does_not_grow_a_full_index() {
    let directory = tempfile::tempdir().unwrap();
    touch(directory.path(), "new.txt");
    let full: BTreeMap<String, bool> = (0..MAX_ENTRIES)
        .map(|index| (format!("old/{index:06}"), false))
        .collect();
    let paths = RwLock::new(full);
    let (version, _updates) = watch::channel(0u64);
    let mut ignore = ignore_matcher(directory.path());
    let created =
        Event::new(EventKind::Create(CreateKind::File)).add_path(directory.path().join("new.txt"));

    apply_events(
        directory.path(),
        &paths,
        vec![created],
        &version,
        &mut ignore,
        false,
    );

    let paths = paths.read().unwrap();
    assert_eq!(paths.len(), MAX_ENTRIES);
    assert!(!paths.contains_key("new.txt"));
}
