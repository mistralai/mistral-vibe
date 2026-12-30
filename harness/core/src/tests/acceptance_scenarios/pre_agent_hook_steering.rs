use super::*;

fn config_with_pre_agent_hook() -> HarnessConfig {
    let mut config = config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreAgentTurn);
    config
}

fn pre_agent_hook(text: &str) -> Value {
    hook_call(
        "pre_agent_turn",
        &["test-hook-0-PreAgentTurn"],
        json!({"user_content": [{"type": "text", "text": text}]}),
    )
}

fn continue_with(text: &str) -> Value {
    json!({"type": "continue", "user_content": [{"type": "text", "text": text}]})
}

///
/// *Prepare*: A turn waits on its pre-agent hook.
/// *Do*: Steer the turn, restart from the checkpoint, then let the hook continue with rewritten content.
/// *Assert*: Core keeps the hook, says the turn's input is committed, starts the turn with the
/// hook's content, and the first model input carries the steering right after it.
///
#[test]
fn steering_during_the_pre_agent_hook_follows_the_message_it_passes_on() {
    // Prepare
    let turn_id = "turn-steer-pre-agent-hook";
    let mut runtime = SynchronousRuntime::new(config_with_pre_agent_hook());
    let hook = runtime
        .apply(
            user_message(turn_id, "find flights to Lisbon", "queue"),
            running(turn_id)
                .dispatch(pre_agent_hook("find flights to Lisbon"))
                .observe(turn_started(turn_id, "find flights to Lisbon")),
        )
        .only_action();

    // Do
    runtime.receive_steering(turn_id, "only direct ones", &[&hook]);
    runtime.restart_from_checkpoint();
    let completion = runtime
        .apply(
            hook_completed(
                &hook,
                "pre_agent_turn",
                continue_with("find flights to Lisbon, as JSON"),
            ),
            running(turn_id)
                .observe(with_held_steering(
                    turn_input_settled_committed(turn_id, "find flights to Lisbon"),
                    &["only direct ones"],
                ))
                .dispatch(llm_call(0))
                .observe(turn_steered(turn_id, "only direct ones")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[
            model_system(),
            model_user_text("find flights to Lisbon, as JSON"),
            model_user_text("only direct ones"),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &completion, "two direct flights");
}

///
/// *Prepare*: A turn waits on its pre-agent hook, with a pre-LLM hook after it, and took
/// steering; its checkpoint has a field a newer build wrote on the steering's queue entry.
/// *Do*: Restore that checkpoint and let the pre-agent hook pass the message on.
/// *Assert*: The steering stays queued for the pre-LLM hook, and the next checkpoint writes the
/// field back on its queue entry (ADR 0044).
///
#[test]
fn steering_queued_past_the_pre_agent_hook_keeps_the_fields_a_newer_build_wrote() {
    // Prepare
    let turn_id = "turn-steer-keeps-fields";
    let mut config = config_with_pre_agent_hook();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreLlmCall);
    let mut runtime = SynchronousRuntime::new(config.clone());
    let hook = runtime
        .apply(
            user_message(turn_id, "find flights to Lisbon", "queue"),
            running(turn_id)
                .dispatch(pre_agent_hook("find flights to Lisbon"))
                .observe(turn_started(turn_id, "find flights to Lisbon")),
        )
        .only_action();
    runtime.receive_steering(turn_id, "only direct ones", &[&hook]);
    let mut saved = runtime.checkpoint_value();
    assert_eq!(saved["pending_input"][0]["type"], "steering");
    saved["pending_input"][0]["newer_field"] = json!("kept");
    runtime.restore_checkpoint_value(saved, config);

    // Do
    runtime.apply(
        hook_completed(
            &hook,
            "pre_agent_turn",
            continue_with("find flights to Lisbon"),
        ),
        running(turn_id)
            .observe(with_held_steering(
                turn_input_settled_committed(turn_id, "find flights to Lisbon"),
                &["only direct ones"],
            ))
            .dispatch(hook_call(
                "pre_llm_call",
                &["test-hook-1-PreLlmCall"],
                Value::Null,
            )),
    );

    // Assert
    let pending = &runtime.checkpoint_value()["pending_input"];
    assert_eq!(pending[0]["type"], "steering", "{pending}");
    assert_eq!(pending[0]["newer_field"], "kept", "{pending}");
}

///
/// *Prepare*: For each way a turn can end before its pre-agent hook passes a message on (skip,
/// hook failure, interrupt), a turn waits on its hook and took steering.
/// *Do*: End the turn that way, then run the next turn through its own hook.
/// *Assert*: The turn ends with its usual terminal Observation and no second start, and the next
/// model input has neither the ended turn's message nor its steering.
///
#[test]
fn steering_during_the_pre_agent_hook_ends_with_a_turn_the_hook_does_not_continue() {
    let hook_error = json!({
        "code": "hook_failed_for_test",
        "message": "the pre-agent hook failed",
        "retryable": false,
        "details": null,
    });
    let skip_reason = vec![json!({"type": "text", "text": "out of scope"})];
    for ending in ["skip", "hook failure", "interrupt"] {
        // Prepare
        let turn_id = "turn-ended-in-hook";
        let next_turn_id = "turn-after-hook";
        let mut runtime = SynchronousRuntime::new(config_with_pre_agent_hook());
        let hook = runtime
            .apply(
                user_message(turn_id, "find flights to Lisbon", "queue"),
                running(turn_id)
                    .dispatch(pre_agent_hook("find flights to Lisbon"))
                    .observe(turn_started(turn_id, "find flights to Lisbon")),
            )
            .only_action();
        runtime.receive_steering(turn_id, "only direct ones", &[&hook]);

        // Do
        let (end_command, ended) = match ending {
            "skip" => (
                hook_completed(
                    &hook,
                    "pre_agent_turn",
                    json!({"type": "skip", "reason": skip_reason}),
                ),
                completed(turn_id, skip_reason.clone())
                    .observe(with_held_steering(
                        turn_input_discarded(turn_id, "skipped", "find flights to Lisbon"),
                        &["only direct ones"],
                    ))
                    .observe(turn_completed_skipped(turn_id, skip_reason.clone())),
            ),
            "hook failure" => (
                json!({"type": "hook_failed", "action_id": action_id(&hook), "error": hook_error}),
                failed(turn_id, hook_error.clone())
                    .observe(with_held_steering(
                        turn_input_discarded(turn_id, "failure", "find flights to Lisbon"),
                        &["only direct ones"],
                    ))
                    .observe(json!({
                        "type": "turn_failed",
                        "turn_id": turn_id,
                        "error": hook_error,
                    })),
            ),
            _ => (
                json!({"type": "interrupt", "expected_turn_id": turn_id, "reason": "stop"}),
                interrupted(turn_id, "stop")
                    .observe(with_held_steering(
                        turn_input_discarded(turn_id, "interrupt", "find flights to Lisbon"),
                        &["only direct ones"],
                    ))
                    .observe(turn_interrupted(turn_id, "stop"))
                    .observe(action_abandoned(turn_id, &hook, "interrupt")),
            ),
        };
        runtime.apply(end_command, ended);
        let next_hook = runtime
            .apply(
                user_message(next_turn_id, "next request", "queue"),
                running(next_turn_id)
                    .dispatch(pre_agent_hook("next request"))
                    .observe(turn_started(next_turn_id, "next request")),
            )
            .only_action();
        let completion = runtime
            .apply(
                hook_completed(&next_hook, "pre_agent_turn", continue_with("next request")),
                running(next_turn_id)
                    .observe(turn_input_settled_committed(next_turn_id, "next request"))
                    .dispatch(llm_call(0)),
            )
            .only_action();

        // Assert
        runtime.assert_last_model_message_update(
            &completion,
            "replace",
            &[model_system(), model_user_text("next request")],
        );
    }
}

///
/// *Prepare*: For each way a turn can end without completing (interrupt, hook failure, Runtime
/// failure), a turn waits on its pre-agent hook, and another turn's hook already passed its
/// message on to a model call.
/// *Do*: End each turn that way.
/// *Assert*: The terminal Observation of the turn whose hook still held its message says its input
/// was discarded; the one whose hook passed it on omits the field.
///
#[test]
fn a_turn_that_ends_before_its_pre_agent_hook_passes_its_message_says_its_input_was_discarded() {
    let error = json!({
        "code": "ended_for_test",
        "message": "the turn ended",
        "retryable": false,
        "details": null,
    });
    for ending in ["interrupt", "hook failure", "runtime failure"] {
        // Prepare
        let held_turn_id = "turn-held-by-hook";
        let mut held = SynchronousRuntime::new(config_with_pre_agent_hook());
        let hook = held
            .apply(
                user_message(held_turn_id, "find flights to Lisbon", "queue"),
                running(held_turn_id)
                    .dispatch(pre_agent_hook("find flights to Lisbon"))
                    .observe(turn_started(held_turn_id, "find flights to Lisbon")),
            )
            .only_action();
        let passed_turn_id = "turn-passed-by-hook";
        let mut passed = SynchronousRuntime::new(config_with_pre_agent_hook());
        let passed_hook = passed
            .apply(
                user_message(passed_turn_id, "find flights to Porto", "queue"),
                running(passed_turn_id)
                    .dispatch(pre_agent_hook("find flights to Porto"))
                    .observe(turn_started(passed_turn_id, "find flights to Porto")),
            )
            .only_action();
        let completion = passed
            .apply(
                hook_completed(
                    &passed_hook,
                    "pre_agent_turn",
                    continue_with("find flights to Porto"),
                ),
                running(passed_turn_id)
                    .observe(turn_input_settled_committed(
                        passed_turn_id,
                        "find flights to Porto",
                    ))
                    .dispatch(llm_call(0)),
            )
            .only_action();

        // Do
        match ending {
            "interrupt" => {
                held.apply(
                    json!({"type": "interrupt", "expected_turn_id": held_turn_id, "reason": "stop"}),
                    interrupted(held_turn_id, "stop")
                        .observe(turn_input_discarded(held_turn_id, "interrupt", "find flights to Lisbon"))
                        .observe(turn_interrupted(held_turn_id, "stop"))
                        .observe(action_abandoned(held_turn_id, &hook, "interrupt")),
                );
                passed.apply(
                    json!({"type": "interrupt", "expected_turn_id": passed_turn_id, "reason": "stop"}),
                    interrupted(passed_turn_id, "stop")
                        .observe(agent_completion_candidate_discarded(
                            passed_turn_id,
                            &completion,
                            "interrupt",
                        ))
                        .observe(turn_interrupted(passed_turn_id, "stop"))
                        .observe(action_abandoned(passed_turn_id, &completion, "interrupt")),
                );
            }
            "hook failure" => {
                held.apply(
                    json!({"type": "hook_failed", "action_id": action_id(&hook), "error": error}),
                    failed(held_turn_id, error.clone())
                        .observe(turn_input_discarded(
                            held_turn_id,
                            "failure",
                            "find flights to Lisbon",
                        ))
                        .observe(json!({
                            "type": "turn_failed",
                            "turn_id": held_turn_id,
                            "error": error,
                        })),
                );
                passed.apply(
                    json!({"type": "completion_failed", "action_id": action_id(&completion), "error": error}),
                    failed(passed_turn_id, error.clone())
                        .observe(json!({
                            "type": "agent_completion_candidate_discarded",
                            "turn_id": passed_turn_id,
                            "action_id": action_id(&completion),
                            "cause": {"type": "failure", "error": error},
                        }))
                        .observe(json!({
                            "type": "turn_failed",
                            "turn_id": passed_turn_id,
                            "error": error,
                        })),
                );
            }
            _ => {
                held.apply(
                    json!({
                        "type": "fail_turn",
                        "expected_turn_id": held_turn_id,
                        "action_id": action_id(&hook),
                        "error": error,
                    }),
                    failed(held_turn_id, error.clone())
                        .observe(turn_input_discarded(
                            held_turn_id,
                            "failure",
                            "find flights to Lisbon",
                        ))
                        .observe(json!({
                            "type": "turn_failed",
                            "turn_id": held_turn_id,
                            "error": error,
                        }))
                        .observe(action_abandoned(held_turn_id, &hook, "runtime_failure")),
                );
                passed.apply(
                    json!({
                        "type": "fail_turn",
                        "expected_turn_id": passed_turn_id,
                        "action_id": action_id(&completion),
                        "error": error,
                    }),
                    failed(passed_turn_id, error.clone())
                        .observe(json!({
                            "type": "agent_completion_candidate_discarded",
                            "turn_id": passed_turn_id,
                            "action_id": action_id(&completion),
                            "cause": {"type": "failure", "error": error},
                        }))
                        .observe(json!({
                            "type": "turn_failed",
                            "turn_id": passed_turn_id,
                            "error": error,
                        }))
                        .observe(action_abandoned(
                            passed_turn_id,
                            &completion,
                            "runtime_failure",
                        )),
                );
            }
        }
    }
}

///
/// *Prepare*: A turn waits on its pre-agent hook.
/// *Do*: Another agent steers the turn with a message and its message id, restart from the
/// checkpoint, the hook skips the turn, then the next turn runs through its own hook.
/// *Assert*: Core holds the agent's message as a notification, which the skip does not drop: the
/// next turn's first model input reads it before its user message.
///
#[test]
fn agent_steering_during_the_pre_agent_hook_is_held_as_a_notification() {
    assert_agent_input_during_the_hook_is_held(
        json!({"sender_agent_path": "/root/scout", "kind": "message",
            "content": [{"type": "text", "text": "fares drop on Tuesday"}]}),
        json!({"type": "agent_message", "sender_agent_path": "/root/scout"}),
        json!([{"type": "text", "text": "fares drop on Tuesday"}]),
        json!([
            {"type": "text", "text": "Agent message from /root/scout:\n"},
            {"type": "text", "text": "fares drop on Tuesday"},
        ]),
    );
}

///
/// *Prepare*: A turn waits on its pre-agent hook.
/// *Do*: A child's result steers the turn with its message id, restart from the checkpoint, the
/// hook skips the turn, then the next turn runs through its own hook.
/// *Assert*: Core holds the result as an `agent_result` notification with its termination, which
/// the skip does not drop: the next turn's first model input reads it before its user message.
///
#[test]
fn agent_result_during_the_pre_agent_hook_is_held_with_its_termination() {
    let termination = json!({"outcome": "completed", "output": "found it"});
    assert_agent_input_during_the_hook_is_held(
        json!({"sender_agent_path": "/root/scout", "kind": "result", "termination": termination}),
        json!({"type": "agent_result", "sender_agent_path": "/root/scout", "termination": termination}),
        json!([]),
        json!([
            {"type": "text", "text": "Agent result from /root/scout:\n"},
            {"type": "text", "text": "Status: completed\nOutput: \"found it\""},
        ]),
    );
}

fn assert_agent_input_during_the_hook_is_held(
    message: Value,
    source: Value,
    content: Value,
    model_content: Value,
) {
    // Prepare
    let turn_id = "turn-agent-steer-in-hook";
    let next_turn_id = "turn-after-agent-steer";
    let mut runtime = SynchronousRuntime::new(config_with_pre_agent_hook());
    let hook = runtime
        .apply(
            user_message(turn_id, "find flights to Lisbon", "queue"),
            running(turn_id)
                .dispatch(pre_agent_hook("find flights to Lisbon"))
                .observe(turn_started(turn_id, "find flights to Lisbon")),
        )
        .only_action();
    let held = json!({"notification": {
        "id": "agent-input-1",
        "source": source,
        "level": "info",
        "message": "Agent input",
        "content": content,
    }});
    let skip_reason = vec![json!({"type": "text", "text": "out of scope"})];

    // Do
    runtime.apply(
        json!({
            "type": "agent_message", "turn_id": turn_id, "mode": "steer",
            "message_id": "agent-input-1", "message": message,
        }),
        running(turn_id)
            .keep(&hook)
            .observe(notification_received(turn_id, observed_notification(&held))),
    );
    runtime.restart_from_checkpoint();
    runtime.apply(
        hook_completed(
            &hook,
            "pre_agent_turn",
            json!({"type": "skip", "reason": skip_reason}),
        ),
        completed(turn_id, skip_reason.clone())
            .observe(turn_input_discarded(
                turn_id,
                "skipped",
                "find flights to Lisbon",
            ))
            .observe(turn_completed_skipped(turn_id, skip_reason.clone())),
    );
    let next_hook = runtime
        .apply(
            user_message(next_turn_id, "next request", "queue"),
            running(next_turn_id)
                // The next turn's hook reads the held input as context that reaches its model.
                .dispatch(hook_call(
                    "pre_agent_turn",
                    &["test-hook-0-PreAgentTurn"],
                    json!({
                        "user_content": [{"type": "text", "text": "next request"}],
                        "context_messages": [{"content": model_content.clone()}],
                    }),
                ))
                .observe(turn_started(next_turn_id, "next request")),
        )
        .only_action();
    let completion = runtime
        .apply(
            hook_completed(&next_hook, "pre_agent_turn", continue_with("next request")),
            running(next_turn_id)
                .observe(turn_input_settled_committed(next_turn_id, "next request"))
                .dispatch(llm_call(0))
                .observe(notification_delivered(
                    next_turn_id,
                    observed_notification(&held),
                )),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[
            model_system(),
            json!({"role": "user", "content": model_content}),
            model_user_text("next request"),
        ],
    );
}

///
/// *Prepare*: A turn waits on its pre-agent hook.
/// *Do*: Another agent steers the turn without a message id, then with a task, then names
/// another turn.
/// *Assert*: Core refuses all three: it could not hold the first two as a notification, and the
/// third steers a turn that is not active.
///
#[test]
fn agent_steering_during_the_pre_agent_hook_without_an_id_or_with_a_task_is_refused() {
    // Prepare
    let turn_id = "turn-agent-steer-refused";
    let mut runtime = SynchronousRuntime::new(config_with_pre_agent_hook());
    runtime.apply(
        user_message(turn_id, "find flights to Lisbon", "queue"),
        running(turn_id)
            .dispatch(pre_agent_hook("find flights to Lisbon"))
            .observe(turn_started(turn_id, "find flights to Lisbon")),
    );
    let refused = |message: &str| {
        json!({"code": "invalid_command", "error": {
            "code": "invalid_command", "message": message,
            "retryable": false, "details": null,
        }})
    };

    // Do / Assert
    runtime.reject(
        json!({
            "type": "agent_message", "turn_id": turn_id, "mode": "steer",
            "message": {"sender_agent_path": "/root/scout", "kind": "message",
                "content": [{"type": "text", "text": "fares drop on Tuesday"}]},
        }),
        refused("agent steering during the pre_agent_turn hook requires message_id"),
    );
    runtime.reject(
        json!({
            "type": "agent_message", "turn_id": turn_id, "mode": "steer",
            "message_id": "agent-task-1",
            "message": {"sender_agent_path": "/root", "kind": "task",
                "context": {"type": "current", "recipient_agent_path": "/root/scout"},
                "content": [{"type": "text", "text": "compare fares"}]},
        }),
        refused("a task cannot steer a turn awaiting its pre-agent hook"),
    );
    runtime.reject(
        json!({
            "type": "agent_message", "turn_id": "turn-other", "mode": "steer",
            "message_id": "agent-input-1",
            "message": {"sender_agent_path": "/root/scout", "kind": "message",
                "content": [{"type": "text", "text": "fares drop on Tuesday"}]},
        }),
        refused(&format!(
            "steer turn mismatch: expected {turn_id:?}, got \"turn-other\""
        )),
    );
}

///
/// *Prepare*: A turn waits on its pre-agent hook, and another agent steers it with its message id.
/// *Do*: The hook continues the turn.
/// *Assert*: The turn's first model input reads the held agent input with the turn's request.
///
#[test]
fn agent_steering_held_during_the_pre_agent_hook_reaches_the_continued_turn() {
    // Prepare
    let turn_id = "turn-agent-steer-then-continue";
    let mut runtime = SynchronousRuntime::new(config_with_pre_agent_hook());
    let hook = runtime
        .apply(
            user_message(turn_id, "find flights to Lisbon", "queue"),
            running(turn_id)
                .dispatch(pre_agent_hook("find flights to Lisbon"))
                .observe(turn_started(turn_id, "find flights to Lisbon")),
        )
        .only_action();
    let held = json!({"notification": {
        "id": "agent-input-1",
        "source": {"type": "agent_message", "sender_agent_path": "/root/scout"},
        "level": "info",
        "message": "Agent input",
        "content": [{"type": "text", "text": "fares drop on Tuesday"}],
    }});
    runtime.apply(
        json!({
            "type": "agent_message", "turn_id": turn_id, "mode": "steer",
            "message_id": "agent-input-1",
            "message": {"sender_agent_path": "/root/scout", "kind": "message",
                "content": [{"type": "text", "text": "fares drop on Tuesday"}]},
        }),
        running(turn_id)
            .keep(&hook)
            .observe(notification_received(turn_id, observed_notification(&held))),
    );

    // Do
    let completion = runtime
        .apply(
            hook_completed(
                &hook,
                "pre_agent_turn",
                continue_with("find flights to Lisbon"),
            ),
            running(turn_id)
                .observe(turn_input_settled_committed(
                    turn_id,
                    "find flights to Lisbon",
                ))
                .dispatch(llm_call(0))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&held),
                )),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[
            model_system(),
            json!({"role": "user", "content": [
                {"type": "text", "text": "Agent message from /root/scout:\n"},
                {"type": "text", "text": "fares drop on Tuesday"},
            ]}),
            model_user_text("find flights to Lisbon"),
        ],
    );
}

///
/// *Prepare*: A turn without a pre-agent hook waits on its model call.
/// *Do*: Another agent steers it with its message id.
/// *Assert*: The message id changes nothing: Core takes the input as steering, as without one.
///
#[test]
fn agent_steering_with_a_message_id_outside_the_pre_agent_hook_is_steering() {
    // Prepare
    let turn_id = "turn-agent-steer-with-id";
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime
        .apply(
            user_message(turn_id, "find flights to Lisbon", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "find flights to Lisbon")),
        )
        .only_action();
    let message = json!([
        {"type": "text", "text": "Agent message from /root/scout:\n"},
        {"type": "text", "text": "fares drop on Tuesday"},
    ]);

    // Do
    runtime.apply(
        json!({
            "type": "agent_message", "turn_id": turn_id, "mode": "steer",
            "message_id": "agent-input-1",
            "message": {"sender_agent_path": "/root/scout", "kind": "message",
                "content": [{"type": "text", "text": "fares drop on Tuesday"}]},
        }),
        running(turn_id).keep(&first).observe(json!({
            "type": "turn_steering_received", "turn_id": turn_id, "content": message,
        })),
    );
    let next = runtime
        .apply(
            text_completion(&first, "searching"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(turn_id, &first, "searching"))
                .observe(json!({"type": "turn_steered", "turn_id": turn_id, "content": message})),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next,
        "append",
        &[
            model_assistant_text("searching"),
            json!({"role": "user", "content": message}),
        ],
    );
}
