//! A sent prompt's display content: its collapsed-paste and plugin markers, built and rendered in one place.

use std::sync::Arc;

use serde_json::{json, Value};

use crate::collapsed_pastes::{mark, Collapsed, CollapsedPastes};

/// The queued entry annotation the app server stores as the message's display content.
pub const ANNOTATION: &str = "vibe.userDisplayContent";

/// The display content of `text`: its remembered pastes, then the plugins its chips named.
pub fn build(pastes: &CollapsedPastes, text: &str, plugins: &[Arc<str>]) -> Option<Value> {
    let mut markers = pastes.markers(text);
    markers.extend(crate::plugin_mention::markers(plugins));
    wrap(markers)
}

/// `markers` as display content, or `None` when there are none.
pub fn wrap(markers: Vec<Value>) -> Option<Value> {
    (!markers.is_empty()).then(|| json!({"version": "1", "host": "vibe", "content": markers}))
}

/// A sent message's text with its pastes collapsed, those `open` sets in full, its placeholders and plugin mentions marked.
pub fn render(text: &str, display: Option<&Value>, open: u64) -> Collapsed {
    let mut collapsed = mark(text, display, open);
    // A placeholder holds no `@`, and an `@name` inside a paste shown in full is pasted text, not a mention.
    let mentions = crate::plugin_mention::ranges(&collapsed.text, display)
        .into_iter()
        .filter(|mention| {
            !collapsed
                .pastes
                .iter()
                .any(|paste| paste.contains(&mention.start))
        });
    collapsed.marks.extend(mentions);
    collapsed.marks.sort_unstable_by_key(|range| range.start);
    collapsed
}
