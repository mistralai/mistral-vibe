//! A sent prompt's display content: its collapsed-paste and plugin markers, built and rendered in one place.

use std::sync::Arc;

use serde_json::{json, Value};

use crate::collapsed_pastes::{collapse_marked, Collapsed, CollapsedPastes};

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

/// A sent message's text with its pastes collapsed, its placeholders and plugin mentions marked.
pub fn render(text: &str, display: Option<&Value>) -> Collapsed {
    let mut collapsed = collapse_marked(text, display);
    // A placeholder holds no `@`, so a plugin mention never overlaps one.
    let mentions = crate::plugin_mention::ranges(&collapsed.text, display);
    collapsed.marks.extend(mentions);
    collapsed.marks.sort_unstable_by_key(|range| range.start);
    collapsed
}
