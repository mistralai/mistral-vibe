use super::*;

fn context_input(turn_id: &str, mode: &str, text: Option<&str>) -> Value {
    let mut command = json!({"type": "context_input", "turn_id": turn_id, "mode": mode});
    if let Some(text) = text {
        command["content"] = json!([{"type": "text", "text": text}]);
    }
    command
}

fn context_turn_started(turn_id: &str, content: Value) -> Value {
    json!({
        "type": "turn_started",
        "turn_id": turn_id,
        "content": content,
        "input_kind": "context",
    })
}

/// *Prepare*: An idle session.
/// *Do*: Queue a context input with content.
/// *Assert*: Core starts a context turn with one injected context message.
#[test]
fn queued_context_input_starts_a_turn() {
    // Prepare
    let turn_id = "turn-ctx-queue";
    let mut runtime = SynchronousRuntime::new(config());

    // Do
    let completion = runtime
        .apply(
            context_input(turn_id, "queue", Some("CI failed on main")),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_turn_started(
                    turn_id,
                    json!([{"type": "text", "text": "CI failed on main"}]),
                )),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[model_system(), model_context_text("CI failed on main")],
    );
    runtime.finish_turn_with_text(turn_id, &completion, "looking at CI");
}

/// *Prepare*: A user turn with one model completion in flight.
/// *Do*: Steer it with a context input, restore from checkpoint, then finish the completion.
/// *Assert*: The context survives restore, extends the same turn, and emits no `turn_steered`.
#[test]
fn steered_context_input_extends_the_turn_without_turn_steered() {
    // Prepare
    let turn_id = "turn-ctx-steer";
    let mut runtime = SynchronousRuntime::new(config());
    let original = runtime.start_turn(turn_id, "fix the build");

    // Do
    runtime.apply(
        context_input(turn_id, "steer", Some("CI failed again")),
        running(turn_id).keep(&original),
    );
    runtime.restart_from_checkpoint();
    let follow_up = runtime
        .apply(
            text_completion(&original, "pushed a fix"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(turn_id, &original, "pushed a fix")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &follow_up,
        "replace",
        &[
            model_system(),
            model_user_text("fix the build"),
            model_assistant_text("pushed a fix"),
            model_context_text("CI failed again"),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &follow_up, "fixed again");
}

/// *Prepare*: A session with a pre-agent hook.
/// *Do*: Queue a context input, restore from checkpoint mid-hook, and continue with empty content.
/// *Assert*: The hook reads `input_kind: "context"` and `context_messages`, and the turn runs on it.
#[test]
fn the_pre_agent_hook_reads_context_sent_alone_as_context_messages() {
    // Prepare
    let turn_id = "turn-hook-context-only";
    let mut harness_config = config();
    crate::core::testing::add_always_hook(&mut harness_config, HookPoint::PreAgentTurn);
    let mut runtime = SynchronousRuntime::new(harness_config);
    let log = json!([{"type": "text", "text": "CI log: 3 failures"}]);
    let call = hook_call(
        "pre_agent_turn",
        &["test-hook-0-PreAgentTurn"],
        json!({
            "user_content": [],
            "input_kind": "context",
            "context_messages": [{"content": log}],
        }),
    );

    // Do
    let hook = runtime
        .apply(
            context_input(turn_id, "queue", Some("CI log: 3 failures")),
            running(turn_id)
                .dispatch(call.clone())
                .observe(context_turn_started(turn_id, log.clone())),
        )
        .only_action();
    runtime.restart_from_checkpoint();
    let completion = runtime
        .apply(
            hook_completed(
                &hook,
                "pre_agent_turn",
                json!({"type": "continue", "user_content": []}),
            ),
            running(turn_id)
                .observe(turn_input_settled(
                    turn_id,
                    json!({"type": "committed"}),
                    json!([]),
                ))
                .dispatch(llm_call(0)),
        )
        .only_action();

    // Assert
    assert_eq!(hook["input"], call["input"]);
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[model_system(), model_context_text("CI log: 3 failures")],
    );
}

/// *Prepare*: A context-only turn interrupted before any reply, restored from checkpoint.
/// *Do*: Queue an empty context input.
/// *Assert*: Rejected, because the ended turn's input is not waiting context.
#[test]
fn ended_context_only_turn_is_not_treated_as_waiting_context_for_next_turn() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    let turn_1 = "turn-ctx-1";
    let completion_1 = runtime
        .apply(
            context_input(turn_1, "queue", Some("Turn 1 context")),
            running(turn_1)
                .dispatch(llm_call(0))
                .observe(context_turn_started(
                    turn_1,
                    json!([{"type": "text", "text": "Turn 1 context"}]),
                )),
        )
        .only_action();
    runtime.apply(
        json!({"type": "interrupt", "expected_turn_id": turn_1, "reason": "stopped early"}),
        interrupted(turn_1, "stopped early")
            .observe(json!({
                "type": "agent_completion_candidate_discarded",
                "turn_id": turn_1,
                "action_id": action_id(&completion_1),
                "cause": {"type": "interrupt"},
            }))
            .observe(turn_interrupted(turn_1, "stopped early"))
            .observe(json!({
                "type": "action_abandoned",
                "turn_id": turn_1,
                "action_id": action_id(&completion_1),
                "cause": "interrupt",
            })),
    );
    runtime.restart_from_checkpoint();

    // Do / Assert
    runtime.reject(
        context_input("turn-ctx-empty", "queue", None),
        json!({
            "code": "invalid_command",
            "error": {
                "code": "invalid_command",
                "message": "context input without content needs notifications or context waiting for the turn",
                "retryable": false,
                "details": null,
            },
        }),
    );
}
