//! `@` file completion in `!` shell mode: raw paths, Enter submits unless the typed path names the entry.

use std::path::PathBuf;

use vibe_rs::app::App;
use vibe_rs::completion_manager;
use vibe_rs::dir_complete::{self, Entry, Listed, Listing, ReadKey};
use vibe_rs::input_modes::InputMode;
use vibe_rs::shell_syntax::ShellSyntax;
use vibe_rs::utils::startup_cache::StartupConfig;

fn typed(input: &str) -> App {
    let mut app = App::default();
    app.session.cwd = Some("/repo".into());
    app.session.startup_config = StartupConfig {
        enable_file_autocomplete: true,
        ..Default::default()
    };
    app.chat_input.mode = InputMode::Bash;
    app.session.shell_syntax = Some(ShellSyntax::Posix);
    app.chat_input.input = input.into();
    app.chat_input.cursor = input.len();
    completion_manager::input_changed(&mut app);
    app
}

fn land(app: &mut App, dir: &str, entries: &[(&str, bool)]) {
    let entries = entries
        .iter()
        .map(|(name, is_dir)| Entry {
            name: (*name).into(),
            is_dir: *is_dir,
        })
        .collect();
    dir_complete::apply_event(
        app,
        Listed {
            key: ReadKey::whole(&PathBuf::from(dir)),
            listing: Some(Listing {
                entries,
                truncated: false,
            }),
        },
    );
}

#[test]
fn accepting_a_file_inserts_its_raw_path() {
    let mut app = typed("cat @/opt/b");
    land(&mut app, "/opt/", &[("boot.log", false)]);
    assert!(completion_manager::accept(&mut app));
    assert_eq!(app.chat_input.input, "cat /opt/boot.log ");
    assert!(app
        .chat_input
        .mentions
        .spans(&app.chat_input.input)
        .is_empty());
}

#[test]
fn a_path_with_spaces_stays_quoted() {
    let mut app = typed("open @/Apps/M");
    land(&mut app, "/Apps/", &[("My App.app", false)]);
    assert!(completion_manager::accept(&mut app));
    assert_eq!(app.chat_input.input, "open '/Apps/My App.app' ");
}

#[test]
fn a_cmd_shell_gets_double_quotes() {
    let mut app = typed("type @/Apps/i");
    app.session.shell_syntax = Some(ShellSyntax::Cmd);
    land(&mut app, "/Apps/", &[("it's (1).txt", false)]);
    assert!(completion_manager::accept(&mut app));
    assert_eq!(app.chat_input.input, r#"type "\Apps\it's (1).txt" "#);
}

#[test]
fn a_quoted_home_path_keeps_the_tilde_outside_the_quotes() {
    let mut app = typed("cat @~/M");
    let home = dir_complete::resolve("~/", None).expect("home");
    land(
        &mut app,
        home.to_str().expect("utf-8"),
        &[("My Docs.md", false)],
    );
    assert!(completion_manager::accept(&mut app));
    assert_eq!(app.chat_input.input, "cat ~/'My Docs.md' ");
}

#[test]
fn tab_into_a_folder_keeps_browsing_then_the_file_lands_raw() {
    let mut app = typed("cat @/opt/b");
    land(&mut app, "/opt/", &[("bin", true)]);
    completion_manager::tab(&mut app);
    assert_eq!(app.chat_input.input, "cat @/opt/bin/");
    land(&mut app, "/opt/bin/", &[("tool", false)]);
    completion_manager::navigate(&mut app, true);
    assert!(completion_manager::accept(&mut app));
    assert_eq!(app.chat_input.input, "cat /opt/bin/tool ");
}

#[test]
fn enter_leaves_the_typed_argument_for_submission() {
    let mut app = typed("npm i @/opt/b");
    land(&mut app, "/opt/", &[("boot.log", false)]);
    assert!(completion_manager::is_open(&app));
    assert!(!completion_manager::active_is_mention(&app));
    assert!(!completion_manager::accept_on_enter(&mut app));
    assert_eq!(app.chat_input.input, "npm i @/opt/b");
}

#[test]
fn enter_takes_the_entry_the_arrows_picked() {
    let mut app = typed("cat @/opt/b");
    land(&mut app, "/opt/", &[("bin", true), ("boot.log", false)]);
    completion_manager::navigate(&mut app, true);
    assert!(completion_manager::accept_on_enter(&mut app));
    assert_eq!(app.chat_input.input, "cat /opt/boot.log ");
}

#[test]
fn enter_on_a_typed_folder_takes_its_raw_path() {
    let mut app = typed("cat @/opt/bin/");
    land(&mut app, "/opt/bin/", &[("tool", false)]);
    assert_eq!(app.completion.entries[0].label, "@/opt/bin/");
    assert!(completion_manager::accept_on_enter(&mut app));
    assert_eq!(app.chat_input.input, "cat /opt/bin/");
}
