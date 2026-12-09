//! Startup first-frame cache projection and freshness contracts.

use serde_json::Value;

use vibe_rs::server::{AgentSafety, AgentType};
use vibe_rs::terminal_detect::EnvSource;
use vibe_rs::utils::startup_cache::{
    shared_app_server_requested, SharedAppServerFlag, StartupConfig, MAX_AGE_SECONDS,
    SHARED_APP_SERVER_ENV,
};

const CLIENT_VERSION: &str = env!("CARGO_PKG_VERSION");

fn runtime(safety: &str) -> Value {
    serde_json::json!({
        "runtime": {
            "config": {
                "theme": "ansi-dark",
                "activeModel": {"displayName": "Medium", "thinking": "off"},
                "defaultAgent": "reviewer",
                "defaultApprovalPolicy": "audit",
            },
            "activeAgent": {"name": "default", "displayName": "Default"},
            "agents": [
                {"name": "default", "displayName": "Default"},
                {"name": "reviewer", "displayName": "Reviewer"},
                {"name": "explore", "displayName": "Explore", "agentType": "subagent"},
            ],
            "activeApprovalPolicy": {"name": "ask", "displayName": "Ask", "safety": "neutral"},
            "approvalPolicies": [
                {"name": "ask", "displayName": "Ask", "safety": "neutral"},
                {"name": "audit", "displayName": "Audit", "safety": safety},
            ],
        }
    })
}

fn config_with(server_version: &str, cached_at: i64) -> StartupConfig {
    let mut config = StartupConfig::from_runtime(server_version, &runtime("safe")).unwrap();
    config.cached_at = cached_at;
    config
}

#[test]
fn projects_the_defaults_the_agents_and_the_cycleable_policies() {
    let config = StartupConfig::from_runtime("1.0.0", &runtime("safe")).unwrap();
    assert_eq!(config.default_agent, "reviewer");
    assert_eq!(config.agents.len(), 3);
    assert_eq!(config.agents[2].agent_type, AgentType::Subagent);
    assert_eq!(config.default_approval_policy, "audit");
    assert_eq!(config.approval_policies.len(), 2);
    assert_eq!(config.approval_policies[1].safety, AgentSafety::Safe);
}

#[test]
fn an_older_runtime_without_defaults_uses_the_builtin_defaults() {
    let mut runtime = runtime("safe");
    let config = runtime["runtime"]["config"].as_object_mut().unwrap();
    config.remove("defaultAgent");
    config.remove("defaultApprovalPolicy");
    let config = StartupConfig::from_runtime("1.0.0", &runtime).unwrap();
    assert_eq!(config.default_agent, "default");
    assert_eq!(config.default_approval_policy, "accept-edits");
}

#[test]
fn image_support_follows_the_backend_promise_with_a_model_fallback() {
    let mut runtime = runtime("safe");
    let config = &mut runtime["runtime"]["config"];
    config["activeModel"]["supportsImages"] = false.into();
    config["imagesSupported"] = true.into();
    assert!(
        StartupConfig::from_runtime("1.0.0", &runtime)
            .unwrap()
            .images_supported
    );

    let config = &mut runtime["runtime"]["config"];
    config.as_object_mut().unwrap().remove("imagesSupported");
    config["activeModel"]["supportsImages"] = true.into();
    assert!(
        StartupConfig::from_runtime("1.0.0", &runtime)
            .unwrap()
            .images_supported
    );
}

#[test]
fn with_no_cache_the_builtins_are_cycleable() {
    let config = StartupConfig::default();
    assert_eq!(config.default_agent, "default");
    assert_eq!(config.agents.len(), 1);
    assert_eq!(config.default_approval_policy, "accept-edits");
    assert_eq!(config.approval_policies.len(), 4);
    assert_eq!(config.approval_policies[2].name, "smart-approve");
    assert_eq!(config.approval_policies[2].safety, AgentSafety::Smart);
}

#[test]
fn round_trips_through_the_cache_file_format() {
    let config = StartupConfig::from_runtime("1.0.0", &runtime("destructive")).unwrap();
    let raw = serde_json::to_string(&config).unwrap();
    assert!(raw.contains("\"defaultApprovalPolicy\":\"audit\""));
    assert!(raw.contains("\"cachedAt\":"));
    assert!(!raw.contains("activeAgent"));
    assert_eq!(serde_json::from_str::<StartupConfig>(&raw).unwrap(), config);
}

#[test]
fn projects_mouse_capture_from_the_runtime_config() {
    assert!(config_with(CLIENT_VERSION, 1000).enable_mouse_capture);
    let mut disabled = runtime("safe");
    disabled["runtime"]["config"]["enableMouseCapture"] = false.into();
    let config = StartupConfig::from_runtime("1.0.0", &disabled).unwrap();
    assert!(!config.enable_mouse_capture);
}

#[test]
fn an_older_cache_without_mouse_capture_keeps_capturing() {
    let mut cache = serde_json::to_value(config_with(CLIENT_VERSION, 1000)).unwrap();
    cache.as_object_mut().unwrap().remove("enableMouseCapture");
    let config: StartupConfig = serde_json::from_value(cache).unwrap();
    assert!(config.enable_mouse_capture);
}

#[test]
fn an_older_cache_without_cursor_blink_keeps_blinking_enabled() {
    let mut cache = serde_json::to_value(config_with(CLIENT_VERSION, 1000)).unwrap();
    cache.as_object_mut().unwrap().remove("cursorBlink");
    let config: StartupConfig = serde_json::from_value(cache).unwrap();
    assert!(config.cursor_blink);
    assert!(config.is_fresh(CLIENT_VERSION, 1000));
}

#[test]
fn the_selection_animation_flag_is_cached_and_older_caches_keep_it_on() {
    let mut runtime = runtime("safe");
    runtime["runtime"]["config"]["disableSelectionAnimation"] = true.into();
    let config = StartupConfig::from_runtime(CLIENT_VERSION, &runtime).unwrap();
    assert!(config.disable_selection_animation);
    let mut cache = serde_json::to_value(config).unwrap();
    cache
        .as_object_mut()
        .unwrap()
        .remove("disableSelectionAnimation");
    let config: StartupConfig = serde_json::from_value(cache).unwrap();
    assert!(!config.disable_selection_animation);
}

#[test]
fn freshness_requires_a_parsable_version_from_the_same_minor_release() {
    for (case, cached, client, fresh) in [
        ("older release", "2.24.3", "2.25.1", false),
        ("patch drift", "2.25.4", "2.25.3", true),
        ("unparsable cached", "stable", CLIENT_VERSION, false),
        ("unparsable client", CLIENT_VERSION, "stable", false),
    ] {
        assert_eq!(
            config_with(cached, 1000).is_fresh(client, 1000),
            fresh,
            "{case}"
        );
    }
}

#[test]
fn freshness_requires_a_stamp_within_max_age_of_now() {
    let now = 1_000_000;
    for (case, cached_at, fresh) in [
        ("older than the ttl", now - MAX_AGE_SECONDS - 1, false),
        ("exactly at the ttl", now - MAX_AGE_SECONDS, true),
        ("extreme past", i64::MIN, false),
        ("exactly max age ahead", now + MAX_AGE_SECONDS, true),
        ("extreme future", i64::MAX, false),
    ] {
        let config = config_with(CLIENT_VERSION, cached_at);
        assert_eq!(config.is_fresh(CLIENT_VERSION, now), fresh, "{case}");
    }
}

#[test]
fn defaults_are_never_fresh() {
    let config = StartupConfig::default();
    assert_eq!(config.cached_at, 0);
    assert!(!config.is_fresh(CLIENT_VERSION, 1_000_000_000));
}

#[test]
fn from_runtime_stamps_the_write_time() {
    let before = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    let config = StartupConfig::from_runtime(CLIENT_VERSION, &runtime("safe")).unwrap();
    let after = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs() as i64;
    assert!(config.cached_at >= before && config.cached_at <= after);
    assert!(config.is_fresh(CLIENT_VERSION, after));
}

#[test]
fn file_autocomplete_defaults_to_enabled_when_the_runtime_omits_it() {
    let config = StartupConfig::from_runtime("1.0.0", &runtime("safe")).unwrap();
    assert!(config.enable_file_autocomplete);
    assert!(config.file_watcher_for_autocomplete);
}

#[test]
fn dangerous_directory_warning_follows_the_runtime() {
    let mut runtime = runtime("safe");
    let shown = StartupConfig::from_runtime("1.0.0", &runtime).unwrap();
    assert!(shown.show_dangerous_directory_warning);
    runtime["runtime"]["config"]["showDangerousDirectoryWarning"] = false.into();
    let hidden = StartupConfig::from_runtime("1.0.0", &runtime).unwrap();
    assert!(!hidden.show_dangerous_directory_warning);
}

#[test]
fn runtime_flags_project_into_the_startup_config() {
    let mut runtime = runtime("safe");
    let config = &mut runtime["runtime"]["config"];
    config["enableFileAutocomplete"] = false.into();
    config["fileWatcherForAutocomplete"] = false.into();
    let config = StartupConfig::from_runtime("1.0.0", &runtime).unwrap();
    assert!(!config.enable_file_autocomplete);
    assert!(!config.file_watcher_for_autocomplete);
}

struct FakeEnv(Option<&'static str>);

impl EnvSource for FakeEnv {
    fn get(&self, name: &str) -> Option<String> {
        (name == SHARED_APP_SERVER_ENV)
            .then_some(self.0)
            .flatten()
            .map(str::to_owned)
    }
}

#[test]
fn the_shared_app_server_flag_is_cached_and_off_by_default() {
    let mut runtime = runtime("safe");
    let off = StartupConfig::from_runtime(CLIENT_VERSION, &runtime).unwrap();
    assert_eq!(off.shared_app_server, SharedAppServerFlag::default());
    assert_eq!(
        StartupConfig::default().shared_app_server,
        SharedAppServerFlag::default()
    );
    runtime["runtime"]["config"]["experimentalSharedAppServer"] = true.into();
    runtime["runtime"]["config"]["experimentalSharedAppServerEnforced"] = true.into();
    let on = StartupConfig::from_runtime(CLIENT_VERSION, &runtime).unwrap();
    let flag = SharedAppServerFlag {
        on: true,
        enforced: true,
    };
    assert_eq!(on.shared_app_server, flag);
    let mut cache = serde_json::to_value(&on).unwrap();
    assert_eq!(cache["sharedAppServer"], true);
    assert_eq!(cache["sharedAppServerEnforced"], true);
    assert_eq!(
        serde_json::from_value::<StartupConfig>(cache.clone()).unwrap(),
        on
    );
    let entry = cache.as_object_mut().unwrap();
    entry.remove("sharedAppServer");
    entry.remove("sharedAppServerEnforced");
    let older: StartupConfig = serde_json::from_value(cache).unwrap();
    assert_eq!(older.shared_app_server, SharedAppServerFlag::default());
}

#[test]
fn the_shared_app_server_flag_survives_an_upgrade_and_an_old_cache() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    let mut config = config_with("1.0.0", 0);
    config.shared_app_server.on = true;
    assert!(!config.is_fresh(CLIENT_VERSION, 30 * 24 * 3600));
    std::fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();

    assert_eq!(
        SharedAppServerFlag::load_from(&path),
        Some(SharedAppServerFlag {
            on: true,
            enforced: false
        })
    );

    config.schema_version += 1;
    std::fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
    assert_eq!(SharedAppServerFlag::load_from(&path), None);
    assert_eq!(
        SharedAppServerFlag::load_from(&dir.path().join("absent.json")),
        None
    );
}

#[test]
fn the_variable_wins_over_the_users_flag_but_not_over_the_organizations() {
    let user = |on| SharedAppServerFlag {
        on,
        enforced: false,
    };
    let org = |on| SharedAppServerFlag { on, enforced: true };
    for (case, env, cached, requested) in [
        ("no cache, no variable", None, None, false),
        ("user on", None, Some(user(true)), true),
        ("user off", None, Some(user(false)), false),
        (
            "variable on over user off",
            Some("1"),
            Some(user(false)),
            true,
        ),
        ("variable on, no cache", Some("TRUE"), None, true),
        (
            "variable off over user on",
            Some("0"),
            Some(user(true)),
            false,
        ),
        ("pydantic's short false", Some("n"), Some(user(true)), false),
        (
            "unreadable variable",
            Some("enable"),
            Some(user(true)),
            true,
        ),
        ("empty variable", Some(""), Some(user(true)), true),
        ("padded variable", Some(" 0"), Some(user(true)), true),
        (
            "org off beats variable on",
            Some("1"),
            Some(org(false)),
            false,
        ),
        (
            "org on beats variable off",
            Some("0"),
            Some(org(true)),
            true,
        ),
        ("org on, no variable", None, Some(org(true)), true),
    ] {
        assert_eq!(
            shared_app_server_requested(&FakeEnv(env), cached),
            requested,
            "{case}"
        );
    }
}
