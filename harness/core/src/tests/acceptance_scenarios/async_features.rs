use super::*;

fn config_with_background_processes() -> HarnessConfig {
    let mut value = serde_json::to_value(config()).expect("base config serializes");
    value["settings"]["tools"]["background_processes"] = json!({"mode": "enabled"});
    serde_json::from_value(value).expect("background-process config deserializes")
}

fn subagent_notification(id: &str, agent_name: &str, message: &str) -> Value {
    json!({
        "type": "notification",
        "notification": {
            "id": id,
            "source": {
                "type": "subagent",
                "agent_name": agent_name,
                "status": "completed",
            },
            "level": "info",
            "message": message,
            "content": [],
        },
    })
}

fn process_notification(id: &str, process_id: &str, message: &str) -> Value {
    json!({
        "type": "notification",
        "notification": {
            "id": id,
            "source": {
                "type": "background_process",
                "process_id": process_id,
                "status": "completed",
                "exit_code": 0,
            },
            "level": "info",
            "message": message,
            "content": [],
        },
    })
}

/// *Prepare*: A two-identity replay budget and three accepted notifications.
/// *Do*: Deliver them, restart Core, and retry both sides of the retention boundary.
/// *Assert*: Recent and pending duplicates keep the current Action; an evicted ID is delivered again.
#[test]
fn notification_replay_is_bounded_without_losing_pending_delivery() {
    // Prepare
    let mut settings = config();
    settings.settings.context.notifications.recent_ids = 2;
    let mut runtime = SynchronousRuntime::new(settings);
    let turn_id = "notification-retention";
    let first = runtime.start_turn(turn_id, "collect results");
    let notifications = [
        subagent_notification("old", "researcher", "old result"),
        subagent_notification("middle", "researcher", "middle result"),
        subagent_notification("recent", "researcher", "recent result"),
    ];
    for notification in &notifications {
        runtime.receive_notification(turn_id, notification, &[&first]);
    }

    // Do
    let mut expected = running(turn_id)
        .dispatch(llm_call(1))
        .observe(assistant_text_committed(turn_id, &first, "continue"));
    for notification in &notifications {
        expected = expected.observe(notification_delivered(
            turn_id,
            observed_notification(notification),
        ));
    }
    let second = runtime
        .apply(text_completion(&first, "continue"), expected)
        .only_action();
    runtime.restart_from_checkpoint();
    runtime.apply(notifications[2].clone(), running(turn_id).keep(&second));
    runtime.receive_notification(turn_id, &notifications[0], &[&second]);
    runtime.restart_from_checkpoint();
    runtime.apply(notifications[0].clone(), running(turn_id).keep(&second));
    let third = runtime
        .apply(
            text_completion(&second, "one more"),
            running(turn_id)
                .dispatch(llm_call(2))
                .observe(assistant_text_committed(turn_id, &second, "one more"))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notifications[0]),
                )),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &third,
        "replace",
        &[
            model_system(),
            model_user_text("collect results"),
            model_assistant_text("continue"),
            model_notifications(&[&notifications[0], &notifications[1], &notifications[2]]),
            model_assistant_text("one more"),
            model_notifications(&[&notifications[0]]),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &third, "done");
}

/// *Prepare*: A delivered background-process notification and a restored received-only ID.
/// *Do*: Retry the delivered ID, then restore a checkpoint that still lists the other ID.
/// *Assert*: Delivery releases the process ID; a received entry from the checkpoint still suppresses.
#[test]
fn delivered_process_notification_ids_are_released_but_restored_ids_still_suppress() {
    // Prepare
    let turn_id = "process-notification-identity";
    let mut runtime = SynchronousRuntime::new(config());
    let first = runtime.start_turn(turn_id, "collect results");
    let delivered = process_notification("delivered", "process-delivered", "build done");
    let restored = process_notification("restored", "process-restored", "test done");
    runtime.receive_notification(turn_id, &delivered, &[&first]);
    let second = runtime
        .apply(
            text_completion(&first, "continue"),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe(assistant_text_committed(turn_id, &first, "continue"))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&delivered),
                )),
        )
        .only_action();
    let released_checkpoint = runtime.checkpoint_value();
    let mut checkpoint = released_checkpoint.clone();
    checkpoint["notifications"]
        .as_array_mut()
        .expect("checkpoint notifications are an array")
        .push(json!({"type": "received", "id": "restored"}));

    // Do
    runtime.receive_notification(turn_id, &delivered, &[&second]);
    runtime.restore_checkpoint_value(checkpoint, config());
    runtime.apply(restored.clone(), running(turn_id).keep(&second));

    // Assert
    assert_eq!(released_checkpoint["notifications"], json!([]));
    assert_eq!(
        runtime.checkpoint_value()["notifications"],
        json!([{"type": "received", "id": "restored"}])
    );
}

/// *Prepare*: An active Session with room for one pending notification.
/// *Do*: Fill the count or byte budget, retry retained work, and restore before delivery.
/// *Assert*: Overflow is non-mutating and pending input remains deliverable exactly once.
#[test]
fn pending_notification_capacity_preserves_retained_input_through_restore() {
    for byte_limited in [false, true] {
        // Prepare
        let mut settings = config();
        settings.settings.context.notifications.pending_count = if byte_limited { 100 } else { 1 };
        settings.settings.context.notifications.pending_bytes = 512;
        let mut runtime = SynchronousRuntime::new(settings);
        let turn_id = "notification-capacity";
        let first = runtime.start_turn(turn_id, "collect results");
        let retained = process_notification("retained", "process", "ready");
        let overflow = process_notification(
            "overflow",
            "other",
            &if byte_limited {
                "x".repeat(1024)
            } else {
                "ready".to_string()
            },
        );
        runtime.receive_notification(turn_id, &retained, &[&first]);

        // Do
        runtime.reject(overflow, json!({"code": "queue_full"}));
        runtime.apply(retained.clone(), running(turn_id).keep(&first));
        runtime.restart_from_checkpoint();
        runtime.apply(retained.clone(), running(turn_id).keep(&first));
        let second = runtime
            .apply(
                text_completion(&first, "continue"),
                running(turn_id)
                    .dispatch(llm_call(1))
                    .observe(assistant_text_committed(turn_id, &first, "continue"))
                    .observe(notification_delivered(
                        turn_id,
                        observed_notification(&retained),
                    )),
            )
            .only_action();

        // Assert
        runtime.assert_last_model_message_update(
            &second,
            "replace",
            &[
                model_system(),
                model_user_text("collect results"),
                model_assistant_text("continue"),
                model_notifications(&[&retained]),
            ],
        );
        runtime.finish_turn_with_text(turn_id, &second, "done");
    }
}

///
/// *Prepare*: A model starts one subagent through a programmatic tool call.
/// *Do*: Accept the spawn result, deliver completion notification while a model action is pending, and finish after Core exposes it to the model.
/// *Assert*: The notification retains the pending completion, emits its observation immediately, and causes one follow-up model call before completion.
///
#[test]
fn one_subagent_completion_notification_reaches_the_model() {
    // Prepare
    let turn_id = "turn-one-subagent";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "delegate one investigation");
    let source = "async function main() { return tools.agents.spawn({ name: 'researcher', message: 'Investigate the issue', instructions: 'Work.' }); }";

    // Do
    let spawn_action = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            "program-one-subagent",
            source,
            [runtime_tool(
                "agents.spawn",
                json!({"name": "researcher", "message": "Investigate the issue", "instructions": "Work."}),
            )],
        )
        .only_action();
    let spawn_result = structured_tool_success(&spawn_action, json!({"type": "success"}));
    let outer_result = run_typescript_success(json!({"type": "success"}));
    let waiting_completion = runtime
        .apply(
            spawn_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&spawn_action, &spawn_result, 1)
                .observe_tool_execution_finished("program-one-subagent", outer_result),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &waiting_completion,
        "append",
        &[
            model_assistant_typescript("program-one-subagent", source),
            model_tool("program-one-subagent", "run_typescript"),
        ],
    );
    let notification = subagent_notification(
        "notification-researcher-completed",
        "researcher",
        "researcher completed with evidence",
    );
    runtime.receive_notification(turn_id, &notification, &[&waiting_completion]);
    let notification_completion = runtime
        .apply(
            text_completion(&waiting_completion, "waiting for delegated work"),
            running(turn_id)
                .dispatch(llm_call(2))
                .observe(assistant_text_committed(
                    turn_id,
                    &waiting_completion,
                    "waiting for delegated work",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notification),
                )),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &notification_completion,
        "append",
        &[
            model_assistant_text("waiting for delegated work"),
            model_notifications(&[&notification]),
        ],
    );
    runtime.finish_turn_with_text(
        turn_id,
        &notification_completion,
        "researcher evidence incorporated",
    );

    // Assert
    assert_eq!(spawn_action["call"]["name"], "agents.spawn");
    assert_eq!(spawn_action["call"]["arguments"]["name"], "researcher");
}

#[test]
fn keeps_notification_pending_after_iteration_limit() {
    let turn_id = "turn-notification-at-iteration-limit";
    let mut harness_config = config();
    harness_config.settings.turn.max_iterations = Some(1);
    let mut runtime = SynchronousRuntime::new(harness_config);
    let completion = runtime.start_turn(turn_id, "write the answer");
    let notification = process_notification(
        "notification-at-iteration-limit",
        "process-at-iteration-limit",
        "background work completed",
    );
    runtime.receive_notification(turn_id, &notification, &[&completion]);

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
    let next_turn_id = "turn-after-notification-limit";
    let next_completion = runtime
        .apply(
            user_message(next_turn_id, "continue", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "continue"))
                .observe(notification_delivered(
                    next_turn_id,
                    observed_notification(&notification),
                )),
        )
        .only_action();

    runtime.assert_last_model_message_update(
        &next_completion,
        "replace",
        &[
            model_system(),
            model_user_text("write the answer"),
            model_assistant_text("the accepted answer"),
            // Input retained before the next Turn starts precedes that Turn's user message.
            model_notifications(&[&notification]),
            model_user_text("continue"),
        ],
    );
}

///
/// *Prepare*: A notification arrives while the turn's first completion is still running.
/// *Do*: Interrupt the turn before any model call carries it, restart, then start the next turn.
/// *Assert*: The next turn's first completion already carries the notification, before the new user message.
///
#[test]
fn notification_left_by_an_interrupted_turn_reaches_the_next_turns_first_completion() {
    // Prepare
    let turn_id = "turn-notification-then-interrupt";
    let reason = "user pressed stop";
    let mut runtime = SynchronousRuntime::new(config());
    let completion = runtime.start_turn(turn_id, "start work");
    let notification = process_notification(
        "notification-before-interrupt",
        "process-before-interrupt",
        "background work completed",
    );
    runtime.receive_notification(turn_id, &notification, &[&completion]);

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
                &completion,
                "interrupt",
            ))
            .observe(turn_interrupted(turn_id, reason))
            .observe(action_abandoned(turn_id, &completion, "interrupt")),
    );
    runtime.restart_from_checkpoint();
    let next_turn_id = "turn-after-interrupt";
    let next_completion = runtime
        .apply(
            user_message(next_turn_id, "continue", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "continue"))
                .observe(notification_delivered(
                    next_turn_id,
                    observed_notification(&notification),
                )),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &next_completion,
        "replace",
        &[
            model_system(),
            model_user_text("start work"),
            model_notifications(&[&notification]),
            model_user_text("continue"),
        ],
    );
}

///
/// *Prepare*: A model starts two subagents in parallel and later sends each one a follow-up message.
/// *Do*: Resolve both tool batches, deliver both completion notifications while the model is pending, and complete after the notifications are injected.
/// *Assert*: Every unfinished sibling is retained, both notifications are observed, and the final model cache contains both reports.
///
#[test]
fn parallel_subagents_receive_messages_and_completion_notifications() {
    // Prepare
    let turn_id = "turn-parallel-subagents";
    let mut runtime = SynchronousRuntime::new(config());
    let first_completion = runtime.start_turn(turn_id, "coordinate two researchers");
    let spawn_source = "async function main() { return Promise.all([tools.agents.spawn({ name: 'alpha', message: 'Investigate alpha', instructions: 'Work.' }), tools.agents.spawn({ name: 'beta', message: 'Investigate beta', instructions: 'Work.' })]); }";

    // Do
    let spawn_actions = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            "program-spawn-subagents",
            spawn_source,
            [
                runtime_tool(
                    "agents.spawn",
                    json!({"name": "alpha", "message": "Investigate alpha", "instructions": "Work."}),
                ),
                runtime_tool(
                    "agents.spawn",
                    json!({"name": "beta", "message": "Investigate beta", "instructions": "Work."}),
                ),
            ],
        )
        .actions();
    let [alpha_spawn, beta_spawn]: [Value; 2] = spawn_actions
        .try_into()
        .expect("two subagents are dispatched");
    let alpha_spawn_result = structured_tool_success(&alpha_spawn, json!({"type": "success"}));
    runtime.apply(
        alpha_spawn_result.clone(),
        running(turn_id).keep(&beta_spawn).observe_tool_result(
            &alpha_spawn,
            &alpha_spawn_result,
            1,
        ),
    );
    let beta_spawn_result = structured_tool_success(&beta_spawn, json!({"type": "success"}));
    let spawn_outer_result = run_typescript_success(json!([
        {"type": "success"},
        {"type": "success"},
    ]));
    let message_completion = runtime
        .apply(
            beta_spawn_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&beta_spawn, &beta_spawn_result, 2)
                .observe_tool_execution_finished("program-spawn-subagents", spawn_outer_result),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &message_completion,
        "append",
        &[
            model_assistant_typescript("program-spawn-subagents", spawn_source),
            model_tool("program-spawn-subagents", "run_typescript"),
        ],
    );
    let message_source = "async function main() { return Promise.all([tools.agents.send_message({ agent_path: 'alpha', message: 'Check logs' }), tools.agents.send_message({ agent_path: 'beta', message: 'Check tests' })]); }";
    let message_actions = runtime
        .complete_with_typescript_program(
            turn_id,
            &message_completion,
            "program-message-subagents",
            message_source,
            [
                runtime_tool(
                    "agents.send_message",
                    json!({"agent_path": "alpha", "message": "Check logs"}),
                ),
                runtime_tool(
                    "agents.send_message",
                    json!({"agent_path": "beta", "message": "Check tests"}),
                ),
            ],
        )
        .actions();
    let [alpha_message, beta_message]: [Value; 2] = message_actions
        .try_into()
        .expect("two subagent messages are dispatched");
    let alpha_message_result = structured_tool_success(&alpha_message, json!({"type": "success"}));
    runtime.apply(
        alpha_message_result.clone(),
        running(turn_id).keep(&beta_message).observe_tool_result(
            &alpha_message,
            &alpha_message_result,
            1,
        ),
    );
    let beta_message_result = structured_tool_success(&beta_message, json!({"type": "success"}));
    let message_outer_result = run_typescript_success(json!([
        {"type": "success"},
        {"type": "success"},
    ]));
    let waiting_completion = runtime
        .apply(
            beta_message_result.clone(),
            running(turn_id)
                .dispatch(llm_call(2))
                .observe_tool_result(&beta_message, &beta_message_result, 2)
                .observe_tool_execution_finished("program-message-subagents", message_outer_result),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &waiting_completion,
        "append",
        &[
            model_assistant_typescript("program-message-subagents", message_source),
            model_tool("program-message-subagents", "run_typescript"),
        ],
    );
    let alpha_notification = subagent_notification(
        "notification-alpha-completed",
        "alpha",
        "alpha completed with log evidence",
    );
    runtime.receive_notification(turn_id, &alpha_notification, &[&waiting_completion]);
    let beta_notification = subagent_notification(
        "notification-beta-completed",
        "beta",
        "beta completed with test evidence",
    );
    runtime.receive_notification(turn_id, &beta_notification, &[&waiting_completion]);
    let notification_completion = runtime
        .apply(
            text_completion(&waiting_completion, "waiting for both researchers"),
            running(turn_id)
                .dispatch(llm_call(3))
                .observe(assistant_text_committed(
                    turn_id,
                    &waiting_completion,
                    "waiting for both researchers",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&alpha_notification),
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&beta_notification),
                )),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &notification_completion,
        "append",
        &[
            model_assistant_text("waiting for both researchers"),
            model_notifications(&[&alpha_notification, &beta_notification]),
        ],
    );
    runtime.finish_turn_with_text(
        turn_id,
        &notification_completion,
        "both reports incorporated",
    );

    // Assert
    assert_eq!(alpha_spawn["call"]["arguments"]["name"], "alpha");
    assert_eq!(beta_spawn["call"]["arguments"]["name"], "beta");
    assert_eq!(alpha_message["call"]["arguments"]["message"], "Check logs");
    assert_eq!(beta_message["call"]["arguments"]["message"], "Check tests");
}

///
/// *Prepare*: A model starts one enabled background process through programmatic tool calling.
/// *Do*: Accept the start result, deliver the process completion notification while the model is pending, and finish after Core exposes it to the model.
/// *Assert*: The Runtime route, retained completion, notification observation, and final turn state are all explicit.
///
#[test]
fn one_background_process_completion_notification_reaches_the_model() {
    // Prepare
    let turn_id = "turn-one-process";
    let mut runtime = SynchronousRuntime::new(config_with_background_processes());
    let first_completion = runtime.start_turn(turn_id, "start one background process");
    let source = "async function main() { return tools.process.start({ command: 'build' }); }";

    // Do
    let process_action = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            "program-one-process",
            source,
            [runtime_tool("process.start", json!({"command": "build"}))],
        )
        .only_action();
    let process_result = structured_tool_success(
        &process_action,
        json!({"processId": "process-1", "status": "running"}),
    );
    let outer_result = run_typescript_success(json!({
        "processId": "process-1",
        "status": "running",
    }));
    let waiting_completion = runtime
        .apply(
            process_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&process_action, &process_result, 1)
                .observe_tool_execution_finished("program-one-process", outer_result),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &waiting_completion,
        "append",
        &[
            model_assistant_typescript("program-one-process", source),
            model_tool("program-one-process", "run_typescript"),
        ],
    );
    let notification = process_notification(
        "notification-process-completed",
        "process-1",
        "background build completed",
    );
    runtime.receive_notification(turn_id, &notification, &[&waiting_completion]);
    let notification_completion = runtime
        .apply(
            text_completion(&waiting_completion, "waiting for the build"),
            running(turn_id)
                .dispatch(llm_call(2))
                .observe(assistant_text_committed(
                    turn_id,
                    &waiting_completion,
                    "waiting for the build",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notification),
                )),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &notification_completion,
        "append",
        &[
            model_assistant_text("waiting for the build"),
            model_notifications(&[&notification]),
        ],
    );
    runtime.finish_turn_with_text(
        turn_id,
        &notification_completion,
        "background build incorporated",
    );

    // Assert
    assert_eq!(process_action["call"]["name"], "process.start");
    assert_eq!(process_action["call"]["arguments"]["command"], "build");
}

///
/// *Prepare*: A post-LLM hook is pending with an uncommitted assistant message.
/// *Do*: Receive a notification, restore the checkpoint, and accept the retained assistant message.
/// *Assert*: Core keeps the hook and delivers the notification only after it commits the assistant message.
///
#[test]
fn notification_during_post_llm_hook_waits_for_the_accepted_assistant_message() {
    // Prepare
    let turn_id = "turn-notification-post-llm-hook";
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": "notification-post-llm",
        "point": "post_llm_call",
        "order": 0,
        "selector": {"type": "always"},
    }]))
    .expect("post-LLM hook config deserializes");
    let mut runtime = SynchronousRuntime::new(config);
    let original_completion = runtime.start_turn(turn_id, "wait for the background result");
    let retained_hook = runtime
        .apply(
            text_completion(&original_completion, "answer before notification"),
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &["notification-post-llm"],
                json!({"candidate": text_candidate("answer before notification")}),
            )),
        )
        .only_action();
    let notification = process_notification(
        "notification-during-post-llm",
        "process-hook",
        "background work completed during the hook",
    );

    // Do
    runtime.receive_notification(turn_id, &notification, &[&retained_hook]);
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
                    "answer before notification",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notification),
                )),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "replace",
        &[
            model_system(),
            model_user_text("wait for the background result"),
            model_assistant_text("answer before notification"),
            model_notifications(&[&notification]),
        ],
    );
    let final_hook = runtime
        .apply(
            text_completion(&follow_up_completion, "background result received"),
            running(turn_id).dispatch(hook_call(
                "post_llm_call",
                &["notification-post-llm"],
                json!({"candidate": text_candidate("background result received")}),
            )),
        )
        .only_action();
    runtime.apply(
        hook_completed(
            &final_hook,
            "post_llm_call",
            json!({"type": "accept", "acceptance": {"type": "candidate"}}),
        ),
        completed(
            turn_id,
            vec![json!({"type": "text", "text": "background result received"})],
        )
        .observe(assistant_text_committed(
            turn_id,
            &follow_up_completion,
            "background result received",
        ))
        .observe(turn_completed(turn_id, "background result received")),
    );

    // Assert
    assert_eq!(retained_hook["hook"], "post_llm_call");
    assert_eq!(final_hook["hook"], "post_llm_call");
}

///
/// *Prepare*: Two tool Actions from one assistant message are running in parallel.
/// *Do*: Receive a notification, restore the checkpoint, and return both tool results.
/// *Assert*: Core waits for the complete tool batch, then delivers the notification after both tool results.
///
#[test]
fn notification_during_parallel_tools_waits_for_the_complete_batch() {
    // Prepare
    let turn_id = "turn-notification-tools";
    let mut runtime = SynchronousRuntime::new(config());
    let original_completion = runtime.start_turn(turn_id, "read both reports");
    let calls = vec![
        tool_call("notification-tool-a", "read_file", json!({"path": "a.txt"})),
        tool_call("notification-tool-b", "read_file", json!({"path": "b.txt"})),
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
    let notification = process_notification(
        "notification-during-tools",
        "process-tools",
        "background work completed during the tool batch",
    );

    // Do
    runtime.receive_notification(turn_id, &notification, &[&first_tool, &second_tool]);
    runtime.restart_from_checkpoint();
    let first_result = text_tool_success(&first_tool, "a contents");
    runtime.apply(
        first_result.clone(),
        running(turn_id)
            .keep(&second_tool)
            .observe_completed_tool_result(&first_tool, &first_result, 0),
    );
    let second_result = text_tool_success(&second_tool, "b contents");
    let completion = runtime
        .apply(
            second_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(&second_tool, &second_result, 0)
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&notification),
                )),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[
            model_system(),
            model_user_text("read both reports"),
            model_assistant_tool_calls(&calls),
            model_tool_text("notification-tool-a", "read_file", "a contents"),
            model_tool_text("notification-tool-b", "read_file", "b contents"),
            model_notifications(&[&notification]),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &completion, "both reports and the update received");

    // Assert
    assert_eq!(first_tool["call_id"], "notification-tool-a");
    assert_eq!(second_tool["call_id"], "notification-tool-b");
}

///
/// *Prepare*: One program starts a subagent and a background process in parallel, and both later complete while a model call is pending.
/// *Do*: Deliver both notifications, steer the active turn, and finish the retained model call.
/// *Assert*: Steering keeps the completion, then enters model context after its tool-free assistant message together with both notifications.
///
#[test]
fn steering_combines_subagent_and_background_process_notifications() {
    // Prepare
    let turn_id = "turn-combined-steering";
    let mut runtime = SynchronousRuntime::new(config_with_background_processes());
    let first_completion = runtime.start_turn(turn_id, "delegate research and start the build");
    let source = "async function main() { return Promise.all([tools.agents.spawn({ name: 'researcher', message: 'Investigate', instructions: 'Work.' }), tools.process.start({ command: 'build' })]); }";
    let tool_actions = runtime
        .complete_with_typescript_program(
            turn_id,
            &first_completion,
            "program-combined-work",
            source,
            [
                runtime_tool(
                    "agents.spawn",
                    json!({"name": "researcher", "message": "Investigate", "instructions": "Work."}),
                ),
                runtime_tool("process.start", json!({"command": "build"})),
            ],
        )
        .actions();
    let [subagent_action, process_action]: [Value; 2] = tool_actions
        .try_into()
        .expect("combined work dispatches two actions");
    assert_eq!(subagent_action["call"]["name"], "agents.spawn");
    assert_eq!(process_action["call"]["name"], "process.start");
    let subagent_result = structured_tool_success(&subagent_action, json!({"type": "success"}));
    runtime.apply(
        subagent_result.clone(),
        running(turn_id).keep(&process_action).observe_tool_result(
            &subagent_action,
            &subagent_result,
            1,
        ),
    );
    let process_result = structured_tool_success(
        &process_action,
        json!({"processId": "process-1", "status": "running"}),
    );
    let waiting_completion = runtime
        .apply(
            process_result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_tool_result(&process_action, &process_result, 2)
                .observe_tool_execution_finished(
                    "program-combined-work",
                    run_typescript_success(json!([
                        {"type": "success"},
                        {"processId": "process-1", "status": "running"},
                    ])),
                ),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &waiting_completion,
        "append",
        &[
            model_assistant_typescript("program-combined-work", source),
            model_tool("program-combined-work", "run_typescript"),
        ],
    );

    // Do
    let subagent_notification = subagent_notification(
        "notification-combined-subagent",
        "researcher",
        "researcher completed combined work",
    );
    runtime.receive_notification(turn_id, &subagent_notification, &[&waiting_completion]);
    let process_notification = process_notification(
        "notification-combined-process",
        "process-1",
        "background build completed combined work",
    );
    runtime.receive_notification(turn_id, &process_notification, &[&waiting_completion]);
    runtime.receive_steering(
        turn_id,
        "focus the final answer on regressions",
        &[&waiting_completion],
    );
    let follow_up_completion = runtime
        .apply(
            text_completion(&waiting_completion, "combined work before steering"),
            running(turn_id)
                .dispatch(llm_call(2))
                .observe(assistant_text_committed(
                    turn_id,
                    &waiting_completion,
                    "combined work before steering",
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&subagent_notification),
                ))
                .observe(notification_delivered(
                    turn_id,
                    observed_notification(&process_notification),
                ))
                .observe(turn_steered(
                    turn_id,
                    "focus the final answer on regressions",
                )),
        )
        .only_action();
    runtime.assert_last_model_message_update(
        &follow_up_completion,
        "append",
        &[
            model_assistant_text("combined work before steering"),
            model_notifications(&[&subagent_notification, &process_notification]),
            model_user_text("focus the final answer on regressions"),
        ],
    );
    runtime.finish_turn_with_text(turn_id, &follow_up_completion, "combined work redirected");

    // Assert
    assert_eq!(follow_up_completion["type"], "llm_call");
}
