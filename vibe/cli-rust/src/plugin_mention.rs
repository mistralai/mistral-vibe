//! `@plugin` chips: the plugins they name, their `vibe.plugin_mention` markers, and chips rebuilt from markers.

use std::ops::Range;
use std::sync::Arc;

use serde_json::{json, Value};

use crate::app::ChatInput;
use crate::mentions::Mention;

/// The display-content block naming one mentioned plugin.
pub const MARKER: &str = "vibe.plugin_mention";

impl ChatInput {
    /// Track `start..end` of the input as a chip naming the plugin `name`.
    pub fn add_plugin_mention(&mut self, start: usize, end: usize, name: Arc<str>) {
        let plugin = Some(name);
        let chip = Mention {
            start,
            end,
            plugin,
            ..Mention::default()
        };
        self.mentions.insert(&self.input, chip);
    }

    /// The plugins the input's chips name, in order and without repeats: what a submit marks.
    pub fn plugin_chips(&mut self) -> Vec<Arc<str>> {
        self.sync_mentions();
        let mut names: Vec<Arc<str>> = Vec::new();
        for mention in self.mentions.spans(&self.input) {
            match &mention.plugin {
                Some(name) if !names.contains(name) => names.push(name.clone()),
                _ => {}
            }
        }
        names
    }
}

/// One marker per chip plugin, in order.
pub fn markers(plugins: &[Arc<str>]) -> Vec<Value> {
    plugins
        .iter()
        .map(|name| json!({"type": MARKER, "name": &**name}))
        .collect()
}

/// The plugin names a message's display content marks, in order.
pub fn names(display: Option<&Value>) -> Vec<Arc<str>> {
    display
        .and_then(|display| display.get("content"))
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
        .filter(|block| block.get("type").and_then(Value::as_str) == Some(MARKER))
        .filter_map(|block| block.get("name").and_then(Value::as_str))
        .filter(|name| !name.is_empty())
        .map(Arc::from)
        .collect()
}

/// Byte ranges of every `@name` the display content marks in `text`, in order.
pub fn ranges(text: &str, display: Option<&Value>) -> Vec<Range<usize>> {
    let names = names(display);
    let mut ranges: Vec<Range<usize>> = names.iter().flat_map(|name| spans(text, name)).collect();
    ranges.sort_unstable_by_key(|range| range.start);
    ranges.dedup();
    ranges
}

/// Turn each `@name` of the input naming one of `plugins` back into its chip.
pub fn restore(input: &mut ChatInput, plugins: &[Arc<str>]) {
    input.sync_mentions();
    for name in plugins {
        let found: Vec<Range<usize>> = spans(&input.input, name).collect();
        for range in found {
            input.add_plugin_mention(range.start, range.end, name.clone());
        }
    }
}

/// Each `@name` of `text` standing alone, with whitespace or the text edge on both sides.
pub fn spans<'a>(text: &'a str, name: &'a str) -> impl Iterator<Item = Range<usize>> + 'a {
    let token_len = 1 + name.len();
    text.match_indices('@').filter_map(move |(start, _)| {
        let end = start + token_len;
        let alone = text.get(start + 1..end) == Some(name)
            && text[..start]
                .chars()
                .next_back()
                .is_none_or(char::is_whitespace)
            && text[end..].chars().next().is_none_or(char::is_whitespace);
        alone.then_some(start..end)
    })
}
