//! `@` file completion gating: `enable_file_autocomplete` decides the file rows, not the plugin ones.

use vibe_rs::app::App;
use vibe_rs::completion_manager;
use vibe_rs::completion_manager::plugin_entries::{Plugin, ReadState};
use vibe_rs::utils::file_index::FileIndexHandle;
use vibe_rs::utils::startup_cache::StartupConfig;

fn app_with_file_completion(input: &str, enabled: bool) -> App {
    let mut app = App::default();
    app.completion.files = FileIndexHandle::parked(std::path::PathBuf::from("/repo"));
    app.session.startup_config = StartupConfig {
        enable_file_autocomplete: enabled,
        ..Default::default()
    };
    app.chat_input.input = input.into();
    app.chat_input.cursor = input.len();
    completion_manager::input_changed(&mut app);
    app
}

#[test]
fn an_at_token_completes_when_file_autocomplete_is_enabled() {
    let app = app_with_file_completion("@read", true);
    assert!(completion_manager::active_is_at_mention(&app));
}

#[test]
fn an_at_token_lists_no_file_row_when_file_autocomplete_is_disabled_and_no_plugin_is_on() {
    for query in ["@read", "@/", "@"] {
        let app = app_with_file_completion(query, false);
        assert!(completion_manager::active_is_at_mention(&app), "{query}");
        assert!(app.completion.entries.is_empty(), "{query}");
        assert!(!completion_manager::is_open(&app), "{query}");
    }
}

#[test]
fn an_at_token_still_offers_plugins_when_file_autocomplete_is_disabled() {
    let mut app = app_with_file_completion("", false);
    app.session.session_id = Some("session".into());
    let plugin = Plugin {
        name: "reader".into(),
        display_name: "reader".into(),
        description: String::new(),
    };
    app.completion.plugins.state = ReadState::Read(("session".into(), 0), vec![plugin]);
    app.chat_input.input = "@read".into();
    app.chat_input.cursor = 5;
    completion_manager::input_changed(&mut app);
    let labels: Vec<_> = app
        .completion
        .entries
        .iter()
        .map(|e| e.label.as_str())
        .collect();
    assert_eq!(labels, ["@reader"]);
}
