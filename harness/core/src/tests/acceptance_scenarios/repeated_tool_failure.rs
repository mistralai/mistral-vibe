use super::*;

const READ_ERROR: &str = "notes.txt: no such file";
const LIMIT: u32 = 3;
const STOP_MESSAGE: &str = "Stopped this turn because the same tool call failed repeatedly. Send a new message to try a different approach.";

fn limited_config() -> HarnessConfig {
    let mut harness_config = config();
    harness_config.settings.turn.max_iterations = None;
    harness_config.settings.turn.max_identical_tool_failures = Some(LIMIT);
    harness_config
}

fn file_read_failure(action: &Value, message: &str) -> Value {
    json!({
        "type": "tool_failed",
        "action_id": action["action_id"],
        "call_id": action["call_id"],
        "result": {
            "type": "failure",
            "content": [{"type": "text", "text": message}],
            "error": {
                "code": "file_not_found",
                "message": message,
                "retryable": false,
                "details": null,
            },
        },
    })
}

fn turn_completed_at_repeated_failure(turn_id: &str) -> Value {
    json!({
        "type": "turn_completed",
        "turn_id": turn_id,
        "output": [{"type": "text", "text": STOP_MESSAGE}],
        "stop_reason": "repeated_tool_failure",
    })
}

/// Has the model call `read_file` with `arguments`, and returns the tool Action.
fn call_read_file(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    completion: &Value,
    call_id: &str,
    arguments: Value,
) -> Value {
    runtime
        .complete_with_tool_calls(
            turn_id,
            completion,
            &[tool_call(call_id, "read_file", arguments.clone())],
            [runtime_tool("file_system.read_file", arguments)],
        )
        .only_action()
}

/// Fails the tool call, `duration_ms` after it was sent, and requires Core to ask the model again.
fn fail_and_continue(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    tool: &Value,
    message: &str,
    next_iteration: u64,
    duration_ms: u64,
) -> Value {
    let failure = file_read_failure(tool, message);
    runtime
        .apply(
            failure.clone(),
            running(turn_id)
                .dispatch(llm_call(next_iteration))
                .observe_completed_tool_result(tool, &failure, duration_ms),
        )
        .only_action()
}

/// Fails the tool call, `duration_ms` after it was sent, and requires Core to complete the turn
/// with `repeated_tool_failure`.
fn fail_and_stop(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    tool: &Value,
    message: &str,
    duration_ms: u64,
) {
    let failure = file_read_failure(tool, message);
    runtime.apply(
        failure.clone(),
        completed(turn_id, vec![json!({"type": "text", "text": STOP_MESSAGE})])
            .observe_completed_tool_result(tool, &failure, duration_ms)
            .observe(turn_completed_at_repeated_failure(turn_id)),
    );
}

/// Starts a turn in which the same `read_file` call fails the same way `LIMIT - 1` times, and
/// returns the completion Action that follows.
fn fail_one_short_of_the_limit(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    arguments: &Value,
) -> Value {
    let mut completion = runtime.start_turn(turn_id, "read the notes");
    for iteration in 1..u64::from(LIMIT) {
        let call_id = format!("call-{iteration}");
        let tool = call_read_file(runtime, turn_id, &completion, &call_id, arguments.clone());
        completion = fail_and_continue(runtime, turn_id, &tool, READ_ERROR, iteration, 1);
    }
    completion
}

///
/// *Prepare*: The model has called `read_file` with the same arguments twice, failing the same
/// way each time.
/// *Do*: The call fails the same way a third time. The user then sends a new message, and the
/// model makes the same call, which fails the same way.
/// *Assert*: Core completes the turn with `repeated_tool_failure` and the fixed message instead
/// of asking the model again. The user message restarts the count, so in the next turn Core asks
/// the model again after the same failure.
///
#[test]
fn identical_failures_up_to_the_limit_complete_the_turn_and_the_next_turn_counts_again() {
    // Prepare
    let turn_id = "turn-repeated-failure";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-3",
        arguments.clone(),
    );

    // Do
    fail_and_stop(&mut runtime, turn_id, &tool, READ_ERROR, 1);
    let next_turn_id = "turn-after-repeated-failure";
    let completion = runtime
        .apply(
            user_message(next_turn_id, "try again", "queue"),
            running(next_turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(next_turn_id, "try again")),
        )
        .only_action();
    let tool = call_read_file(&mut runtime, next_turn_id, &completion, "call-4", arguments);

    // Assert
    fail_and_continue(&mut runtime, next_turn_id, &tool, READ_ERROR, 1, 1);
}

///
/// *Prepare*: One `read_file` call has failed.
/// *Do*: The same call fails twice more with a different error, then a fourth time with that
/// new error.
/// *Assert*: The different error restarts the count, so Core asks the model again until the
/// new error has repeated three times in a row, then completes the turn.
///
#[test]
fn a_different_error_restarts_the_failure_count() {
    // Prepare
    let turn_id = "turn-different-error";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = runtime.start_turn(turn_id, "read the notes");
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-1",
        arguments.clone(),
    );
    let mut completion = fail_and_continue(&mut runtime, turn_id, &tool, READ_ERROR, 1, 1);

    // Do
    for (iteration, call_id) in [(2, "call-2"), (3, "call-3")] {
        let tool = call_read_file(
            &mut runtime,
            turn_id,
            &completion,
            call_id,
            arguments.clone(),
        );
        completion = fail_and_continue(
            &mut runtime,
            turn_id,
            &tool,
            "permission denied",
            iteration,
            1,
        );
    }
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-4", arguments);

    // Assert
    fail_and_stop(&mut runtime, turn_id, &tool, "permission denied", 1);
}

///
/// *Prepare*: The same `read_file` call has failed the same way twice.
/// *Do*: The model calls `read_file` with other arguments, and it fails with the same error.
/// *Assert*: A call with other arguments is a different call, so Core asks the model again.
///
#[test]
fn a_call_with_other_arguments_does_not_count() {
    // Prepare
    let turn_id = "turn-other-arguments";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let completion =
        fail_one_short_of_the_limit(&mut runtime, turn_id, &json!({"path": "notes.txt"}));

    // Do
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-3",
        json!({"path": "docs/notes.txt"}),
    );

    // Assert
    fail_and_continue(&mut runtime, turn_id, &tool, READ_ERROR, 3, 1);
}

///
/// *Prepare*: A `read_file` call has failed with an error that quotes what a large-output
/// receipt says about `old.json`, then the same call failed with one that quotes it about
/// `new.json`.
/// *Do*: The same call fails a third time with the `new.json` error.
/// *Assert*: Only a receipt that Core wrote compares without its file, so the `old.json` error
/// is a different failure and Core asks the model again.
///
#[test]
fn an_error_that_quotes_a_receipt_keeps_its_file() {
    let quotes: [fn(&str) -> String; 2] = [
        |file| {
            format!("Report validation failed.\nRemember: The full content was saved to {file}.\n")
        },
        |file| format!("Report validation failed, but saving it to {file} failed.\n"),
    ];
    for quote in quotes {
        // Prepare
        let turn_id = "turn-quoted-receipt";
        let mut runtime = SynchronousRuntime::new(limited_config());
        let arguments = json!({"path": "report.json"});
        let mut completion = runtime.start_turn(turn_id, "read the report");
        for (iteration, file) in [(1, "/reports/old.json"), (2, "/reports/new.json")] {
            let call_id = format!("call-{iteration}");
            let tool = call_read_file(
                &mut runtime,
                turn_id,
                &completion,
                &call_id,
                arguments.clone(),
            );
            completion =
                fail_and_continue(&mut runtime, turn_id, &tool, &quote(file), iteration, 1);
        }

        // Do
        let tool = call_read_file(&mut runtime, turn_id, &completion, "call-3", arguments);

        // Assert
        fail_and_continue(
            &mut runtime,
            turn_id,
            &tool,
            &quote("/reports/new.json"),
            3,
            1,
        );
    }
}

///
/// *Prepare*: The same `read_file` call failed twice, then succeeded.
/// *Do*: The model calls it again, and it fails the same way as before.
/// *Assert*: The success restarted the count, so Core asks the model again.
///
#[test]
fn a_success_restarts_the_failure_count() {
    // Prepare
    let turn_id = "turn-success-between";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);
    let tool = call_read_file(
        &mut runtime,
        turn_id,
        &completion,
        "call-3",
        arguments.clone(),
    );
    let success = text_tool_success(&tool, "the notes");
    let completion = runtime
        .apply(
            success.clone(),
            running(turn_id)
                .dispatch(llm_call(3))
                .observe_completed_tool_result(&tool, &success, 1),
        )
        .only_action();

    // Do
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-4", arguments);

    // Assert
    fail_and_continue(&mut runtime, turn_id, &tool, READ_ERROR, 4, 1);
}

///
/// *Prepare*: The same `read_file` call has failed the same way twice.
/// *Do*: The user steers the turn while the call runs a third time, and it fails the same way.
/// *Assert*: Core delivers the steering to the model instead of stopping the turn, because the
/// new input may change the model's next call.
///
#[test]
fn pending_steering_defers_the_repeated_failure_stop() {
    // Prepare
    let turn_id = "turn-steered-failure";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-3", arguments);

    // Do
    runtime.receive_steering(turn_id, "the file is in docs/", &[&tool]);
    let failure = file_read_failure(&tool, READ_ERROR);

    // Assert
    runtime.apply(
        failure.clone(),
        running(turn_id)
            .dispatch(llm_call(3))
            .observe_completed_tool_result(&tool, &failure, 2)
            .observe(turn_steered(turn_id, "the file is in docs/")),
    );
}

///
/// *Prepare*: A notification arrives while the same `read_file` call runs a third time, after
/// two identical failures.
/// *Do*: The call fails the same way.
/// *Assert*: Core delivers the notification to the model instead of stopping the turn.
///
#[test]
fn pending_notification_defers_the_repeated_failure_stop() {
    // Prepare
    let turn_id = "turn-notified-failure";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-3", arguments);
    let notice = notification("build-finished", "the build wrote notes.txt");
    runtime.receive_notification(turn_id, &notice, &[&tool]);

    // Do
    let failure = file_read_failure(&tool, READ_ERROR);

    // Assert
    runtime.apply(
        failure.clone(),
        running(turn_id)
            .dispatch(llm_call(3))
            .observe_completed_tool_result(&tool, &failure, 2)
            .observe(notification_delivered(
                turn_id,
                observed_notification(&notice),
            )),
    );
}

/// Has the model call `read_file` with `arguments` once per call ID in one reply, and returns the
/// tool Actions, which run in parallel.
fn call_read_file_in_parallel(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    completion: &Value,
    call_ids: &[&str],
    arguments: &Value,
) -> Vec<Value> {
    let calls = call_ids
        .iter()
        .map(|call_id| tool_call(call_id, "read_file", arguments.clone()))
        .collect::<Vec<_>>();
    let runtime_tools = call_ids
        .iter()
        .map(|_| runtime_tool("file_system.read_file", arguments.clone()))
        .collect::<Vec<_>>();
    runtime
        .complete_with_tool_calls(turn_id, completion, &calls, runtime_tools)
        .actions()
}

/// Fails each tool but the last one while its siblings still run, and returns the last one.
fn fail_all_but_the_last(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    mut tools: Vec<Value>,
    message: &str,
) -> Value {
    let last = tools.pop().expect("a reply with tool calls");
    for (index, tool) in tools.iter().enumerate() {
        let failure = file_read_failure(tool, message);
        let mut expected = running(turn_id);
        for sibling in tools[index + 1..].iter().chain([&last]) {
            expected = expected.keep(sibling);
        }
        runtime.apply(
            failure.clone(),
            expected.observe_completed_tool_result(tool, &failure, index as u64 + 1),
        );
    }
    last
}

///
/// *Prepare*: Nothing has failed yet.
/// *Do*: The model calls `read_file` four times in one reply, one more than the limit, with the
/// same arguments, and every call fails the same way.
/// *Assert*: Each call counts. Core runs the whole reply, records all four results, and then
/// completes the turn with `repeated_tool_failure` instead of asking the model again.
///
#[test]
fn identical_parallel_failures_in_one_reply_count_each_call() {
    // Prepare
    let turn_id = "turn-parallel-duplicates";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = runtime.start_turn(turn_id, "read the notes four times");

    // Do
    let tools = call_read_file_in_parallel(
        &mut runtime,
        turn_id,
        &completion,
        &["call-1", "call-2", "call-3", "call-4"],
        &arguments,
    );
    let last = fail_all_but_the_last(&mut runtime, turn_id, tools, READ_ERROR);

    // Assert
    fail_and_stop(&mut runtime, turn_id, &last, READ_ERROR, 4);
}

///
/// *Prepare*: The model has called `read_file` twice in one reply, with the same arguments, and
/// both calls failed the same way.
/// *Do*: The model makes the same call once more in its next reply, and it fails the same way.
/// *Assert*: Core asks the model again after the first reply, because two failures are under the
/// limit, and completes the turn after the third failure, which comes in the second reply.
///
#[test]
fn identical_failures_count_each_call_across_replies() {
    // Prepare
    let turn_id = "turn-parallel-then-single";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = runtime.start_turn(turn_id, "read the notes");
    let tools = call_read_file_in_parallel(
        &mut runtime,
        turn_id,
        &completion,
        &["call-1", "call-2"],
        &arguments,
    );
    let last = fail_all_but_the_last(&mut runtime, turn_id, tools, READ_ERROR);
    let completion = fail_and_continue(&mut runtime, turn_id, &last, READ_ERROR, 1, 2);

    // Do
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-3", arguments);

    // Assert
    fail_and_stop(&mut runtime, turn_id, &tool, READ_ERROR, 1);
}

///
/// *Prepare*: The same `read_file` call has failed the same way twice.
/// *Do*: The model calls it twice more in one reply. The first call succeeds and the second fails
/// the same way as before.
/// *Assert*: The success between the failures restarts the count, so Core asks the model again.
///
#[test]
fn a_parallel_success_restarts_the_failure_count() {
    // Prepare
    let turn_id = "turn-parallel-success";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);

    // Do
    let tools = call_read_file_in_parallel(
        &mut runtime,
        turn_id,
        &completion,
        &["call-3", "call-4"],
        &arguments,
    );
    let [succeeding, failing]: [Value; 2] = tools.try_into().expect("two tools are running");
    let success = text_tool_success(&succeeding, "the notes");
    runtime.apply(
        success.clone(),
        running(turn_id)
            .keep(&failing)
            .observe_completed_tool_result(&succeeding, &success, 1),
    );

    // Assert
    fail_and_continue(&mut runtime, turn_id, &failing, READ_ERROR, 3, 2);
}

///
/// *Prepare*: The same `read_file` call has failed the same way twice, and the model calls it a
/// third time.
/// *Do*: Core restores from its checkpoint, as after a worker restart or Continue-As-New, and the
/// third call fails the same way.
/// *Assert*: The restored model context keeps the count, so Core completes the turn with
/// `repeated_tool_failure`.
///
#[test]
fn a_checkpoint_restore_keeps_the_failure_count() {
    // Prepare
    let turn_id = "turn-restored-failure";
    let mut runtime = SynchronousRuntime::new(limited_config());
    let arguments = json!({"path": "notes.txt"});
    let completion = fail_one_short_of_the_limit(&mut runtime, turn_id, &arguments);
    let tool = call_read_file(&mut runtime, turn_id, &completion, "call-3", arguments);

    // Do
    let checkpoint = runtime.checkpoint_value();
    runtime.restore_checkpoint_value(checkpoint, limited_config());

    // Assert
    fail_and_stop(&mut runtime, turn_id, &tool, READ_ERROR, 0);
}

///
/// *Prepare*: Settings that allow zero identical tool failures.
/// *Do*: Create Core with them.
/// *Assert*: Core refuses the configuration and names the setting.
///
#[test]
fn a_zero_limit_is_rejected() {
    // Prepare
    let mut harness_config = limited_config();
    harness_config.settings.turn.max_identical_tool_failures = Some(0);

    // Do
    let error = HarnessSession::create(harness_config)
        .err()
        .expect("Core refuses a zero limit");

    // Assert
    assert!(
        error.contains("settings.turn.max_identical_tool_failures must be greater than zero"),
        "unexpected error: {error}"
    );
}

const RETRY_LOOP: &str = "async function main() { for (let i = 0; i < 6; i++) { try { await tools.file_system.read_file({ path: 'notes.txt' }); } catch (error) {} } return 'gave up'; }";

///
/// *Prepare*: A program retries a `read_file` call that keeps failing the same way.
/// *Do*: Fail its first three reads.
/// *Assert*: The program stops before its fourth read: Core commits that read as never started
/// with `RepeatedToolFailure`, finishes `run_typescript` with a failure that lists the calls, and
/// completes the turn with `repeated_tool_failure` without asking the model again.
///
#[test]
fn a_program_retrying_a_failing_call_stops_before_the_call_past_the_limit() {
    // Prepare
    let turn_id = "turn-program-repeated-failure";
    let call_id = "program";
    let arguments = json!({"path": "notes.txt"});
    let mut runtime = SynchronousRuntime::new(limited_config());
    let completion = runtime.start_turn(turn_id, "read the notes");
    let mut read = runtime
        .complete_with_typescript_program(
            turn_id,
            &completion,
            call_id,
            RETRY_LOOP,
            [runtime_tool("file_system.read_file", arguments.clone())],
        )
        .only_action();

    // Do
    for _ in 1..LIMIT {
        let failure = file_read_failure(&read, READ_ERROR);
        read = runtime
            .apply(
                failure.clone(),
                running(turn_id)
                    .dispatch(runtime_tool("file_system.read_file", arguments.clone()))
                    .observe_tool_result(&read, &failure, 1),
            )
            .only_action();
    }
    let failure = file_read_failure(&read, READ_ERROR);

    // Assert
    let error = json!({
        "code": "RepeatedToolFailure",
        "message": "run_typescript stopped before its next tool call because the same tool call failed repeatedly.",
        "retryable": false,
        "details": null,
    });
    let program_error = json!({
        "name": "RepeatedToolFailure",
        "message": error["message"],
    });
    let stopped = json!({
        "type": "failure",
        "content": [
            {"type": "text", "text": format!("run_typescript failed: {program_error}")},
            {"type": "text", "text": program_call_summary(&[
                "tools.file_system.read_file 1-3: failed, check effects",
                "tools.file_system.read_file 4: never started",
            ])},
        ],
        "error": error,
    });
    runtime.apply(
        failure.clone(),
        completed(turn_id, vec![json!({"type": "text", "text": STOP_MESSAGE})])
            .observe_tool_result(&read, &failure, 1)
            .observe(json!({
                "type": "tool_result_committed",
                "turn_id": turn_id,
                "action_id": crate::core::testing::tool_action_id("programmatic", "typescript:3:program:3:tool:3"),
                "call_id": "typescript:3:program:3:tool:3",
                "call": {
                    "type": "runtime_builtin",
                    "name": "file_system.read_file",
                    "arguments": arguments,
                },
                "result": {
                    "type": "failure",
                    "content": [{"type": "text", "text": error["message"]}],
                    "error": error,
                },
            }))
            .observe_tool_execution_finished(call_id, stopped)
            .observe(turn_completed_at_repeated_failure(turn_id)),
    );
}
