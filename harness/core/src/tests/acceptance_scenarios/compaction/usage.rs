//! What a compaction adds to the committed token usage of the Session and of
//! the Turn it runs in, and the context size it leaves, as Core inspection
//! reports them.

use super::*;

fn reported(input_tokens: u64, output_tokens: u64, context_tokens: Option<u64>) -> Value {
    json!({
        "token_usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_input_tokens": 0,
        },
        "context_tokens": context_tokens,
    })
}

fn turn_usage(input_tokens: u64, output_tokens: u64) -> Value {
    json!({
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": 0,
    })
}

pub(super) fn manual_compaction_completed(action: &Value, summary: &str) -> Value {
    let mut compacted = context_compacted("", action, summary);
    compacted["turn_id"] = Value::Null;
    compacted["trigger"] = json!("manual");
    compacted
}

pub(super) fn run_text_turn(
    runtime: &mut SynchronousRuntime,
    turn_id: &str,
    request: &str,
    answer: &str,
) {
    let completion = runtime
        .apply(
            user_message(turn_id, request, "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, request)),
        )
        .only_action();
    runtime.finish_turn_with_text(turn_id, &completion, answer);
}

/// *Prepare*: One Turn has committed a reply of 20 output tokens.
/// *Do*: Compact between Turns with a summary reply of the same size, then run another Turn.
/// *Assert*: The compaction adds its usage to the Session only, leaving the finished Turn's
/// usage; the next committed reply adds its usage to the Session and to its own Turn.
#[test]
fn a_manual_compaction_adds_its_usage_to_the_session_only() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    assert_eq!(
        reported_usage(&runtime),
        json!({"token_usage": null, "context_tokens": null})
    );
    run_text_turn(
        &mut runtime,
        "turn-before-compaction",
        "first request",
        "first answer",
    );
    assert_eq!(reported_usage(&runtime), reported(0, 20, None));

    // Do
    let compaction = runtime
        .apply(
            compact(""),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();
    assert_eq!(reported_usage(&runtime), reported(0, 20, None));
    runtime.apply(
        summary_completion(&compaction, "the earlier work"),
        idle().observe(manual_compaction_completed(&compaction, "the earlier work")),
    );
    let after_compaction = reported_usage(&runtime);
    let turn_after_compaction = reported_turn_usage(&runtime);
    run_text_turn(
        &mut runtime,
        "turn-after-compaction",
        "next request",
        "next answer",
    );

    // Assert
    assert_eq!(after_compaction, reported(0, 40, None));
    assert_eq!(turn_after_compaction, turn_usage(0, 20));
    assert_eq!(reported_usage(&runtime), reported(0, 60, None));
    assert_eq!(reported_turn_usage(&runtime), turn_usage(0, 20));
}

/// Runs a whole Turn whose text reply reports 100 input and 20 output tokens. The shared
/// fixtures report no input, which measures no context size.
fn run_turn_reporting_input(runtime: &mut SynchronousRuntime, turn_id: &str, answer: &str) {
    let completion = runtime
        .apply(
            user_message(turn_id, "a request", "queue"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(turn_started(turn_id, "a request")),
        )
        .only_action();
    let usage = json!({
        "input_tokens": 100,
        "output_tokens": 20,
        "total_tokens": 120,
        "cached_input_tokens": 0,
        "cache_write_tokens": 0,
        "reasoning_tokens": 0,
    });
    let mut reply = text_completion(&completion, answer);
    reply["result"]["usage"] = usage.clone();
    let mut committed = assistant_text_committed(turn_id, &completion, answer);
    committed["candidate"]["usage"] = usage;
    runtime.apply(
        reply,
        completed(turn_id, vec![json!({"type": "text", "text": answer})])
            .observe(committed)
            .observe(turn_completed(turn_id, answer)),
    );
}

/// *Prepare*: One Turn whose reply reports 100 input and 20 output tokens.
/// *Do*: Compact between Turns, then run another Turn whose reply reports the same.
/// *Assert*: The first reply measures a context size of 120 tokens, the compaction clears
/// it while adding its usage to the Session, and the next reply measures it again.
#[test]
fn a_reply_that_reports_input_measures_the_context_size_and_a_compaction_clears_it() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    run_turn_reporting_input(&mut runtime, "turn-usage-measured", "first answer");
    let measured = reported_usage(&runtime);

    // Do
    let compaction = runtime
        .apply(
            compact(""),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();
    runtime.apply(
        summary_completion(&compaction, "the earlier work"),
        idle().observe(manual_compaction_completed(&compaction, "the earlier work")),
    );
    let after_compaction = reported_usage(&runtime);
    run_turn_reporting_input(&mut runtime, "turn-usage-measured-again", "next answer");

    // Assert
    assert_eq!(measured, reported(100, 20, Some(120)));
    assert_eq!(after_compaction, reported(100, 40, None));
    assert_eq!(reported_usage(&runtime), reported(200, 60, Some(120)));
}

/// *Prepare*: A Turn starts over the compaction threshold, so Core compacts before its first
/// agent request.
/// *Do*: Reply to the summary request, then to the resumed agent request.
/// *Assert*: The summary reply adds its usage to the Session and to the Turn.
#[test]
fn an_automatic_compaction_in_a_turn_adds_its_usage() {
    // Prepare
    let turn_id = "turn-usage-automatic-compaction";
    let mut runtime = runtime_needing_compaction("request requiring compaction");
    let compaction = start_continued_turn(&mut runtime, turn_id);
    assert_eq!(
        reported_usage(&runtime),
        json!({"token_usage": null, "context_tokens": null})
    );
    assert_eq!(reported_turn_usage(&runtime), Value::Null);

    // Do
    let resumed = runtime
        .apply(
            summary_completion(&compaction, "the earlier work"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(turn_id, &compaction, "the earlier work")),
        )
        .only_action();
    let after_compaction = reported_usage(&runtime);
    let turn_after_compaction = reported_turn_usage(&runtime);
    runtime.finish_turn_with_text(turn_id, &resumed, "done");

    // Assert
    assert_eq!(after_compaction, reported(0, 20, None));
    assert_eq!(turn_after_compaction, turn_usage(0, 20));
    assert_eq!(reported_usage(&runtime), reported(0, 40, None));
    assert_eq!(reported_turn_usage(&runtime), turn_usage(0, 40));
}

/// *Prepare*: A Turn has committed a tool-call reply of 20 output tokens, and
/// the tool result puts the context over the threshold, so Core compacts inside the Turn.
/// *Do*: Both the in-context and the standalone summary replies, each reporting usage, hold
/// no summary, so the compaction fails and fails the Turn.
/// *Assert*: Neither failed summary reply adds usage to the Session or to the Turn.
#[test]
fn a_failed_automatic_compaction_in_a_turn_adds_no_usage() {
    // Prepare
    let turn_id = "turn-usage-failed-automatic-compaction";
    let mut runtime = SynchronousRuntime::new_with_history(
        automatic_compaction_config_with_threshold(20_000),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let tool_action = read_large_file(&mut runtime, turn_id);
    let tool_output = format!("large file contents {}", "0123456789abcdef".repeat(5_000));
    let tool_result = file_read_success(&tool_action, &tool_output);
    let compaction = runtime
        .apply(
            tool_result.clone(),
            running(turn_id)
                .dispatch(compaction_call("automatic", 1, 1))
                .observe_completed_tool_result(&tool_action, &tool_result, 1),
        )
        .only_action();
    let before_compaction = reported_usage(&runtime);
    let turn_before_compaction = reported_turn_usage(&runtime);

    // Do
    let standalone = runtime
        .apply(
            reasoning_only_completion(&compaction),
            running(turn_id).dispatch(standalone_compaction_call("automatic", 1, 2)),
        )
        .only_action();
    let error = json!({
        "code": "invalid_compaction_summary",
        "message": "compaction response was empty",
        "retryable": false,
        "details": {"reason": "empty_reply"},
    });
    runtime.apply(
        reasoning_only_completion(&standalone),
        failed(turn_id, error.clone())
            .observe(context_compaction_failed(
                turn_id,
                &standalone,
                error.clone(),
            ))
            .observe(turn_failed(turn_id, error)),
    );

    // Assert
    assert_eq!(before_compaction, reported(0, 20, None));
    assert_eq!(turn_before_compaction, turn_usage(0, 20));
    assert_eq!(reported_usage(&runtime), before_compaction);
    assert_eq!(reported_turn_usage(&runtime), turn_before_compaction);
}

/// *Prepare*: A Turn starts over the compaction threshold; its summary reply of 20 output
/// tokens is cut off with some text, so the cut-off retry is out.
/// *Do*: The retry fails at the provider.
/// *Assert*: Core keeps the cut-off text in place of a summary, and adds the usage of the
/// reply that wrote it to the Session and to the Turn.
#[test]
fn a_kept_cut_off_text_adds_the_usage_of_the_reply_that_wrote_it() {
    // Prepare
    let turn_id = "turn-usage-kept-cut-off-text";
    let mut runtime = runtime_needing_compaction("request requiring compaction");
    let compaction = start_continued_turn(&mut runtime, turn_id);
    let partial = "what was written before the cut";
    let retry = runtime
        .apply(
            length_completion(&compaction, &format!("<summary>{partial}")),
            running(turn_id).dispatch(standalone_compaction_call("automatic", 0, 2)),
        )
        .only_action();
    let before_retry = reported_usage(&runtime);

    // Do
    runtime.apply(
        completion_failed(&retry, "provider_unavailable", "the provider is down"),
        running(turn_id)
            .dispatch(llm_call(0))
            .observe(context_compacted(turn_id, &retry, partial))
            .observe(summary_cut_off(
                turn_id,
                "cut_off",
                partial.len(),
                partial.len(),
            )),
    );

    // Assert
    assert_eq!(
        before_retry,
        json!({"token_usage": null, "context_tokens": null})
    );
    assert_eq!(reported_usage(&runtime), reported(0, 20, None));
    assert_eq!(reported_turn_usage(&runtime), turn_usage(0, 20));
}
