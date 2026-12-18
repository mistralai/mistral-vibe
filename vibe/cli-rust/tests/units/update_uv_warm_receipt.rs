//! The warm's receipt checks: registry-only installs, the uv version floor, and entrypoints moved into the sandbox.

use std::path::Path;

use vibe_rs::update_notifier::uv_warm::{
    installs_from_registry, sandboxed_receipt, uv_version_is_recent,
};

fn receipt(requirement: &str, install_path: &str) -> String {
    format!(
        "[tool]\nrequirements = [{requirement}]\nentrypoints = [{{ name = \"vibe\", install-path = \"{install_path}\", from = \"mistral-vibe\" }}]\n"
    )
}

#[test]
fn only_registry_requirements_are_warmed() {
    let registry = receipt(r#"{ name = "mistral-vibe" }"#, "/bin/vibe");
    let pinned = receipt(
        r#"{ name = "mistral-vibe", specifier = ">=3" }"#,
        "/bin/vibe",
    );
    assert!(installs_from_registry(&registry));
    assert!(installs_from_registry(&pinned));
    for source in [
        r#"git = "https://example.com/vibe.git""#,
        r#"directory = "/src/vibe""#,
        r#"path = "/dist/vibe.whl""#,
        r#"url = "https://example.com/vibe.whl""#,
        r#"directory = "/src/vibe", editable = true"#,
    ] {
        let local = receipt(
            &format!(r#"{{ name = "mistral-vibe", {source} }}"#),
            "/bin/vibe",
        );
        assert!(!installs_from_registry(&local), "{source}");
    }
    assert!(!installs_from_registry(&receipt(
        r#"{ name = "other" }"#,
        "/bin/vibe"
    )));
    assert!(!installs_from_registry("not toml ["));
}

#[test]
fn requirements_written_as_an_array_of_tables_are_read() {
    let registry = "[[tool.requirements]]\nname = \"mistral-vibe\"\n";
    let local = "[[tool.requirements]]\nname = \"mistral-vibe\"\n\n[[tool.requirements]]\nname = \"extra\"\ngit = \"https://example.com/extra.git\"\n";
    assert!(installs_from_registry(registry));
    assert!(!installs_from_registry(local));
}

#[test]
fn a_constraint_or_override_from_a_source_is_never_warmed() {
    for list in ["constraints", "overrides", "build-constraint-dependencies"] {
        let with = |entry: &str| {
            format!("[tool]\nrequirements = [{{ name = \"mistral-vibe\" }}]\n{list} = [{entry}]\n")
        };
        let sourced = with(r#"{ name = "extra", url = "https://example.com/extra.whl" }"#);
        assert!(!installs_from_registry(&sourced), "{list}");
        assert!(
            installs_from_registry(&with(r#"{ name = "extra", specifier = "<2" }"#)),
            "{list}"
        );
    }
}

#[test]
fn only_a_uv_with_outdated_is_recent_enough() {
    assert!(uv_version_is_recent("uv 0.10.10 (abc 2026-03-13)"));
    assert!(uv_version_is_recent("uv 0.13.5"));
    assert!(!uv_version_is_recent("uv 0.10.9"));
    assert!(!uv_version_is_recent("uv 0.2.37 (Homebrew 2024-08-19)"));
    assert!(!uv_version_is_recent(""));
}

fn moved_install_path(receipt: &str, bin: &Path) -> String {
    let moved = sandboxed_receipt(receipt, bin).unwrap();
    let document: toml_edit::DocumentMut = moved.parse().unwrap();
    document["tool"]["entrypoints"][0]["install-path"]
        .as_str()
        .unwrap()
        .to_owned()
}

#[test]
fn an_exe_entrypoint_moves_into_the_sandbox() {
    let bin = Path::new("sandbox").join("bin");
    let forward = receipt(
        r#"{ name = "mistral-vibe" }"#,
        "C:/Users/x/.local/bin/vibe.exe",
    );
    let expected = bin.join("vibe.exe").to_str().unwrap().to_owned();
    assert_eq!(moved_install_path(&forward, &bin), expected);
}

#[cfg(windows)]
#[test]
fn a_backslash_windows_entrypoint_moves_into_the_sandbox() {
    let bin = Path::new("sandbox").join("bin");
    let backslash = receipt(
        r#"{ name = "mistral-vibe" }"#,
        r"C:\\Users\\x\\.local\\bin\\vibe.exe",
    );
    let expected = bin.join("vibe.exe").to_str().unwrap().to_owned();
    assert_eq!(moved_install_path(&backslash, &bin), expected);
}

#[test]
fn a_receipt_without_entrypoints_is_not_warmed() {
    let bin = Path::new("sandbox").join("bin");
    let empty = "[tool]\nrequirements = [{ name = \"mistral-vibe\" }]\nentrypoints = []\n";
    assert_eq!(sandboxed_receipt(empty, &bin), None);
}
