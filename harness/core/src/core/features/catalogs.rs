//! Where requests carry the Session's own catalogs: the tool-group inventory,
//! the skills catalog, the knowledge folders and the plugins.
//!
//! Both modes show them in one order, the connector inventory last. By default
//! the system prompt ends with them. In `instructions` mode the system prompt
//! holds only the generic guidance and the use-case instructions, so it stays
//! the same for every user of a product, and each non-empty catalog is held as
//! keyed instructions under a Core-owned key. A catalog that changes appends a
//! newer note under its key, and one that becomes empty is removed, so the
//! history before it and its prompt cache stay valid. Compaction carries them
//! like any instructions.

use serde::{Deserialize, Serialize};

use crate::core::capabilities;
use crate::core::config::HarnessConfig;
use crate::core::error::CoreError;
use crate::core::features::{instructions, skills};
use crate::core::state::HarnessState;
use crate::core::wire::message::StoredMessage;

/// The catalogs' keys, in the order both modes show them: the connector
/// inventory last. It lists each user's own connectors, while the other
/// catalogs, such as the skills of an organization, are often the same for many
/// users, so two users' requests share a longer prefix in the model provider's
/// prompt cache.
const KEYS: [&str; 4] = [
    "core.skills",
    "core.knowledge_folders",
    "core.plugins",
    "core.connectors",
];

#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "mode", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum CatalogPlacement {
    /// The system prompt ends with the catalogs.
    #[default]
    SystemPrompt,
    /// Each non-empty catalog is held as instructions under a Core-owned key.
    Instructions,
}

impl CatalogPlacement {
    pub(crate) fn is_system_prompt(&self) -> bool {
        matches!(self, Self::SystemPrompt)
    }
}

/// The catalogs in the order of [`KEYS`], each with its key; `None` is an
/// empty or blank catalog. As instructions, the skills catalog also says where
/// connector skills are, which the system prompt then does not say.
fn render(
    config: &HarnessConfig,
    tool_group_inventory_prompt_section: &str,
) -> [(&'static str, Option<String>); 4] {
    let [skills_key, knowledge, plugins, connectors] = KEYS;
    let skills_catalog = match config.settings.context.catalogs {
        CatalogPlacement::SystemPrompt => skills::catalog_prompt_section(config.skills()),
        CatalogPlacement::Instructions => skills::catalog_note(config),
    };
    [
        (skills_key, skills_catalog),
        (knowledge, capabilities::render_knowledge_section(config)),
        (plugins, capabilities::render_plugins(&config.plugins)),
        (
            connectors,
            Some(tool_group_inventory_prompt_section.to_string()),
        ),
    ]
    .map(|(key, catalog)| (key, catalog.filter(|text| !text.trim().is_empty())))
}

/// The non-empty catalogs, as the system prompt ends with them.
pub(crate) fn render_for_system_prompt(
    config: &HarnessConfig,
    tool_group_inventory_prompt_section: &str,
) -> impl Iterator<Item = String> + use<> {
    render(config, tool_group_inventory_prompt_section)
        .into_iter()
        .filter_map(|(_, catalog)| catalog)
}

/// Appends, before the next Turn's input, a note for each catalog whose live
/// text differs and a removal for each that became empty. Nothing in
/// `system_prompt` mode unless an earlier mode left catalogs live.
pub(crate) fn sync(state: &mut HarnessState) -> Result<(), CoreError> {
    for note in pending_notes(state) {
        instructions::push_note(state, note)?;
    }
    Ok(())
}

fn pending_notes(state: &HarnessState) -> Vec<StoredMessage> {
    let live = instructions::live_note_texts(state);
    let config = state.config();
    let wanted = match config.settings.context.catalogs {
        CatalogPlacement::SystemPrompt => KEYS.map(|key| (key, None)),
        CatalogPlacement::Instructions => render(
            config,
            state.resolved_tools().tool_group_inventory_prompt_section(),
        ),
    };
    wanted
        .into_iter()
        .filter_map(|(key, text)| {
            let held = live.get(key);
            let Some(text) = text else {
                return held.map(|_| instructions::deletion_note(state, key.to_string()));
            };
            let note = instructions::note_text(state, key, &text);
            if held.copied().flatten() == Some(note.as_str()) {
                return None;
            }
            Some(instructions::upsert_note_given(
                state,
                key.to_string(),
                &text,
                note,
                held.is_some(),
            ))
        })
        .collect()
}
