//! `/org` (`/workspace`) split-pane picker: commands, API-key guard, filtering, Tab, Esc, env note, selection.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use vibe_rs::app::App;
use vibe_rs::hints::{self, action, key};
use vibe_rs::org_picker::{self, Event, OIDC_REQUIRED_MESSAGE};
use vibe_rs::post_ready::AccountReads;
use vibe_rs::server::CliAuthMechanism;
use vibe_rs::setup::auth::oidc_tenants::{OidcListTenants, OidcTenantOption, OidcTenantRef};
use vibe_rs::setup::auth::tenant_picker::PickerPane;
use vibe_rs::{commands, focus};

use crate::support::{key as plain_key, render, rows as screen_rows, stub};

const ORG1: &str = "11111111-aaaa-bbbb-cccc-000000000001";
const ORG2: &str = "22222222-dddd-eeee-ffff-000000000002";

fn tref(org: Option<&str>, ws: Option<&str>) -> OidcTenantRef {
    OidcTenantRef {
        organization_id: org.map(str::to_owned),
        workspace_id: ws.map(str::to_owned),
    }
}

fn tenant(org_id: &str, org_name: &str, ws_id: &str, ws_name: &str) -> OidcTenantOption {
    OidcTenantOption {
        organization_id: org_id.into(),
        organization_name: org_name.into(),
        workspace_id: ws_id.into(),
        workspace_name: ws_name.into(),
    }
}

fn sample_tenants() -> Vec<OidcTenantOption> {
    vec![
        tenant(ORG1, "Acme", "ws-1", "Dev"),
        tenant(ORG1, "Acme", "ws-2", "Prod"),
        tenant(ORG2, "Beta Labs", "ws-3", "Research"),
    ]
}

fn apply(app: &mut App, event: Event) {
    org_picker::apply_event(app, &stub(), event);
}
fn press(app: &mut App, code: KeyCode) {
    org_picker::handle_key(app, &stub(), plain_key(code));
}

fn loaded_app(
    tenants: Vec<OidcTenantOption>,
    current: Option<OidcTenantRef>,
    env_override: Option<OidcTenantRef>,
) -> App {
    let mut app = App::default();
    app.org_picker.open = true;
    app.org_picker.loading = true;
    app.org_picker.generation = 1;
    let list = OidcListTenants {
        tenants,
        current,
        suggested: None,
        env_override,
    };
    apply(
        &mut app,
        Event::Loaded {
            generation: 1,
            result: Ok(list),
        },
    );
    app
}

fn rendered_text(app: &mut App) -> String {
    screen_rows(&render(100, 24, |frame| app.draw(frame))).join("\n")
}

#[test]
fn command_registers_org_and_workspace_aliases() {
    assert_eq!(commands::parse("/org"), Some("/org"));
    assert_eq!(commands::parse("/workspace"), Some("/org"));
    assert!(!commands::is_side_channel("/org"));
}

#[test]
fn open_on_api_key_prints_status_message_without_opening_picker() {
    let (mut app, client) = (App::default(), stub());
    client.set_cli_auth_mechanism(CliAuthMechanism::ApiKey);
    org_picker::open(&mut app, &client);
    assert!(!app.org_picker.open);
    let screen = rendered_text(&mut app);
    assert!(screen.contains("/org requires signing in") && screen.contains("vibe --setup"));
    assert!(!OIDC_REQUIRED_MESSAGE.is_empty());
}

#[test]
fn selected_label_disambiguates_only_distinct_orgs_with_same_name() {
    let same = sample_tenants();
    assert_eq!(
        org_picker::selected_label(&same, ORG1, "ws-1"),
        "Acme / Dev"
    );
    assert_eq!(
        org_picker::selected_label(&same, ORG1, "ws-2"),
        "Acme / Prod"
    );
    let dup = vec![
        tenant(ORG1, "Acme", "ws-1", "Default"),
        tenant(ORG2, "Acme", "ws-2", "Default"),
    ];
    assert_eq!(
        org_picker::selected_label(&dup, ORG1, "ws-1"),
        "Acme (11111111) / Default"
    );
    assert_eq!(
        org_picker::selected_label(&dup, ORG2, "ws-2"),
        "Acme (22222222) / Default"
    );
}

#[test]
fn split_pane_filter_tab_navigation_and_esc_back_then_cancel() {
    let mut app = loaded_app(sample_tenants(), None, None);
    assert_eq!(app.org_picker.picker.focus, PickerPane::Organizations);
    assert!(focus::tab_navigates(&app));
    assert!(org_picker::footer_hints(&app.org_picker).contains(&hints::CANCEL));

    press(&mut app, KeyCode::Tab);
    assert_eq!(app.org_picker.picker.focus, PickerPane::Workspaces);
    assert!(org_picker::footer_hints(&app.org_picker).contains(&(key::LEFT_ESC, action::BACK)));

    press(&mut app, KeyCode::Char('p'));
    assert_eq!(app.org_picker.picker.ws_filter, "p");
    press(&mut app, KeyCode::Esc);
    assert!(app.org_picker.picker.ws_filter.is_empty());
    assert_eq!(app.org_picker.picker.focus, PickerPane::Workspaces);

    let shift_tab = KeyEvent::new(KeyCode::BackTab, KeyModifiers::SHIFT);
    org_picker::handle_key(&mut app, &stub(), shift_tab);
    assert_eq!(app.org_picker.picker.focus, PickerPane::Organizations);

    press(&mut app, KeyCode::Esc);
    assert!(!app.org_picker.open);
}

#[test]
fn single_org_auto_focuses_workspaces_and_disables_tab_navigation() {
    let single_org = sample_tenants().into_iter().take(2).collect();
    let mut app = loaded_app(single_org, None, None);
    assert_eq!(app.org_picker.picker.focus, PickerPane::Workspaces);
    assert!(!focus::tab_navigates(&app));
    assert!(org_picker::footer_hints(&app.org_picker).contains(&hints::CANCEL));

    let screen = rendered_text(&mut app);
    for needle in ["Choose your workspace", "Workspaces — Acme", "Dev", "Prod"] {
        assert!(screen.contains(needle), "missing {needle}");
    }
}

#[test]
fn empty_and_error_states_render_cleanly_and_cancel_on_esc() {
    let mut empty = loaded_app(Vec::new(), None, None);
    assert!(rendered_text(&mut empty).contains("No accessible organizations found"));
    press(&mut empty, KeyCode::Esc);
    assert!(!empty.org_picker.open);

    let mut errored = App::default();
    errored.org_picker.open = true;
    errored.org_picker.loading = true;
    errored.org_picker.generation = 1;
    let err = Err("Failed to list organizations: token expired".into());
    apply(
        &mut errored,
        Event::Loaded {
            generation: 1,
            result: err,
        },
    );
    assert!(rendered_text(&mut errored).contains("token expired"));
    press(&mut errored, KeyCode::Esc);
    assert!(!errored.org_picker.open);
}

#[test]
fn env_override_note_names_active_env_vars_and_blocks_submit() {
    assert_eq!(org_picker::env_override_note(None), None);
    let org_note = org_picker::env_override_note(Some(&tref(Some("org-1"), None))).unwrap();
    let ws_note = org_picker::env_override_note(Some(&tref(None, Some("ws-1")))).unwrap();
    let both = org_picker::env_override_note(Some(&tref(Some("org-1"), Some("ws-1")))).unwrap();
    assert!(org_note.contains("VIBE_CLI_OIDC_ORGANIZATION_ID"));
    assert!(ws_note.contains("VIBE_CLI_OIDC_WORKSPACE_ID"));
    assert!(
        both.contains("VIBE_CLI_OIDC_ORGANIZATION_ID")
            && both.contains("VIBE_CLI_OIDC_WORKSPACE_ID")
    );

    let mut app = loaded_app(sample_tenants(), None, Some(tref(Some(ORG1), None)));
    press(&mut app, KeyCode::Tab);
    press(&mut app, KeyCode::Enter);
    assert!(!app.org_picker.open && app.org_picker.switching_generation.is_none());
    assert!(!app.view.command_loading);
    let screen = rendered_text(&mut app);
    assert!(screen.contains("VIBE_CLI_OIDC_ORGANIZATION_ID") && screen.contains("Unset"));
    assert!(!screen.contains("Switched to"));
}

#[test]
fn selected_event_clears_whoami_applies_runtime_and_logs_confirmation() {
    let mut app = App::default();
    app.org_picker.switching_generation = Some(4);
    app.whoami.store(
        "old-model".into(),
        AccountReads {
            identity: json!({"email": "u@example.com"}),
            account: json!({"plan": {"title": "Pro"}}),
            auth: None,
        },
    );
    let runtime = json!({
        "organizationId": "org-2", "workspaceId": "ws-2",
        "runtime": {"config": {
            "activeModel": {"alias": "new-model", "thinking": "off"},
            "defaultModelAlias": "new-model",
            "models": [{"alias": "new-model", "thinking": "off"}]
        }}
    });
    apply(&mut app, select_event(3, "Stale", runtime.clone()));
    assert!(app.whoami.hit("old-model").is_some());
    assert_eq!(app.org_picker.switching_generation, Some(4));

    apply(&mut app, select_event(4, "Beta Labs / Research", runtime));
    assert!(app.org_picker.switching_generation.is_none() && app.whoami.hit("old-model").is_none());
    assert_eq!(app.model_picker.current_model, "new-model");
    assert!(rendered_text(&mut app).contains("Switched to Beta Labs / Research."));
}

fn fail_event(generation: u64, msg: &str) -> Event {
    Event::SelectFailed {
        generation,
        message: msg.into(),
    }
}

fn select_event(generation: u64, label: &str, runtime: serde_json::Value) -> Event {
    Event::Selected {
        generation,
        label: label.into(),
        runtime: Some(runtime),
    }
}

#[test]
fn loaded_event_preselects_current_and_renders_split_pane_with_env_override_note() {
    let mut app = loaded_app(
        sample_tenants(),
        Some(tref(Some(ORG1), Some("ws-2"))),
        Some(tref(Some(ORG1), None)),
    );
    assert_eq!(app.org_picker.picker.org_list.selected(), 0);
    assert_eq!(app.org_picker.picker.ws_list.selected(), 1);
    let screen = rendered_text(&mut app);
    for needle in [
        "Choose organization & workspace",
        "Organizations",
        "Workspaces",
        "Beta Labs",
        "VIBE_CLI_OIDC_ORGANIZATION_ID",
    ] {
        assert!(screen.contains(needle), "missing {needle}");
    }
}

#[test]
fn paste_wheel_stale_generation_and_select_failed_behave_cleanly() {
    let mut app = loaded_app(sample_tenants(), None, None);
    let client = stub();
    client.set_cli_auth_mechanism(CliAuthMechanism::Oidc);
    let stale = Event::Loaded {
        generation: 99,
        result: Err("stale".into()),
    };
    apply(&mut app, stale);
    assert!(app.org_picker.error.is_none());
    org_picker::wheel(&mut app, true);
    assert_eq!(app.org_picker.picker.org_list.selected(), 1);
    org_picker::paste_search(&mut app, "Acme");
    assert_eq!(app.org_picker.picker.org_filter, "Acme");
    assert_eq!(app.org_picker.picker.org_rows().len(), 1);

    org_picker::cancel(&mut app);
    app.org_picker.switching_generation = Some(7);
    app.view.command_loading = true;
    org_picker::open(&mut app, &client);
    assert!(!app.org_picker.open);
    apply(&mut app, fail_event(6, "stale"));
    assert!(app.view.command_loading);
    apply(&mut app, fail_event(7, "Busy turn"));
    assert!(!app.view.command_loading && app.org_picker.switching_generation.is_none());
}
