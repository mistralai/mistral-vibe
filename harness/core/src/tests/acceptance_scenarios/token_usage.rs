//! The committed token usage of the Session and of the latest Turn, and the
//! context size, that Core inspection reports across Turns, checkpoint
//! restores, candidates a post-LLM hook discards, and a starting usage given at
//! creation.

use super::*;

const POST_LLM_BINDING: &str = "usage-post-llm";

/// Usage far from the 20 output tokens of the committed replies,
/// so a sum that included it would show.
fn discarded_usage() -> Value {
    json!({
        "input_tokens": 7_000,
        "output_tokens": 700,
        "total_tokens": 7_700,
        "cached_input_tokens": 5_000,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    })
}

fn post_llm_hook_config() -> HarnessConfig {
    let mut config = config();
    config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": POST_LLM_BINDING,
        "point": "post_llm_call",
        "order": 0,
        "selector": {"type": "always"},
    }]))
    .expect("post-LLM hook config deserializes");
    config
}

fn post_llm_hook(candidate: Value) -> Value {
    hook_call(
        "post_llm_call",
        &[POST_LLM_BINDING],
        json!({"candidate": candidate}),
    )
}

fn accept_candidate(hook: &Value) -> Value {
    hook_completed(
        hook,
        "post_llm_call",
        json!({"type": "accept", "acceptance": {"type": "candidate"}}),
    )
}

/// The usage of `replies` committed replies of the shared fixtures: 20 output
/// tokens each and no input, so they measure no context size.
fn usage_of_committed_replies(replies: u64) -> Value {
    json!({
        "token_usage": {
            "input_tokens": 0,
            "output_tokens": 20 * replies,
            "cached_input_tokens": 0,
        },
        "context_tokens": null,
    })
}

/// The `turn_token_usage` of `replies` committed replies of 20 output tokens
/// each.
fn turn_usage_of_committed_replies(replies: u64) -> Value {
    json!({
        "input_tokens": 0,
        "output_tokens": 20 * replies,
        "cached_input_tokens": 0,
    })
}

/// Queues a Turn and returns its first agent completion Action.
fn queue_turn(runtime: &mut SynchronousRuntime, turn_id: &str, request: &str) -> Value {
    runtime
        .apply(
            user_message(turn_id, request, "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, request)),
        )
        .only_action()
}

/// Starts a Turn whose first reply calls `read_file`, and returns the tool
/// Action the Runtime runs.
fn start_turn_reading_a_file(runtime: &mut SynchronousRuntime, turn_id: &str) -> Value {
    let completion = queue_turn(runtime, turn_id, "read the notes");
    let calls = vec![tool_call(
        "usage-read",
        "read_file",
        json!({"path": "notes.txt"}),
    )];
    runtime
        .complete_with_tool_calls(
            turn_id,
            &completion,
            &calls,
            [runtime_tool(
                "file_system.read_file",
                json!({"path": "notes.txt"}),
            )],
        )
        .only_action()
}

/// Returns the read file to the Turn and finishes it with a text reply.
fn finish_turn_reading_a_file(runtime: &mut SynchronousRuntime, turn_id: &str, tool: &Value) {
    let result = text_tool_success(tool, "the notes");
    let completion = runtime
        .apply(
            result.clone(),
            running(turn_id)
                .dispatch(llm_call(1))
                .observe_completed_tool_result(tool, &result, 0),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &completion, "the notes say hello");
}

/// Usage a Session counted before this Core was created, far from the 20
/// output tokens of a committed reply, so a lost or doubled start would show.
fn starting_usage() -> Value {
    json!({
        "input_tokens": 48_000,
        "output_tokens": 1_500,
        "cached_input_tokens": 30_000,
    })
}

///
/// *Prepare*: Create Core with a starting usage, as a Runtime does when it continues a
/// Session whose earlier usage it kept.
/// *Do*: Run one Turn whose reply commits usage.
/// *Assert*: Before the Turn, Core reports the starting usage as the Session total, with no
/// context size and no Turn usage. After it, the Session total is the starting usage plus the
/// reply, and the Turn total is the reply alone.
///
#[test]
fn a_session_created_with_a_starting_usage_counts_replies_on_top_of_it() {
    // Prepare
    let turn_id = "turn-usage-after-start";
    let mut runtime = SynchronousRuntime::new_with_token_usage(config(), starting_usage());
    let before_turn = reported_usage(&runtime);
    let turn_usage_before_turn = reported_turn_usage(&runtime);

    // Do
    let completion = runtime.start_turn(turn_id, "first request");
    runtime.finish_turn_with_text(turn_id, &completion, "first answer");

    // Assert
    assert_eq!(
        before_turn,
        json!({"token_usage": starting_usage(), "context_tokens": null})
    );
    assert_eq!(turn_usage_before_turn, Value::Null);
    assert_eq!(
        reported_usage(&runtime),
        json!({
            "token_usage": {
                "input_tokens": 48_000,
                "output_tokens": 1_520,
                "cached_input_tokens": 30_000,
            },
            "context_tokens": null,
        })
    );
    assert_eq!(
        reported_turn_usage(&runtime),
        turn_usage_of_committed_replies(1)
    );
}

///
/// *Prepare*: One Turn has finished, and the next Turn has committed a tool-call reply and
/// waits on its tool.
/// *Do*: Restore Core from its checkpoint, and finish the Turn.
/// *Assert*: The restored Turn keeps the reply it counted and adds the reply that ends it.
///
#[test]
fn a_turn_restored_from_a_checkpoint_keeps_its_usage() {
    // Prepare
    let turn_id = "turn-usage-restored";
    let mut runtime = SynchronousRuntime::new(config());
    let completion = runtime.start_turn("turn-usage-before-restore", "first request");
    runtime.finish_turn_with_text("turn-usage-before-restore", &completion, "first answer");
    let tool = start_turn_reading_a_file(&mut runtime, turn_id);

    // Do
    runtime.restart_from_checkpoint();
    let after_restore = reported_turn_usage(&runtime);
    finish_turn_reading_a_file(&mut runtime, turn_id, &tool);

    // Assert
    assert_eq!(after_restore, turn_usage_of_committed_replies(1));
    assert_eq!(
        reported_turn_usage(&runtime),
        turn_usage_of_committed_replies(2)
    );
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(3));
}

/// *Prepare*: A saved Session and its active Turn have distinct extra fields on their totals.
/// *Do*: Commit one more reply to both totals, then start and finish a new Turn.
/// *Assert*: Each total keeps its own fields as it grows. The new Turn inherits none,
/// and inspection exposes only the counts.
#[test]
fn token_totals_keep_their_fields_only_for_the_lifetime_of_each_total() {
    let mut runtime = SynchronousRuntime::new(config());
    let tool = start_turn_reading_a_file(&mut runtime, "first");
    let mut saved = runtime.checkpoint_value();
    saved["committed_token_usage"]["extra"] = json!({"session": 1});
    saved["turn_token_usage"]["extra"] = json!({"turn": 2});
    runtime.restore_checkpoint_value(saved, config());

    finish_turn_reading_a_file(&mut runtime, "first", &tool);
    let after_reply = runtime.checkpoint_value();
    assert_eq!(
        after_reply["committed_token_usage"]["extra"],
        json!({"session": 1})
    );
    assert_eq!(after_reply["turn_token_usage"]["extra"], json!({"turn": 2}));
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(2));
    assert_eq!(
        reported_turn_usage(&runtime),
        turn_usage_of_committed_replies(2)
    );

    let next = queue_turn(&mut runtime, "second", "continue");
    assert!(runtime.checkpoint_value().get("turn_token_usage").is_none());
    runtime.finish_turn_with_text("second", &next, "done");
    let after_turn = runtime.checkpoint_value();
    assert_eq!(
        after_turn["committed_token_usage"]["extra"],
        json!({"session": 1})
    );
    assert_eq!(
        after_turn["turn_token_usage"],
        turn_usage_of_committed_replies(1)
    );
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(3));
}

///
/// *Prepare*: A Turn has committed a tool-call reply and waits on its tool; its checkpoint
/// has no `turn_token_usage`, as one captured before Core counted a Turn's usage.
/// *Do*: Restore that checkpoint, and finish the Turn.
/// *Assert*: It restores with the Session total and no Turn usage; the Turn then counts the
/// reply committed after the restore.
///
#[test]
fn a_checkpoint_without_turn_usage_restores() {
    // Prepare
    let turn_id = "turn-usage-older-checkpoint";
    let mut runtime = SynchronousRuntime::new(config());
    let tool = start_turn_reading_a_file(&mut runtime, turn_id);
    let mut checkpoint = runtime.checkpoint_value();
    let removed = checkpoint
        .as_object_mut()
        .expect("checkpoint is an object")
        .remove("turn_token_usage");
    assert_eq!(removed, Some(turn_usage_of_committed_replies(1)));

    // Do
    runtime.restore_checkpoint_value(checkpoint, config());
    let after_restore = reported_turn_usage(&runtime);
    let usage_after_restore = reported_usage(&runtime);
    finish_turn_reading_a_file(&mut runtime, turn_id, &tool);

    // Assert
    assert_eq!(after_restore, Value::Null);
    assert_eq!(usage_after_restore, usage_of_committed_replies(1));
    assert_eq!(
        reported_turn_usage(&runtime),
        turn_usage_of_committed_replies(1)
    );
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(2));
}

/// Runs a whole Turn whose text reply the post-LLM hook accepts.
fn complete_turn_through_hook(runtime: &mut SynchronousRuntime, turn_id: &str, answer: &str) {
    let completion = runtime.start_turn(turn_id, "first request");
    let hook = runtime
        .apply(
            text_completion(&completion, answer),
            running(turn_id).dispatch(post_llm_hook(text_candidate(answer))),
        )
        .only_action();
    runtime.apply(
        accept_candidate(&hook),
        completed(turn_id, vec![json!({"type": "text", "text": answer})])
            .observe(assistant_text_committed(turn_id, &completion, answer))
            .observe(turn_completed(turn_id, answer)),
    );
}

/// Sends a reply carrying [`discarded_usage`] and returns the post-LLM hook
/// Action that holds it.
fn reply_held_by_hook(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    completion: &Value,
) -> Value {
    let mut reply = text_completion(completion, "draft");
    reply["result"]["usage"] = discarded_usage();
    let mut candidate = text_candidate("draft");
    candidate["usage"] = discarded_usage();
    runtime
        .apply(reply, running(turn_id).dispatch(post_llm_hook(candidate)))
        .only_action()
}

///
/// *Prepare*: A post-LLM hook is bound, and one Turn has committed a reply.
/// *Do*: The hook asks for a retry of the next Turn's reply, and accepts the retried reply.
/// *Assert*: The held and the discarded reply leave the Session and Turn usage unchanged;
/// only the committed retried reply adds to them.
///
#[test]
fn a_reply_discarded_by_a_hook_retry_adds_no_usage() {
    // Prepare
    let turn_id = "turn-usage-hook-retry";
    let mut runtime = SynchronousRuntime::new(post_llm_hook_config());
    complete_turn_through_hook(&mut runtime, "turn-usage-before-retry", "first answer");
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(1));
    let completion = runtime
        .apply(
            user_message(turn_id, "write the report", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "write the report")),
        )
        .only_action();
    let held = reply_held_by_hook(&mut runtime, turn_id, &completion);
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(1));

    // Do
    let retried =
        runtime
            .apply(
                hook_completed(
                    &held,
                    "post_llm_call",
                    json!({
                        "type": "retry",
                        "feedback": [{"type": "text", "text": "add evidence"}],
                    }),
                ),
                running(turn_id).dispatch(llm_call(1)).observe(
                    agent_completion_candidate_discarded(turn_id, &completion, "retry"),
                ),
            )
            .only_action();
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(1));
    assert_eq!(reported_turn_usage(&runtime), Value::Null);
    let retried_hook = runtime
        .apply(
            text_completion(&retried, "report with evidence"),
            running(turn_id).dispatch(post_llm_hook(text_candidate("report with evidence"))),
        )
        .only_action();
    runtime.apply(
        accept_candidate(&retried_hook),
        completed(
            turn_id,
            vec![json!({"type": "text", "text": "report with evidence"})],
        )
        .observe(assistant_text_committed(
            turn_id,
            &retried,
            "report with evidence",
        ))
        .observe(turn_completed(turn_id, "report with evidence")),
    );

    // Assert
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(2));
    assert_eq!(
        reported_turn_usage(&runtime),
        turn_usage_of_committed_replies(1)
    );
}

///
/// *Prepare*: A post-LLM hook is bound, one Turn has committed a reply, and the next Turn's
/// reply waits on the hook.
/// *Do*: Interrupt the Turn.
/// *Assert*: The discarded reply leaves the usage and the context size of the committed reply
/// unchanged, and the interrupted Turn counts no usage.
///
#[test]
fn a_reply_discarded_by_an_interrupt_during_its_hook_adds_no_usage() {
    // Prepare
    let turn_id = "turn-usage-hook-interrupt";
    let reason = "stop during the post-LLM hook";
    let mut runtime = SynchronousRuntime::new(post_llm_hook_config());
    complete_turn_through_hook(&mut runtime, "turn-usage-before-interrupt", "first answer");
    let completion = runtime
        .apply(
            user_message(turn_id, "write the report", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "write the report")),
        )
        .only_action();
    let held = reply_held_by_hook(&mut runtime, turn_id, &completion);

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
            .observe(action_abandoned(turn_id, &held, "interrupt")),
    );

    // Assert
    assert_eq!(reported_usage(&runtime), usage_of_committed_replies(1));
    assert_eq!(reported_turn_usage(&runtime), Value::Null);
}
