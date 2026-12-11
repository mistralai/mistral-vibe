use super::*;

#[test]
fn dangerous_directories_are_named_by_location() {
    let home = Path::new("/Users/tester");
    let reason = |path: &str| dangerous_directory_reason_at(Path::new(path), home);
    assert_eq!(
        reason("/Users/tester").as_deref(),
        Some("You are in the home directory")
    );
    assert_eq!(
        reason("/Users/tester/Downloads").as_deref(),
        Some("You are in the Downloads folder")
    );
    assert_eq!(
        reason("/private").as_deref(),
        Some("You are in the System private folder")
    );
    assert_eq!(
        reason("/usr").as_deref(),
        Some("You are in the System usr folder")
    );
}

#[test]
fn safe_directories_have_no_reason() {
    let home = Path::new("/Users/tester");
    assert_eq!(
        dangerous_directory_reason_at(Path::new("/Users/tester/projects"), home),
        None
    );
    assert_eq!(dangerous_directory_reason_at(Path::new("/tmp"), home), None);
    assert_eq!(
        dangerous_directory_reason_at(Path::new("/Users/other"), home),
        None
    );
}

#[cfg(unix)]
#[test]
fn the_physical_home_under_a_symlinked_home_is_still_the_home() {
    let root = tempfile::tempdir().unwrap();
    let physical = root.path().join("var/home/tester");
    std::fs::create_dir_all(&physical).unwrap();
    std::os::unix::fs::symlink(root.path().join("var/home"), root.path().join("home")).unwrap();
    let home = root.path().join("home/tester");
    assert_eq!(
        dangerous_directory_reason_at(&physical, &home).as_deref(),
        Some("You are in the home directory")
    );
    assert_eq!(
        dangerous_directory_reason_at(&physical.join("missing"), &home),
        None
    );
}

#[test]
fn only_filesystem_roots_are_roots() {
    assert!(is_filesystem_root(Path::new("/")));
    assert!(is_filesystem_root(Path::new("/.")));
    assert!(!is_filesystem_root(Path::new("/usr")));
    assert!(!is_filesystem_root(Path::new("")));
    assert!(!is_filesystem_root(Path::new("relative")));
}

#[cfg(windows)]
#[test]
fn drive_roots_are_roots() {
    assert!(is_filesystem_root(Path::new(r"C:\")));
    assert!(is_filesystem_root(Path::new(r"\\?\C:\")));
    assert!(!is_filesystem_root(Path::new(r"C:\Users")));
}
