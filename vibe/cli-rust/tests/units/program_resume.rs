//! Unit tests for OSC 7577 Program Resume Protocol encoding, validation, and state machine.

use vibe_rs::app::{App, Status};
use vibe_rs::cli::StartModel;
use vibe_rs::event_loop::QuitReason;
use vibe_rs::invocation::Invocation;
use vibe_rs::program_resume::{
    compute_mac, current_target, encode_clear, encode_report, has_control_char, take_flush,
    EncodeError, ProgramResume, ResumeTarget, ResumeToken, MAX_ARGV_ELEMENTS, MAX_SEQUENCE_BYTES,
};
use vibe_rs::server::signal::SignalKind;

const SPEC_TOKEN: &str = "dummy-token-replace-me";
const SPEC_TIME: u64 = 1_795_543_200;

fn token() -> ResumeToken {
    ResumeToken::parse(SPEC_TOKEN.to_owned()).expect("valid spec token")
}

#[test]
fn matches_spec_vectors() {
    let tok = token();
    assert_eq!(
        encode_report(
            74_877,
            SPEC_TIME,
            &[
                "nvim".into(),
                "-S".into(),
                "/home/user/.local/state/nvim/sessions/8f2c1d.vim".into()
            ],
            None,
            &tok,
        )
        .unwrap(),
        "\x1b]7577;pid=74877:time=1795543200:argv=bnZpbQ==,LVM=,L2hvbWUvdXNlci8ubG9jYWwvc3RhdGUvbnZpbS9zZXNzaW9ucy84ZjJjMWQudmlt:mac=9dbb99bfb856749a87563839d7ce9062818d78cf25909db93f309e0cd3b1909b\x1b\\"
    );
    assert_eq!(
        encode_clear(74_877, SPEC_TIME, &tok).unwrap(),
        "\x1b]7577;pid=74877:time=1795543200:clear=1:mac=c30603369f98fef581a4098be889175b0c74f0641e49f8b25f4326cb38f97c93\x1b\\"
    );
    assert_eq!(
        encode_report(
            74_877,
            SPEC_TIME,
            &["lazygit".into()],
            Some("/home/user/src/project"),
            &tok,
        )
        .unwrap(),
        "\x1b]7577;pid=74877:time=1795543200:argv=bGF6eWdpdA==:cwd=L2hvbWUvdXNlci9zcmMvcHJvamVjdA==:mac=35cb909805c380336efd3689a125acc774a9dec8422a1d21492ebec06ca758e1\x1b\\"
    );
    assert_eq!(
        encode_report(
            90_412,
            SPEC_TIME,
            &["resume-wrap".into(), "ssh".into(), "devbox".into()],
            None,
            &tok,
        )
        .unwrap(),
        "\x1b]7577;pid=90412:time=1795543200:argv=cmVzdW1lLXdyYXA=,c3No,ZGV2Ym94:mac=e76149d0ba54a83570ffab0583867dacdfa23928ba9d18604f0badea88b62b65\x1b\\"
    );
    let mac = compute_mac("pid=74877:time=1795543200:clear=1", SPEC_TOKEN);
    assert_eq!(mac.len(), 64);
    assert!(mac
        .chars()
        .all(|c| c.is_ascii_digit() || ('a'..='f').contains(&c)));
}

#[test]
fn token_rejects_empty_and_control_chars_and_redacts_debug() {
    assert!(ResumeToken::parse(String::new()).is_none());
    assert!(ResumeToken::parse("abc\ndef".to_owned()).is_none());
    assert!(ResumeToken::parse("abc\x1bdef".to_owned()).is_none());
    let debug = format!("{:?}", token());
    assert!(!debug.contains(SPEC_TOKEN));
    assert!(debug.contains("redacted"));
}

#[test]
fn validation_rejects_invalid_inputs_and_enforces_limits() {
    let tok = token();
    assert_eq!(
        encode_report(0, SPEC_TIME, &["vibe".into()], None, &tok),
        Err(EncodeError::InvalidPid)
    );
    assert_eq!(
        encode_report(1, 0, &["vibe".into()], None, &tok),
        Err(EncodeError::InvalidTime)
    );
    assert_eq!(
        encode_report(1, SPEC_TIME, &[], None, &tok),
        Err(EncodeError::EmptyArgv)
    );
    for bad_prog in ["", "-vibe", "./vibe", "bin/vibe"] {
        assert_eq!(
            encode_report(1, SPEC_TIME, &[bad_prog.into()], None, &tok),
            Err(EncodeError::InvalidProgram)
        );
    }
    assert!(encode_report(1, SPEC_TIME, &["vibe".into(), String::new()], None, &tok).is_ok());
    assert!(encode_report(1, SPEC_TIME, &["/usr/local/bin/vibe".into()], None, &tok).is_ok());
    assert!(encode_report(1, SPEC_TIME, &[r"C:\bin\vibe.exe".into()], None, &tok).is_ok());
    assert_eq!(
        encode_report(1, SPEC_TIME, &["vibe".into()], Some("relative/dir"), &tok),
        Err(EncodeError::RelativeCwd)
    );

    for bad in [
        "a\x00b",
        "a\nb",
        "a\x1bb",
        "a\x7fb",
        "a\u{0080}b",
        "a\u{009f}b",
    ] {
        assert!(has_control_char(bad));
        assert_eq!(
            encode_report(1, SPEC_TIME, &["vibe".into(), bad.into()], None, &tok),
            Err(EncodeError::ControlChar)
        );
        assert_eq!(
            encode_report(
                1,
                SPEC_TIME,
                &["vibe".into()],
                Some(&format!("/tmp/{bad}")),
                &tok
            ),
            Err(EncodeError::ControlChar)
        );
    }

    let mut args64 = vec!["vibe".to_owned()];
    args64.extend((0..(MAX_ARGV_ELEMENTS - 1)).map(|i| format!("a{i}")));
    assert!(encode_report(1, SPEC_TIME, &args64, None, &tok).is_ok());
    args64.push("extra".to_owned());
    assert_eq!(
        encode_report(1, SPEC_TIME, &args64, None, &tok),
        Err(EncodeError::TooManyArgs)
    );

    let err =
        encode_report(1, SPEC_TIME, &["vibe".into(), "x".repeat(2000)], None, &tok).unwrap_err();
    assert_eq!(err, EncodeError::TooLong);
    let ok = encode_report(1, SPEC_TIME, &["vibe".into(), "x".repeat(1400)], None, &tok).unwrap();
    assert!(ok.len() <= MAX_SEQUENCE_BYTES);
}

#[test]
fn state_machine_dedupes_invalidates_clears_on_unreportable_and_respects_quit_reason() {
    let mut tracker = ProgramResume::default();
    tracker.configure(Some(token()), true);

    let first = ResumeTarget {
        argv: vec!["vibe".into()],
        cwd: Some("/workspace".into()),
    };
    let seq1 = tracker.take_report(Some(&first), 42, 1000).unwrap();
    assert!(seq1.contains("time=1000:"));
    assert!(tracker.take_report(Some(&first), 42, 1005).is_none());

    tracker.invalidate();
    let seq2 = tracker.take_report(Some(&first), 42, 1010).unwrap();
    assert!(seq2.contains("time=1010:"));
    assert_ne!(seq1, seq2);

    let too_long = ResumeTarget {
        argv: vec!["vibe".into(), "a".repeat(2000)],
        cwd: Some("/workspace".into()),
    };
    let clear = tracker.take_report(Some(&too_long), 42, 1020).unwrap();
    assert!(clear.contains(":clear=1:mac="));
    assert!(tracker.take_report(Some(&too_long), 42, 1025).is_none());

    let resumed = ResumeTarget {
        argv: vec!["vibe".into(), "--resume".into(), "sess-1".into()],
        cwd: Some("/workspace".into()),
    };
    assert!(tracker.take_report(Some(&resumed), 42, 1030).is_some());

    for reason in [
        QuitReason::Signal(SignalKind::Hangup),
        QuitReason::Signal(SignalKind::Terminate),
        QuitReason::TerminalLost,
    ] {
        assert!(tracker.take_shutdown_clear(reason, 42, 1035).is_none());
    }

    let shutdown_clear = tracker
        .take_shutdown_clear(QuitReason::User, 42, 1040)
        .unwrap();
    assert!(shutdown_clear.contains("time=1040:clear=1:mac="));
    assert!(tracker
        .take_shutdown_clear(QuitReason::Signal(SignalKind::Interrupt), 42, 1041)
        .is_none());
}

#[test]
fn current_target_follows_session_persistence_and_cwd() {
    let mut app = App::default();
    app.session.invocation = Invocation::new("/usr/local/bin/vibe");
    app.session.cwd = Some("/repo".into());
    app.session.start_model = StartModel {
        model: Some("devstral".into()),
        thinking: None,
        session_id: None,
    };

    assert!(current_target(&app).is_none());
    app.set_session_id("sess-abc".into());
    app.set_status(Status::Ready);
    app.session.session_log_enabled = true;
    app.session.session_persisted = false;

    assert_eq!(
        current_target(&app),
        Some(ResumeTarget {
            argv: vec![
                "/usr/local/bin/vibe".into(),
                "--model".into(),
                "devstral".into()
            ],
            cwd: Some("/repo".into()),
        })
    );

    app.session.session_persisted = true;
    app.session.cwd = Some("/repo/subdir".into());
    assert_eq!(
        current_target(&app),
        Some(ResumeTarget {
            argv: vec![
                "/usr/local/bin/vibe".into(),
                "--resume".into(),
                "sess-abc".into(),
            ],
            cwd: Some("/repo/subdir".into()),
        })
    );

    app.set_session_id("sess-new".into());
    assert!(!app.session.session_persisted);
    assert_eq!(
        current_target(&app).unwrap().argv,
        vec!["/usr/local/bin/vibe", "--model", "devstral"]
    );
}

#[test]
fn current_target_tracks_agent_policy_switches_and_drops_raw_workdir_add_dir() {
    let mut app = App::default();
    app.session.invocation = Invocation {
        program: "vibe".into(),
        raw_args: vec![
            "--agent".into(),
            "plan".into(),
            "--yolo".into(),
            "--workdir".into(),
            "sub".into(),
            "--add-dir".into(),
            "../shared".into(),
        ],
    };
    app.session.agent_config.agent = Some("plan".into());
    app.session.agent_config.auto_approve = true;
    app.session.agent_config.workspace_roots = vec!["/x/shared".into()];
    app.session.startup_config.default_agent = "default".into();
    app.session.startup_config.default_approval_policy = "ask".into();
    app.agents.active.name = "plan".into();
    app.agents.active_policy.name = "auto-approve".into();
    app.session.cwd = Some("/x/sub".into());
    app.set_session_id("sess-1".into());
    app.set_status(Status::Ready);
    app.session.session_log_enabled = true;
    app.session.session_persisted = true;

    assert_eq!(
        current_target(&app),
        Some(ResumeTarget {
            argv: vec![
                "vibe".into(),
                "--resume".into(),
                "sess-1".into(),
                "--agent".into(),
                "plan".into(),
                "--yolo".into(),
                "--add-dir".into(),
                "/x/shared".into(),
            ],
            cwd: Some("/x/sub".into()),
        })
    );

    // Switching back to the default agent and default policy drops both launch flags.
    app.agents.active.name = "default".into();
    app.agents.active_policy.name = "ask".into();
    assert_eq!(
        current_target(&app),
        Some(ResumeTarget {
            argv: vec![
                "vibe".into(),
                "--resume".into(),
                "sess-1".into(),
                "--add-dir".into(),
                "/x/shared".into(),
            ],
            cwd: Some("/x/sub".into()),
        })
    );
}

#[test]
fn failed_startup_after_attach_does_not_report_plain_vibe() {
    let mut app = App::default();
    app.program_resume.configure(Some(token()), true);
    app.session.invocation = Invocation {
        program: "vibe".into(),
        raw_args: vec!["--resume".into(), "old-sess".into()],
    };
    app.session.cwd = Some("/repo".into());
    app.set_session_id("new-sess".into());
    app.set_status(Status::Failed);

    assert!(current_target(&app).is_none());
    assert!(take_flush(&mut app, 42, 1000).is_none());
}

#[test]
fn server_crash_mid_session_preserves_terminal_record() {
    let mut app = App::default();
    app.program_resume.configure(Some(token()), true);
    app.session.invocation = Invocation::new("vibe");
    app.session.cwd = Some("/repo".into());
    app.set_session_id("sess-crash".into());
    app.set_status(Status::Ready);
    app.session.session_log_enabled = true;
    app.session.session_persisted = true;

    assert!(take_flush(&mut app, 42, 1000).is_some());

    // Simulate app-server crash mid-session: surface_server_close sets server_closed before Failed.
    assert!(vibe_rs::event_loop::notifications::surface_server_close(
        &mut app, true
    ));
    assert!(app.server_closed);
    assert!(matches!(app.session.status, Status::Failed));

    // flush must return early when server_closed is set so no clear=1 is emitted,
    // keeping the record active for shutdown/restore.
    assert!(take_flush(&mut app, 42, 1010).is_none());
    let shutdown_clear = app
        .program_resume
        .take_shutdown_clear(QuitReason::User, 42, 1020);
    assert!(
        shutdown_clear.is_some_and(|seq| seq.contains(":clear=1:mac=")),
        "active record should still be preserved after crash until user exits"
    );
}

#[test]
fn current_target_preserves_yolo_for_resumed_session_bypass() {
    let mut app = App::default();
    app.session.invocation = Invocation {
        program: "vibe".into(),
        raw_args: vec!["-c".into(), "--yolo".into()],
    };
    app.session.agent_config.auto_approve = true;
    app.session.startup_config.default_agent = "default".into();
    app.session.startup_config.default_approval_policy = "ask".into();
    app.agents.active.name = "default".into();
    app.agents.active_policy.name = "ask".into();
    app.agents.force_bypass_tool_permissions = true;
    app.session.cwd = Some("/repo".into());
    app.set_session_id("sess-1".into());
    app.set_status(Status::Ready);
    app.session.session_log_enabled = true;
    app.session.session_persisted = true;

    assert_eq!(
        current_target(&app),
        Some(ResumeTarget {
            argv: vec![
                "vibe".into(),
                "--resume".into(),
                "sess-1".into(),
                "--yolo".into(),
            ],
            cwd: Some("/repo".into()),
        })
    );
}

#[test]
fn current_target_keeps_session_id_only_for_the_launch_session() {
    let launch = "0b6c3f9e-2d4a-4e8b-9c1f-5a7d3e2b1c0a";
    let mut app = App::default();
    app.session.invocation = Invocation::new("vibe");
    app.session.start_model = StartModel {
        session_id: Some(launch.into()),
        ..StartModel::default()
    };
    app.set_session_id(launch.into());
    app.set_status(Status::Ready);
    app.session.session_log_enabled = true;
    let argv = |app: &App| current_target(app).unwrap().argv;

    let unsaved_launch = argv(&app);
    app.set_session_id("sess-after-clear".into());
    let unsaved_other = argv(&app);

    assert_eq!(unsaved_launch, vec!["vibe", "--session-id", launch]);
    assert_eq!(unsaved_other, vec!["vibe"]);
}
