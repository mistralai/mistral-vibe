//! Startup settings cache file load and store contracts.

use std::path::{Path, PathBuf};

use serde_json::{json, Value};

use vibe_rs::utils::startup_cache::StartupConfig;

const CLIENT_VERSION: &str = env!("CARGO_PKG_VERSION");

struct RestoreEnv(&'static str, Option<std::ffi::OsString>);

impl Drop for RestoreEnv {
    fn drop(&mut self) {
        match self.1.take() {
            Some(value) => std::env::set_var(self.0, value),
            None => std::env::remove_var(self.0),
        }
    }
}

fn runtime() -> Value {
    serde_json::json!({
        "runtime": {
            "config": {
                "theme": "ansi-dark",
                "activeModel": {"displayName": "Medium", "thinking": "off"},
                "defaultAgent": "audit",
            },
            "agents": [
                {"name": "ask", "displayName": "Ask", "safety": "neutral"},
                {"name": "audit", "displayName": "Audit", "safety": "safe"},
            ],
        }
    })
}

fn fresh_config() -> StartupConfig {
    StartupConfig::from_runtime(CLIENT_VERSION, &runtime()).unwrap()
}

/// Creates a temp VIBE_HOME and points the process at it.
/// Callers must hold an active `RestoreEnv` first.
fn isolated_home(name: &str) -> PathBuf {
    let home = std::env::temp_dir().join(format!(
        "vibe-rs-startup-cache-{}-{name}",
        std::process::id()
    ));
    std::env::set_var("VIBE_HOME", &home);
    std::fs::create_dir_all(&home).expect("create test home");
    home
}

fn cache_path(home: &Path) -> PathBuf {
    home.join("ui_startup_config.json")
}

fn with_isolated_home(name: &str, f: impl FnOnce(&Path)) {
    let _restore = RestoreEnv("VIBE_HOME", std::env::var_os("VIBE_HOME"));
    let home = isolated_home(name);
    f(&home);
    std::fs::remove_dir_all(&home).expect("remove test home");
}

#[test]
fn cursor_preference_survives_runtime_updates_and_cached_startup() {
    with_isolated_home("cursor-blink", |_home| {
        // Both RuntimeSnapshot producers project ConfigView in app_server/_projection.py.
        let fixture: Value =
            serde_json::from_str(include_str!("../../../../client-e2e/fixtures/fixture.json"))
                .unwrap();
        let mut runtime = fixture["handshake"]["runtime/read"].clone();
        runtime["runtime"]["config"]["cursorBlink"] = false.into();
        let mut app = vibe_rs::app::App::default();
        app.view.cursor_on = false;

        vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime);
        assert!(app.main_input_cursor_on());
        assert!(!app.view.cursor_on);

        let mut restarted = vibe_rs::app::App::default();
        restarted.session.startup_config = StartupConfig::load().unwrap();
        restarted.view.cursor_on = false;
        assert!(restarted.main_input_cursor_on());

        runtime["runtime"]["config"]["theme"] = "ansi-light".into();
        vibe_rs::event_handler::apply_response_runtime(&mut app, &runtime);
        assert!(app.main_input_cursor_on());
        assert!(!app.view.cursor_on);

        runtime["runtime"]["config"]["cursorBlink"] = true.into();
        vibe_rs::event_handler::apply_response_runtime(&mut app, &runtime);
        assert!(!app.main_input_cursor_on());
        assert!(StartupConfig::load().unwrap().cursor_blink);

        runtime["runtime"]["config"]
            .as_object_mut()
            .unwrap()
            .remove("cursorBlink");
        vibe_rs::event_handler::apply_runtime_value(&mut app, &runtime);
        assert!(!app.main_input_cursor_on());
        assert!(app.session.startup_config.cursor_blink);
    });
}

#[test]
fn the_cached_mouse_capture_setting_is_loaded_for_terminal_init() {
    with_isolated_home("mouse-capture", |_home| {
        let mut runtime = runtime();
        runtime["runtime"]["config"]["enableMouseCapture"] = false.into();
        let config = StartupConfig::from_runtime(CLIENT_VERSION, &runtime).unwrap();
        assert!(config.update_cache().unwrap());
        assert!(!StartupConfig::load().unwrap().enable_mouse_capture);

        assert!(fresh_config().update_cache().unwrap());
        assert!(StartupConfig::load().unwrap().enable_mouse_capture);
    });
}

#[test]
fn the_settings_are_loaded_and_the_runtime_values_start_as_placeholders() {
    with_isolated_home("load-settings", |_home| {
        assert!(fresh_config().update_cache().unwrap());

        let loaded = StartupConfig::load().unwrap();
        assert_eq!(loaded.theme, "ansi-dark");
        assert_eq!(loaded.active_model, "");
        assert_eq!(loaded.default_agent, "default");
        assert_eq!(loaded.agents.len(), 1);
    });
}

#[test]
fn a_cache_file_of_another_schema_is_rejected() {
    with_isolated_home("schema-7", |home| {
        let mut legacy = serde_json::to_value(fresh_config()).unwrap();
        legacy["schemaVersion"] = json!(7);
        std::fs::write(cache_path(home), serde_json::to_vec(&legacy).unwrap())
            .expect("write legacy cache");

        assert!(StartupConfig::load().is_none());
    });
}

#[test]
fn a_cache_file_without_a_schema_is_rejected() {
    with_isolated_home("no-schema", |home| {
        std::fs::write(cache_path(home), b"{\"theme\": \"ansi-light\"}").expect("write cache");

        assert!(StartupConfig::load().is_none());
    });
}

#[test]
fn an_old_cache_file_from_another_release_is_loaded() {
    with_isolated_home("old-release", |home| {
        let mut old = serde_json::to_value(fresh_config()).unwrap();
        old["serverVersion"] = json!("1.0.0");
        old["cachedAt"] = json!(0);
        std::fs::write(cache_path(home), serde_json::to_vec(&old).unwrap())
            .expect("write old cache");

        assert_eq!(StartupConfig::load().unwrap().theme, "ansi-dark");
    });
}

#[test]
fn an_oversized_cache_file_is_ignored() {
    with_isolated_home("oversized", |home| {
        let mut body = serde_json::to_vec_pretty(&fresh_config()).unwrap();
        body.resize(1024 * 1024 + 1, b' ');
        std::fs::write(cache_path(home), body).expect("write oversized cache");

        assert!(StartupConfig::load().is_none());
        assert!(fresh_config().update_cache().unwrap());
        assert!(StartupConfig::load().is_some());
    });
}

#[test]
fn update_cache_skips_the_write_when_the_cache_is_unchanged() {
    with_isolated_home("skip-rewrite", |_home| {
        let config = fresh_config();
        assert!(config.update_cache().unwrap());
        assert!(!config.update_cache().unwrap());
    });
}

#[test]
fn update_cache_skips_the_write_when_only_runtime_values_changed() {
    with_isolated_home("skip-runtime-rewrite", |_home| {
        assert!(fresh_config().update_cache().unwrap());

        let mut other_model = fresh_config();
        other_model.active_model = "Large[high]".into();
        other_model.context_window = 1000;
        assert!(!other_model.update_cache().unwrap());
    });
}

#[test]
fn update_cache_rewrites_when_a_setting_changed() {
    with_isolated_home("rewrite-setting", |_home| {
        assert!(fresh_config().update_cache().unwrap());

        let mut changed = fresh_config();
        changed.theme = "ansi-light".into();
        assert!(changed.update_cache().unwrap());
        assert_eq!(StartupConfig::load().unwrap().theme, "ansi-light");
    });
}

#[test]
fn file_autocomplete_flags_round_trip_through_the_cache() {
    with_isolated_home("file-autocomplete", |_home| {
        let mut runtime = runtime();
        runtime["runtime"]["config"]["enableFileAutocomplete"] = false.into();
        runtime["runtime"]["config"]["fileWatcherForAutocomplete"] = false.into();
        let config = StartupConfig::from_runtime(CLIENT_VERSION, &runtime).unwrap();
        assert!(config.update_cache().unwrap());

        let loaded = StartupConfig::load().unwrap();
        assert!(!loaded.enable_file_autocomplete);
        assert!(!loaded.file_watcher_for_autocomplete);
    });
}
