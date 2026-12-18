//! Bracketed paste: the focused surface takes the text, or drops it.

use std::sync::Arc;

use crate::app::App;
use crate::focus::Focus;
use crate::server::Client;
use crate::{config, input};

/// Hand `text` to the focused surface; the rail leaves first, then the surface it uncovers takes it.
pub fn route(app: &mut App, client: &Arc<Client>, text: String) {
    match app.focus() {
        // These surfaces take no text input and hide the composer; the paste is dropped.
        Focus::Trust
        | Focus::Approval
        | Focus::VoiceApp
        | Focus::BranchApp
        | Focus::Storage
        | Focus::McpOAuth
        | Focus::ConnectorAuth
        | Focus::Rewind
        | Focus::ThemePicker
        | Focus::LogLevelPicker
        | Focus::ThinkingPicker
        | Focus::ModePicker
        | Focus::ContextApp
        | Focus::Scratchpad
        | Focus::UsageApp => {}
        Focus::RailWindow => {
            if !crate::transcript_search::paste(app, &text) {
                crate::tasks_panel::paste(app, &text);
            }
        }
        Focus::Loops => crate::loops::paste(app, &text),
        Focus::Goal => crate::goal::paste(app, &text),
        Focus::Question => crate::question_input::handle_paste(app, text),
        Focus::ProxySetup => crate::proxy_setup::paste(app, &text),
        Focus::ProviderKey => crate::provider_key::paste(app, &text),
        Focus::Config => config::handle_paste(app, text),
        Focus::ReleaseNotes => crate::release_notes::paste(app, &text),
        Focus::Mcp => crate::mcp::search::paste(app, &text),
        Focus::SessionsPage => crate::sessions_page::keys::paste(app, &text),
        Focus::ModelPicker => crate::model_picker::paste_search(app, &text),
        Focus::OrgPicker => crate::org_picker::paste_search(app, &text),
        Focus::Plugins => crate::plugins::paste(app, &text),
        Focus::TrustedFolders => crate::trusted_folders::paste(app, client, &text),
        Focus::Hooks => crate::hooks::paste(app, &text),
        Focus::Skills => crate::skills_browser::paste(app, client, &text),
        Focus::OidcRecovery => {
            if !text.is_empty() && crate::oidc_recovery::dismiss_for_paste(app) {
                route(app, client, text);
            }
        }
        Focus::OidcMigration => {
            if !text.is_empty()
                && !crate::oidc_migration::paste(app, &text)
                && crate::oidc_migration::dismiss_for_paste(app)
            {
                route(app, client, text);
            }
        }
        Focus::Rail => {
            crate::rail::back(app);
            // A child view keeps the rail focused: its prompt takes the text.
            match app.focus() {
                Focus::Rail => input::handle_paste(app, text),
                _ => route(app, client, text),
            }
        }
        Focus::SubagentList | Focus::Composer => input::handle_paste(app, text),
    }
}
