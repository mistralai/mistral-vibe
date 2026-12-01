//! A plugin read landing under an open `@` popup keeps the highlighted row.

use std::collections::BTreeMap;
use std::sync::{Arc, RwLock};

use super::{apply, Loaded, Plugin, ReadState};
use crate::app::App;
use crate::utils::file_index::FileIndex;

fn labels(app: &App) -> Vec<&str> {
    let entries = &app.completion.entries;
    entries.iter().map(|entry| entry.label.as_str()).collect()
}

#[test]
fn a_plugin_read_landing_keeps_the_highlighted_file() {
    let mut app = App::default();
    app.session.session_id = Some("s".into());
    app.session.startup_config.enable_file_autocomplete = true;
    let paths = BTreeMap::from([("dev.txt".to_owned(), false)]);
    app.completion.files.index = FileIndex::from_paths(Arc::new(RwLock::new(paths)));
    let key = ("s".to_owned(), 0);
    app.completion.plugins.state = ReadState::Reading(key.clone());
    app.chat_input.input = "ask @dev".into();
    app.chat_input.cursor = app.chat_input.input.len();
    crate::completion_manager::input_changed(&mut app);
    assert_eq!(labels(&app), ["@dev.txt"]);
    assert_eq!(app.completion.selected, 0);

    let devtools = Plugin {
        name: "devtools".into(),
        display_name: "devtools".into(),
        description: String::new(),
    };
    let plugins = Some(vec![devtools]);
    apply(&mut app, Loaded { key, plugins });
    assert_eq!(labels(&app), ["@devtools", "@dev.txt"]);
    assert_eq!(app.completion.selected, 1, "the file stays highlighted");

    crate::completion_manager::tab(&mut app);
    assert_eq!(app.chat_input.input, "ask @dev.txt ");
    assert!(app.chat_input.plugin_chips().is_empty());
}
