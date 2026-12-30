//! The one channel carrying every widget's async answer back to the main thread.

use std::future::Future;
use std::sync::Arc;

use tokio::sync::mpsc;

use crate::app::App;
use crate::server::Client;
use crate::{
    agents, approval, connector_auth, debug_console, feedback, log_level_picker, mcp, mcp_oauth,
    message_queue, model_picker, older_history, paste_image, question_app, rewind, sessions_page,
    storage_panel, subagents, theme_picker, thinking_picker, turn_summary, usage_gauge,
};

/// Room for every answer in flight at once; senders await rather than drop.
pub const CHANNEL_CAP: usize = 64;

pub type Sender = mpsc::Sender<UiEvent>;

macro_rules! ui_events {
    ($($variant:ident($ty:ty)),* $(,)?) => {
        pub enum UiEvent {
            $($variant($ty),)*
        }
        $(impl From<$ty> for UiEvent {
            fn from(event: $ty) -> Self {
                Self::$variant(event)
            }
        })*
    };
}

ui_events! {
    Theme(theme_picker::Event),
    Model(model_picker::Event),
    Org(crate::org_picker::Event),
    LogLevel(log_level_picker::Event),
    Thinking(thinking_picker::Event),
    Mode(crate::mode_picker::Event),
    Agents(agents::Event),
    Sessions(sessions_page::Event),
    Storage(storage_panel::Event),
    Rewind(rewind::Event),
    Mcp(mcp::Event),
    McpOAuth(mcp_oauth::Event),
    ProviderKey(crate::provider_key::Event),
    ConnectorAuth(connector_auth::Event),
    OidcRecovery(crate::oidc_recovery::Event),
    OidcMigration(crate::oidc_migration::Event),
    OidcMigrationReconciled(crate::oidc_migration::BypassReconciled),
    Queue(message_queue::QueueEvent),
    Approval(approval::Event),
    Question(question_app::Event),
    Feedback(feedback::Event),
    PasteImage(paste_image::Event),
    Narrator(turn_summary::Event),
    Subagents(subagents::Event),
    OlderHistory(older_history::Event),
    DebugConsole(debug_console::Event),
    Account(usage_gauge::AccountRead),
    CodePreview(crate::code_preview::Event),
    Loops(crate::loops::Event),
    Goal(crate::goal::Event),
    Trust(crate::trust_gate::Event),
    Cd(crate::commands::cd::Event),
    Dirs(crate::dir_completion::Event),
    DirListing(crate::dir_complete::Listed),
    Resync(crate::resync::Event),
    TranscriptSearch(crate::transcript_search::Event),
    Export(crate::commands::export::Event),
}

/// Run `task` off the main thread and hand its answer back, holding the app busy until it lands.
pub fn spawn<E>(app: &App, task: impl Future<Output = E> + Send + 'static)
where
    E: Into<UiEvent> + Send + 'static,
{
    let tx = app.events.clone();
    crate::work::spawn(async move { crate::input::deliver(tx, task.await).await });
}

/// Apply one answer on the main thread.
pub fn apply(app: &mut App, client: &Arc<Client>, event: UiEvent) {
    match event {
        UiEvent::Theme(event) => theme_picker::apply_event(app, event),
        UiEvent::Model(event) => model_picker::apply_event(app, event),
        UiEvent::Org(event) => crate::org_picker::apply_event(app, client, event),
        UiEvent::LogLevel(event) => log_level_picker::apply_event(app, event),
        UiEvent::Thinking(event) => thinking_picker::apply_event(app, event),
        UiEvent::Mode(event) => crate::mode_picker::apply_event(app, event),
        UiEvent::Agents(event) => agents::apply_event(app, client, event),
        UiEvent::Rewind(event) => rewind::apply_event(app, client, event),
        UiEvent::Mcp(event) => mcp::apply_event(app, client, event),
        UiEvent::McpOAuth(event) => mcp_oauth::apply_event(app, client, event),
        UiEvent::ProviderKey(event) => crate::provider_key::apply_event(app, client, event),
        UiEvent::ConnectorAuth(event) => connector_auth::apply_event(app, client, event),
        UiEvent::OidcRecovery(event) => crate::oidc_recovery::apply_event(app, client, event),
        UiEvent::OidcMigration(event) => crate::oidc_migration::apply_event(app, client, event),
        UiEvent::OidcMigrationReconciled(event) => {
            crate::oidc_migration::apply_bypass_reconciled(app, event)
        }
        UiEvent::Feedback(event) => feedback::apply_event(app, event),
        UiEvent::Narrator(event) => turn_summary::apply_event(app, event),
        UiEvent::Sessions(event) => sessions_page::apply_event(app, client, event),
        UiEvent::Storage(event) => storage_panel::apply_event(app, client, event),
        UiEvent::Queue(event) => {
            if let Some(session) = message_queue::apply_event(app, client, event) {
                feedback::maybe_show(app, client, Some(session));
            }
        }
        UiEvent::Approval(event) => approval::apply_event(app, event),
        UiEvent::Question(event) => question_app::apply_event(app, event),
        UiEvent::PasteImage(event) => paste_image::apply_event(app, event),
        UiEvent::Subagents(event) => subagents::apply_event(app, event),
        UiEvent::OlderHistory(event) => older_history::apply_event(app, client, event),
        UiEvent::DebugConsole(event) => debug_console::apply_event(app, client, event),
        UiEvent::Account(read) => {
            crate::model_picker::list_changed(app, |app| usage_gauge::apply(app, read))
        }
        UiEvent::CodePreview(event) => crate::code_preview::apply_event(app, event),
        UiEvent::Loops(event) => crate::loops::apply_event(app, event),
        UiEvent::Goal(event) => crate::goal::apply_event(app, event),
        UiEvent::Trust(event) => crate::trust_gate::apply_event(app, client, event),
        UiEvent::Cd(event) => crate::commands::cd::apply_event(app, event),
        UiEvent::Dirs(event) => crate::dir_completion::apply_event(app, event),
        UiEvent::DirListing(listed) => crate::dir_complete::apply_event(app, listed),
        UiEvent::Resync(event) => crate::resync::apply_event(app, client, event),
        UiEvent::TranscriptSearch(event) => crate::transcript_search::apply_event(app, event),
        UiEvent::Export(event) => crate::commands::export::apply_event(app, event),
    }
}
