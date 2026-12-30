//! A slash command submitted during `Status::Starting` is deferred, named on
//! the queue header, and replayed once `apply_ready` settles.

use crossterm::event::KeyCode;
use ratatui::style::Modifier;
use tokio::sync::mpsc;

use vibe_rs::app::{App, Status};
use vibe_rs::commands::submission;
use vibe_rs::commands::CommandEvent;
use vibe_rs::{completion_manager, config};

use crate::feedback_support::notice_text;
use crate::support::{ctrl, press, redraw, render, rows, send_key, stub, with_status};

/// Every slash command submitted while starting, side-channel ones too, is held in `pending_command` before classification instead of firing RPCs against an unready session.
#[tokio::test]
async fn slash_commands_during_starting_are_deferred() {
    for command in ["/whoami", "/help"] {
        let mut app = with_status(Status::Starting);
        app.chat_input.load_full_text(command.to_owned());
        let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);

        submission::submit(&mut app, &stub(), &config_tx);

        assert_eq!(
            vibe_rs::commands::waiting::next_command(&app),
            Some(command),
            "{command}"
        );
        assert!(
            app.chat_input.input.is_empty(),
            "{command}: input should be cleared"
        );
    }
}

#[tokio::test]
async fn sandbox_waits_for_the_flag_before_opening_permissions() {
    use vibe_rs::commands::waiting;

    for enabled in [true, false] {
        let mut app = with_status(Status::Starting);
        let (tx, _rx) = mpsc::channel(1);
        let client = stub();
        app.chat_input.load_full_text("/sandbox".to_owned());
        submission::submit(&mut app, &client, &tx);
        assert_eq!(waiting::next_command(&app), Some("/sandbox"));

        app.config_screen.sandbox_available = enabled;
        app.session.status = Status::Ready;
        assert!(waiting::flush(&mut app, &client, &tx));
        assert_eq!(app.config_screen.open, enabled);
        assert_eq!(notice_text(&app).is_some(), !enabled);
    }
}

/// `/exit` while starting quits at once, as Ctrl+C does, instead of waiting for the session.
#[tokio::test]
async fn exit_while_starting_quits_at_once() {
    for typed in ["/exit", "quit"] {
        let mut app = with_status(Status::Starting);
        app.chat_input.load_full_text(typed.to_owned());
        let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);

        let exit = submission::submit(&mut app, &stub(), &config_tx);

        assert!(exit, "{typed} should quit while starting");
        assert!(
            vibe_rs::commands::waiting::next_command(&app).is_none(),
            "{typed}"
        );
    }
}

/// Commands typed while starting all wait, and run in the order they were typed once Vibe has started.
#[tokio::test]
async fn commands_typed_while_starting_run_in_order() {
    use vibe_rs::commands::waiting::{self, Waiting};
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();

    app.chat_input.load_full_text("/help".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("/config".to_owned());
    submission::submit(&mut app, &client, &config_tx);

    let typed = [
        Waiting::Command("/help".into()),
        Waiting::Command("/config".into()),
    ];
    assert!(app.waiting.iter().eq(typed.iter()));
    app.session.status = Status::Ready;
    assert!(waiting::flush(&mut app, &client, &config_tx));
    assert!(app.waiting.is_empty());
    assert!(!app.view.transcript.is_empty(), "/help ran");
    assert!(app.config_screen.open, "then /config");
}

/// The queue header rows on a 120-column terminal, trailing blanks trimmed.
fn header_rows(app: &mut App) -> Vec<String> {
    header_rows_of(&rows(&render(120, 24, |frame| app.draw(frame))))
}

fn header_rows_of(rows: &[String]) -> Vec<String> {
    rows.iter()
        .filter(|row| row.contains("» "))
        .map(|row| row.trim_end().to_owned())
        .collect()
}

/// A command waiting alone gets its own header, naming the word typed, for as long as it waits.
#[tokio::test]
async fn a_command_deferred_alone_waits_under_its_own_header() {
    for (typed, header) in [
        ("/model", "» Waiting — /model runs once Vibe has started"),
        ("/new seed", "» Waiting — /new runs once Vibe has started"),
    ] {
        let mut app = with_status(Status::Starting);
        let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
        app.chat_input.load_full_text(typed.to_owned());
        submission::submit(&mut app, &stub(), &config_tx);

        let headers = header_rows(&mut app);
        assert_eq!(headers.len(), 1, "{typed}: {headers:?}");
        assert!(headers[0].starts_with(header), "{typed}: {headers:?}");
        assert!(headers[0].ends_with("· Esc to cancel it"), "{headers:?}");
    }
}

/// The header paints the command in the text color, undimmed, and the rest of its note muted.
#[tokio::test]
async fn the_header_paints_the_command_as_text() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    app.chat_input.load_full_text("/model".to_owned());
    submission::submit(&mut app, &stub(), &config_tx);

    let buffer = render(120, 24, |frame| app.draw(frame));
    let rows = rows(&buffer);
    let y = rows
        .iter()
        .position(|row| row.contains("» Waiting"))
        .unwrap();
    let at = |word: &str| {
        let row = &rows[y];
        let column = row[..row.find(word).unwrap()].chars().count();
        buffer[(u16::try_from(column).unwrap(), u16::try_from(y).unwrap())].style()
    };

    let command = at("/model");
    assert_eq!(command.fg, Some(vibe_rs::ui::theme::foreground()));
    assert!(!command.add_modifier.contains(Modifier::DIM));
    assert_ne!(
        at("runs").fg,
        command.fg,
        "the rest of the note stays muted"
    );
}

/// Behind queued prompts, a side-channel command sits on their `Queued` header and runs once Vibe has started: it does not wait for their turns.
#[tokio::test]
async fn a_side_channel_command_behind_queued_prompts_runs_once_started() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();
    app.chat_input.load_full_text("hello".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("/model".to_owned());
    submission::submit(&mut app, &client, &config_tx);

    let headers = header_rows(&mut app);
    assert_eq!(
        headers,
        ["» Queued — /model runs once Vibe has started · Esc to cancel it · Ctrl+C to cancel last queued message"],
    );
    // On 80 columns Ctrl+C gives way first: the header stays one row and keeps the command and its Esc.
    let narrow = header_rows_of(&rows(&redraw(&mut app)));
    assert_eq!(
        narrow,
        ["» Queued — /model runs once Vibe has started · Esc to cancel it"]
    );
}

/// A command that needs an idle session waits for the turns of the prompts queued before it.
#[tokio::test]
async fn a_busy_only_command_behind_queued_prompts_waits_for_them() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();
    app.chat_input.load_full_text("hello".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("/clear".to_owned());
    submission::submit(&mut app, &client, &config_tx);

    let headers = header_rows(&mut app);
    assert_eq!(
        headers,
        ["» Queued — /clear runs after these, once Vibe has started · Esc to cancel it · Ctrl+C to cancel last queued message"],
    );
}

/// The positional `vibe <prompt>` starts a turn first, and a command that needs an idle session waits for it.
#[tokio::test]
async fn a_busy_only_command_behind_the_positional_prompt_waits_for_it() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    app.session.initial_prompt = Some("fix the build".to_owned());
    app.chat_input.load_full_text("/clear".to_owned());
    submission::submit(&mut app, &stub(), &config_tx);

    let headers = header_rows(&mut app);
    assert_eq!(
        headers,
        ["» Waiting — /clear runs after your prompt, once Vibe has started · Esc to cancel it"],
    );
}

/// The startup page holds queued prompts, so the deferred command replays before them and the header does not say it runs after them.
#[tokio::test]
async fn prompts_held_by_the_startup_page_do_not_run_before_the_command() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();
    app.session.startup_resume = vibe_rs::cli::StartupResume::Picker;
    app.session.initial_prompt = Some("fix the build".to_owned());
    app.chat_input.load_full_text("hello".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("/model".to_owned());
    submission::submit(&mut app, &client, &config_tx);

    let headers = header_rows(&mut app);
    assert_eq!(
        headers,
        ["» Queued — /model runs once Vibe has started · Esc to cancel it · Ctrl+C to cancel last queued message"],
    );
}

/// The startup page holds the positional prompt too, so a command that needs an idle session does not say it runs after it.
#[tokio::test]
async fn a_positional_prompt_held_by_the_startup_page_does_not_run_before_the_command() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    app.session.startup_resume = vibe_rs::cli::StartupResume::Picker;
    app.session.initial_prompt = Some("fix the build".to_owned());
    app.chat_input.load_full_text("/clear".to_owned());
    submission::submit(&mut app, &stub(), &config_tx);

    assert_eq!(
        header_rows(&mut app),
        ["» Waiting — /clear runs once Vibe has started · Esc to cancel it"],
    );
}

/// A transcript one row tall shows the waiting header row, not the gap above it, and paints nothing outside its area.
#[tokio::test]
async fn a_one_row_transcript_keeps_the_waiting_header_row() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    app.chat_input.load_full_text("/model".to_owned());
    submission::submit(&mut app, &stub(), &config_tx);

    let buffer = render(120, 3, |frame| {
        let area = ratatui::layout::Rect {
            y: 1,
            height: 1,
            ..frame.area()
        };
        vibe_rs::ui::transcript::draw(&mut app, frame, area, 0);
    });
    let rows = rows(&buffer);
    assert!(
        rows[1].starts_with("» Waiting — /model runs once Vibe has started"),
        "{rows:?}"
    );
    assert_eq!(rows[0].trim(), "", "{rows:?}");
}

/// Without a deferred command the queue header keeps its plain label.
#[tokio::test]
async fn queued_prompts_alone_keep_the_plain_header() {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    app.chat_input.load_full_text("hello".to_owned());
    submission::submit(&mut app, &stub(), &config_tx);

    let headers = header_rows(&mut app);
    assert_eq!(headers, ["» Queued — Ctrl+C to cancel last queued message"]);
}

/// Deferred `/model` behind a queued `hello`, the order of the reported case.
fn command_behind_a_queued_prompt() -> App {
    let mut app = with_status(Status::Starting);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();
    app.chat_input.load_full_text("hello".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app.chat_input.load_full_text("/model".to_owned());
    submission::submit(&mut app, &client, &config_tx);
    app
}

/// Ctrl+C keeps to what its hint names, the last queued message, and leaves the deferred command waiting.
#[tokio::test]
async fn ctrl_c_cancels_the_queued_message_not_the_command() {
    let mut app = command_behind_a_queued_prompt();

    send_key(&mut app, ctrl('c'));

    assert!(app.queue.items.is_empty(), "the queued prompt goes");
    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/model")
    );
    assert_eq!(
        header_rows(&mut app),
        ["» Waiting — /model runs once Vibe has started · Esc to cancel it"]
    );
}

/// Esc cancels the deferred command its hint names, and leaves the queued message.
#[tokio::test]
async fn esc_cancels_the_waiting_command() {
    let mut app = command_behind_a_queued_prompt();

    press(&mut app, KeyCode::Esc);

    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
    assert_eq!(app.queue.items.len(), 1, "the queued prompt stays");
    assert_eq!(
        header_rows(&mut app),
        ["» Queued — Ctrl+C to cancel last queued message"]
    );
}

/// A failed start never replays the deferred command, so nothing goes on naming it.
#[test]
fn a_failed_start_drops_the_deferred_command() {
    let mut app = with_status(Status::Starting);
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/model".to_owned(),
        ));

    app.set_status(Status::Failed);

    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
}

/// A regular prompt (not a slash command) during `Starting` goes through the
/// message queue, not the pending-commands list.
#[tokio::test]
async fn regular_prompt_during_starting_is_not_deferred() {
    let mut app = with_status(Status::Starting);
    app.chat_input.input = "hello world".to_owned();
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);

    submission::submit(&mut app, &stub(), &config_tx);

    assert!(
        vibe_rs::commands::waiting::next_command(&app).is_none(),
        "prompts are not deferred"
    );
    assert!(!app.queue.is_empty(), "prompt should be queued");
}

/// Commands are not deferred when the session is already `Ready`.
#[tokio::test]
async fn command_during_ready_is_not_deferred() {
    let mut app = with_status(Status::Ready);
    app.chat_input.load_full_text("/help".to_owned());
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);

    submission::submit(&mut app, &stub(), &config_tx);

    assert!(
        vibe_rs::commands::waiting::next_command(&app).is_none(),
        "command should not be deferred when Ready"
    );
}

/// `flush_pending` actually executes the deferred command: `/help` adds its
/// output to the transcript, proving the replay path works end-to-end.
#[tokio::test]
async fn flush_pending_executes_deferred_help() {
    let mut app = with_status(Status::Ready);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);

    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/help".to_owned(),
        ));
    let before = app.view.transcript.revision();
    vibe_rs::commands::waiting::flush(&mut app, &stub(), &config_tx);

    assert!(
        vibe_rs::commands::waiting::next_command(&app).is_none(),
        "the pending command should be flushed"
    );
    assert!(
        app.view.transcript.revision() > before,
        "the deferred /help should have added entries to the transcript"
    );
}

/// A deferred RPC command replayed against a stub client fails gracefully: the
/// background read is dispatched and returns `None`, with no panic left behind.
#[tokio::test]
async fn flush_pending_replay_against_stub_does_not_panic() {
    let mut app = with_status(Status::Ready);
    app.session.session_id = Some("rs-test".to_owned());
    let (command_tx, mut command_rx) = mpsc::channel::<CommandEvent>(8);
    app.command_tx = Some(command_tx);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);

    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/whoami".to_owned(),
        ));
    vibe_rs::commands::waiting::flush(&mut app, &stub(), &config_tx);

    assert!(
        vibe_rs::commands::waiting::next_command(&app).is_none(),
        "the pending command should be flushed"
    );
    let answer = tokio::time::timeout(std::time::Duration::from_secs(5), command_rx.recv()).await;
    assert!(
        matches!(answer, Ok(Some(CommandEvent::Whoami { .. }))),
        "the deferred /whoami should dispatch its background identity read"
    );
}

fn generating() -> Status {
    Status::Generating {
        since: vibe_rs::clock::now(),
    }
}

/// `/config` typed during a turn waits for it instead of being refused, under a header that names it and its keys.
#[tokio::test]
async fn a_command_typed_during_a_turn_waits_for_it() {
    let mut app = with_status(generating());
    app.session.active_turn_id = Some("t-1".into());
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    app.chat_input.load_full_text("/config".to_owned());

    submission::submit(&mut app, &stub(), &config_tx);

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/config")
    );
    assert!(app.chat_input.input.is_empty());
    assert_eq!(notice_text(&app), None);
    assert_eq!(
        header_rows(&mut app),
        ["» Waiting — /config runs after this turn · Esc to cancel it · Tab to run it now"]
    );
}

/// The waiting command keeps waiting while the turn runs, then runs once it ends, leaving the draft typed since.
#[tokio::test]
async fn the_waiting_command_runs_once_the_turn_ends() {
    let mut app = with_status(generating());
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let client = stub();
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/config".to_owned(),
        ));
    app.chat_input.input = "unfinished thought".to_owned();

    assert!(!vibe_rs::commands::waiting::flush(
        &mut app, &client, &config_tx
    ));
    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/config")
    );

    app.session.status = Status::Ready;
    assert!(vibe_rs::commands::waiting::flush(
        &mut app, &client, &config_tx
    ));

    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
    assert!(app.config_screen.open);
    assert_eq!(app.chat_input.input, "unfinished thought");
}

/// An active goal starts its next turn by itself: the gap between its turns does not run the waiting command.
#[tokio::test]
async fn the_waiting_command_waits_for_an_active_goal() {
    let mut app = with_status(Status::Ready);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);
    let goal: vibe_rs::server::PublicGoal = serde_json::from_value(serde_json::json!({
        "goalId": "goal-1", "revision": 1, "objective": "Ship it", "status": "active",
    }))
    .unwrap();
    vibe_rs::goal::adopt(&mut app, Some(Box::new(goal)), true);
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/clear".to_owned(),
        ));

    assert!(!vibe_rs::commands::waiting::flush(
        &mut app,
        &stub(),
        &config_tx
    ));

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/clear")
    );
    let headers = header_rows(&mut app);
    assert!(
        headers[0].starts_with("» Waiting — /clear runs after the goal"),
        "{headers:?}"
    );
}

/// During a turn, Esc first cancels the waiting command; the next Esc interrupts the turn.
#[tokio::test]
async fn esc_cancels_the_waiting_command_before_the_turn() {
    let mut app = with_status(generating());
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/config".to_owned(),
        ));

    press(&mut app, KeyCode::Esc);
    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
    assert!(matches!(app.session.status, Status::Generating { .. }));

    press(&mut app, KeyCode::Esc);
    assert!(matches!(app.session.status, Status::Ready));
}

/// Tab interrupts the turn and runs the waiting command at once.
#[tokio::test]
async fn tab_interrupts_the_turn_and_runs_the_waiting_command() {
    let mut app = with_status(generating());
    app.session.active_turn_id = Some("t-1".into());
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/config".to_owned(),
        ));

    press(&mut app, KeyCode::Tab);

    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
    assert!(matches!(app.session.status, Status::Ready));
    assert!(app.config_screen.open);
}

/// Tab cannot run a command deferred while starting: there is no session yet.
#[tokio::test]
async fn tab_leaves_a_command_deferred_while_starting() {
    let mut app = with_status(Status::Starting);
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/config".to_owned(),
        ));

    press(&mut app, KeyCode::Tab);

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/config")
    );
}

/// Between a goal's turns the session looks idle, but Tab cannot run the command the goal holds, nor offer to.
#[tokio::test]
async fn tab_leaves_a_command_waiting_for_an_active_goal() {
    let mut app = with_status(Status::Ready);
    let goal: vibe_rs::server::PublicGoal = serde_json::from_value(serde_json::json!({
        "goalId": "goal-1", "revision": 1, "objective": "Ship it", "status": "active",
    }))
    .unwrap();
    vibe_rs::goal::adopt(&mut app, Some(Box::new(goal)), true);
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/clear".to_owned(),
        ));

    press(&mut app, KeyCode::Tab);

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/clear")
    );
    let headers = header_rows(&mut app);
    assert!(!headers[0].contains("Tab to run it now"), "{headers:?}");
}

/// A docked to-do panel takes Esc, so the header offers neither key, and Tab leaves the turn and the command alone.
#[tokio::test]
async fn tab_leaves_the_command_while_the_todo_panel_takes_esc() {
    let mut app = with_status(generating());
    app.waiting
        .push_back(vibe_rs::commands::waiting::Waiting::Command(
            "/config".to_owned(),
        ));
    app.todo_sidebar.open = true;
    app.todo_sidebar.visible = true;

    press(&mut app, KeyCode::Tab);

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&app),
        Some("/config")
    );
    assert!(matches!(app.session.status, Status::Generating { .. }));
    let headers = header_rows(&mut app);
    assert!(
        headers[0].starts_with("» Waiting — /config runs after this turn ")
            && !headers[0].contains("Esc")
            && !headers[0].contains("Tab"),
        "{headers:?}"
    );
}

/// `flush_pending` with nothing deferred keeps a dismissed completion popup
/// closed: a Ready event alone must not reset the user's completion state
/// (Bugbot: ready resets open completions).
#[tokio::test]
async fn flush_pending_without_commands_preserves_dismissed_completions() {
    let mut app = with_status(Status::Ready);
    let (config_tx, _config_rx) = mpsc::channel::<config::Loaded>(1);

    app.chat_input.load_full_text("/he".to_owned());
    completion_manager::input_changed(&mut app);
    assert!(completion_manager::is_open(&app), "popup should be open");
    assert!(completion_manager::dismiss(&mut app));
    assert!(
        !completion_manager::is_open(&app),
        "popup should be dismissed"
    );

    vibe_rs::commands::waiting::flush(&mut app, &stub(), &config_tx);

    assert!(
        !completion_manager::is_open(&app),
        "a Ready with no deferred commands must not reopen the dismissed popup"
    );
    assert_eq!(app.chat_input.full_text(), "/he");
    assert!(vibe_rs::commands::waiting::next_command(&app).is_none());
}
