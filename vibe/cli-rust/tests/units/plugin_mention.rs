//! `@plugin` mentions: popup rows, chips, the display content built from chips, and chips restored from markers.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::collapsed_pastes::CollapsedPastes;
use vibe_rs::completion_manager::plugin_entries::{self, Loaded, Plugin, ReadState};
use vibe_rs::completion_manager::Origin;
use vibe_rs::input_modes::InputMode;
use vibe_rs::message_queue::{self as mq, Prompt, QueueItem};
use vibe_rs::{display_content, plugin_mention};

use crate::support::{queued, send_key, stub};

const SESSION: &str = "session-1";

fn plugin(name: &str, display_name: &str, description: &str) -> Plugin {
    Plugin {
        name: name.into(),
        display_name: display_name.into(),
        description: description.into(),
    }
}

fn names(list: &[&str]) -> Vec<Arc<str>> {
    list.iter().map(|name| Arc::from(*name)).collect()
}

fn app_with(plugins: Vec<Plugin>) -> App {
    let mut app = App::default();
    app.session.session_id = Some(SESSION.into());
    app.completion.plugins.state = ReadState::Read((SESSION.into(), 0), plugins);
    app
}

fn app_with_plugins() -> App {
    app_with(vec![
        plugin("devtools", "Dev Tools", "Lint and format."),
        plugin("docs", "docs", "Write docs."),
    ])
}

fn type_text(app: &mut App, text: &str) {
    for character in text.chars() {
        key(app, KeyCode::Char(character));
    }
}

fn key(app: &mut App, code: KeyCode) {
    send_key(app, KeyEvent::new(code, KeyModifiers::NONE));
}

fn labels(app: &App) -> Vec<&str> {
    app.completion
        .entries
        .iter()
        .map(|entry| entry.label.as_str())
        .collect()
}

#[tokio::test]
async fn at_offers_the_session_plugins_first_tagged_and_described() {
    let mut app = app_with_plugins();
    type_text(&mut app, "ask @");

    let entries = &app.completion.entries;
    assert_eq!(&labels(&app)[..2], ["@devtools", "@docs"]);
    assert_eq!(entries[0].origin, Some(Origin::Plugin));
    assert_eq!(entries[0].description, "Dev Tools · Lint and format.");
    assert_eq!(entries[1].description, "Write docs.");
    assert!(app.completion.plugins.wanted);
}

#[tokio::test]
async fn the_query_matches_the_name_or_the_display_name() {
    let mut app = app_with_plugins();
    type_text(&mut app, "@dt");
    assert_eq!(labels(&app).first(), Some(&"@devtools"));

    let mut app = app_with(vec![plugin("kit-x", "Lint Kit", "")]);
    type_text(&mut app, "@lintk");
    assert_eq!(labels(&app), ["@kit-x"]);
}

#[tokio::test]
async fn a_glued_at_a_path_another_session_or_a_reload_offers_no_plugin() {
    for typed in ["mail@dev", "@dev/", "@'dev"] {
        let mut app = app_with_plugins();
        type_text(&mut app, typed);
        assert!(!labels(&app).contains(&"@devtools"), "{typed}");
    }
    let mut app = app_with_plugins();
    app.session.session_id = Some("other".into());
    type_text(&mut app, "@dev");
    assert!(!labels(&app).contains(&"@devtools"));

    let mut app = app_with_plugins();
    app.plugins.reloads = 1;
    type_text(&mut app, "@dev");
    assert!(!labels(&app).contains(&"@devtools"));
}

#[tokio::test]
async fn a_shell_command_offers_no_plugin() {
    let mut app = app_with_plugins();
    app.chat_input.mode = InputMode::Bash;
    type_text(&mut app, "ls @dev");
    assert!(!labels(&app).contains(&"@devtools"));
}

#[tokio::test]
async fn accepting_inserts_a_chip_one_backspace_removes() {
    let mut app = app_with_plugins();
    type_text(&mut app, "ask @dev");
    key(&mut app, KeyCode::Tab);

    assert_eq!(app.chat_input.input, "ask @devtools ");
    let spans = app.chat_input.mentions.spans(&app.chat_input.input);
    assert_eq!((spans[0].start, spans[0].end), (4, 13));
    assert_eq!(spans[0].plugin.as_deref(), Some("devtools"));

    key(&mut app, KeyCode::Backspace);
    key(&mut app, KeyCode::Backspace);
    assert_eq!(app.chat_input.input, "ask ");
    assert!(app.chat_input.plugin_chips().is_empty());
}

#[tokio::test]
async fn only_live_chips_are_marked() {
    let mut app = app_with_plugins();
    type_text(&mut app, "@dev");
    key(&mut app, KeyCode::Enter);
    type_text(&mut app, "and @docs ");
    assert_eq!(app.chat_input.plugin_chips(), names(&["devtools"]));

    // Glueing text to the chip breaks it back into plain text.
    let mut app = app_with_plugins();
    type_text(&mut app, "@dev");
    key(&mut app, KeyCode::Tab);
    key(&mut app, KeyCode::Backspace);
    type_text(&mut app, "x");
    assert_eq!(app.chat_input.input, "@devtoolsx");
    assert!(app.chat_input.plugin_chips().is_empty());
}

#[test]
fn display_content_marks_pastes_then_chip_plugins() {
    let mut pastes = CollapsedPastes::default();
    pastes.remember("pasted @docs text".into());
    let display = display_content::build(
        &pastes,
        "@devtools pasted @docs text",
        &names(&["devtools"]),
    );
    let types: Vec<_> = display.as_ref().unwrap()["content"]
        .as_array()
        .unwrap()
        .iter()
        .map(|block| block["type"].as_str().unwrap())
        .collect();
    assert_eq!(types, ["vibe.collapsed_paste", plugin_mention::MARKER]);
    assert_eq!(display.unwrap()["content"][1]["name"], "devtools");
    assert_eq!(display_content::build(&pastes, "hi", &[]), None);
}

#[test]
fn the_transcript_marks_each_marked_plugin() {
    let display = json!({"content": [{"type": "vibe.plugin_mention", "name": "devtools"}]});
    let rendered = display_content::render("ask @devtools, @devtools now @docs", Some(&display), 0);
    assert_eq!(rendered.marks.len(), 1);
    assert_eq!(rendered.marks[0], 15..24);
    let runs = rendered.lines().next().unwrap();
    let segments: Vec<_> = runs.iter().map(|run| (run.text, run.marked)).collect();
    assert_eq!(
        segments,
        [
            ("ask @devtools, ", false),
            ("@devtools", true),
            (" now @docs", false)
        ]
    );
    assert!(display_content::render("ask @devtools", None, 0)
        .marks
        .is_empty());
}

#[test]
fn a_mention_inside_a_paste_shown_in_full_stays_plain() {
    let pasted = "log: @devtools failed";
    let text = format!("ask @devtools about {pasted}");
    let mut pastes = CollapsedPastes::default();
    pastes.remember(Arc::from(pasted));
    let display = display_content::build(&pastes, &text, &names(&["devtools"]));

    let rendered = display_content::render(&text, display.as_ref(), 1);

    assert_eq!(rendered.text, text);
    assert_eq!(rendered.marks.len(), 1);
    assert_eq!(rendered.marks[0], 4..13);
}

#[test]
fn a_rewound_prompt_gets_its_chips_back_from_its_markers() {
    let mut app = App::default();
    app.chat_input
        .load_prompt_text("ask @devtools and @docs".into());
    let display = json!({"content": [{"type": "vibe.plugin_mention", "name": "devtools"}]});
    let plugins = plugin_mention::names(Some(&display));
    plugin_mention::restore(&mut app.chat_input, &plugins);

    let spans = app.chat_input.mentions.spans(&app.chat_input.input);
    assert_eq!(spans.len(), 1);
    assert_eq!((spans[0].start, spans[0].end), (4, 13));
    assert_eq!(app.chat_input.plugin_chips(), names(&["devtools"]));
}

#[test]
fn editing_a_queued_prompt_restores_its_chips() {
    let mut app = App::default();
    app.session.status = Status::Starting;
    app.queue.items.push(QueueItem {
        prompt: Prompt::marked("fix @docs now".into(), names(&["docs"])),
        ..queued("m1", "fix @docs now")
    });
    assert!(mq::enter(&mut app));
    mq::edit_selected(&mut app, &stub());

    assert_eq!(app.chat_input.input, "fix @docs now");
    assert_eq!(app.chat_input.plugin_chips(), names(&["docs"]));
}

#[tokio::test]
async fn a_read_lands_only_while_it_is_the_one_in_flight() {
    let mut app = App::default();
    app.session.session_id = Some(SESSION.into());
    let key = (SESSION.to_owned(), 0);
    app.completion.plugins.state = ReadState::Reading(key.clone());
    let loaded = |key: (String, u64)| Loaded {
        key,
        plugins: Some(vec![plugin("devtools", "devtools", "Lint.")]),
    };
    plugin_entries::apply(&mut app, loaded(("stale".into(), 0)));
    assert_eq!(
        app.completion.plugins.state,
        ReadState::Reading(key.clone())
    );

    plugin_entries::apply(&mut app, loaded(key.clone()));
    assert_eq!(
        app.completion.plugins.state,
        ReadState::Read(key, vec![plugin("devtools", "devtools", "Lint.")])
    );
}

#[tokio::test]
async fn a_failed_read_is_read_again_on_the_next_at_keystroke() {
    let mut app = app_with_plugins();
    let key = (SESSION.to_owned(), 0);
    app.completion.plugins.wanted = true;
    app.completion.plugins.state = ReadState::Reading(key.clone());
    plugin_entries::apply(&mut app, Loaded { key, plugins: None });
    assert_eq!(app.completion.plugins.state, ReadState::Unread);
    assert!(
        !app.completion.plugins.wanted,
        "no retry loop while the popup idles"
    );

    type_text(&mut app, "@d");
    assert!(
        app.completion.plugins.wanted,
        "the next @ keystroke asks again"
    );
}

#[tokio::test]
async fn a_failed_re_read_after_a_session_switch_leaves_no_plugin_rows() {
    let mut app = app_with_plugins();
    type_text(&mut app, "ask @d");
    assert!(labels(&app).contains(&"@devtools"));

    app.session.session_id = Some("other".into());
    plugin_entries::follow(&mut app, &stub());
    let read = ("other".to_owned(), 0);
    assert_eq!(
        app.completion.plugins.state,
        ReadState::Reading(read.clone())
    );
    assert!(
        !labels(&app).contains(&"@devtools"),
        "the old session's rows go at once"
    );

    plugin_entries::apply(
        &mut app,
        Loaded {
            key: read,
            plugins: None,
        },
    );
    assert!(!labels(&app).contains(&"@devtools"));
    assert!(!app.completion.plugins.wanted);
    key(&mut app, KeyCode::Tab);
    assert!(
        app.chat_input.plugin_chips().is_empty(),
        "Tab inserts no stale chip"
    );
}

#[test]
fn plugin_chips_count_as_plugin_mentions_without_names() {
    use vibe_rs::telemetry::{mention_properties, with_plugin_mentions};

    let files = json!({"count": 1, "contextTypes": {"file": 1}, "fileExtensions": {".md": 1}});
    let merged = with_plugin_mentions(Some(&files), 2).unwrap();
    assert_eq!(merged["count"], 3);
    assert_eq!(merged["contextTypes"], json!({"file": 1, "plugin": 2}));
    assert_eq!(merged["fileExtensions"], json!({".md": 1}));

    let only = with_plugin_mentions(None, 1).unwrap();
    let properties = mention_properties(Some(&only), "m1").unwrap();
    assert_eq!(properties["nb_mentions"], 1);
    assert_eq!(properties["context_types"], json!({"plugin": 1}));

    assert_eq!(with_plugin_mentions(Some(&files), 0), Some(files.clone()));
    assert_eq!(with_plugin_mentions(None, 0), None);
}

#[test]
fn a_resumed_queue_keeps_its_plugins_for_the_next_edit() {
    let mut app = App::default();
    app.session.status = Status::Starting;
    let queue: vibe_rs::server::PublicTurnQueue = serde_json::from_value(json!({
        "paused": false,
        "items": [{"id": "q-1", "entries": [{
            "entryId": "m1",
            "role": "user",
            "content": [{"type": "text", "text": "fix @docs now"}],
            "annotations": {"vibe.userDisplayContent": {"version": "1", "host": "vibe",
                "content": [{"type": "vibe.plugin_mention", "name": "docs"}]}},
        }]}, {"id": "q-2", "entries": [{
            "entryId": "m2",
            "role": "user",
            "content": [{"type": "text", "text": "@docs as text"}],
            "annotations": "unexpected",
        }]}],
    }))
    .unwrap();
    mq::adopt(&mut app, Some(&queue));
    assert_eq!(app.queue.items[0].prompt.plugins, names(&["docs"]));
    assert!(app.queue.items[1].prompt.plugins.is_empty());

    assert!(mq::enter(&mut app));
    mq::select_older(&mut app);
    mq::edit_selected(&mut app, &stub());
    assert_eq!(app.chat_input.plugin_chips(), names(&["docs"]));
}
