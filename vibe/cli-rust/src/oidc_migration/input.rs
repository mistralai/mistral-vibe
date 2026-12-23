//! Keyboard, mouse, and paste input handlers for the OIDC migration bottom app.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};

use crate::app::App;
use crate::clipboard;
use crate::external_url;
use crate::selection::{self, RegionId};
use crate::server::Client;
use crate::setup::auth::tenant_picker::PickerOutcome;

use super::{cache, close, flow, input_guarded, outcome, tenant, Phase};

/// Close the soft prompt for this session when the user starts typing so the key reaches the composer.
pub fn dismiss_for_typing(app: &mut App, key: &KeyEvent) -> bool {
    if app.oidc_migration.mode.is_forced() || !matches!(app.oidc_migration.phase, Phase::Prompt) {
        return false;
    }
    let printable = matches!(key.code, KeyCode::Char(c) if !c.is_control())
        && !key
            .modifiers
            .intersects(KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER);
    if !printable {
        return false;
    }
    close(app);
    true
}

/// Paste into the tenant-picker filter when `Phase::SelectTenant` is active.
pub fn paste(app: &mut App, text: &str) -> bool {
    let Phase::SelectTenant(view) = &mut app.oidc_migration.phase else {
        return false;
    };
    if !view.submitting {
        view.picker.paste(text);
    }
    true
}

/// Close the soft prompt for this session when the user pastes text so it reaches the composer.
pub fn dismiss_for_paste(app: &mut App) -> bool {
    if app.oidc_migration.mode.is_forced() || !matches!(app.oidc_migration.phase, Phase::Prompt) {
        return false;
    }
    close(app);
    true
}

/// Handle a key press while `Focus::OidcMigration` is active.
pub fn handle_key(app: &mut App, client: &Arc<Client>, key: KeyEvent) {
    let plain = key.modifiers.is_empty();
    match &mut app.oidc_migration.phase {
        Phase::Prompt => {
            if input_guarded(app) {
                return;
            }
            match key.code {
                KeyCode::Enter => choose(app, client, 0),
                KeyCode::Esc if !app.oidc_migration.mode.is_forced() => snooze(app),
                _ => {}
            }
        }
        Phase::SigningIn(view) => {
            let can_switch = view.can_switch_to_device_flow();
            match key.code {
                KeyCode::Esc => flow::cancel_sign_in(app),
                KeyCode::Char('c') if plain => copy_active_link(app),
                KeyCode::Char('d') if plain && can_switch => {
                    flow::switch_to_device_flow(app, client);
                }
                KeyCode::Enter if key.modifiers == KeyModifiers::NONE => reopen_browser(app),
                _ => {}
            }
        }
        Phase::SelectTenant(view) => {
            if view.submitting {
                return;
            }
            match view.picker.handle_key(key) {
                PickerOutcome::None => {}
                PickerOutcome::Selected {
                    organization_id,
                    workspace_id,
                } => tenant::submit_tenant(app, client, organization_id, workspace_id),
                PickerOutcome::Skipped => tenant::skip_tenant_selection(app, client),
            }
        }
    }
}

/// Act on choice index: 0 = sign in.
pub fn choose(app: &mut App, client: &Arc<Client>, index: usize) {
    if index == 0 {
        outcome::record_action(app, "accept");
        flow::start_sign_in(app, client);
    }
}

/// Snooze the soft prompt for 7 days and close it.
pub fn snooze(app: &mut App) {
    outcome::record_action(app, "later");
    cache::record_cooldown(crate::utils::now_unix());
    close(app);
}

/// Scroll the tenant-picker pane under the cursor (or focused pane) on mouse wheel.
pub fn wheel(app: &mut App, down: bool) {
    let at = app.view.mouse_position;
    if let Phase::SelectTenant(view) = &mut app.oidc_migration.phase {
        if !view.submitting {
            view.picker.handle_wheel(down, at);
        }
    }
}

/// Handle a routed mouse event on the prompt or split-pane tenant picker.
pub fn mouse(app: &mut App, client: &Arc<Client>, event: MouseEvent) {
    if matches!(app.oidc_migration.phase, Phase::Prompt) {
        if crate::mouse::option_gesture(app, event, RegionId::BottomApp, |app| {
            &mut app.oidc_migration.list
        })
        .is_some()
            && !input_guarded(app)
        {
            choose(app, client, app.oidc_migration.list.selected());
        }
        return;
    }
    let outcome = match &mut app.oidc_migration.phase {
        Phase::SelectTenant(view) if !view.submitting => view.picker.handle_mouse(event),
        _ => return,
    };
    if matches!(event.kind, MouseEventKind::Up(MouseButton::Left)) {
        selection::clear_region(app, RegionId::BottomApp);
    }
    if let PickerOutcome::Selected {
        organization_id,
        workspace_id,
    } = outcome
    {
        tenant::submit_tenant(app, client, organization_id, workspace_id);
    }
}

fn copy_active_link(app: &mut App) {
    let target = match &app.oidc_migration.phase {
        Phase::SigningIn(view) => view
            .verification_uri_complete
            .as_deref()
            .or(view.sign_in_url.as_deref())
            .or(view.verification_uri.as_deref())
            .map(str::to_owned),
        Phase::Prompt | Phase::SelectTenant(_) => None,
    };
    let Some(url) = target else {
        return;
    };
    let verified = clipboard::copy_to_clipboard(&url);
    crate::ui::notice::copied_as(
        app,
        "Sign-in URL copied to clipboard",
        "Sign-in URL copied",
        verified,
    );
}

fn reopen_browser(app: &mut App) {
    let url = match &app.oidc_migration.phase {
        Phase::SigningIn(view) if !view.is_device_flow => view.sign_in_url.clone(),
        _ => None,
    };
    if let Some(url) = url {
        external_url::open(&url);
    }
}
