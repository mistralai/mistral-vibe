//! The detached shared server starts from the allow-list, not this terminal's environment.

use vibe_rs::server::Launch;
use vibe_rs::shared_server::spawn::{spawn_detached, SpawnParams};

#[test]
fn spawn_detached_leaves_the_terminal_secrets_behind() {
    let home = tempfile::tempdir().expect("temp home");
    std::env::set_var("GITHUB_TOKEN", "ghp_terminal_a");
    std::env::set_var("KUBECONFIG", "/terminal-a/kubeconfig");
    std::env::set_var("https_proxy", "http://proxy.example:3128");
    std::env::set_var("VIBE_SHARED_APP_SERVER_LINGER_MS", "10");

    let seen = home.path().join("seen");
    let launch = Launch {
        program: "/bin/sh".into(),
        args: vec![
            "-c".into(),
            "env > \"$0\"".into(),
            seen.display().to_string(),
        ],
        cwd: None,
    };
    let mut child = spawn_detached(&SpawnParams {
        launch: &launch,
        build: "3.2.0+r.0123456789ab",
        run_dir: home.path(),
        vibe_home: home.path(),
        cwd: home.path(),
    })
    .expect("spawn");
    assert!(child.wait().expect("wait").success());

    let env = std::fs::read_to_string(&seen).expect("seen");
    let names: Vec<&str> = env
        .lines()
        .filter_map(|line| line.split_once('='))
        .map(|(name, _)| name)
        .collect();
    assert!(!names.contains(&"GITHUB_TOKEN"), "{names:?}");
    assert!(!names.contains(&"KUBECONFIG"), "{names:?}");
    for kept in [
        "PATH",
        "https_proxy",
        "VIBE_HOME",
        "VIBE_SHARED_APP_SERVER_LINGER_MS",
    ] {
        assert!(names.contains(&kept), "{kept} missing: {names:?}");
    }
}
