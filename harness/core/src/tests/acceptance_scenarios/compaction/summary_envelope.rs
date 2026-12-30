//! How Core reads the summary out of the reply's `<summary>` envelope when the
//! summary's own text holds the envelope's tags: a session about prompts,
//! about this parser, or about HTML such as `<details><summary>`.

use super::*;

/// *Prepare*: A Turn whose in-context summary request is out.
/// *Do*: The reply's summary holds a `</summary>` of its own before the
/// envelope's closing tag.
/// *Assert*: The envelope ends at its last closing tag, so the whole summary
/// replaces the history.
#[test]
fn a_summary_that_holds_the_closing_tag_is_kept_whole() {
    let replies = [
        (
            "<summary>Goal: fix the parser that stops at </summary> today.\nNext: test it.</summary>",
            "Goal: fix the parser that stops at </summary> today.\nNext: test it.",
        ),
        (
            "<summary>Goal: PR body.\nWrote <details><summary>Logs</summary>the log</details>.\nNext: push.</summary>",
            "Goal: PR body.\nWrote <details><summary>Logs</summary>the log</details>.\nNext: push.",
        ),
        (
            "<summary></summary> closes the summary.\nNext: test it.</summary>",
            "</summary> closes the summary.\nNext: test it.",
        ),
    ];
    for (index, (reply, summary)) in replies.into_iter().enumerate() {
        let turn_id = format!("turn-summary-holds-closing-tag-{index}");
        let turn_id = turn_id.as_str();
        let mut runtime = runtime_needing_compaction("request requiring compaction");
        let compaction = start_continued_turn(&mut runtime, turn_id);

        let resumed = runtime
            .apply(
                text_completion(&compaction, reply),
                running(turn_id)
                    .dispatch(llm_call(0))
                    .observe(context_compacted(turn_id, &compaction, summary)),
            )
            .only_action();
        runtime.finish_turn_with_text(turn_id, &resumed, "done");
    }
}

/// *Prepare*: A Turn whose in-context summary request is out.
/// *Do*: The reply stops at the output limit inside its envelope, after a
/// `</summary>` that the summary quotes; the brief retry is cut off shorter.
/// *Assert*: A cut-off reply stopped before its envelope closed, so the quoted
/// tag does not end it: Core asks again, then keeps the whole first text with
/// the note.
#[test]
fn a_cut_off_summary_that_quotes_the_closing_tag_is_not_taken_as_complete() {
    let turn_id = "turn-cut-off-summary-quotes-closing-tag";
    let mut runtime = runtime_needing_compaction("request requiring compaction");
    let compaction = start_continued_turn(&mut runtime, turn_id);
    let partial = "Goal: fix the parser that stops at </summary> today.\nNext: test";
    let retry = runtime
        .apply(
            length_completion(&compaction, &format!("<summary>{partial}")),
            running(turn_id).dispatch(standalone_compaction_call("automatic", 0, 2)),
        )
        .only_action();
    assert_cut_off_retry_request(&retry, "request requiring compaction");

    let resumed = runtime
        .apply(
            length_completion(&retry, "<summary>Goal"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(turn_id, &retry, partial))
                .observe(summary_cut_off(
                    turn_id,
                    "cut_off",
                    partial.len(),
                    partial.len(),
                )),
        )
        .only_action();
    assert!(
        action_messages(&resumed)
            .iter()
            .filter_map(message_text)
            .any(|text| text.contains(&format!("{partial}\n\n{SUMMARY_CUT_NOTE}")))
    );
    runtime.finish_turn_with_text(turn_id, &resumed, "done");
}

/// *Prepare*: A Turn whose in-context summary request is out.
/// *Do*: The reply, with no envelope, stops at the output limit after a
/// `</summary>` that the summary quotes; the brief retry is cut off shorter.
/// *Assert*: The kept cut-off text runs past the quoted tag to where the reply
/// stopped.
#[test]
fn a_kept_cut_off_text_runs_past_a_quoted_closing_tag() {
    let turn_id = "turn-kept-cut-off-text-quotes-closing-tag";
    let mut runtime = runtime_needing_compaction("request requiring compaction");
    let compaction = start_continued_turn(&mut runtime, turn_id);
    let partial = "Goal: fix the parser that stops at </summary> today.\nNext: test";
    let retry = runtime
        .apply(
            length_completion(&compaction, partial),
            running(turn_id).dispatch(standalone_compaction_call("automatic", 0, 2)),
        )
        .only_action();
    assert_cut_off_retry_request(&retry, "request requiring compaction");

    let resumed = runtime
        .apply(
            length_completion(&retry, "Goal"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(turn_id, &retry, partial))
                .observe(summary_cut_off(
                    turn_id,
                    "cut_off",
                    partial.len(),
                    partial.len(),
                )),
        )
        .only_action();
    assert!(
        action_messages(&resumed)
            .iter()
            .filter_map(message_text)
            .any(|text| text.contains(&format!("{partial}\n\n{SUMMARY_CUT_NOTE}")))
    );
    runtime.finish_turn_with_text(turn_id, &resumed, "done");
}
