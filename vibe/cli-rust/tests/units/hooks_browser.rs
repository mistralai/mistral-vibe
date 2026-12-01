//! `/hooks`: sections per file, the footer's keys, the form's fields and the params it saves.

use vibe_rs::app::App;
use vibe_rs::chat_input::Action;
use vibe_rs::hooks::form::{Form, FormField};
use vibe_rs::hooks::rows::{self, Row};
use vibe_rs::hooks::{apply_event, Change, Event};
use vibe_rs::server::{HookEntry, HookFile, HooksList};

fn hook(name: &str, kind: &str) -> HookEntry {
    HookEntry {
        name: name.to_owned(),
        kind: kind.to_owned(),
        command: format!("run-{name}"),
        ..HookEntry::default()
    }
}

fn file(scope: &str, path: &str, editable: bool, hooks: Vec<HookEntry>) -> HookFile {
    HookFile {
        scope: scope.to_owned(),
        path: path.to_owned(),
        exists: !hooks.is_empty(),
        version: format!("v-{path}"),
        editable,
        hooks,
        ..HookFile::default()
    }
}

fn listed() -> HooksList {
    let mut plugin = file(
        "user_plugin",
        "/plugins/guard/hooks.toml",
        false,
        vec![hook("guard:deny", "pre_tool")],
    );
    plugin.plugin = Some("guard".to_owned());
    HooksList {
        files: vec![
            file(
                "project",
                "/srv/repo/.vibe/hooks.toml",
                true,
                vec![hook("lint", "post_agent")],
            ),
            file("user", "/home/u/.vibe/hooks.toml", true, vec![]),
            plugin,
        ],
        untrusted_project_file: None,
    }
}

fn opened(hooks: HooksList) -> App {
    let mut app = App::default();
    apply_event(&mut app, Event::Read(Ok(hooks)));
    app
}

fn keys(app: &App) -> Vec<&'static str> {
    rows::help(&app.hooks).iter().map(|(key, _)| *key).collect()
}

#[test]
fn lists_one_section_per_file_and_highlights_the_first_hook() {
    let app = opened(listed());

    assert_eq!(
        rows::rows(&app.hooks),
        vec![
            Row::File(0),
            Row::Hook(0, 0),
            Row::Blank,
            Row::File(1),
            Row::Note(1, "No file yet: press n to add a hook here"),
            Row::Blank,
            Row::File(2),
            Row::Hook(2, 0),
        ]
    );
    assert_eq!(app.hooks.list.selected(), 1);
    assert_eq!(
        rows::heading(&app.hooks.hooks.files[2]),
        (
            "User plugin guard".to_owned(),
            "/plugins/guard/hooks.toml".to_owned()
        )
    );
}

#[test]
fn a_plugin_hook_offers_no_edit_or_delete() {
    let mut app = opened(listed());
    assert_eq!(
        keys(&app),
        vec!["↑↓/jk", "Enter/e", "x", "o", "n", "/", "Esc"]
    );

    app.hooks.list.select(7);

    assert_eq!(keys(&app), vec!["↑↓/jk", "o", "n", "/", "Esc"]);
    assert_eq!(rows::target_file(&app.hooks), Some(0));
}

#[test]
fn the_search_hides_files_without_a_match() {
    let mut app = opened(listed());
    app.hooks.filter.query = "DENY".to_owned();

    assert_eq!(rows::rows(&app.hooks), vec![Row::File(2), Row::Hook(2, 0)]);
}

#[test]
fn an_untrusted_project_file_is_named_after_the_files() {
    let mut hooks = listed();
    hooks.untrusted_project_file = Some("/srv/other/.vibe/hooks.toml".to_owned());
    let app = opened(hooks);

    assert_eq!(rows::rows(&app.hooks).last(), Some(&Row::Untrusted));
    assert!(rows::untrusted("/srv/other/.vibe/hooks.toml").contains("/trusted-folders"));
}

#[test]
fn the_form_shows_strict_only_where_it_blocks_and_hides_the_file_when_editing() {
    let hooks = listed();
    let mut form = Form::new(&hooks, 1);
    assert_eq!(form.kind(), "post_agent");
    assert!(!form.visible().contains(&FormField::Strict));
    assert_eq!(form.files, vec![0, 1]);
    assert_eq!(form.file, 1);

    form.focused = Some(FormField::Event);
    form.cycle(false);
    assert_eq!(form.kind(), "post_tool");
    assert!(form.visible().contains(&FormField::Strict));

    let editing = Form::editing(0, &hooks.files[0].hooks[0]).unwrap();
    assert!(!editing.visible().contains(&FormField::File));
}

#[test]
fn the_form_saves_only_the_fields_set() {
    let hooks = listed();
    let mut form = Form::new(&hooks, 1);
    form.name.text = " notify ".to_owned();
    form.command.text = "say done".to_owned();
    form.timeout.text = "5s".to_owned();
    form.strict = true;

    let params = form.request(&hooks, Some("/srv/repo")).unwrap();

    assert_eq!(
        params,
        serde_json::json!({
            "cwd": "/srv/repo",
            "path": "/home/u/.vibe/hooks.toml",
            "expectedVersion": "v-/home/u/.vibe/hooks.toml",
            "hook": {
                "name": "notify",
                "type": "post_agent",
                "command": "say done",
                "timeout": 5.0,
                "strict": false,
            },
        })
    );
}

#[test]
fn the_form_says_what_is_missing() {
    let hooks = listed();
    let mut form = Form::new(&hooks, 0);
    assert_eq!(
        form.request(&hooks, None).unwrap_err(),
        "Give the hook a name."
    );
    form.name.text = "a".to_owned();
    assert_eq!(
        form.request(&hooks, None).unwrap_err(),
        "Write the command the hook runs."
    );
    form.command.text = "x".to_owned();
    form.timeout.text = "soon".to_owned();
    assert!(form.request(&hooks, None).unwrap_err().contains("seconds"));
}

#[test]
fn editing_saves_over_the_original_name() {
    let hooks = listed();
    let mut form = Form::editing(0, &hooks.files[0].hooks[0]).unwrap();
    form.name.text = "eslint".to_owned();

    let params = form.request(&hooks, None).unwrap();

    assert_eq!(params["originalName"], "lint");
    assert_eq!(params["hook"]["name"], "eslint");
}

#[test]
fn a_saved_change_closes_the_form_and_highlights_the_hook() {
    let mut app = opened(listed());
    app.hooks.form = Some(Form::new(&app.hooks.hooks, 1));
    let mut after = listed();
    after.files[1].hooks.push(hook("notify", "notification"));

    apply_event(
        &mut app,
        Event::Changed {
            change: Change::Created,
            name: "notify".to_owned(),
            path: "/home/u/.vibe/hooks.toml".to_owned(),
            scope: "user".to_owned(),
            kind: "notification".to_owned(),
            answer: Ok(after),
        },
    );

    assert!(app.hooks.form.is_none());
    assert_eq!(rows::highlighted(&app.hooks).unwrap().1.name, "notify");
}

#[test]
fn a_refused_change_keeps_the_form_and_shows_why() {
    let mut app = opened(listed());
    app.hooks.form = Some(Form::new(&app.hooks.hooks, 1));

    apply_event(
        &mut app,
        Event::Changed {
            change: Change::Created,
            name: "lint".to_owned(),
            path: "/home/u/.vibe/hooks.toml".to_owned(),
            scope: "user".to_owned(),
            kind: "post_agent".to_owned(),
            answer: Err("already declares a hook named 'lint'".to_owned()),
        },
    );

    assert!(app.hooks.form.is_some());
    assert!(app.hooks.error.as_deref().unwrap().contains("lint"));
}

#[test]
fn only_the_command_and_the_description_take_line_breaks() {
    let hooks = listed();
    let mut form = Form::new(&hooks, 0);
    form.edit(Action::Insert('a'));
    form.edit(Action::Insert('\n'));
    form.focused = Some(FormField::Command);
    for c in "set -e\nmake".chars() {
        form.edit(Action::Insert(c));
    }
    form.focused = Some(FormField::Description);
    form.edit(Action::Insert('\n'));

    assert_eq!(form.name.text, "a");
    assert_eq!(form.command.text, "set -e\nmake");
    assert_eq!(form.description.text, "\n");
}

#[test]
fn the_details_keep_vibes_notes_apart_from_the_file_values() {
    let mut guard = hook("guard", "pre_tool");
    guard.strict = true;
    guard.r#match = Some("bash".to_owned());
    let file = file("project", "/srv/repo/.vibe/hooks.toml", true, vec![]);

    let details: Vec<(&str, String, String)> = rows::details(&file, &guard)
        .into_iter()
        .map(|d| (d.label, d.value, d.note))
        .filter(|(label, ..)| ["Match", "Timeout", "Strict"].contains(label))
        .collect();

    assert_eq!(
        details,
        vec![
            (
                "Match",
                "bash".to_owned(),
                "compared with the tool's name".to_owned()
            ),
            ("Timeout", String::new(), "60s, the default".to_owned()),
            ("Strict", "yes".to_owned(), "a failure blocks".to_owned()),
        ]
    );
}

#[test]
fn a_reread_after_the_browser_closed_leaves_it_closed() {
    let mut app = opened(listed());
    vibe_rs::hooks::close(&mut app);

    apply_event(&mut app, Event::Reread(Ok(listed())));

    assert!(!app.hooks.open);
}

#[test]
fn the_events_are_the_loaders() {
    use std::collections::BTreeSet;
    use vibe_rs::hooks::kinds::{strict_kinds, KINDS};
    let models = include_str!("../../../core/hooks/models.py");
    let section = |start: &str, end: &str| -> BTreeSet<String> {
        let body = &models[models.find(start).unwrap()..];
        let body = &body[..body.find(end).unwrap()];
        body.lines()
            .filter_map(|line| line.trim().strip_prefix("HookType."))
            .chain(
                body.lines()
                    .filter_map(|line| line.trim().strip_suffix(" = auto()")),
            )
            .map(|name| name.trim_end_matches(',').to_lowercase())
            .collect()
    };
    let kinds: BTreeSet<String> = KINDS.iter().map(|k| k.name.to_owned()).collect();
    let strict: BTreeSet<String> = strict_kinds().iter().map(|k| (*k).to_owned()).collect();
    assert_eq!(kinds, section("class HookType(StrEnum):", "\n\n\n"));
    assert_eq!(strict, section("STRICT_HOOK_TYPES = frozenset({", "})"));
}

#[test]
fn a_hook_of_an_unknown_event_is_not_opened_in_the_form() {
    assert!(Form::editing(0, &hook("later", "post_compact")).is_none());
}

#[test]
fn a_form_waits_for_its_save_before_esc_or_a_new_form() {
    use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
    use vibe_rs::hooks::handle_key;
    use vibe_rs::server::Client;

    let mut app = opened(listed());
    let client = std::sync::Arc::new(Client::stub());
    app.hooks.form = Some(Form::new(&app.hooks.hooks, 1));
    app.hooks.saving = true;

    handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Esc, KeyModifiers::NONE),
    );
    assert!(app.hooks.form.is_some());

    app.hooks.form = None;
    handle_key(
        &mut app,
        &client,
        KeyEvent::new(KeyCode::Char('n'), KeyModifiers::NONE),
    );
    assert!(app.hooks.form.is_none());
}

#[test]
fn a_file_with_no_hook_that_loads_can_still_be_opened() {
    use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
    use vibe_rs::hooks::handle_key;
    use vibe_rs::server::Client;

    let mut broken = file("project", "/srv/repo/.vibe/hooks.toml", false, vec![]);
    broken.exists = true;
    broken.problem = Some("The file is not valid TOML.".to_owned());
    let mut app = opened(HooksList {
        files: vec![broken],
        untrusted_project_file: None,
    });

    assert_eq!(
        rows::rows(&app.hooks).get(app.hooks.list.selected()),
        Some(&Row::Problem(0))
    );
    assert_eq!(keys(&app), vec!["↑↓/jk", "Enter/o", "/", "Esc"]);

    let client = std::sync::Arc::new(Client::stub());
    for code in [KeyCode::Char('o'), KeyCode::Enter] {
        app.external_editor_file = None;
        handle_key(&mut app, &client, KeyEvent::new(code, KeyModifiers::NONE));
        assert_eq!(
            app.external_editor_file.as_deref(),
            Some(std::path::Path::new("/srv/repo/.vibe/hooks.toml"))
        );
    }
}
