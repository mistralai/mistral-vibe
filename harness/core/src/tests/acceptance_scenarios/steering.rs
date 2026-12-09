use super::*;

///
/// *Prepare*: A turn has one model completion in flight.
/// *Do*: Steer before that completion returns, then finish the retained completion.
/// *Assert*: Core keeps the original completion, commits its tool-free assistant message,
/// inserts steering after it, and continues the same turn with one new completion.
///
#[test]
fn steering_while_completion_is_running_waits_for_its_assistant_message() {
    // Prepare
    let turn_id = "turn-steer-completion";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "first direction");

    // Do
    runtime.receive_steering(turn_id, "changed direction", &[&original_completion]);
    runtime.restart_from_checkpoint();
    let follow_up_completion = runtime
        .apply(
            text_completion(&original_completion, "answer before steering"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(
                    turn_id,
                    &original_completion,
                    "answer before steering",
                ))
                .observe(turn_steered(turn_id, "changed direction")),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "replace",
        &[
            model_system(),
            model_user_text("first direction"),
            model_assistant_text("answer before steering"),
            model_user_text("changed direction"),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &follow_up_completion, "changed answer");

    // Assert
    assert_ne!(
        action_id(&original_completion),
        action_id(&follow_up_completion)
    );
}

///
/// *Prepare*: A post-LLM hook is running for a text completion candidate.
/// *Do*: Steer before the hook returns, then accept the retained candidate.
/// *Assert*: Core keeps the hook, commits the accepted assistant message, inserts steering
/// after it, and runs the normal post-LLM hook pipeline for the follow-up completion.
///
#[test]
fn steering_while_hook_is_running_waits_for_the_accepted_assistant_message() {
    // Prepare
    let turn_id = "turn-steer-hook";
    let mut runtime = SynchronousRuntime::new(config_with_post_llm_hook());
    let original_completion = runtime.start_turn(turn_id, "first direction");
    let retained_hook = runtime
        .apply(
            text_completion(&original_completion, "draft before steering"),
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &["test-hook-0-PostLlmCall"],
                json!({"candidate": text_candidate("draft before steering")}),
            )),
        )
        .only_action();

    // Do
    runtime.receive_steering(turn_id, "changed direction", &[&retained_hook]);
    runtime.restart_from_checkpoint();
    let follow_up_completion = runtime
        .apply(
            hook_completed(
                &retained_hook,
                "post_llm_call",
                json!({"type": "accept", "acceptance": {"type": "candidate"}}),
            ),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(
                    turn_id,
                    &original_completion,
                    "draft before steering",
                ))
                .observe(turn_steered(turn_id, "changed direction")),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "replace",
        &[
            model_system(),
            model_user_text("first direction"),
            model_assistant_text("draft before steering"),
            model_user_text("changed direction"),
        ],
    );
    let follow_up_hook = runtime
        .apply(
            text_completion(&follow_up_completion, "changed answer"),
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &["test-hook-0-PostLlmCall"],
                json!({"candidate": text_candidate("changed answer")}),
            )),
        )
        .only_action();
    runtime.apply(
        hook_completed(
            &follow_up_hook,
            "post_llm_call",
            json!({"type": "accept", "acceptance": {"type": "candidate"}}),
        ),
        completed(
            turn_id,
            vec![json!({"type": "text", "text": "changed answer"})],
        )
        .observe(assistant_text_committed(
            turn_id,
            &follow_up_completion,
            "changed answer",
        ))
        .observe(turn_completed(turn_id, "changed answer")),
    );

    // Assert
    assert_eq!(retained_hook["hook"], "post_llm_call");
    assert_eq!(follow_up_hook["hook"], "post_llm_call");
}

///
/// *Prepare*: Two direct filesystem Actions from one model tool-call batch are executing in parallel.
/// *Do*: Steer while both remain in flight, then return their results one at a time.
/// *Assert*: Core keeps both tools, waits for the complete batch, inserts steering after both
/// model-visible tool messages, and continues the same turn with one completion.
///
#[test]
fn steering_while_tools_are_running_waits_for_the_complete_tool_batch() {
    // Prepare
    let turn_id = "turn-steer-tool";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "read both files");
    let calls = vec![
        tool_call("steer-tool-a", "read_file", json!({"path": "a.txt"})),
        tool_call("steer-tool-b", "read_file", json!({"path": "b.txt"})),
    ];
    let tools = runtime
        .complete_with_tool_calls(
            turn_id,
            &original_completion,
            &calls,
            [
                runtime_tool("file_system.read_file", json!({"path": "a.txt"})),
                runtime_tool("file_system.read_file", json!({"path": "b.txt"})),
            ],
        )
        .actions();
    let [first_tool, second_tool]: [Value; 2] = tools.try_into().expect("two tools are running");

    // Do
    runtime.receive_steering(
        turn_id,
        "change direction after both results",
        &[&first_tool, &second_tool],
    );
    runtime.restart_from_checkpoint();
    let first_result = text_tool_success(&first_tool, "a contents");
    runtime.apply(
        first_result.clone(),
        running(turn_id)
            .keep(&second_tool)
            .observe_completed_tool_result(&first_tool, &first_result, 0),
    );
    let second_result = text_tool_success(&second_tool, "b contents");
    let follow_up_completion = runtime
        .apply(
            second_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&second_tool, &second_result, 0)
                .observe(turn_steered(turn_id, "change direction after both results")),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "replace",
        &[
            model_system(),
            model_user_text("read both files"),
            model_assistant_tool_calls(&calls),
            model_tool_text("steer-tool-a", "read_file", "a contents"),
            model_tool_text("steer-tool-b", "read_file", "b contents"),
            model_user_text("change direction after both results"),
        ],
    );
    runtime.finish_turn_with_text(
        turn_id,
        &follow_up_completion,
        "redirected after both tools",
    );

    // Assert
    assert_eq!(first_tool["call_id"], "steer-tool-a");
    assert_eq!(second_tool["call_id"], "steer-tool-b");
}

///
/// *Prepare*: One completion is pending for an active turn.
/// *Do*: Receive two steering messages with one notification between them, then restore and finish the retained completion.
/// *Assert*: Core preserves admission order across sources and emits one delivery Observation for each input.
///
#[test]
fn steering_and_notifications_keep_their_shared_admission_order() {
    // Prepare
    let turn_id = "turn-multiple-steering";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "prepare the first answer");
    let notification = notification(
        "notification-between-steering",
        "background evidence is ready",
    );

    // Do
    runtime.receive_steering(turn_id, "use the first correction", &[&original_completion]);
    runtime.receive_notification(turn_id, &notification, &[&original_completion]);
    runtime.receive_steering(
        turn_id,
        "then use the second correction",
        &[&original_completion],
    );
    runtime.restart_from_checkpoint();
    let follow_up_completion = runtime
        .apply(
            text_completion(&original_completion, "answer before both corrections"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(
                    turn_id,
                    &original_completion,
                    "answer before both corrections",
                ))
                .observe(turn_steered(turn_id, "use the first correction"))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notification),
                ))
                .observe(turn_steered(turn_id, "then use the second correction")),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "replace",
        &[
            model_system(),
            model_user_text("prepare the first answer"),
            model_assistant_text("answer before both corrections"),
            model_user_text("use the first correction"),
            model_notifications(&[&notification]),
            model_user_text("then use the second correction"),
        ],
    );
    runtime.finish_turn_with_text(
        turn_id,
        &follow_up_completion,
        "answer with both corrections and the evidence",
    );

    // Assert
    assert_ne!(
        action_id(&original_completion),
        action_id(&follow_up_completion)
    );
}

///
/// *Prepare*: One completion is pending for an active turn.
/// *Do*: Receive a context message, a notification, then steering, and restore and finish the
/// retained completion.
/// *Assert*: The next model call reads the three in the order Core received them.
///
#[test]
fn context_notifications_and_steering_keep_their_admission_order() {
    // Prepare
    let turn_id = "turn-context-notification-steer";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "prepare the answer");
    let notification = notification("notification-after-context", "background evidence is ready");

    // Do
    runtime.apply(
        json!({
            "type": "context_message",
            "content": [{"type": "text", "text": "github is down"}],
        }),
        running(turn_id).keep(&original_completion),
    );
    runtime.receive_notification(turn_id, &notification, &[&original_completion]);
    runtime.receive_steering(turn_id, "use the evidence", &[&original_completion]);
    runtime.restart_from_checkpoint();
    let follow_up_completion = runtime
        .apply(
            text_completion(&original_completion, "first answer"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(
                    turn_id,
                    &original_completion,
                    "first answer",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notification),
                ))
                .observe(turn_steered(turn_id, "use the evidence")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "replace",
        &[
            model_system(),
            model_user_text("prepare the answer"),
            model_assistant_text("first answer"),
            model_context_text("github is down"),
            model_notifications(&[&notification]),
            model_user_text("use the evidence"),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &follow_up_completion, "answer with the evidence");
}

///
/// *Prepare*: One completion is pending for an active turn.
/// *Do*: Receive a notification, a context message, then steering, and restore and finish the
/// retained completion.
/// *Assert*: The next model call reads the three in the order Core received them.
///
#[test]
fn notifications_context_and_steering_keep_their_admission_order() {
    // Prepare
    let turn_id = "turn-notification-context-steer";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "check the connection");
    let notification = notification("notification-before-context", "github was disconnected");

    // Do
    runtime.receive_notification(turn_id, &notification, &[&original_completion]);
    runtime.apply(
        json!({
            "type": "context_message",
            "content": [{"type": "text", "text": "github is connected now"}],
        }),
        running(turn_id).keep(&original_completion),
    );
    runtime.receive_steering(
        turn_id,
        "continue with the latest state",
        &[&original_completion],
    );
    runtime.restart_from_checkpoint();
    let follow_up_completion = runtime
        .apply(
            text_completion(&original_completion, "first answer"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(
                    turn_id,
                    &original_completion,
                    "first answer",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notification),
                ))
                .observe(turn_steered(turn_id, "continue with the latest state")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "replace",
        &[
            model_system(),
            model_user_text("check the connection"),
            model_assistant_text("first answer"),
            model_notifications(&[&notification]),
            model_context_text("github is connected now"),
            model_user_text("continue with the latest state"),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &follow_up_completion, "continue");
}

#[test]
fn stops_at_iteration_limit_before_delivering_pending_steering() {
    let turn_id = "turn-steer-at-iteration-limit";
    let mut harness_config = config();
    harness_config.settings.turn.max_iterations = Some(1);
    let mut runtime = SynchronousRuntime::new(harness_config);
    let completion = runtime.start_turn(turn_id, "write the answer");
    runtime.receive_steering(turn_id, "add one more detail", &[&completion]);

    runtime.apply(
        text_completion(&completion, "the accepted answer"),
        completed(
            turn_id,
            vec![json!({"type": "text", "text": "the accepted answer"})],
        )
        .observe(assistant_text_committed(
            turn_id,
            &completion,
            "the accepted answer",
        ))
        .observe(turn_completed_at_iteration_limit(
            turn_id,
            vec![json!({"type": "text", "text": "the accepted answer"})],
        )),
    );

    runtime.restart_from_checkpoint();
    let next_turn_id = "turn-after-steer-limit";
    let next_completion = runtime
        .apply(
            user_message(next_turn_id, "continue", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "continue")),
        )
        .only_action();

    runtime.assert_last_model_message_update(
        &next_completion,
        "replace",
        &[
            model_system(),
            model_user_text("write the answer"),
            model_assistant_text("the accepted answer"),
            model_user_text("add one more detail"),
            model_user_text("continue"),
        ],
    );
}

///
/// *Prepare*: A turn has one model completion in flight and one accepted steering message.
/// *Do*: Interrupt the turn before any model call carries the steering, then start the next turn.
/// *Assert*: Core keeps the steering message in model context, so the next turn's completion reads it
/// before the new user message.
///
#[test]
fn interrupting_a_turn_keeps_its_undelivered_steering_in_model_context() {
    // Prepare
    let turn_id = "turn-steer-then-interrupt";
    let reason = "user pressed stop";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "first direction");
    runtime.receive_steering(turn_id, "changed direction", &[&original_completion]);

    // Do
    runtime.apply(
        json!({
            "type": "interrupt",
            "expected_turn_id": turn_id,
            "reason": reason,
        }),
        interrupted(turn_id, reason)
            .observe(agent_completion_candidate_discarded(
                turn_id,
                &original_completion,
                "interrupt",
            ))
            .observe(turn_interrupted(turn_id, reason))
            .observe(action_abandoned(turn_id, &original_completion, "interrupt")),
    );
    runtime.restart_from_checkpoint();
    let next_turn_id = "turn-after-interrupt";
    let next_completion = runtime
        .apply(
            user_message(next_turn_id, "act on what i just wrote", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "act on what i just wrote")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next_completion,
        "replace",
        &[
            model_system(),
            model_user_text("first direction"),
            model_user_text("changed direction"),
            model_user_text("act on what i just wrote"),
        ],
    );
}

///
/// *Prepare*: A direct filesystem Action from a model tool call is running with two accepted
/// steering messages waiting behind it.
/// *Do*: Interrupt the turn while the tool is still in flight, then start the next turn.
/// *Assert*: Core commits the interrupted tool message, keeps both steering messages after it in
/// arrival order, and the next turn's completion reads them before the new user message.
///
#[test]
fn interrupting_a_running_tool_keeps_its_steering_after_the_interrupted_tool_message() {
    // Prepare
    let turn_id = "turn-steer-tool-then-interrupt";
    let reason = "client interrupt";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "read the file");
    let calls = vec![tool_call(
        "steer-interrupt-tool",
        "read_file",
        json!({"path": "a.txt"}),
    )];
    let tools = runtime
        .complete_with_tool_calls(
            turn_id,
            &original_completion,
            &calls,
            [runtime_tool(
                "file_system.read_file",
                json!({"path": "a.txt"}),
            )],
        )
        .actions();
    let [tool]: [Value; 1] = tools.try_into().expect("one tool is running");
    runtime.receive_steering(turn_id, "stop running tests", &[&tool]);
    runtime.receive_steering(turn_id, "just add the logs", &[&tool]);

    // Do
    runtime.apply(
        json!({
            "type": "interrupt",
            "expected_turn_id": turn_id,
            "reason": reason,
        }),
        interrupted(turn_id, reason)
            .observe(turn_interrupted(turn_id, reason))
            .observe(action_abandoned(turn_id, &tool, "interrupt")),
    );
    runtime.restart_from_checkpoint();
    let next_turn_id = "turn-after-tool-interrupt";
    let next_completion = runtime
        .apply(
            user_message(next_turn_id, "act on what i just wrote", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "act on what i just wrote")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next_completion,
        "replace",
        &[
            model_system(),
            model_user_text("read the file"),
            model_assistant_tool_calls(&calls),
            json!({"role": "tool", "tool_call_id": "steer-interrupt-tool"}),
            model_user_text("stop running tests"),
            model_user_text("just add the logs"),
            model_user_text("act on what i just wrote"),
        ],
    );
}

/// *Prepare*: A notification then a steering message arrive during a completion; the checkpoint is rewritten
/// to the earlier V1 layout, which keeps steering on the active Turn and pending notifications beside the
/// delivered identities, each with the number of steering messages admitted before it.
/// *Do*: Restore that earlier layout and finish the retained model completion.
/// *Assert*: The restored queue keeps admission order: the notification comes before the steering.
#[test]
fn earlier_checkpoint_layout_restores_admission_order() {
    // Prepare
    let turn_id = "earlier-input-order";
    let mut runtime = SynchronousRuntime::new(config());
    let original = runtime.start_turn(turn_id, "start");
    let notice = notification("retained-notice", "background evidence");
    runtime.receive_notification(turn_id, &notice, &[&original]);
    runtime.receive_steering(turn_id, "correction", &[&original]);
    let mut checkpoint = runtime.checkpoint_value();
    let pending_input = checkpoint
        .as_object_mut()
        .unwrap()
        .remove("pending_input")
        .unwrap();
    let mut pending_steer = Vec::new();
    let mut pending_notifications = Vec::new();
    for entry in pending_input.as_array().unwrap() {
        match entry["type"].as_str().unwrap() {
            "steering" => pending_steer.push(entry["message"].clone()),
            _ => pending_notifications.push(json!({
                "type": "pending",
                "notification": entry["notification"].clone(),
                "preceding_steers": pending_steer.len(),
            })),
        }
    }
    checkpoint["turn"]["pending_steer"] = Value::Array(pending_steer);
    checkpoint["notifications"] = Value::Array(pending_notifications);

    // Do
    runtime.restore_checkpoint_value(checkpoint, config());
    let next = runtime
        .apply(
            text_completion(&original, "initial answer"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(
                    turn_id,
                    &original,
                    "initial answer",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notice),
                ))
                .observe(turn_steered(turn_id, "correction")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next,
        "replace",
        &[
            model_system(),
            model_user_text("start"),
            model_assistant_text("initial answer"),
            model_notifications(&[&notice]),
            model_user_text("correction"),
        ],
    );
}

///
/// *Prepare*: A pre-LLM hook is running before the turn's first completion.
/// *Do*: Steer before the hook returns, then let the hook continue.
/// *Assert*: Core commits the steering when it dispatches the completion, so that
/// completion already carries it.
///
#[test]
fn steering_while_pre_llm_hook_is_running_reaches_the_next_completion() {
    // Prepare
    let turn_id = "turn-steer-pre-llm-hook";
    let mut config = config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreLlmCall);
    let mut runtime = SynchronousRuntime::new(config);
    let pre_llm_hook = runtime
        .apply(
            user_message(turn_id, "first direction", "queue"),
            running(turn_id)
                .dispatch(hook_call(
                    "pre_llm_call",
                    &["test-hook-0-PreLlmCall"],
                    Value::Null,
                ))
                .observe(turn_started(turn_id, "first direction")),
        )
        .only_action();

    // Do
    runtime.receive_steering(turn_id, "changed direction", &[&pre_llm_hook]);
    let completion = runtime
        .apply(
            hook_completed(&pre_llm_hook, "pre_llm_call", json!({"type": "continue"})),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_steered(turn_id, "changed direction")),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[
            model_system(),
            model_user_text("first direction"),
            model_user_text("changed direction"),
        ],
    );
}
