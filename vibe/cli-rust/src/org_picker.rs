//! `/org` (`/workspace`) picker state: searchable split-pane organization and workspace switcher.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, MouseButton, MouseEvent, MouseEventKind};
use serde_json::{json, Value};

use crate::app::{App, Severity};
use crate::event_handler;
use crate::hints::{self, action, key, Hint};
use crate::option_list::OptionView;
use crate::selection::{self, RegionId};
use crate::server::Client;
use crate::setup::auth::oidc_tenants::{
    display_org_name, OidcListTenants, OidcTenantOption, OidcTenantRef, SETUP_OIDC_LIST_TENANTS,
    SETUP_OIDC_SELECT_TENANT,
};
use crate::setup::auth::tenant_picker::{PickerOutcome, TenantPicker};

pub const OIDC_REQUIRED_MESSAGE: &str = "/org requires signing in with your Mistral account. Run `vibe --setup` to switch from an API key.";
pub const SWITCH_IN_PROGRESS_MESSAGE: &str = "Organization switch already in progress.";
pub const LOADING_LABEL: &str = "Loading organizations…";
pub const EMPTY_LABEL: &str = "No accessible organizations found";
const SWITCHING_STATUS: &str = "Switching organization…";

/// `/org` picker state (a bottom-app reusing the split-pane `TenantPicker`).
#[derive(Default)]
pub struct OrgPickerState {
    pub open: bool,
    pub loading: bool,
    pub error: Option<String>,
    pub picker: TenantPicker,
    pub current: Option<OidcTenantRef>,
    pub env_override: Option<OidcTenantRef>,
    pub generation: u64,
    pub switching_generation: Option<u64>,
}

impl OrgPickerState {
    pub fn is_ready(&self) -> bool {
        !self.loading && self.error.is_none() && !self.picker.tenants.is_empty()
    }

    pub fn list_at(&self, at: (u16, u16)) -> &dyn OptionView {
        self.picker.list_at(at)
    }

    pub fn tab_navigates(&self) -> bool {
        self.is_ready() && self.picker.can_focus_orgs()
    }
}

pub enum Event {
    Loaded {
        generation: u64,
        result: Result<OidcListTenants, String>,
    },
    Selected {
        generation: u64,
        label: String,
        runtime: Option<Value>,
    },
    SelectFailed {
        generation: u64,
        message: String,
    },
}

/// Open `/org`, or print a status message when on API-key auth or a switch is in flight.
pub fn open(app: &mut App, client: &Arc<Client>) {
    if !crate::credentials::oidc::uses_oidc_for_client(Some(client.as_ref())) {
        crate::commands::simple::add_text(app, OIDC_REQUIRED_MESSAGE);
        return;
    }
    if app.org_picker.switching_generation.is_some() {
        crate::commands::simple::add_text(app, SWITCH_IN_PROGRESS_MESSAGE);
        return;
    }
    let generation = app.org_picker.generation.wrapping_add(1);
    app.org_picker = OrgPickerState {
        open: true,
        loading: true,
        generation,
        ..Default::default()
    };
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        let result = match client.request(SETUP_OIDC_LIST_TENANTS, json!({})).await {
            Ok(value) => serde_json::from_value::<OidcListTenants>(value)
                .map_err(|_| "Invalid organization list response".to_owned()),
            Err(error) => Err(format!(
                "Failed to list organizations: {}",
                crate::server::request_error::describe(&error)
            )),
        };
        Event::Loaded { generation, result }
    });
}

pub fn apply_event(app: &mut App, client: &Arc<Client>, event: Event) {
    match event {
        Event::Loaded { generation, result } => {
            if !app.org_picker.open || app.org_picker.generation != generation {
                return;
            }
            app.org_picker.loading = false;
            match result {
                Ok(res) => {
                    app.org_picker.error = None;
                    app.org_picker.picker = TenantPicker::new(
                        res.tenants,
                        res.suggested.as_ref(),
                        res.current.as_ref(),
                    );
                    app.org_picker.current = res.current;
                    app.org_picker.env_override = res.env_override;
                }
                Err(message) => app.org_picker.error = Some(message),
            }
        }
        Event::Selected {
            generation,
            label,
            runtime,
        } => {
            if app.org_picker.switching_generation != Some(generation) {
                return;
            }
            app.org_picker.switching_generation = None;
            app.view.command_loading = false;
            app.whoami.clear();
            if let Some(runtime) = runtime {
                event_handler::apply_runtime_value(app, &runtime);
            }
            crate::post_ready::fetch(app, client);
            crate::commands::simple::add_text(app, &format!("Switched to {label}."));
        }
        Event::SelectFailed {
            generation,
            message,
        } => {
            if app.org_picker.switching_generation != Some(generation) {
                return;
            }
            app.org_picker.switching_generation = None;
            app.view.command_loading = false;
            app.whoami.clear();
            crate::notices::inline(app, Severity::Error, &message);
        }
    }
}

pub fn cancel(app: &mut App) {
    app.org_picker.open = false;
    app.org_picker.loading = false;
    app.org_picker.error = None;
    app.org_picker.picker = TenantPicker::default();
    app.org_picker.generation = app.org_picker.generation.wrapping_add(1);
}

pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    if !app.org_picker.is_ready() {
        if key.code == KeyCode::Esc {
            cancel(app);
        }
        return;
    }
    match app.org_picker.picker.handle_key(key) {
        PickerOutcome::None => {}
        PickerOutcome::Selected {
            organization_id,
            workspace_id,
        } => submit(app, client, organization_id, workspace_id),
        PickerOutcome::Skipped => cancel(app),
    }
}

pub fn paste_search(app: &mut App, text: &str) {
    if app.org_picker.is_ready() {
        app.org_picker.picker.paste(text);
    }
}

pub fn wheel(app: &mut App, down: bool) {
    if app.org_picker.is_ready() {
        let at = app.view.mouse_position;
        app.org_picker.picker.handle_wheel(down, at);
    }
}

pub fn mouse(app: &mut App, event: MouseEvent, client: &Arc<Client>) {
    if !app.org_picker.is_ready() {
        return;
    }
    let outcome = app.org_picker.picker.handle_mouse(event);
    if matches!(event.kind, MouseEventKind::Up(MouseButton::Left)) {
        selection::clear_region(app, RegionId::BottomApp);
    }
    if let PickerOutcome::Selected {
        organization_id,
        workspace_id,
    } = outcome
    {
        submit(app, client, organization_id, workspace_id);
    }
}

fn submit(app: &mut App, client: &Arc<Client>, organization_id: String, workspace_id: String) {
    if let Some(note) = env_override_note(app.org_picker.env_override.as_ref()) {
        cancel(app);
        crate::notices::inline(
            app,
            Severity::Warning,
            &format!("{note} Unset before switching with /org."),
        );
        return;
    }
    let label = selected_label(
        &app.org_picker.picker.tenants,
        &organization_id,
        &workspace_id,
    );
    cancel(app);
    let generation = app.org_picker.generation;
    app.org_picker.switching_generation = Some(generation);
    app.begin_command_loading(SWITCHING_STATUS);
    let mut params = json!({
        "organizationId": organization_id,
        "workspaceId": workspace_id,
    });
    if let Some(session_id) = &app.session.session_id {
        params["sessionId"] = json!(session_id);
    }
    let client = client.clone();
    crate::ui_event::spawn(app, async move {
        match client.request(SETUP_OIDC_SELECT_TENANT, params).await {
            Ok(value) => Event::Selected {
                generation,
                label,
                runtime: value.get("runtime").is_some().then_some(value),
            },
            Err(error) => Event::SelectFailed {
                generation,
                message: format!(
                    "Failed to switch organization: {}",
                    crate::server::request_error::describe(&error)
                ),
            },
        }
    });
}

/// Format `Org / Workspace`, adding a short org ID only when two distinct orgs share a name.
pub fn selected_label(tenants: &[OidcTenantOption], org_id: &str, ws_id: &str) -> String {
    match tenants
        .iter()
        .find(|t| t.organization_id == org_id && t.workspace_id == ws_id)
    {
        Some(t) => format!("{} / {}", display_org_name(t, tenants), t.workspace_name),
        None => format!("{org_id} / {ws_id}"),
    }
}

pub fn env_override_note(env_override: Option<&OidcTenantRef>) -> Option<String> {
    let t = env_override?;
    let has_org = t.organization_id.as_deref().is_some_and(|s| !s.is_empty());
    let has_ws = t.workspace_id.as_deref().is_some_and(|s| !s.is_empty());
    match (has_org, has_ws) {
        (true, true) => Some(
            "VIBE_CLI_OIDC_ORGANIZATION_ID and VIBE_CLI_OIDC_WORKSPACE_ID are set and override /org."
                .to_owned(),
        ),
        (true, false) => {
            Some("VIBE_CLI_OIDC_ORGANIZATION_ID is set and overrides /org.".to_owned())
        }
        (false, true) => Some("VIBE_CLI_OIDC_WORKSPACE_ID is set and overrides /org.".to_owned()),
        (false, false) => None,
    }
}

pub fn footer_hints(state: &OrgPickerState) -> Vec<Hint> {
    if !state.is_ready() {
        return vec![hints::CANCEL];
    }
    state
        .picker
        .hints()
        .into_iter()
        .map(|hint| {
            if hint == (key::ESC, action::SKIP) {
                hints::CANCEL
            } else {
                hint
            }
        })
        .collect()
}
