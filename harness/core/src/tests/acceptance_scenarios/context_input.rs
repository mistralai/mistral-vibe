use rstest::rstest;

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
    let mut runtime = SynchronousRuntime::new(config_with_pre_agent_hook());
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
    interrupt_turn(&mut runtime, turn_1, &completion_1, "stopped early");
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

fn config_with_pre_agent_hook() -> HarnessConfig {
    let mut cfg = config();
    crate::core::testing::add_always_hook(&mut cfg, HookPoint::PreAgentTurn);
    cfg
}

fn start_hooked_turn(
    rt: &mut SynchronousRuntime,
    turn: &str,
    text: Option<&str>,
    ctx: &[&str],
) -> Value {
    let (cmd, obs, content, mut input) = match text {
        Some(t) => {
            let content = json!([{"type": "text", "text": t}]);
            (
                user_message(turn, t, "queue"),
                turn_started(turn, t),
                content.clone(),
                json!({"user_content": content}),
            )
        }
        None => (
            context_input(turn, "queue", None),
            context_turn_started(turn, json!([])),
            json!([]),
            json!({"user_content": [], "input_kind": "context"}),
        ),
    };
    if !ctx.is_empty() {
        input["context_messages"] = ctx
            .iter()
            .map(|c| json!({"content": [{"type": "text", "text": c}]}))
            .collect();
    }
    let expected = hook_call("pre_agent_turn", &["test-hook-0-PreAgentTurn"], input);
    let hook = rt
        .apply(cmd, running(turn).dispatch(expected.clone()).observe(obs))
        .only_action();
    assert_eq!(hook["input"], expected["input"]);
    rt.apply(
        hook_completed(
            &hook,
            "pre_agent_turn",
            json!({"type": "continue", "user_content": content}),
        ),
        running(turn)
            .observe(turn_input_settled(
                turn,
                json!({"type": "committed"}),
                content,
            ))
            .dispatch(llm_call(0)),
    )
    .only_action()
}

fn interrupt_turn(rt: &mut SynchronousRuntime, turn: &str, c: &Value, reason: &str) {
    rt.apply(
        json!({"type": "interrupt", "expected_turn_id": turn, "reason": reason}),
        interrupted(turn, reason)
            .observe(agent_completion_candidate_discarded(turn, c, "interrupt"))
            .observe(turn_interrupted(turn, reason))
            .observe(action_abandoned(turn, c, "interrupt")),
    );
}

#[rstest]
#[case::interrupt(false)]
#[case::max_iterations(true)]
fn undelivered_steered_context_input_reaches_the_next_turns_pre_agent_hook(
    #[case] hit_limit: bool,
) {
    let mut cfg = config_with_pre_agent_hook();
    if hit_limit {
        cfg.settings.turn.max_iterations = Some(1);
    }
    let mut rt = SynchronousRuntime::new(cfg);
    let c1 = start_hooked_turn(&mut rt, "turn-1", Some("fix the build"), &[]);
    rt.apply(
        context_input("turn-1", "steer", Some("CI failed on main")),
        running("turn-1").keep(&c1),
    );

    if hit_limit {
        let out = vec![json!({"type": "text", "text": "partial fix"})];
        rt.apply(
            text_completion(&c1, "partial fix"),
            completed("turn-1", out.clone())
                .observe(assistant_text_committed("turn-1", &c1, "partial fix"))
                .observe(turn_completed_at_iteration_limit("turn-1", out)),
        );
    } else {
        interrupt_turn(&mut rt, "turn-1", &c1, "cancelled");
    }
    rt.restart_from_checkpoint();
    let c2 = start_hooked_turn(&mut rt, "turn-2", Some("try again"), &["CI failed on main"]);

    let mut expected = vec![model_system(), model_user_text("fix the build")];
    if hit_limit {
        expected.push(model_assistant_text("partial fix"));
    }
    expected.extend([
        model_context_text("CI failed on main"),
        model_user_text("try again"),
    ]);
    rt.assert_last_model_message_update(&c2, "replace", &expected);
}

#[test]
fn empty_queued_context_input_starts_a_turn_after_undelivered_steered_context() {
    let mut rt = SynchronousRuntime::new(config_with_pre_agent_hook());
    let c1 = start_hooked_turn(&mut rt, "turn-1", Some("fix the build"), &[]);
    rt.apply(
        context_input("turn-1", "steer", Some("CI failed on main")),
        running("turn-1").keep(&c1),
    );
    interrupt_turn(&mut rt, "turn-1", &c1, "cancelled");
    rt.restart_from_checkpoint();

    let c2 = start_hooked_turn(&mut rt, "turn-2", None, &["CI failed on main"]);
    rt.assert_last_model_message_update(
        &c2,
        "replace",
        &[
            model_system(),
            model_user_text("fix the build"),
            model_context_text("CI failed on main"),
        ],
    );
}

#[test]
fn undelivered_context_message_on_normal_completion_reaches_the_next_turns_pre_agent_hook() {
    let mut rt = SynchronousRuntime::new(config_with_pre_agent_hook());
    let c1 = start_hooked_turn(&mut rt, "turn-1", Some("fix the build"), &[]);
    rt.apply(
        instructions_support::context_message("Deployments are frozen"),
        running("turn-1").keep(&c1),
    );
    rt.finish_turn_with_text("turn-1", &c1, "fixed");
    rt.restart_from_checkpoint();
    start_hooked_turn(
        &mut rt,
        "turn-2",
        Some("ship it"),
        &["Deployments are frozen"],
    );
}

#[test]
fn mixed_undelivered_steering_keeps_prefix_with_ended_turn_and_waits_trailing_context() {
    use instructions_support::context_message;

    let mut rt = SynchronousRuntime::new(config_with_pre_agent_hook());
    let c1 = start_hooked_turn(&mut rt, "turn-1", Some("fix the build"), &[]);
    rt.apply(context_message("C1"), running("turn-1").keep(&c1));
    rt.receive_steering("turn-1", "U1", &[&c1]);
    rt.apply(context_message("C2"), running("turn-1").keep(&c1));
    interrupt_turn(&mut rt, "turn-1", &c1, "cancelled");
    rt.restart_from_checkpoint();

    let c2 = start_hooked_turn(&mut rt, "turn-2", Some("next"), &["C2"]);
    rt.assert_last_model_message_update(
        &c2,
        "replace",
        &[
            model_system(),
            model_user_text("fix the build"),
            model_context_text("C1"),
            model_user_text("U1"),
            model_context_text("C2"),
            model_user_text("next"),
        ],
    );
}
