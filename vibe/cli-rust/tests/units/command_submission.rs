//! Which submitted inputs exit, get refused while busy, or show a loading line, and what reaches the wire.

use crossterm::event::KeyCode;
use serde_json::Value;
use vibe_rs::app::{App, Status};
use vibe_rs::commands::{branch, submission, CommandEvent};
use vibe_rs::focus::Focus;
use vibe_rs::post_ready::AccountReads;
use vibe_rs::server::{HistoryEntry, MessageContent, RpcError};

use crate::feedback_support::notice_text;
use crate::support::wired::Wired;
use crate::support::{key, settle};

#[tokio::test]
async fn every_exit_alias_exits_without_starting_a_turn() {
    for alias in ["/exit", "exit", "quit", ":q", ":quit"] {
        let mut harness = Wired::ready();

        assert!(harness.submit(alias), "{alias:?} exits");

        assert!(harness.app.queue.is_empty(), "{alias:?} is not queued");
        assert!(matches!(harness.app.session.status, Status::Ready));
        assert_eq!(harness.sent_methods().await, Vec::<String>::new());
    }
}

#[tokio::test]
async fn the_fork_alias_branches_the_session_like_branch() {
    let mut harness = Wired::ready();

    assert!(!harness.submit("/fork"));

    let sent = harness.sent_methods().await;
    assert!(sent.contains(&"session/fork".to_owned()), "{sent:?}");
    let echoed = harness
        .app
        .view
        .transcript
        .lines()
        .any(|line| match line.entry {
            HistoryEntry::Message(message) => message.content.iter().any(|block| match block {
                MessageContent::Text { text } => text.contains("/fork"),
                _ => false,
            }),
            _ => false,
        });
    assert!(!echoed, "slash commands are not echoed");
}

#[tokio::test]
async fn branch_forks_at_once_while_busy_but_waits_for_a_running_job() {
    let busy_states: [fn(&mut App); 3] = [
        |app| {
            app.session.active_turn_id = Some("turn".into());
            app.session.status = Status::Generating {
                since: vibe_rs::clock::now(),
            };
        },
        |app| {
            app.session.status = Status::Generating {
                since: vibe_rs::clock::now(),
            };
        },
        |app| app.queue.paused = true,
    ];
    for make_busy in busy_states {
        let mut harness = Wired::ready();
        make_busy(&mut harness.app);

        assert!(!harness.submit("/branch"));

        assert!(harness.app.chat_input.full_text().is_empty());
        assert_eq!(notice_text(&harness.app), None);
        assert!(harness
            .sent_methods()
            .await
            .contains(&"session/fork".to_owned()));
    }
    let mut harness = Wired::ready();
    crate::support::compacting(&mut harness.app);

    assert!(!harness.submit("/branch"));

    assert_eq!(
        vibe_rs::commands::waiting::next_command(&harness.app),
        Some("/branch")
    );
    assert!(harness.app.chat_input.full_text().is_empty());
    assert!(!harness
        .sent_methods()
        .await
        .contains(&"session/fork".to_owned()));
}

#[test]
fn a_branch_opens_the_resume_command_and_adds_no_row() {
    let statuses = [
        Status::Ready,
        Status::Generating {
            since: vibe_rs::clock::now(),
        },
    ];
    for status in statuses {
        let mut app = App::default();
        app.session.status = status;

        branch::apply_branched(&mut app, "session", "copy-id", Some("unified"));
        app.set_status(Status::Ready);

        assert_eq!(app.focus(), Focus::BranchApp);
        assert_eq!(app.branch_app.session_id, "copy-id");
        assert_eq!(app.view.transcript.lines().count(), 0);
        assert_eq!(notice_text(&app), None);
        vibe_rs::branch_app::handle_key(&mut app, key(KeyCode::Esc));
        assert_eq!(app.focus(), Focus::Composer);
    }
}

#[test]
fn a_refused_busy_branch_says_to_retry_once_the_response_ends() {
    let error = |harness_code: &str| -> RpcError {
        serde_json::from_value(serde_json::json!({
            "code": "conflict",
            "message": "server message",
            "data": {"harnessCode": harness_code},
        }))
        .expect("error parses")
    };

    assert_eq!(
        branch::branch_failure_message(&error("fork_entry_required")),
        "Can't branch while this response is running. Try again when it finishes."
    );
    assert_eq!(
        branch::branch_failure_message(&error("session_busy")),
        "Failed to branch session: server message"
    );
}

#[tokio::test]
async fn display_settings_run_during_a_turn_and_with_a_paused_queue() {
    let busy_states: [fn(&mut App); 2] = [
        |app| {
            app.session.active_turn_id = Some("turn".into());
            app.session.status = Status::Generating {
                since: vibe_rs::clock::now(),
            };
        },
        |app| app.queue.paused = true,
    ];
    for make_busy in busy_states {
        for command in ["/theme", "/log-level", "/voice", "/proxy-setup"] {
            let mut harness = Wired::ready();
            make_busy(&mut harness.app);

            assert!(!harness.submit(command));

            assert!(harness.app.chat_input.full_text().is_empty(), "{command}");
            assert_eq!(notice_text(&harness.app), None, "{command} is not refused");
        }
        let mut harness = Wired::ready();
        make_busy(&mut harness.app);
        for (command, open) in [
            ("/theme", (|app| app.theme_picker.open) as fn(&App) -> bool),
            ("/log-level", |app| app.log_level_picker.open),
            ("/voice", |app| app.voice_app.open),
        ] {
            assert!(!harness.submit(command));
            assert!(open(&harness.app), "{command} opens its picker");
            harness.app.theme_picker.open = false;
            harness.app.log_level_picker.open = false;
            harness.app.voice_app.open = false;
        }
    }
}

#[tokio::test]
async fn integration_changes_wait_for_a_running_turn() {
    // The harness refuses MCP, connector and plugin changes during a turn: they wait for it.
    for command in ["/mcp", "/connectors", "/plugins", "/reload-plugins"] {
        let mut harness = Wired::ready();
        harness.app.session.active_turn_id = Some("turn".into());
        harness.app.session.status = Status::Generating {
            since: vibe_rs::clock::now(),
        };

        harness.app.chat_input.load_full_text(command.to_owned());
        harness.app.chat_input.cursor = 1;
        assert!(!submission::submit(
            &mut harness.app,
            &harness.client,
            &harness.config_tx
        ));

        assert_eq!(
            vibe_rs::commands::waiting::next_command(&harness.app),
            Some(command)
        );
        assert!(harness.app.chat_input.full_text().is_empty());
        assert_eq!(notice_text(&harness.app), None);
    }
}

#[tokio::test]
async fn settings_wait_for_a_running_job_while_read_only_commands_still_run() {
    for command in ["/theme", "/proxy-setup"] {
        let mut harness = Wired::ready();
        crate::support::compacting(&mut harness.app);

        assert!(!harness.submit(command));

        assert_eq!(
            vibe_rs::commands::waiting::next_command(&harness.app),
            Some(command)
        );
        assert!(!harness.app.theme_picker.open);
        assert_eq!(notice_text(&harness.app), None);
    }
    let mut harness = Wired::ready();
    crate::support::compacting(&mut harness.app);

    assert!(!harness.submit("/help"));

    assert!(harness.app.chat_input.full_text().is_empty());
    assert_eq!(notice_text(&harness.app), None);
}

#[tokio::test]
async fn a_command_read_during_a_turn_keeps_the_turn_loading_line() {
    let mut harness = Wired::ready();
    harness.app.session.status = Status::Generating {
        since: vibe_rs::clock::now(),
    };
    harness.app.view.loading.set_label("Thinking");

    assert!(!harness.submit("/whoami"));

    assert!(!harness.app.view.command_loading);
    assert_eq!(harness.app.view.loading.label(), "Thinking");
}

#[tokio::test]
async fn whoami_shows_a_loading_line_only_while_it_reads_the_identity() {
    let mut harness = Wired::ready();

    assert!(!harness.submit("/whoami"));
    assert!(
        harness.app.view.command_loading,
        "a cache miss reads the server"
    );
    let methods = harness.sent_methods().await;
    assert!(methods.contains(&"identity/read".to_owned()));
    assert!(methods.contains(&"providerAuth/read".to_owned()));
    assert!(matches!(
        harness.commands.try_recv(),
        Ok(CommandEvent::Whoami { .. })
    ));

    let mut cached = Wired::ready();
    let model = cached.app.session.startup_config.active_model.clone();
    cached.app.whoami.store(model, AccountReads::default());
    assert!(!cached.submit("/whoami"));
    assert!(
        !cached.app.view.command_loading,
        "a cached answer shows at once"
    );
    let methods = cached.sent_methods().await;
    assert!(!methods.contains(&"identity/read".to_owned()));
    assert!(
        methods.contains(&"providerAuth/read".to_owned()),
        "the credential source is always read fresh"
    );
}

#[tokio::test]
async fn usage_opens_its_app_and_reads_the_account_fresh_even_when_cached() {
    let mut harness = Wired::ready();
    let model = harness.app.session.startup_config.active_model.clone();
    harness.app.whoami.store(model, AccountReads::default());

    assert!(!harness.submit("/usage"));

    assert_eq!(harness.app.focus(), vibe_rs::focus::Focus::UsageApp);
    let methods = harness.sent_methods().await;
    assert!(methods.contains(&"account/read".to_owned()), "{methods:?}");
}

#[tokio::test]
async fn reload_shows_a_loading_line_while_the_server_reloads() {
    let mut harness = Wired::ready();

    assert!(!harness.submit("/reload"));

    assert!(harness.app.view.command_loading);
    assert_eq!(harness.app.view.loading.label(), "Reloading");
    assert!(harness
        .sent_methods()
        .await
        .contains(&"config/reload".to_owned()));
    assert!(matches!(
        harness.commands.try_recv(),
        Ok(CommandEvent::Status(_))
    ));
}

#[tokio::test]
async fn a_turn_started_during_reload_takes_over_the_loading_line() {
    let mut harness = Wired::ready();
    assert!(!harness.submit("/reload"));

    harness.app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    harness.app.set_status(Status::Ready);

    assert!(!harness.app.view.command_loading);
}

#[tokio::test]
async fn escape_interrupts_every_running_shell_command() {
    let mut harness = Wired::ready();
    assert!(!harness.submit("!sleep 10"));
    assert!(!harness.submit("!echo second"));
    let ids: Vec<String> = harness
        .app
        .session
        .shell_operations
        .iter()
        .map(|op| op.id.clone())
        .collect();
    assert_eq!(ids.len(), 2, "both commands run in parallel");
    let methods = harness.sent_methods().await;
    assert_eq!(methods, ["session/shellCommand", "session/shellCommand"]);
    for id in &ids {
        vibe_rs::commands::shell::apply_started(&mut harness.app, &harness.client, id);
    }

    harness.press(KeyCode::Esc);

    settle().await;
    let frames: Vec<Value> = std::iter::from_fn(|| harness.frames.try_recv().ok()).collect();
    let interrupted: Vec<&str> = frames
        .iter()
        .filter(|frame| frame["params"]["action"] == "interrupt")
        .filter_map(|frame| frame["params"]["operationId"].as_str())
        .collect();
    assert_eq!(frames.len(), 2, "one interrupt per command, nothing else");
    assert_eq!(interrupted, ids, "every running command is interrupted");
}

#[tokio::test]
async fn escape_during_a_turn_interrupts_the_turn_before_a_shell_command_beside_it() {
    let mut harness = Wired::ready();
    harness.app.set_active_turn(Some("turn-1".into()));
    harness.app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    assert!(!harness.submit("!sleep 10"));
    let id = harness.app.session.shell_operations[0].id.clone();
    let _ = harness.sent_methods().await;
    vibe_rs::commands::shell::apply_started(&mut harness.app, &harness.client, &id);

    harness.press(KeyCode::Esc);

    settle().await;
    let frames: Vec<Value> = std::iter::from_fn(|| harness.frames.try_recv().ok()).collect();
    let methods: Vec<&str> = frames
        .iter()
        .filter_map(|frame| frame["method"].as_str())
        .collect();
    assert_eq!(
        methods,
        ["turn/interrupt"],
        "the turn is interrupted, the shell command keeps running"
    );
}
