//! The message the rewind panel is open on, and opening the panel on it.

use crate::app::App;
use crate::collapsed_pastes::Collapsed;

/// A rewind target and what `session/rewind/read` said about it.
pub struct Target {
    pub entry_id: String,
    pub preview: Collapsed,
    pub has_file_changes: bool,
    pub has_earlier: bool,
}

impl Target {
    /// The message the panel is open on, if any.
    pub(super) fn highlighted(app: &App) -> Option<Self> {
        Some(Self {
            entry_id: app.rewind.entry_id.clone()?,
            preview: app.rewind.preview.clone(),
            has_file_changes: app.rewind.has_file_changes,
            has_earlier: app.rewind.has_earlier,
        })
    }

    /// Open the panel on this message, scrolled to its row `entry_index` when known.
    pub(super) fn show(self, app: &mut App, entry_index: Option<usize>) {
        app.rewind.open = true;
        app.rewind.entry_id = Some(self.entry_id);
        app.rewind.preview = self.preview;
        app.rewind.has_file_changes = self.has_file_changes;
        app.rewind.has_earlier = self.has_earlier;
        if entry_index.is_some() {
            app.view.scroll_to_entry = entry_index;
        }
    }

    /// The row of this message among the transcript's rewind targets, if it is loaded.
    pub(super) fn entry_index(&self, app: &App) -> Option<usize> {
        app.view
            .transcript
            .rewind_targets()
            .into_iter()
            .find(|(_, id, _)| *id == self.entry_id)
            .map(|(index, _, _)| index)
    }
}
