//! `/skills` sends one analytics event per change once answered, and records the Shared tab, skill pages and update notices as they are seen; never a skill's name.

use std::time::Duration;

use crossterm::event::KeyCode;
use serde_json::{json, Value};
use tokio::sync::mpsc;
use vibe_rs::app::App;
use vibe_rs::commands::CommandEvent;
use vibe_rs::server::{InstalledSkills, SkillCatalog, SkillChange, SkillScope, SkillUpdate};
use vibe_rs::skills_browser::model::Choice;
use vibe_rs::skills_browser::page::Property;
use vibe_rs::skills_browser::picker::PickerRow;
use vibe_rs::skills_browser::tracking::{Origin, Tracked};
use vibe_rs::skills_browser::{self, Event, Failure, Outcome};
use vibe_rs::telemetry::{self, event, TelemetryEvent};

use crate::skills_browser_support::{
    catalog, catalog_row, highlight, highlight_pick, highlight_row, installed_row, open_page,
    opened, pin, pins, press, registry, registry_on, search, session, shared, versions,
};
use crate::support::stub;

fn with_telemetry(app: &mut App) -> mpsc::Receiver<TelemetryEvent> {
    let (tx, rx) = mpsc::channel(telemetry::TELEMETRY_CHANNEL_CAP);
    app.telemetry_tx = Some(tx);
    rx
}

fn recorded(rx: &mut mpsc::Receiver<TelemetryEvent>) -> Vec<(&'static str, Value)> {
    std::iter::from_fn(|| rx.try_recv().ok())
        .map(|event| (event.name, json!(event.properties)))
        .collect()
}

fn recorded_as(rx: &mut mpsc::Receiver<TelemetryEvent>, name: &str) -> Vec<Value> {
    recorded(rx)
        .into_iter()
        .filter(|(recorded, _)| *recorded == name)
        .map(|(_, properties)| properties)
        .collect()
}

/// Apply the browser's answers as the event loop would, up to the change's.
async fn answered(app: &mut App, commands: &mut mpsc::Receiver<CommandEvent>) {
    loop {
        let wait = tokio::time::timeout(Duration::from_secs(5), commands.recv());
        let Some(CommandEvent::Skills(event)) = wait.await.unwrap() else {
            panic!("the browser answers as Skills events");
        };
        let change = matches!(*event, Event::Changed { .. });
        skills_browser::apply_event(app, &stub(), *event);
        if change {
            return;
        }
    }
}

/// The local skill `lint` with its `SKILL.md`; `linked` when its folder is a link.
fn local(linked: bool) -> Value {
    let mut value = pin("lint", "local", "project");
    value["path"] = json!("/repo/.vibe/skills/lint/SKILL.md");
    value["linked"] = json!(linked);
    value
}

fn answering(app: &mut App) -> mpsc::Receiver<CommandEvent> {
    let (tx, commands) = mpsc::channel(8);
    app.command_tx = Some(tx);
    commands
}

#[tokio::test]
async fn turning_a_local_skill_off_records_it_disabled_with_its_source_alone() {
    let mut app = opened(vec![pin("lint", "local", "global")], None);
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    press(&mut app, &client, KeyCode::Char(' '));
    answered(&mut app, &mut commands).await;
    let expected = json!({
        "is_enabled": false,
        "skill_source": "local",
        "from": "list",
        "is_pending": false,
        "status": "success",
    });
    assert_eq!(recorded(&mut events), [(event::SKILL_TOGGLED, expected)]);
}

#[tokio::test]
async fn a_toggle_from_a_server_that_names_no_source_sends_none() {
    let mut app = opened(vec![pin("lint", "", "global")], None);
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    press(&mut app, &client, KeyCode::Char(' '));
    answered(&mut app, &mut commands).await;
    let expected = json!({
        "is_enabled": false,
        "from": "list",
        "is_pending": false,
        "status": "success",
    });
    assert_eq!(recorded(&mut events), [(event::SKILL_TOGGLED, expected)]);
}

#[tokio::test]
async fn removing_a_shared_skill_records_the_scopes_it_left() {
    let mut app = opened(vec![registry("deploy", "global", 2, None)], None);
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    press(&mut app, &client, KeyCode::Char('r'));
    answered(&mut app, &mut commands).await;
    let expected = json!({
        "skill_source": "registry",
        "skill_id": "id-deploy",
        "scopes": ["global"],
        "from": "list",
        "is_pending": false,
        "status": "success",
    });
    assert_eq!(recorded(&mut events), [(event::SKILL_REMOVED, expected)]);
}

#[tokio::test]
async fn removing_a_shared_skill_from_its_page_records_the_page() {
    let mut app = opened(vec![registry("deploy", "global", 2, None)], Some(shared()));
    open_page(&mut app, installed_row("deploy"));
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    press(&mut app, &client, KeyCode::Char('r'));
    answered(&mut app, &mut commands).await;
    let removed = recorded_as(&mut events, event::SKILL_REMOVED);
    assert_eq!(removed.len(), 1);
    assert_eq!(removed[0]["from"], json!("page"));
}

#[tokio::test]
async fn adding_a_shared_skill_from_the_list_records_the_list() {
    let mut app = opened(Vec::new(), Some(shared()));
    highlight(&mut app, &catalog_row("id-zeta"));
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    press(&mut app, &client, KeyCode::Char('a'));
    answered(&mut app, &mut commands).await;
    let imported = recorded_as(&mut events, event::SKILL_IMPORTED);
    assert_eq!(imported.len(), 1);
    assert_eq!(imported[0]["from"], json!("list"));
    assert_eq!(imported[0]["skill_id"], json!("id-zeta"));
}

#[tokio::test]
async fn deleting_a_local_skill_records_whether_its_folder_was_a_link() {
    let mut app = opened(vec![local(true)], None);
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    press(&mut app, &client, KeyCode::Char('x'));
    press(&mut app, &client, KeyCode::Tab);
    press(&mut app, &client, KeyCode::Enter);
    answered(&mut app, &mut commands).await;
    let expected = json!({
        "skill_source": "local",
        "is_linked": true,
        "from": "list",
        "is_pending": false,
        "status": "success",
    });
    assert_eq!(recorded(&mut events), [(event::SKILL_DELETED, expected)]);
}

#[test]
fn a_change_a_running_turn_holds_records_it_pending() {
    let mut app = opened(Vec::new(), None);
    let mut events = with_telemetry(&mut app);
    let parked = Event::Changed {
        tracked: Some(Tracked::deleted(false)),
        outcome: Outcome {
            answer: Some(json!({"status": "pending"})),
            error: None,
        },
        installed: Ok(InstalledSkills::default()),
    };
    skills_browser::apply_event(&mut app, &stub(), parked);
    let expected = json!({
        "skill_source": "local",
        "is_linked": false,
        "is_pending": true,
        "status": "success",
    });
    assert_eq!(recorded(&mut events), [(event::SKILL_DELETED, expected)]);
}

#[test]
fn e_records_a_local_skill_opened_in_the_editor_and_nothing_for_a_shared_one() {
    let client = stub();
    let shared_pin = registry("zed", "global", 2, None);
    let mut app = opened(vec![local(false), shared_pin], None);
    let mut events = with_telemetry(&mut app);
    press(&mut app, &client, KeyCode::Char('e'));
    press(&mut app, &client, KeyCode::Char('j'));
    press(&mut app, &client, KeyCode::Char('e'));
    let expected = json!({"skill_source": "local"});
    assert_eq!(recorded(&mut events), [(event::SKILL_OPENED, expected)]);
}

#[test]
fn n_records_the_skill_creator_started() {
    let mut app = opened(Vec::new(), None);
    let mut events = with_telemetry(&mut app);
    press(&mut app, &stub(), KeyCode::Char('n'));
    assert_eq!(
        recorded(&mut events),
        [(event::SKILL_CREATION_STARTED, json!({}))]
    );
}

#[test]
fn n_that_keeps_a_draft_records_nothing() {
    let mut app = opened(Vec::new(), None);
    let mut events = with_telemetry(&mut app);
    app.chat_input.load_full_text("half a message".into());
    press(&mut app, &stub(), KeyCode::Char('n'));
    assert_eq!(recorded(&mut events), []);
}

#[tokio::test]
async fn an_import_records_whom_the_owner_shares_the_skill_with() {
    let mut app = opened(Vec::new(), Some(shared()));
    open_page(&mut app, catalog_row("id-zeta"));
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    highlight_row(&mut app, Property::Install);
    press(&mut app, &client, KeyCode::Enter);
    answered(&mut app, &mut commands).await;
    let expected = json!({
        "skill_source": "registry",
        "skill_id": "id-zeta",
        "sharing_scope": "workspace",
        "scopes": ["global"],
        "pins": {"global": "alias"},
        "from": "page",
        "is_pending": false,
        "status": "success",
    });
    assert_eq!(recorded_as(&mut events, event::SKILL_IMPORTED), [expected]);
}

#[test]
fn an_import_that_fails_after_its_first_scope_records_the_scope_that_landed_and_the_error_type() {
    let mut app = opened(Vec::new(), None);
    let mut events = with_telemetry(&mut app);
    let import = |version, alias: Option<&str>, scope| SkillChange::Import {
        skill_id: "id-deploy".to_owned(),
        version,
        alias: alias.map(str::to_owned),
        scope,
    };
    let changes = [
        import(None, Some("latest"), SkillScope::Global),
        import(Some(3), None, SkillScope::Project),
    ];
    let tracked = Tracked::imported("id-deploy", None).sent(&changes, Origin::Page);
    let failed = Event::Changed {
        tracked: Some(tracked),
        outcome: Outcome {
            answer: None,
            error: Some(Failure {
                landed: 1,
                ..Failure::new("timeout", "skills/import timed out")
            }),
        },
        installed: Ok(InstalledSkills::default()),
    };
    skills_browser::apply_event(&mut app, &stub(), failed);
    let expected = json!({
        "skill_source": "registry",
        "skill_id": "id-deploy",
        "scopes": ["global", "project"],
        "pins": {"global": "alias", "project": "version"},
        "landed_scopes": ["global"],
        "from": "page",
        "is_pending": false,
        "status": "error",
        "error_type": "timeout",
    });
    assert_eq!(recorded(&mut events), [(event::SKILL_IMPORTED, expected)]);
}

#[tokio::test]
async fn moving_a_pin_records_the_pin_it_left_and_whether_it_reached_the_newest_version() {
    let mut app = opened(vec![registry("deploy", "project", 2, None)], Some(shared()));
    open_page(&mut app, installed_row("deploy"));
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    highlight_row(&mut app, Property::Scope(SkillScope::Project));
    press(&mut app, &client, KeyCode::Enter);
    highlight_pick(&mut app, &PickerRow::Pick(Choice::Version(3)));
    press(&mut app, &client, KeyCode::Enter);
    answered(&mut app, &mut commands).await;
    let expected = json!({
        "skill_source": "registry",
        "skill_id": "id-deploy",
        "scopes": ["project"],
        "pins": {"project": "version"},
        "previous_pin": "version",
        "is_newest_version": true,
        "from": "page",
        "is_pending": false,
        "status": "success",
    });
    assert_eq!(recorded_as(&mut events, event::SKILL_UPDATED), [expected]);
}

#[tokio::test]
async fn choosing_the_pin_a_scope_already_holds_records_nothing() {
    let mut app = opened(vec![registry("deploy", "project", 2, None)], Some(shared()));
    open_page(&mut app, installed_row("deploy"));
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    highlight_row(&mut app, Property::Scope(SkillScope::Project));
    press(&mut app, &client, KeyCode::Enter);
    highlight_pick(&mut app, &PickerRow::Pick(Choice::Version(2)));
    press(&mut app, &client, KeyCode::Enter);
    answered(&mut app, &mut commands).await;
    assert_eq!(recorded(&mut events), []);
}

#[tokio::test]
async fn pinning_an_added_skill_into_a_scope_it_had_no_pin_in_records_an_import_there() {
    let mut app = opened(vec![registry("zeta", "global", 2, None)], Some(shared()));
    open_page(&mut app, installed_row("zeta"));
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let mut commands = answering(&mut app);
    highlight_row(&mut app, Property::Scope(SkillScope::Project));
    press(&mut app, &client, KeyCode::Enter);
    highlight_pick(&mut app, &PickerRow::Pick(Choice::Version(3)));
    press(&mut app, &client, KeyCode::Enter);
    answered(&mut app, &mut commands).await;
    let expected = json!({
        "skill_source": "registry",
        "skill_id": "id-zeta",
        "sharing_scope": "workspace",
        "scopes": ["project"],
        "pins": {"project": "version"},
        "from": "page",
        "is_pending": false,
        "status": "success",
    });
    assert_eq!(recorded_as(&mut events, event::SKILL_IMPORTED), [expected]);
    assert_eq!(
        recorded_as(&mut events, event::SKILL_UPDATED),
        Vec::<Value>::new()
    );
}

#[tokio::test]
async fn a_page_records_the_search_it_was_asked_from_even_if_the_search_is_cleared_while_it_loads()
{
    let mut app = opened(Vec::new(), Some(shared()));
    let mut events = with_telemetry(&mut app);
    let (client, _frames) = session(&mut app);
    let _commands = answering(&mut app);
    press(&mut app, &client, KeyCode::Tab);
    press(&mut app, &client, KeyCode::Char('/'));
    search(&mut app, &client, "zeta");
    press(&mut app, &client, KeyCode::Enter);
    press(&mut app, &client, KeyCode::Esc);
    assert!(
        app.skills_browser.search.query.is_empty(),
        "Esc cleared the search"
    );
    let versions = Event::Page {
        row: catalog_row("id-zeta"),
        versions: Ok(versions()),
    };
    skills_browser::apply_event(&mut app, &client, versions);
    let viewed = recorded_as(&mut events, event::SKILL_VIEWED);
    assert_eq!(viewed.len(), 1);
    assert_eq!(viewed[0]["has_search_query"], json!(true));
}

#[test]
fn a_local_skill_page_records_its_source_and_the_tab_it_was_opened_from() {
    let client = stub();
    let mut app = opened(vec![pin("lint", "local", "global")], None);
    let mut events = with_telemetry(&mut app);
    press(&mut app, &client, KeyCode::Enter);
    let expected = json!({"skill_source": "local", "tab": "my_skills", "has_search_query": false});
    assert_eq!(recorded(&mut events), [(event::SKILL_VIEWED, expected)]);
}

#[test]
fn a_blank_search_keeps_every_skill_so_a_page_records_no_search() {
    let client = stub();
    let mut app = opened(vec![pin("lint", "local", "global")], None);
    let mut events = with_telemetry(&mut app);
    press(&mut app, &client, KeyCode::Char('/'));
    search(&mut app, &client, "  ");
    press(&mut app, &client, KeyCode::Enter);
    let expected = json!({"skill_source": "local", "tab": "my_skills", "has_search_query": false});
    assert_eq!(recorded(&mut events), [(event::SKILL_VIEWED, expected)]);
}

#[test]
fn a_shared_skill_page_found_by_search_records_it_and_whether_it_is_in_my_skills() {
    let client = stub();
    let mut app = opened(Vec::new(), Some(shared()));
    let mut events = with_telemetry(&mut app);
    press(&mut app, &client, KeyCode::Tab);
    press(&mut app, &client, KeyCode::Char('/'));
    search(&mut app, &client, "zeta");
    open_page(&mut app, catalog_row("id-zeta"));
    let expected = json!({
        "skill_source": "registry",
        "skill_id": "id-zeta",
        "sharing_scope": "workspace",
        "is_imported": false,
        "tab": "shared",
        "has_search_query": true,
    });
    assert_eq!(recorded_as(&mut events, event::SKILL_VIEWED), [expected]);
}

#[test]
fn the_shared_tab_records_one_look_per_opening_once_its_catalog_answers() {
    let client = stub();
    let mut app = App::default();
    registry_on(&mut app);
    let mut events = with_telemetry(&mut app);
    let installed = Event::Opened(Ok(pins(vec![registry("deploy", "global", 2, None)]).into()));
    skills_browser::apply_event(&mut app, &client, installed);
    press(&mut app, &client, KeyCode::Tab);
    assert_eq!(
        recorded(&mut events),
        [],
        "nothing before the catalog answers"
    );
    let generation = app.skills_browser.generation;
    let answer = Event::Catalog {
        generation,
        catalog: shared(),
    };
    skills_browser::apply_event(&mut app, &client, answer);
    press(&mut app, &client, KeyCode::Tab);
    press(&mut app, &client, KeyCode::Tab);
    let expected = json!({"nb_skills": 3, "nb_imported": 1, "status": "success"});
    assert_eq!(
        recorded(&mut events),
        [(event::SKILL_CATALOG_VIEWED, expected.clone())]
    );
    press(&mut app, &client, KeyCode::Esc);
    skills_browser::apply_event(&mut app, &client, installed_again());
    let generation = app.skills_browser.generation;
    let again = Event::Catalog {
        generation,
        catalog: shared(),
    };
    skills_browser::apply_event(&mut app, &client, again);
    press(&mut app, &client, KeyCode::Tab);
    assert_eq!(
        recorded(&mut events),
        [(event::SKILL_CATALOG_VIEWED, expected)],
        "the next opening looks again"
    );
}

fn installed_again() -> Event {
    Event::Opened(Ok(pins(vec![registry("deploy", "global", 2, None)]).into()))
}

#[test]
fn the_shared_tab_counts_only_the_skills_it_lists_so_a_project_pin_takes_its_skill_out() {
    let installed = vec![
        registry("deploy", "global", 2, None),
        registry("zeta", "project", 2, None),
    ];
    let looks = shared_tab_looks(installed, shared());
    let expected = json!({"nb_skills": 2, "nb_imported": 1, "status": "success"});
    assert_eq!(looks, [expected]);
}

#[test]
fn without_a_project_a_global_pin_takes_its_skill_out_of_the_shared_tab_count() {
    let without_project = catalog(json!({
        "skills": [
            {"name": "deploy", "skillId": "id-deploy", "description": "Ship it", "latestVersion": 4},
            {"name": "Alpha", "skillId": "id-alpha", "description": "Lint helper", "latestVersion": 1},
        ],
        "loaded": true,
        "projectAvailable": false,
    }));
    let looks = shared_tab_looks(vec![registry("deploy", "global", 2, None)], without_project);
    let expected = json!({"nb_skills": 1, "nb_imported": 0, "status": "success"});
    assert_eq!(looks, [expected]);
}

fn shared_tab_looks(installed: Vec<Value>, answer: SkillCatalog) -> Vec<Value> {
    let client = stub();
    let mut app = App::default();
    registry_on(&mut app);
    let mut events = with_telemetry(&mut app);
    let opened = Event::Opened(Ok(pins(installed).into()));
    skills_browser::apply_event(&mut app, &client, opened);
    press(&mut app, &client, KeyCode::Tab);
    let generation = app.skills_browser.generation;
    let catalog = Event::Catalog {
        generation,
        catalog: answer,
    };
    skills_browser::apply_event(&mut app, &client, catalog);
    recorded_as(&mut events, event::SKILL_CATALOG_VIEWED)
}

#[test]
fn a_shared_tab_that_needs_a_sign_in_records_why_it_lists_nothing() {
    let client = stub();
    let signed_out = catalog(json!({"loaded": true, "authenticated": false}));
    let mut app = opened(Vec::new(), Some(signed_out));
    let mut events = with_telemetry(&mut app);
    press(&mut app, &client, KeyCode::Tab);
    let expected = json!({
        "nb_skills": 0,
        "nb_imported": 0,
        "status": "error",
        "error_type": "unauthenticated",
    });
    assert_eq!(
        recorded(&mut events),
        [(event::SKILL_CATALOG_VIEWED, expected)]
    );
}

#[test]
fn a_shared_tab_whose_catalog_request_failed_records_it_unavailable() {
    let looks = shared_tab_looks(Vec::new(), SkillCatalog::default());
    let expected = json!({
        "nb_skills": 0,
        "nb_imported": 0,
        "status": "error",
        "error_type": "unavailable",
    });
    assert_eq!(looks, [expected]);
}

#[test]
fn the_update_notice_records_how_many_pinned_skills_have_a_newer_version() {
    let mut app = App::default();
    let mut events = with_telemetry(&mut app);
    let updates: Vec<SkillUpdate> =
        serde_json::from_value(json!([{"name": "deploy"}, {"name": "review"}])).unwrap();
    skills_browser::apply_event(&mut app, &stub(), Event::Updates(Ok(updates)));
    assert_eq!(
        recorded(&mut events),
        [(event::SKILL_UPDATE_NOTICE_RENDERED, json!({"nb_skills": 2}))]
    );
}
