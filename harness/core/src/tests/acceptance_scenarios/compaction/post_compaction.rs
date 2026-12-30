//! A successful compaction waits for its bindings before resuming.
use super::usage::run_text_turn;
use super::*;

const BINDING: &str = "test-hook-0-PostCompaction";

fn expected_hook(request: &Value, summary: &str) -> Value {
    hook_call(
        "post_compaction",
        &[BINDING],
        json!({
            "trigger":request["trigger"],"compaction_id":request["compaction_id"],
            "attempt":request["attempt"],"summary":summary,
        }),
    )
}

fn manual_hook(runtime: &mut SynchronousRuntime, fallback: bool) -> (Value, Value) {
    let mut request = runtime
        .apply(
            compact(""),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();
    if fallback {
        request = runtime
            .apply(
                completion_failed(&request, "provider_error", "failed"),
                compacting("manual").dispatch(standalone_compaction_call("manual", 0, 2)),
            )
            .only_action();
    }
    let hook = runtime
        .apply(
            summary_completion(&request, "short"),
            compacting("manual").dispatch(expected_hook(&request, "short")),
        )
        .only_action();
    assert!(hook.get("turn_id").is_none());
    (request, hook)
}

#[test]
fn post_compaction_restores_before_returning_idle() {
    let mut config = config();
    add_always_hook(&mut config, HookPoint::PostCompaction);
    let mut runtime = SynchronousRuntime::new(config.clone());
    run_text_turn(&mut runtime, "first", "hello", &"old ".repeat(2000));
    run_text_turn(&mut runtime, "second", "again", "recent");
    let (request, hook) = manual_hook(&mut runtime, false);
    let before = hook["input"]["tokens_before"].as_u64().unwrap();
    let after = hook["input"]["tokens_after"].as_u64().unwrap();
    assert!(before > after && after > 0);
    assert_invalid_post_compaction_bindings(&runtime, "/turn/pending/bindings", &config);
    runtime.restart_from_checkpoint();
    runtime.apply(
        hook_completed(
            &hook,
            "post_compaction",
            json!({"type":"continue","additions":["restore me"]}),
        ),
        idle().observe(manual_compaction_completed(&request, "short")),
    );
    let next = runtime
        .apply(
            user_message("next", "continue", "queue"),
            running("next")
                .dispatch(llm_call(0))
                .observe(turn_started("next", "continue")),
        )
        .only_action();
    assert!(
        action_text_blocks(&next)
            .iter()
            .any(|text| text.contains("restore me"))
    );
    runtime.finish_turn_with_text("next", &next, "done");
}

#[test]
fn post_compaction_runs_only_after_fallback_and_failure_preserves_the_summary() {
    let mut config = config();
    add_always_hook(&mut config, HookPoint::PostCompaction);
    let mut runtime = SynchronousRuntime::new_with_history(
        config,
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let (request, hook) = manual_hook(&mut runtime, true);
    runtime.apply(
        json!({"type":"hook_failed","action_id":action_id(&hook),
        "error":{"code":"failed","message":"hook failed","retryable":false,"details":null}}),
        idle()
            .observe(manual_compaction_completed(&request, "short"))
            .observe(json!({
                "type":"warning","turn_id":null,"code":"post_compaction_hook_failed",
                "message":"Post-compaction hook failed; keeping the rebuilt context.",
                "details":{"code":"failed","hook_binding_ids":[BINDING]}
            })),
    );
}

#[test]
fn abandoning_post_compaction_preserves_the_accepted_summary_once() {
    for fail in [false, true] {
        let mut config = automatic_compaction_config();
        add_always_hook(&mut config, HookPoint::PostCompaction);
        let mut runtime = SynchronousRuntime::new_with_history(
            config.clone(),
            vec![
                Message::user_text(large_text("old request")),
                assistant_text("old answer"),
                Message::user_text("latest"),
                assistant_text("working"),
            ],
        );
        let request = start_continued_turn(&mut runtime, "active");
        let hook = runtime
            .apply(
                summary_completion(&request, "accepted"),
                running("active").dispatch(expected_hook(&request, "accepted")),
            )
            .only_action();
        assert_invalid_post_compaction_bindings(&runtime, "/turn/phase/pending/bindings", &config);
        runtime.restart_from_checkpoint();
        let completed = context_compacted("active", &request, "accepted");
        if fail {
            let error = json!({"code":"action_recovery_unsafe","message":"cannot resume","retryable":false,"details":null});
            runtime.apply(json!({"type":"fail_turn","expected_turn_id":"active","action_id":action_id(&hook),"error":error}),
                failed("active",error.clone()).observe(completed).observe(turn_failed("active",error)).observe(action_abandoned("active",&hook,"runtime_failure")));
        } else {
            let mut interrupted_event = turn_interrupted("active", "stop");
            interrupted_event["output"] = json!([{"type":"text","text":"working"}]);
            runtime.apply(
                json!({"type":"interrupt","expected_turn_id":"active","reason":"stop"}),
                interrupted("active", "stop")
                    .observe(completed)
                    .observe(interrupted_event)
                    .observe(action_abandoned("active", &hook, "interrupt")),
            );
        }
    }
}

fn assert_invalid_post_compaction_bindings(
    runtime: &SynchronousRuntime,
    path: &str,
    config: &HarnessConfig,
) {
    for bindings in [json!([]), json!([" "]), json!(["same", "same"])] {
        let mut saved = runtime.checkpoint_value();
        *saved.pointer_mut(path).unwrap() = bindings;
        let checkpoint = Checkpoint::load(&saved.to_string()).unwrap();
        assert!(HarnessSession::restore(config.clone(), checkpoint, 0).is_err());
    }
}

#[test]
fn disabled_additions_still_run_hooks_and_keep_the_summary() {
    let mut config = config();
    config.settings.turn.post_compaction_context_percent = Some(0);
    add_always_hook(&mut config, HookPoint::PostCompaction);
    let mut runtime = SynchronousRuntime::new_with_history(
        config,
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let (request, hook) = manual_hook(&mut runtime, false);
    runtime.apply(hook_completed(&hook,"post_compaction",json!({"type":"continue","additions":["not admitted"]})),
        idle().observe(manual_compaction_completed(&request,"short")).observe(json!({
            "type":"warning","turn_id":null,"code":"post_compaction_context_skipped",
            "message":format!("Skipped context from {BINDING}: post-compaction budget exceeded."),
            "details":{"hook_binding_id":BINDING,"budget_tokens":0}
        })));
    let next = runtime
        .apply(
            user_message("next", "continue", "queue"),
            running("next")
                .dispatch(llm_call(0))
                .observe(turn_started("next", "continue")),
        )
        .only_action();
    assert!(
        !action_text_blocks(&next)
            .iter()
            .any(|text| text.contains("not admitted"))
    );
    runtime.finish_turn_with_text("next", &next, "done");
}

#[test]
fn malformed_additions_warn_and_resume() {
    for additions in [json!([]), json!([" "]), json!([null, "extra"])] {
        let mut config = config();
        add_always_hook(&mut config, HookPoint::PostCompaction);
        let mut runtime = SynchronousRuntime::new_with_history(
            config,
            vec![Message::user_text("hello"), assistant_text("hi")],
        );
        let (request, hook) = manual_hook(&mut runtime, false);
        runtime.apply(
            hook_completed(
                &hook,
                "post_compaction",
                json!({"type":"continue","additions":additions}),
            ),
            idle()
                .observe(manual_compaction_completed(&request, "short"))
                .observe(json!({
                    "type":"warning","turn_id":null,"code":"post_compaction_hook_failed",
                    "message":"Post-compaction hook failed; keeping the rebuilt context.",
                    "details":{"code":"invalid_post_compaction_result","hook_binding_ids":[BINDING]}
                })),
        );
    }
}

/// *Prepare*: A post-compaction hook pending between Turns and one pending inside a Turn, each
/// checkpoint with a field a newer build wrote on the turn state, on the pending hook and on its
/// input.
/// *Do*: Load and restore each, then checkpoint it again.
/// *Assert*: The new checkpoint writes every one of those fields back where it was (ADR 0044).
#[test]
fn a_pending_post_compaction_hook_writes_back_the_fields_a_newer_build_wrote() {
    for in_turn in [false, true] {
        // Prepare
        let (config, runtime, state_path) = if in_turn {
            let mut config = automatic_compaction_config();
            add_always_hook(&mut config, HookPoint::PostCompaction);
            let mut runtime = SynchronousRuntime::new_with_history(
                config.clone(),
                vec![
                    Message::user_text(large_text("old request")),
                    assistant_text("old answer"),
                    Message::user_text("latest"),
                    assistant_text("working"),
                ],
            );
            let request = start_continued_turn(&mut runtime, "active");
            runtime.apply(
                summary_completion(&request, "accepted"),
                running("active").dispatch(expected_hook(&request, "accepted")),
            );
            (config, runtime, "/turn/phase")
        } else {
            let mut config = config();
            add_always_hook(&mut config, HookPoint::PostCompaction);
            let mut runtime = SynchronousRuntime::new_with_history(
                config.clone(),
                vec![Message::user_text("hello"), assistant_text("hi")],
            );
            manual_hook(&mut runtime, false);
            (config, runtime, "/turn")
        };
        let mut saved = runtime.checkpoint_value();
        for path in [
            state_path.to_string(),
            format!("{state_path}/pending"),
            format!("{state_path}/pending/input"),
        ] {
            saved.pointer_mut(&path).unwrap()["newer_field"] = json!(path);
        }

        // Do
        let checkpoint = Checkpoint::load(&saved.to_string()).expect("the checkpoint loads");
        let session =
            HarnessSession::restore(config, checkpoint, 0).expect("the checkpoint restores");

        // Assert
        assert_eq!(
            serde_json::to_value(session.checkpoint().unwrap()).unwrap(),
            saved,
            "in turn: {in_turn}"
        );
    }
}
