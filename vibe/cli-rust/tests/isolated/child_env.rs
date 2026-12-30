//! Process-private environment variables are scrubbed from the process and
//! never reach the spawned app-server child, nor a mode the CLI did not set.

use serde_json::{json, Value};
use std::io::{BufRead, Write};

#[test]
#[ignore]
fn child_env_echo_server() {
    let env: serde_json::Map<String, Value> = std::env::vars()
        .map(|(key, value)| (key, Value::String(value)))
        .collect();
    for line in std::io::stdin().lock().lines() {
        let msg: Value = serde_json::from_str(&line.expect("stdin line")).expect("json line");
        if msg.get("id").is_none() {
            continue;
        }
        let reply = json!({"jsonrpc": "2.0", "id": msg["id"], "result": {"env": env}});
        println!("{}", serde_json::to_string(&reply).expect("reply json"));
        std::io::stdout().flush().expect("flush stdout");
    }
}

#[tokio::test]
async fn private_env_vars_do_not_reach_app_server_child() {
    std::env::set_var("VIBE_TEST_PRIVATE_SECRET", "top-secret");
    std::env::set_var("VIBE_TEST_PUBLIC_VAR", "visible");

    let taken = vibe_rs::child_env::take_private_var("VIBE_TEST_PRIVATE_SECRET");
    assert_eq!(taken.as_deref(), Some("top-secret"));
    assert!(std::env::var_os("VIBE_TEST_PRIVATE_SECRET").is_none());

    // Even if re-inserted later, explicit stripping on child commands blocks inheritance.
    std::env::set_var("VIBE_TEST_PRIVATE_SECRET", "reinserted");

    let launch = vibe_rs::server::Launch {
        program: std::env::current_exe()
            .unwrap()
            .to_string_lossy()
            .into_owned(),
        args: vec![
            "--ignored".into(),
            "--exact".into(),
            test_name!("child_env_echo_server"),
            "--nocapture".into(),
        ],
        cwd: None,
    };
    let (client, child, _notifications, _crash) = vibe_rs::server::Client::spawn(launch)
        .await
        .expect("spawn echo child");

    let env = client
        .request("test/env", json!({}))
        .await
        .expect("env echo")["env"]
        .as_object()
        .expect("env object")
        .clone();
    assert!(env.get("VIBE_TEST_PRIVATE_SECRET").is_none());
    assert_eq!(
        env.get("VIBE_TEST_PUBLIC_VAR").and_then(Value::as_str),
        Some("visible")
    );

    drop(child);
    std::env::remove_var("VIBE_TEST_PRIVATE_SECRET");
    std::env::remove_var("VIBE_TEST_PUBLIC_VAR");
}

#[tokio::test]
async fn update_command_inherits_dotenv_proxy_settings() {
    let home = tempfile::tempdir().expect("temp vibe home");
    std::fs::write(
        home.path().join(".env"),
        "VIBE_TEST_PROXY_SETTING=http://proxy.internal:8080\n",
    )
    .unwrap();
    std::env::set_var("VIBE_HOME", home.path());
    std::env::remove_var("VIBE_TEST_PROXY_SETTING");
    vibe_rs::credentials::dotenv::load_dotenv_values();
    assert_eq!(
        std::env::var("VIBE_TEST_PROXY_SETTING").ok().as_deref(),
        Some("http://proxy.internal:8080")
    );

    let (_tx, rx) = tokio::sync::watch::channel(false);
    let probe = if cfg!(windows) {
        "echo %VIBE_TEST_PROXY_SETTING%".to_owned()
    } else {
        "printf '%s' \"$VIBE_TEST_PROXY_SETTING\"".to_owned()
    };
    let progress = tokio::sync::watch::channel(Default::default()).0;
    let outcome = vibe_rs::update_notifier::update::spawn_update_command(probe, rx, progress).await;
    assert!(outcome.succeeded, "probe failed: {}", outcome.output);
    assert_eq!(outcome.output.trim(), "http://proxy.internal:8080");

    std::env::remove_var("VIBE_TEST_PROXY_SETTING");
    std::env::remove_var("VIBE_HOME");
}

fn echo_launch() -> vibe_rs::server::Launch {
    vibe_rs::server::Launch {
        program: std::env::current_exe()
            .unwrap()
            .to_string_lossy()
            .into_owned(),
        args: vec![
            "--ignored".into(),
            "--exact".into(),
            test_name!("child_env_echo_server"),
            "--nocapture".into(),
        ],
        cwd: None,
    }
}

async fn child_mode(mode: Option<&vibe_rs::shared_server::ServerMode>) -> (Value, Value) {
    let (client, child, _notifications, _crash) = match mode {
        Some(mode) => vibe_rs::shared_server::spawn_private(echo_launch(), mode).await,
        None => vibe_rs::server::Client::spawn(echo_launch()).await,
    }
    .expect("spawn echo child");
    let env = client
        .request("test/env", json!({}))
        .await
        .expect("env echo")["env"]
        .clone();
    drop(child);
    (
        env["VIBE_APP_SERVER_MODE"].clone(),
        env["VIBE_APP_SERVER_MODE_REASON"].clone(),
    )
}

#[tokio::test]
async fn only_the_cli_tells_a_private_child_its_mode() {
    std::env::set_var("VIBE_APP_SERVER_MODE", "private_fallback");
    std::env::set_var("VIBE_APP_SERVER_MODE_REASON", "left_in_the_shell");

    assert_eq!(child_mode(None).await, (Value::Null, Value::Null));
    let gated = vibe_rs::shared_server::ServerMode::Private(Some("flag_off"));
    assert_eq!(
        child_mode(Some(&gated)).await,
        (json!("private"), json!("flag_off"))
    );
    let ungated = vibe_rs::shared_server::ServerMode::default();
    assert_eq!(
        child_mode(Some(&ungated)).await,
        (json!("private"), Value::Null)
    );

    std::env::remove_var("VIBE_APP_SERVER_MODE");
    std::env::remove_var("VIBE_APP_SERVER_MODE_REASON");
}
