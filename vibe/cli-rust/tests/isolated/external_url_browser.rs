//! Web links open with the `$BROWSER` command, so remote sessions can route them to the local machine.
#![cfg(all(unix, not(target_os = "macos")))]

use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::time::{Duration, Instant};

fn fake_tool(dir: &Path, name: &str) {
    let path = dir.join(name);
    let out = dir.join(format!("{name}.out"));
    let body = format!("#!/bin/sh\necho \"$@\" > {}\n", out.display());
    std::fs::write(&path, body).unwrap();
    std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755)).unwrap();
}

fn output(dir: &Path, name: &str) -> String {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let out = std::fs::read_to_string(dir.join(format!("{name}.out"))).unwrap_or_default();
        if !out.is_empty() || Instant::now() > deadline {
            return out.trim_end().to_owned();
        }
        std::thread::sleep(Duration::from_millis(20));
    }
}

fn setup(browser: &str) -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    fake_tool(dir.path(), "browser");
    fake_tool(dir.path(), "xdg-open");
    std::env::remove_var("VIBE_E2E_ACTION_LOG");
    std::env::set_var("PATH", dir.path());
    std::env::set_var("BROWSER", browser);
    dir
}

#[test]
fn web_links_open_with_browser_env() {
    let dir = setup("missing-browser:browser --url=%s --port=%c9%%");
    vibe_rs::external_url::open("https://example.com/a?b=%25");
    assert_eq!(
        output(dir.path(), "browser"),
        "--url=https://example.com/a?b=%25 --port=:9%"
    );
}

#[test]
fn browser_env_without_placeholder_gets_the_url_last() {
    let dir = setup("browser --new-tab");
    vibe_rs::external_url::open("https://example.com");
    assert_eq!(
        output(dir.path(), "browser"),
        "--new-tab https://example.com"
    );
}

#[test]
fn editor_and_file_links_skip_browser_env() {
    let dir = setup("browser");
    vibe_rs::external_url::open("vscode://file/tmp/x.rs:1");
    assert_eq!(output(dir.path(), "xdg-open"), "vscode://file/tmp/x.rs:1");
    std::fs::remove_file(dir.path().join("xdg-open.out")).unwrap();
    vibe_rs::external_url::open_file("file:///tmp/x.png");
    assert_eq!(output(dir.path(), "xdg-open"), "file:///tmp/x.png");
    assert!(!dir.path().join("browser.out").exists());
}
