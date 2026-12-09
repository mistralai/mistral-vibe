//! Plugin catalogue wire types (`PluginCatalogState` in `vibe/app_server/models.py`).

use serde::Deserialize;

#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PluginCatalogComponent {
    #[serde(default)]
    pub kind: String,
    #[serde(default)]
    pub name: String,
    /// Route status, set only once a tool route drifted; absent means live.
    #[serde(default)]
    pub status: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PluginCatalogEntry {
    pub name: String,
    /// The manifest's display name; absent from servers that do not send it.
    #[serde(default)]
    pub display_name: Option<String>,
    #[serde(default)]
    pub version: Option<String>,
    #[serde(default)]
    pub source_format: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub author: Option<String>,
    #[serde(default)]
    pub scope: Option<String>,
    #[serde(default)]
    pub content_sha256: Option<String>,
    /// A `vibe.plugin_mention` of it reaches the agent; false from servers that do not say.
    #[serde(default)]
    pub mentionable: bool,
    /// Where the plugin is installed now; `None` once it was uninstalled since the pin.
    #[serde(default)]
    pub installed_root: Option<String>,
    #[serde(default)]
    pub components: Vec<PluginCatalogComponent>,
    #[serde(default)]
    pub drifted: u32,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PluginCatalogDropped {
    #[serde(default)]
    pub file: String,
    #[serde(default)]
    pub message: String,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct PluginCatalogState {
    #[serde(default)]
    pub plugins: Vec<PluginCatalogEntry>,
    #[serde(default)]
    pub dropped: Vec<PluginCatalogDropped>,
    /// Installed plugins that are off, read from `plugins/local/list`, not this answer.
    #[serde(skip)]
    pub off: Vec<LocalPluginSummary>,
    /// Installed plugins `/plugins` cannot switch: locked, required, or from the user's library.
    #[serde(skip)]
    pub fixed: Vec<String>,
    /// Why `plugins/local/list` failed, shown in place of `off`.
    #[serde(skip)]
    pub off_error: Option<String>,
}

/// A `plugins/local/list` row (`LocalPluginSummary` in `vibe/app_server/protocol.py`).
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct LocalPluginSummary {
    pub name: String,
    #[serde(default)]
    pub description: String,
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub locked: bool,
    #[serde(default)]
    pub required: bool,
    /// `remote` for a plugin from the user's library.
    #[serde(default)]
    pub scope: String,
}
