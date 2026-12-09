//! Folding one entry or group open or shut, the same in the conversation and the Sessions page preview.

use std::collections::HashSet;

use super::grouping::KEY_PREFIX;
use super::{Transcript, TURN_DETAILS_PREFIX};

impl Transcript {
    /// Fold `id` open or shut in `expanded`; `None` when it does not fold, else whether it opened.
    pub fn toggle_fold(&self, expanded: &mut HashSet<String>, id: &str) -> Option<bool> {
        if super::is_paste_key(id) {
            return self.toggle_paste(expanded, id);
        }
        if !self.is_expandable(id) {
            return None;
        }
        let lone = self.group_of(id).is_none();
        let flip = !expanded.remove(id);
        let reveal = flip != self.opens_unfolded(id);
        // A lone call carries its fold into the group a later call may open under its id.
        if lone && !id.starts_with(TURN_DETAILS_PREFIX) && !id.starts_with(KEY_PREFIX) {
            let group_key = format!("{KEY_PREFIX}{id}");
            expanded.remove(&group_key);
            if reveal {
                expanded.insert(group_key);
            }
        }
        if flip {
            expanded.insert(id.to_owned());
        }
        Some(reveal)
    }

    /// Whether navigation mode can fold `id`: an expandable entry, or a prompt holding a collapsed paste.
    pub fn folds(&self, id: &str) -> bool {
        self.is_expandable(id) || self.holds_paste(id)
    }
}
