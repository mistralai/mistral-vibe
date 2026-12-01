use super::*;

fn dir_with_file(root: &Path, name: &str, file: &str, content: &str) -> PathBuf {
    let dir = root.join(name);
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join(file), content).unwrap();
    dir
}

#[test]
fn swap_in_renames_the_copy_in_without_a_target() {
    let root = tempfile::tempdir().unwrap();
    let staged = dir_with_file(root.path(), "staged", "journal.jsonl", "new");
    let target = root.path().join("session");
    let previous = root.path().join(".session.old");

    swap_in(&staged, &target, &previous).unwrap();

    assert_eq!(
        std::fs::read_to_string(target.join("journal.jsonl")).unwrap(),
        "new"
    );
    assert!(!staged.exists());
    assert!(!previous.exists());
}

#[test]
fn swap_in_replaces_the_previous_journal_on_success() {
    let root = tempfile::tempdir().unwrap();
    let staged = dir_with_file(root.path(), "staged", "journal.jsonl", "new");
    let target = dir_with_file(root.path(), "session", "journal.jsonl", "old");
    let previous = root.path().join(".session.old");

    swap_in(&staged, &target, &previous).unwrap();

    assert_eq!(
        std::fs::read_to_string(target.join("journal.jsonl")).unwrap(),
        "new"
    );
    assert!(!staged.exists());
    assert!(!previous.exists());
}

#[test]
fn swap_in_restores_the_previous_journal_when_the_copy_fails() {
    let root = tempfile::tempdir().unwrap();
    // A staged path that does not exist fails its rename after the
    // previous journal was set aside.
    let staged = root.path().join("staged");
    let target = dir_with_file(root.path(), "session", "journal.jsonl", "old");
    let previous = root.path().join(".session.old");

    let error = swap_in(&staged, &target, &previous).unwrap_err();

    assert_eq!(error.kind(), std::io::ErrorKind::NotFound);
    // The previous journal is back in place, and nothing is left aside.
    assert_eq!(
        std::fs::read_to_string(target.join("journal.jsonl")).unwrap(),
        "old"
    );
    assert!(!previous.exists());
}

#[test]
fn recover_discards_a_set_aside_journal_older_than_the_target() {
    let root = tempfile::tempdir().unwrap();
    let target = dir_with_file(root.path(), "session", "journal.jsonl", "current");
    let previous = dir_with_file(root.path(), ".session.old", "journal.jsonl", "older");

    recover_previous_journal(&previous, &target).unwrap();

    assert!(!previous.exists());
    assert_eq!(
        std::fs::read_to_string(target.join("journal.jsonl")).unwrap(),
        "current"
    );
}

#[test]
fn recover_restores_a_set_aside_journal_without_a_target() {
    let root = tempfile::tempdir().unwrap();
    let target = root.path().join("session");
    let previous = dir_with_file(root.path(), ".session.old", "journal.jsonl", "latest");

    recover_previous_journal(&previous, &target).unwrap();

    assert!(!previous.exists());
    assert_eq!(
        std::fs::read_to_string(target.join("journal.jsonl")).unwrap(),
        "latest"
    );
}
