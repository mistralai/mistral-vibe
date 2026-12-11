//! Protocol limits and reports through the real application handlers.

use base64::{engine::general_purpose::STANDARD, Engine};
use serde_json::json;
use vibe_rs::app::{App, Status};
use vibe_rs::program_status::{encode_report, BlockedKind, ProgramState};
use vibe_rs::server::notification;
use vibe_rs::terminal_notifier::{NotificationContext, TerminalNotifier};

use crate::common::entries::{assistant, effect, msg, notice, unknown, user};
use crate::support::{notify, queued, stub};

fn notifier() -> TerminalNotifier {
    let mut notifier = TerminalNotifier::default();
    notifier.configure(true, true);
    notifier.enable_program_reports(true);
    notifier
}

#[test]
fn reports_use_standard_base64_and_repeat_the_app_name() {
    assert_eq!(
        encode_report(ProgramState::Blocked(BlockedKind::Permission), "Approve?"),
        "\x1b]7501;state=blocked:kind=permission:app=vibe:msg=QXBwcm92ZT8=\x1b\\"
    );
    assert_eq!(
        encode_report(ProgramState::Blocked(BlockedKind::Question), "Café?"),
        "\x1b]7501;state=blocked:kind=question:app=vibe:msg=Q2Fmw6k/\x1b\\"
    );
    for (state, name) in [
        (ProgramState::Idle, "idle"),
        (ProgramState::Working, "working"),
        (ProgramState::Done, "done"),
        (ProgramState::Error, "error"),
    ] {
        assert_eq!(
            encode_report(state, ""),
            format!("\x1b]7501;state={name}:app=vibe\x1b\\")
        );
    }
}

#[test]
fn messages_remove_controls_and_fit_the_utf8_and_sequence_limits() {
    let controls: String = (0..=31)
        .chain(127..=159)
        .map(|n| char::from_u32(n).unwrap())
        .collect();
    assert_eq!(
        encode_report(ProgramState::Done, &format!("a{controls}b")),
        "\x1b]7501;state=done:app=vibe:msg=YSAgIGI=\x1b\\"
    );
    for message in [format!("{}€z", "a".repeat(2046)), "é".repeat(2048)] {
        let report = encode_report(ProgramState::Blocked(BlockedKind::Question), &message);
        assert!(report.len() <= 4096);
        let encoded = report
            .split(":msg=")
            .nth(1)
            .unwrap()
            .strip_suffix("\x1b\\")
            .unwrap();
        assert!(encoded.len() <= 2732);
        let decoded = STANDARD.decode(encoded).unwrap();
        assert!(decoded.len() <= 2048);
        assert!(std::str::from_utf8(&decoded).is_ok());
    }
}

#[test]
fn focus_does_not_resend_but_title_changes_and_resume_do() {
    let mut n = notifier();
    let state = ProgramState::Working;
    n.take_program_report(state, "").unwrap();
    n.set_focus(false);
    n.set_default_title("Renamed");
    let working = n.take_program_report(state, "").unwrap();
    assert_eq!(working, encode_report(ProgramState::Working, "Renamed"));
    assert!(n.take_program_report(state, "").is_none());
    n.invalidate_program_status();
    assert_eq!(n.take_program_report(state, ""), Some(working));
    n.configure(false, false);
    assert_eq!(
        n.take_program_report(state, "").as_deref(),
        Some("\x1b]7501;state=idle:app=vibe\x1b\\")
    );
    assert!(n.take_program_report(state, "").is_none());
    assert!(n.take_shutdown_report().is_none());
    n.configure(false, true);
    n.take_program_report(state, "");
    assert!(n.take_shutdown_report().is_some());
    assert!(n.take_shutdown_report().is_none());
}

#[test]
fn disabled_outputs_never_emit_reports_or_reset_a_record() {
    let mut n = notifier();
    n.enable_program_reports(false);
    let state = ProgramState::Working;
    assert!(n.take_program_report(state, "").is_none());
    assert!(n.take_shutdown_report().is_none());
}

#[test]
fn completed_failed_and_interrupted_turns_report_distinct_states() {
    for (status, state) in [
        ("completed", "done"),
        ("failed", "error"),
        ("interrupted", "idle"),
    ] {
        let mut app = App {
            terminal_notifier: notifier(),
            ..Default::default()
        };
        app.set_status(Status::Generating {
            since: vibe_rs::clock::now(),
        });
        notify(
            &mut app,
            notification::TURN_COMPLETED,
            json!({"turn":{"status":status}}),
        );
        assert_eq!(
            vibe_rs::terminal_notifier::take_program_report(&mut app),
            Some(encode_report(
                match state {
                    "done" => ProgramState::Done,
                    "error" => ProgramState::Error,
                    _ => ProgramState::Idle,
                },
                match state {
                    "done" => "Vibe",
                    "error" => "Turn failed",
                    _ => "",
                }
            ))
        );
    }
}

#[test]
fn a_turn_a_hook_skipped_before_any_agent_activity_settles_idle_without_a_bell() {
    let mut app = App {
        terminal_notifier: notifier(),
        ..Default::default()
    };
    app.terminal_notifier.set_focus(false);
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    // What a real deny leaves in the turn, plus what a loop prompt or a
    // context input brings to it before the hooks run.
    for entry in [
        notice("loop-1", "scheduled_loop_fired"),
        msg("context-1", "context", "Context"),
        notice("hook-1", "hook_run_started"),
        notice("hook-2", "hook_completed"),
        notice("hook-3", "hook_run_completed"),
        user("message-1", "hi").completed(),
    ] {
        notify(
            &mut app,
            notification::HISTORY_ENTRY_ADDED,
            entry.turn("t1").wrapped(),
        );
    }
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t1","status":"completed","skipReason":"Blocked by policy"}}),
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Idle, ""))
    );
    assert!(!app.terminal_notifier.take_bell());
    assert_eq!(vibe_rs::terminal_notifier::title(&app), "Vibe");
}

#[test]
fn a_queued_prompt_a_hook_skips_reports_the_answer_before_it() {
    let mut app = App {
        terminal_notifier: notifier(),
        ..Default::default()
    };
    app.terminal_notifier.set_focus(false);
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.queue.items.push(queued("message-2", "next"));
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t1","status":"completed"}}),
    );
    assert!(!app.terminal_notifier.take_bell());
    app.queue.items.clear();
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t2","status":"completed","skipReason":"Blocked by policy"}}),
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Done, "Vibe"))
    );
    assert!(app.terminal_notifier.take_bell());
}

#[test]
fn a_queue_the_server_pauses_reports_the_answer_and_leaves_nothing_for_later() {
    let mut app = App {
        terminal_notifier: notifier(),
        ..Default::default()
    };
    app.terminal_notifier.set_focus(false);
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.queue.items.push(queued("message-2", "next"));
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t1","status":"completed"}}),
    );
    assert!(!app.terminal_notifier.take_bell());
    notify(
        &mut app,
        notification::TURN_QUEUE_UPDATED,
        json!({"queue":{"paused":true,"items":[]}}),
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Done, "Vibe"))
    );
    assert!(app.terminal_notifier.take_bell());
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t3","status":"completed","skipReason":"Blocked by policy"}}),
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Idle, ""))
    );
    assert!(!app.terminal_notifier.take_bell());
}

#[tokio::test]
async fn removing_the_queued_prompt_reports_the_answer_and_leaves_nothing_for_later() {
    let mut app = App {
        terminal_notifier: notifier(),
        ..Default::default()
    };
    app.session.session_id = Some("session".into());
    app.terminal_notifier.set_focus(false);
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.queue.items.push(queued("message-2", "next"));
    let entry = user("message-2", "next")
        .completed()
        .local()
        .set("pending", true);
    app.view.transcript.add(&entry.wrapped());
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t1","status":"completed"}}),
    );
    assert!(!app.terminal_notifier.take_bell());
    assert!(vibe_rs::message_queue::pop_last(&mut app, &stub()));
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Done, "Vibe"))
    );
    assert!(app.terminal_notifier.take_bell());
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t3","status":"completed","skipReason":"Blocked by policy"}}),
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Idle, ""))
    );
    assert!(!app.terminal_notifier.take_bell());
}

#[test]
fn a_turn_a_hook_skips_keeps_the_message_of_a_goal_that_stopped_in_it() {
    let mut app = App {
        terminal_notifier: notifier(),
        ..Default::default()
    };
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    app.terminal_notifier.notify(
        NotificationContext::Goal {
            message: "Goal blocked",
            complete: false,
        },
        vibe_rs::clock::now(),
    );
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"id":"t1","status":"completed","skipReason":"Blocked by policy"}}),
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Error, "Goal blocked"))
    );
}

#[test]
fn a_turn_a_hook_stopped_after_agent_activity_still_reports_done() {
    // An answer, a call, and an entry type this client does not know.
    for entry in [
        assistant("answer-1", "Done."),
        effect("call-1", "bash", "completed"),
        unknown("future-1", "future_kind"),
    ] {
        let mut app = App {
            terminal_notifier: notifier(),
            ..Default::default()
        };
        app.terminal_notifier.set_focus(false);
        app.set_status(Status::Generating {
            since: vibe_rs::clock::now(),
        });
        notify(
            &mut app,
            notification::HISTORY_ENTRY_ADDED,
            entry.turn("t1").wrapped(),
        );
        notify(
            &mut app,
            notification::TURN_COMPLETED,
            json!({"turn":{"id":"t1","status":"completed","skipReason":"Budget reached"}}),
        );
        assert_eq!(
            vibe_rs::terminal_notifier::take_program_report(&mut app),
            Some(encode_report(ProgramState::Done, "Vibe"))
        );
        assert!(app.terminal_notifier.take_bell());
    }
}

#[test]
fn approval_takes_precedence_and_dismissal_restores_the_question() {
    let mut app = App {
        terminal_notifier: notifier(),
        ..Default::default()
    };
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    vibe_rs::question_app::on_callback_call(
        &mut app,
        &json!({"callback":{"callbackId":"q","detail":{"kind":"user_input","request":{"questions":[{"question":"Pick?","options":[]}]}}}}),
    );
    let mut approval = vibe_rs::server::ApprovalCallback {
        address: vibe_rs::server::CallbackAddress {
            callback_id: "a".into(),
            ..Default::default()
        },
        ..Default::default()
    };
    approval.detail.effect.display.status_text = "Approve?".into();
    app.approval.enqueue(approval).unwrap();
    vibe_rs::approval::show_pending(&mut app);
    let blocked = encode_report(ProgramState::Blocked(BlockedKind::Permission), "Approve?");
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(blocked.clone())
    );
    notify(
        &mut app,
        notification::TURN_COMPLETED,
        json!({"turn":{"status":"failed"}}),
    );
    assert!(vibe_rs::terminal_notifier::take_program_report(&mut app).is_none());
    vibe_rs::approval::apply_event(
        &mut app,
        vibe_rs::approval::Event::Responded {
            callback_id: "a".into(),
        },
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(
            ProgramState::Blocked(BlockedKind::Question),
            "Pick?"
        ))
    );
    vibe_rs::question_app::dismiss(
        &mut app,
        &vibe_rs::question_app::QuestionSource::Callback(vibe_rs::server::CallbackAddress {
            callback_id: "q".into(),
            ..Default::default()
        }),
    );
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(ProgramState::Error, "Turn failed"))
    );
}

#[test]
fn server_crash_reports_error_without_changing_notification_bells() {
    let mut app = App {
        terminal_notifier: notifier(),
        ..Default::default()
    };
    app.set_status(Status::Generating {
        since: vibe_rs::clock::now(),
    });
    assert!(vibe_rs::event_loop::notifications::surface_server_close(
        &mut app, true
    ));
    assert_eq!(
        vibe_rs::terminal_notifier::take_program_report(&mut app),
        Some(encode_report(
            ProgramState::Error,
            "the app server exited unexpectedly"
        ))
    );
    assert!(!app.terminal_notifier.take_bell());
    assert!(matches!(app.session.status, Status::Failed));
}

#[test]
fn failure_reports_keep_the_existing_completion_title_and_bell() {
    let mut n = notifier();
    n.set_focus(false);
    let state = ProgramState::Error;
    n.notify(NotificationContext::Failed, vibe_rs::clock::now());
    assert_eq!(n.title(ProgramState::Error), "Vibe - Task Complete");
    assert!(n.take_bell());
    assert_eq!(
        n.take_program_report(state, ""),
        Some(encode_report(ProgramState::Error, "Task failed"))
    );
}

#[test]
fn shell_effect_outcome_survives_a_successful_rpc() {
    // _shell.py::shell_effect_state and _unified_harness_backend_adapter.py::_dispatch_shell_command.
    for (status, outcome) in [
        ("completed", ProgramState::Done),
        ("failed", ProgramState::Error),
        ("cancelled", ProgramState::Idle),
    ] {
        let mut app = App::default();
        app.set_status(Status::Ready);
        notify(
            &mut app,
            notification::HISTORY_ENTRY_ADDED,
            effect("shell-1", "shell", status).wrapped(),
        );
        assert_eq!(
            vibe_rs::program_status::shell_outcome(&app, "shell-1", false),
            Some(outcome)
        );
    }
    let app = App::default();
    assert_eq!(
        vibe_rs::program_status::shell_outcome(&app, "missing", true),
        Some(ProgramState::Error)
    );
}

#[test]
fn title_and_error_sources_are_sanitized_and_message_changes_resend() {
    let mut n = notifier();
    n.set_default_title(&format!("a\x1b{}€", "é".repeat(1023)));
    for state in [
        ProgramState::Working,
        ProgramState::Done,
        ProgramState::Error,
    ] {
        n.set_error_message(&format!("a\x1b{}€\nDetails", "é".repeat(1023)));
        n.remember_completion(state);
        let report = n.take_program_report(state, "").unwrap();
        assert_eq!(
            report,
            encode_report(state, &format!("a{}", "é".repeat(1023)))
        );
        assert!(report.len() < 4096);
        assert!(n.take_program_report(state, "").is_none());
    }
    let state = ProgramState::Error;
    n.set_error_message("Different failure\nDetails");
    assert_eq!(
        n.take_program_report(state, ""),
        Some(encode_report(ProgramState::Error, "Different failure"))
    );
    let state = ProgramState::Idle;
    n.clear_outcome();
    assert_eq!(
        n.take_program_report(state, ""),
        Some(encode_report(ProgramState::Idle, ""))
    );
}
