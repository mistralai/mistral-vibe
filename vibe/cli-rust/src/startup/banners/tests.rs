use super::*;
use serde_json::json;

#[test]
fn untrusted_warning_names_every_ignored_folder() {
    let dirs = vec![
        "/home/user/repo/.vibe".to_owned(),
        "/home/user/other/.vibe".to_owned(),
    ];
    let text = warning_text(&dirs, "/home/user/.vibe/trusted_folders.toml");
    assert!(text.starts_with("⚠ Untrusted local config folders are being ignored:\n\n"));
    assert!(text.contains("\n\n  • /home/user/repo/.vibe\n  • /home/user/other/.vibe\n\n"));
    assert!(text.ends_with(
            "If you want them loaded, remove them from \"untrusted\" in /home/user/.vibe/trusted_folders.toml, or ask Vibe to do it."
        ));
}

#[test]
fn an_empty_dir_list_never_warns() {
    assert_eq!(
        untrusted_warning(&json!({"dirs": [], "settingsPath": "p"})),
        None
    );
}

/// Store `account` and optional `auth` as the active model's read, then sync the plan offer to it.
fn store_active_read_with_auth(app: &mut App, account: &Value, auth: Option<Value>) {
    app.session.startup_config.active_model = "model".to_owned();
    app.whoami.store(
        "model".to_owned(),
        crate::post_ready::AccountReads {
            identity: Value::Null,
            account: account.clone(),
            auth,
        },
    );
    sync_plan_offer(app);
}

fn store_active_read(app: &mut App, account: &Value) {
    store_active_read_with_auth(app, account, None);
}

fn whats_new_app(body: &str, promo: bool) -> App {
    let whats_new = WhatsNew {
        id: "whats-new".to_owned(),
        body: body.to_owned(),
        promo,
        offer_id: None,
    };
    let mut app = App::default();
    local::add_whats_new(&mut app.view.transcript, &whats_new.id, &whats_new.text());
    app.session.whats_new = Some(whats_new);
    app
}

fn entry_text<'a>(app: &'a App, id: &str) -> &'a str {
    app.view
        .transcript
        .entry_raw(id)
        .and_then(|entry| entry.pointer("/content/0/text"))
        .and_then(Value::as_str)
        .unwrap()
}

fn whats_new_text(app: &App) -> &str {
    entry_text(app, "whats-new")
}

/// The upgrade box's text, if mounted.
fn upgrade_box(app: &App) -> Option<&str> {
    let id = app.session.whats_new.as_ref()?.offer_id.as_deref()?;
    Some(entry_text(app, id))
}

fn offer(kind: &str) -> Value {
    json!({"planOffer": {"kind": kind, "url": "https://example.test/key"}})
}

const UPGRADE: &str = "Unlock more with Vibe - [Upgrade to Vibe Pro](https://example.test/key)";

#[test]
fn an_upgrade_offer_gets_its_own_box_under_whats_new() {
    let mut app = whats_new_app("# New", true);
    let body = format!("# New{}", promo_whats_new_suffix());

    store_active_read(&mut app, &offer("upgrade_to_pro"));

    assert_eq!(whats_new_text(&app), body);
    assert_eq!(upgrade_box(&app), Some(UPGRADE));
    let ids: Vec<_> = app.view.transcript.lines().map(|entry| entry.id).collect();
    assert_eq!(ids.len(), 2);
    assert_eq!(ids[0], "whats-new");
}

#[test]
fn dismissing_whats_new_drops_the_upgrade_box() {
    let mut app = whats_new_app("# New", false);
    store_active_read(&mut app, &offer("upgrade_to_pro"));

    dismiss_whats_new(&mut app);

    assert_eq!(app.view.transcript.entry_count(), 0);
}

#[test]
fn a_switch_key_offer_never_goes_under_whats_new() {
    let mut app = whats_new_app("# New", false);

    store_active_read(&mut app, &offer("switch_api_key"));

    assert_eq!(whats_new_text(&app), "# New");
    assert_eq!(upgrade_box(&app), None);
    assert_eq!(app.view.transcript.entry_count(), 1);
}

/// An app whose account read for the active model holds `account`.
fn read_app(account: Value) -> App {
    let mut app = App::default();
    store_active_read(&mut app, &account);
    app
}

#[test]
fn the_banner_shows_the_active_reads_switch_offer() {
    let app = read_app(offer("switch_api_key"));

    assert_eq!(
        switch_key_offer(&app).as_deref(),
        Some(
            "You have Vibe Pro, but this API key does not use it.\n\n\
             To use your plan, quit and run `vibe --setup`, then choose the recommended \
             sign-in option. Or copy your [Vibe Pro API key](https://example.test/key), \
             choose **Use an API key** and paste it."
        )
    );
}

#[test]
fn the_banner_drops_the_switch_offer_once_the_model_or_read_changes() {
    let mut app = read_app(offer("switch_api_key"));
    app.session.startup_config.active_model = "other[high]".to_owned();
    assert_eq!(switch_key_offer(&app), None);

    let app = read_app(json!({"status": "unavailable", "planOffer": null}));
    assert_eq!(switch_key_offer(&app), None);

    let app = read_app(offer("upgrade_to_pro"));
    assert_eq!(switch_key_offer(&app), None);
}

#[test]
fn a_later_read_replaces_or_drops_the_upgrade_box() {
    let mut app = whats_new_app("# New", false);

    store_active_read(&mut app, &offer("upgrade_to_pro"));
    store_active_read(&mut app, &offer("upgrade_to_pro"));
    assert_eq!(app.view.transcript.entry_count(), 2);
    assert_eq!(upgrade_box(&app), Some(UPGRADE));

    store_active_read(&mut app, &json!({"planOffer": null}));
    assert_eq!(upgrade_box(&app), None);
    assert_eq!(app.view.transcript.entry_count(), 1);
    assert_eq!(whats_new_text(&app), "# New");
}

#[test]
fn the_upgrade_box_follows_the_active_model() {
    let mut app = whats_new_app("# New", false);
    store_active_read(&mut app, &offer("upgrade_to_pro"));
    assert_eq!(upgrade_box(&app), Some(UPGRADE));

    app.session.startup_config.active_model = "other[high]".to_owned();
    crate::usage_gauge::apply(
        &mut app,
        crate::usage_gauge::AccountRead {
            model: "other".to_owned(),
            reads: None,
        },
    );

    assert_eq!(upgrade_box(&app), None);
    assert_eq!(app.view.transcript.entry_count(), 1);
}

#[test]
fn plan_offer_needs_a_url_and_defaults_to_upgrade() {
    assert!(plan_offer(&json!({"planOffer": {"kind": "switch_api_key"}}), None).is_none());
    let offer = plan_offer(
        &json!({"planOffer": {"kind": "future_kind", "url": "u"}}),
        None,
    )
    .unwrap();
    assert!(!offer.switch_key);
    assert_eq!(offer.url, "u");
    assert_eq!(
        offer.text,
        "Unlock more with Vibe - [Upgrade to Vibe Pro](u)"
    );
}

#[test]
fn switch_offer_names_shell_env_override_and_saved_sources() {
    let switch = offer("switch_api_key");
    let process_env = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "envFilePath": "/nonexistent-home/.vibe/.env",
        "sources": [
            {"kind": "process_env", "state": "in_use"},
            {"kind": "os_keyring", "state": "available"},
        ],
    });
    let mut app = App::default();
    store_active_read_with_auth(&mut app, &switch, Some(process_env));
    let banner = switch_key_offer(&app).unwrap();
    assert!(
        banner.contains("`MISTRAL_API_KEY` from your shell environment"),
        "{banner}"
    );
    assert!(
        banner.contains(
            "`MISTRAL_API_KEY` in your shell environment overrides any saved sign-in or key. Unset it"
        ) && !banner.contains("Unset or update")
            && banner.contains("set it directly to your [Vibe Pro API key](https://example.test/key)."),
        "{banner}"
    );

    let keyring = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "envFilePath": "/nonexistent-home/.vibe/.env",
        "sources": [{"kind": "os_keyring", "state": "in_use"}],
    });
    let keyring_offer = plan_offer(&switch, Some(&keyring)).unwrap().text;
    assert!(
        keyring_offer.contains("saved `MISTRAL_API_KEY` from OS keyring"),
        "{keyring_offer}"
    );
    assert!(
        !keyring_offer.contains("overrides any saved sign-in"),
        "{keyring_offer}"
    );

    let env_file = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "envFilePath": "/nonexistent-home/.vibe/.env",
        "sources": [{"kind": "vibe_home_env_file", "state": "in_use"}],
    });
    let env_file_offer = plan_offer(&switch, Some(&env_file)).unwrap().text;
    assert!(
        env_file_offer.contains("saved `MISTRAL_API_KEY` from /nonexistent-home/\\.vibe/\\.env"),
        "{env_file_offer}"
    );

    let missing_path = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "envFilePath": null,
        "sources": [{"kind": "vibe_home_env_file", "state": "in_use"}],
    });
    assert!(plan_offer(&switch, Some(&missing_path))
        .unwrap()
        .text
        .contains("saved `MISTRAL_API_KEY` from .env"));

    let blank_env = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "``",
        "sources": [{"kind": "process_env", "state": "in_use"}],
    });
    assert!(plan_offer(&switch, Some(&blank_env))
        .unwrap()
        .text
        .contains("The API key in your shell environment overrides any saved sign-in or key"));

    let oidc = json!({
        "authKind": "api_key",
        "apiKeyEnvVar": "MISTRAL_API_KEY",
        "sources": [{"kind": "cli_oidc", "state": "in_use"}],
    });
    assert!(plan_offer(&switch, Some(&oidc))
        .unwrap()
        .text
        .contains("this CLI OIDC session does not use it"));
}

#[test]
fn no_offer_leaves_the_transcript_alone() {
    let mut app = whats_new_app("# New", false);
    store_active_read(&mut app, &json!({"planOffer": null}));
    assert_eq!(app.view.transcript.entry_count(), 1);

    let mut app = App::default();
    store_active_read(&mut app, &offer("upgrade_to_pro"));
    assert_eq!(app.view.transcript.entry_count(), 0);
}
