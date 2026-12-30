//! Startup config projection and the settings-only cache format.

use serde_json::Value;

use vibe_rs::server::{AgentSafety, AgentType};
use vibe_rs::terminal_detect::EnvSource;
use vibe_rs::utils::startup_cache::{
    account_tag, shared_app_server_requested, SharedAppServerFlag, StartupConfig,
    MAX_CACHED_ACCOUNTS, SHARED_APP_SERVER_ENV,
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

fn config() -> StartupConfig {
    StartupConfig::from_runtime(CLIENT_VERSION, &runtime("safe")).unwrap()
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
fn the_cache_file_holds_only_the_settings() {
    let config = StartupConfig::from_runtime("1.0.0", &runtime("destructive")).unwrap();
    let raw = serde_json::to_string(&config).unwrap();
    assert!(raw.contains("\"theme\":\"ansi-dark\""));
    for runtime_key in [
        "serverVersion",
        "activeModel",
        "defaultAgent",
        "agents",
        "approvalPolicies",
        "skills",
        "contextWindow",
        "cachedAt",
    ] {
        assert!(!raw.contains(runtime_key), "{runtime_key}");
    }
    let loaded: StartupConfig = serde_json::from_str(&raw).unwrap();
    assert_eq!(
        loaded,
        StartupConfig {
            theme: "ansi-dark".into(),
            ..StartupConfig::default()
        }
    );
}

#[test]
fn a_full_cache_an_older_release_wrote_keeps_only_its_settings() {
    let legacy = serde_json::json!({
        "schemaVersion": 10,
        "serverVersion": "1.0.0",
        "theme": "ansi-light",
        "enableMouseCapture": false,
        "activeModel": "Medium[off]",
        "activeModelDisplayName": "Medium",
        "defaultApprovalPolicy": "ask",
        "approvalPolicies": [],
        "contextWindow": 1000,
        "cachedAt": 0,
        "sharedAppServer": false,
        "sharedAppServerEnforced": true,
    });
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    std::fs::write(&path, serde_json::to_vec(&legacy).unwrap()).unwrap();
    let config = StartupConfig::load_from(&path).unwrap();
    assert_eq!(config.theme, "ansi-light");
    assert!(!config.enable_mouse_capture);
    assert_eq!(config.active_model, "");
    assert_eq!(config.default_approval_policy, "accept-edits");
    assert_eq!(config.approval_policies.len(), 4);
    assert_eq!(config.context_window, 0);
    // The organization's enforced off it holds still applies to any account.
    assert_eq!(
        SharedAppServerFlag::load_from(&path, "account"),
        Some(flag(false, true))
    );
}

#[test]
fn projects_mouse_capture_from_the_runtime_config() {
    assert!(config().enable_mouse_capture);
    let mut disabled = runtime("safe");
    disabled["runtime"]["config"]["enableMouseCapture"] = false.into();
    let config = StartupConfig::from_runtime("1.0.0", &disabled).unwrap();
    assert!(!config.enable_mouse_capture);
}

#[test]
fn an_older_cache_without_mouse_capture_keeps_capturing() {
    let mut cache = serde_json::to_value(config()).unwrap();
    cache.as_object_mut().unwrap().remove("enableMouseCapture");
    let config: StartupConfig = serde_json::from_value(cache).unwrap();
    assert!(config.enable_mouse_capture);
}

#[test]
fn an_older_cache_without_cursor_blink_keeps_blinking_enabled() {
    let mut cache = serde_json::to_value(config()).unwrap();
    cache.as_object_mut().unwrap().remove("cursorBlink");
    let config: StartupConfig = serde_json::from_value(cache).unwrap();
    assert!(config.cursor_blink);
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
        serde_json::from_value::<StartupConfig>(cache.clone())
            .unwrap()
            .shared_app_server,
        flag
    );
    let entry = cache.as_object_mut().unwrap();
    entry.remove("sharedAppServer");
    entry.remove("sharedAppServerEnforced");
    let older: StartupConfig = serde_json::from_value(cache).unwrap();
    assert_eq!(older.shared_app_server, SharedAppServerFlag::default());
}

#[test]
fn the_shared_app_server_flag_is_read_back_for_its_account_with_the_same_schema() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    let mut config = StartupConfig::from_runtime("1.0.0", &runtime("safe")).unwrap();
    config.shared_app_server.on = true;
    assert!(config.update_at(&path, "account").unwrap());

    assert_eq!(
        SharedAppServerFlag::load_from(&path, "account"),
        Some(SharedAppServerFlag {
            on: true,
            enforced: false
        })
    );

    let mut cache: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    cache["schemaVersion"] = (cache["schemaVersion"].as_u64().unwrap() + 1).into();
    std::fs::write(&path, serde_json::to_vec(&cache).unwrap()).unwrap();
    assert_eq!(SharedAppServerFlag::load_from(&path, "account"), None);
    assert_eq!(
        SharedAppServerFlag::load_from(&dir.path().join("absent.json"), "account"),
        None
    );
}

fn flag(on: bool, enforced: bool) -> SharedAppServerFlag {
    SharedAppServerFlag { on, enforced }
}

fn write_flag(path: &std::path::Path, account: &str, value: SharedAppServerFlag) {
    let mut config = config();
    config.shared_app_server = value;
    config.update_at(path, account).unwrap();
}

#[test]
fn another_accounts_cached_flag_never_applies() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    // The Mistral organization's GrowthBook rollout turned it on.
    write_flag(&path, "mistral", flag(true, false));

    // A launch under another account's key has no cached value: off.
    let other = SharedAppServerFlag::load_from(&path, "payg");
    assert_eq!(other, None);
    assert!(!shared_app_server_requested(&MapEnv(vec![]), other));
    // Its own launch reports off; the Mistral account keeps its value.
    write_flag(&path, "payg", flag(false, false));
    assert_eq!(
        SharedAppServerFlag::load_from(&path, "payg"),
        Some(flag(false, false))
    );
    assert_eq!(
        SharedAppServerFlag::load_from(&path, "mistral"),
        Some(flag(true, false))
    );
    // An organization's enforced value stays with its account too.
    write_flag(&path, "enforced-org", flag(true, true));
    assert_eq!(
        SharedAppServerFlag::load_from(&path, "payg"),
        Some(flag(false, false))
    );
}

#[test]
fn the_cache_keeps_the_latest_accounts_only() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    let accounts: Vec<String> = (0..=MAX_CACHED_ACCOUNTS)
        .map(|n| format!("account-{n}"))
        .collect();
    for account in &accounts {
        write_flag(&path, account, flag(true, false));
    }
    assert_eq!(SharedAppServerFlag::load_from(&path, &accounts[0]), None);
    for account in &accounts[1..] {
        assert_eq!(
            SharedAppServerFlag::load_from(&path, account),
            Some(flag(true, false)),
            "{account}"
        );
    }
    // Writing an account again moves it first: the oldest other one goes.
    write_flag(&path, &accounts[1], flag(false, false));
    write_flag(&path, &accounts[0], flag(true, false));
    assert_eq!(
        SharedAppServerFlag::load_from(&path, &accounts[1]),
        Some(flag(false, false))
    );
    assert_eq!(SharedAppServerFlag::load_from(&path, &accounts[2]), None);
}

#[test]
fn an_entry_without_accounts_names_no_account() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    write_flag(&path, "mistral", flag(true, true));
    let mut cache: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
    // Older CLIs still read the writer's own value at the top level.
    assert_eq!(cache["sharedAppServer"], true);
    assert_eq!(cache["sharedAppServerEnforced"], true);
    // An older release's entry: the writer's value only, for no known account.
    cache
        .as_object_mut()
        .unwrap()
        .remove("sharedAppServerAccounts");
    std::fs::write(&path, serde_json::to_vec(&cache).unwrap()).unwrap();
    assert_eq!(SharedAppServerFlag::load_from(&path, "mistral"), None);
}

#[test]
fn an_organizations_enforced_off_holds_until_the_account_has_its_own_value() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    let variable_on = MapEnv(vec![(SHARED_APP_SERVER_ENV, "1")]);
    let without_accounts = |value: SharedAppServerFlag| {
        let mut cache = serde_json::to_value(config()).unwrap();
        cache["sharedAppServer"] = value.on.into();
        cache["sharedAppServerEnforced"] = value.enforced.into();
        std::fs::write(&path, serde_json::to_vec(&cache).unwrap()).unwrap();
    };

    // A 3.2.x entry, an evicted account or a new one: the last launch's
    // organization turned it off, so the variable cannot turn it on.
    without_accounts(flag(false, true));
    let cached = SharedAppServerFlag::load_from(&path, "new-account");
    assert_eq!(cached, Some(flag(false, true)));
    assert!(!shared_app_server_requested(&variable_on, cached));
    // Any other value of the last launch does not apply to this account.
    for value in [flag(true, true), flag(true, false), flag(false, false)] {
        without_accounts(value);
        let cached = SharedAppServerFlag::load_from(&path, "new-account");
        assert_eq!(cached, None, "{value:?}");
        assert!(shared_app_server_requested(&variable_on, cached));
    }

    // Once the account has its own value, it wins over the last launch's.
    write_flag(&path, "mistral", flag(true, false));
    write_flag(&path, "enforced-org", flag(false, true));
    assert_eq!(
        SharedAppServerFlag::load_from(&path, "mistral"),
        Some(flag(true, false))
    );
}

#[test]
fn the_cache_is_replaced_whole() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    write_flag(&path, "mistral", flag(true, false));
    write_flag(&path, "payg", flag(false, false));
    let names: Vec<_> = std::fs::read_dir(dir.path())
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert_eq!(names, ["ui_startup_config.json"]);
    assert_eq!(
        SharedAppServerFlag::load_from(&path, "mistral"),
        Some(flag(true, false))
    );
}

#[test]
fn an_identical_write_keeps_the_file() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("ui_startup_config.json");
    let mut config = config();
    config.shared_app_server = flag(true, false);
    assert!(config.update_at(&path, "mistral").unwrap());
    assert!(!config.update_at(&path, "mistral").unwrap());
    assert!(config.update_at(&path, "payg").unwrap());
}

struct MapEnv(Vec<(&'static str, &'static str)>);

impl EnvSource for MapEnv {
    fn get(&self, name: &str) -> Option<String> {
        self.0
            .iter()
            .find(|(key, _)| *key == name)
            .map(|(_, value)| (*value).to_owned())
    }
}

#[test]
fn the_account_tag_follows_the_variables_that_choose_the_account() {
    let keyring = account_tag(&MapEnv(vec![]));
    assert_eq!(keyring.len(), 16);
    assert!(keyring.chars().all(|c| c.is_ascii_hexdigit()));
    assert_eq!(keyring, account_tag(&MapEnv(vec![("MISTRAL_API_KEY", "")])));
    assert_eq!(keyring, account_tag(&MapEnv(vec![("TERM", "xterm")])));

    let key_a = account_tag(&MapEnv(vec![("MISTRAL_API_KEY", "key-a")]));
    let key_b = account_tag(&MapEnv(vec![("MISTRAL_API_KEY", "key-b")]));
    assert_ne!(key_a, keyring);
    assert_ne!(key_a, key_b);
    assert_eq!(
        key_a,
        account_tag(&MapEnv(vec![("MISTRAL_API_KEY", "key-a")]))
    );
    assert!(!key_a.contains("key-a"));

    for name in [
        "VIBE_AUTH_MECHANISM",
        "VIBE_CLI_OIDC_ISSUER",
        "VIBE_CLI_OIDC_CLIENT_ID",
        "VIBE_CLI_OIDC_AUDIENCE",
        "VIBE_CLI_OIDC_ORGANIZATION_ID",
        "VIBE_CLI_OIDC_WORKSPACE_ID",
    ] {
        assert_ne!(
            account_tag(&MapEnv(vec![(name, "value")])),
            keyring,
            "{name}"
        );
    }
    // A value moved to another variable is another account.
    assert_ne!(
        account_tag(&MapEnv(vec![("VIBE_CLI_OIDC_ORGANIZATION_ID", "x")])),
        account_tag(&MapEnv(vec![("VIBE_CLI_OIDC_WORKSPACE_ID", "x")]))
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
