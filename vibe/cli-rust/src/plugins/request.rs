//! Plugin catalogue round-trips, answered on the main thread as `CommandEvent::Plugins`.

use std::future::Future;
use std::sync::Arc;

use serde_json::{json, Value};

use super::{text, Event};
use crate::app::App;
use crate::server::request_error::describe;
use crate::server::{method, Client, LocalPluginSummary, PluginCatalogState, RequestFailure};

/// A reload's changes and the catalogue after it; `None` from a backend without plugins.
pub type Diff = Option<(Vec<text::Change>, PluginCatalogState)>;

/// The folder the session resolves plugins in, as `plugins/local/*` takes it.
#[derive(Clone)]
pub(super) struct Folder {
    root: Option<String>,
    trust: bool,
}

impl Folder {
    pub(super) fn of(app: &App) -> Self {
        Self {
            root: app.session.cwd.clone(),
            trust: app.session.agent_config.trust_workspace,
        }
    }

    fn params(&self) -> Value {
        json!({"projectRoot": self.root, "trustWorkspace": self.trust})
    }
}

/// Run `task` off the main thread; false when there is no session to ask.
pub(super) fn spawn<F, Fut>(app: &mut App, client: &Arc<Client>, task: F) -> bool
where
    F: FnOnce(Arc<Client>, String) -> Fut + Send + 'static,
    Fut: Future<Output = Event> + Send + 'static,
{
    crate::commands::spawn_session(app, client, task)
}

/// Two reads either side of `plugin/reload`; one when a running turn defers it.
pub(super) async fn reload(client: &Client, session_id: &str, folder: &Folder) -> Event {
    let before = match read(client, session_id).await {
        Ok(Some(before)) => before,
        other => return Event::Reloaded(other.map(|_| None)),
    };
    let answer = match client
        .request(method::PLUGIN_RELOAD, json!({"sessionId": session_id}))
        .await
    {
        Ok(answer) => answer,
        Err(error) => return Event::Reloaded(Err(describe(&error))),
    };
    if answer.get("deferred").and_then(Value::as_bool) == Some(true) {
        return Event::ReloadDeferred(text::DEFERRED.to_owned());
    }
    Event::Reloaded(match browse(client, session_id, folder).await {
        Ok(Some(after)) => Ok(Some((text::changes(&before, &after), after))),
        other => other.map(|_| None),
    })
}

/// Turn a plugin on or off in the user's config, then reload so this session follows.
pub(super) async fn set_enabled(
    client: &Client,
    session_id: &str,
    folder: &Folder,
    name: &str,
    enabled: bool,
) -> Event {
    let mut params = folder.params();
    params["name"] = json!(name);
    params["enabled"] = json!(enabled);
    let state = if enabled { "on" } else { "off" };
    if let Err(error) = client
        .request(method::PLUGINS_LOCAL_SET_ENABLED, params)
        .await
    {
        let error = describe(&error);
        return Event::Failed(format!("Failed to turn {name} {state}: {error}"));
    }
    match reload(client, session_id, folder).await {
        Event::ReloadDeferred(_) => {
            Event::ReloadDeferred(format!("Turned {name} {state}. {}", text::DEFERRED))
        }
        event => event,
    }
}

/// The session's catalogue with the installed plugins that are off, for the browser.
pub(super) async fn browse(
    client: &Client,
    session_id: &str,
    folder: &Folder,
) -> Result<Option<PluginCatalogState>, String> {
    let (catalog, local) = tokio::join!(read(client, session_id), read_local(client, folder));
    Ok(catalog?.map(|mut catalog| {
        match local {
            Ok(local) => {
                catalog.fixed = local
                    .iter()
                    .filter(|plugin| plugin.locked || plugin.required || plugin.scope == "remote")
                    .map(|plugin| plugin.name.clone())
                    .collect();
                catalog.off = local
                    .into_iter()
                    .filter(|plugin| {
                        !plugin.enabled
                            && !catalog
                                .plugins
                                .iter()
                                .any(|entry| entry.name == plugin.name)
                    })
                    .collect();
            }
            Err(error) => catalog.off_error = Some(error),
        }
        catalog
    }))
}

/// Every installed plugin, on or off; none from a server that cannot list them.
async fn read_local(client: &Client, folder: &Folder) -> Result<Vec<LocalPluginSummary>, String> {
    let value = match client
        .request(method::PLUGINS_LOCAL_LIST, folder.params())
        .await
    {
        Ok(value) => value,
        Err(error) if no_plugin_backend(&error) => return Ok(Vec::new()),
        Err(error) => return Err(describe(&error)),
    };
    let plugins = value.get("plugins").cloned().unwrap_or_else(|| json!([]));
    serde_json::from_value(plugins).map_err(|error| error.to_string())
}

pub(super) async fn read(
    client: &Client,
    session_id: &str,
) -> Result<Option<PluginCatalogState>, String> {
    let params = json!({"sessionId": session_id});
    let value = match client.request(method::PLUGIN_CATALOG_READ, params).await {
        Ok(value) => value,
        Err(error) if no_plugin_backend(&error) => return Ok(None),
        Err(error) => return Err(describe(&error)),
    };
    let catalog = value.get("plugins").cloned().unwrap_or_else(|| json!({}));
    serde_json::from_value(catalog)
        .map(Some)
        .map_err(|error| error.to_string())
}

/// The legacy backend answers plugin methods with `not_implemented`.
fn no_plugin_backend(error: &anyhow::Error) -> bool {
    matches!(
        error.downcast_ref::<RequestFailure>(),
        Some(RequestFailure::Rpc(rpc))
            if matches!(rpc.code().as_str(), "not_implemented" | "method_not_found" | "-32601")
    )
}
