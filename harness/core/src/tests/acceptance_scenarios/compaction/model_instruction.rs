//! A model's own summary instruction: what the summary requests carry, and a
//! restore under another instruction.

use super::*;

const MODEL_INSTRUCTION: &str = "Summarize the conversation above into a handoff brief.";
const EXTRA_INSTRUCTIONS: &str =
    "<extra_compaction_instructions>\npreserve current work\n</extra_compaction_instructions>";

fn with_compaction_instruction(config: HarnessConfig, instruction: &str) -> HarnessConfig {
    let mut value = serde_json::to_value(config).expect("config serializes");
    value["settings"]["prompts"]["compaction"]["in_context"] = json!(instruction);
    serde_json::from_value(value).expect("compaction instruction config is valid")
}

fn last_text(action: &Value) -> &str {
    action_messages(action)
        .last()
        .and_then(message_text)
        .expect("summary request ends with a text message")
}

/// *Prepare*: A model whose settings name its own summary instruction.
/// *Do*: Compact by hand with extra instructions. The in-context reply has no
/// summary, so the standalone request follows.
/// *Assert*: The in-context request ends with the model's instruction and the
/// extra instructions, not with Core's prompt. The standalone request keeps
/// its own prompt and still carries the extra instructions.
#[test]
fn a_model_instruction_ends_the_in_context_summary_request() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        with_compaction_instruction(config(), MODEL_INSTRUCTION),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );

    // Do
    let compaction = runtime
        .apply(
            compact("preserve current work"),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();
    let standalone = runtime
        .apply(
            reasoning_only_completion(&compaction),
            compacting("manual").dispatch(standalone_compaction_call("manual", 0, 2)),
        )
        .only_action();

    // Assert
    assert_eq!(
        last_text(&compaction),
        format!("{MODEL_INSTRUCTION}\n\n{EXTRA_INSTRUCTIONS}")
    );
    assert!(
        action_messages(&compaction)
            .iter()
            .filter_map(message_text)
            .all(|text| !text.contains("CONTEXT CHECKPOINT COMPACTION"))
    );
    assert!(last_text(&standalone).ends_with(EXTRA_INSTRUCTIONS));
    assert!(!last_text(&standalone).contains(MODEL_INSTRUCTION));
}

/// *Prepare*: A pending in-context summary request that ends with the model's
/// instruction.
/// *Do*: Restore its checkpoint under settings without the instruction, then
/// answer the request.
/// *Assert*: The restore keeps the saved request as it was sent, and its
/// summary completes the compaction.
#[test]
fn a_pending_summary_request_restores_under_another_model_instruction() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        with_compaction_instruction(config(), MODEL_INSTRUCTION),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    let compaction = runtime
        .apply(
            compact(""),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();

    // Do
    runtime.restart_from_checkpoint_with_config(config());
    let restored = runtime
        .apply(
            json!({
                "type": "completion_model_input_resync_requested",
                "action_id": action_id(&compaction),
            }),
            compacting("manual").refresh(compaction_call("manual", 0, 1)),
        )
        .only_action();
    runtime.apply(
        summary_completion(&restored, "the earlier work"),
        idle().observe(manual_compaction_completed(&restored, "the earlier work")),
    );

    // Assert
    assert_eq!(action_messages(&restored), action_messages(&compaction));
    assert_eq!(last_text(&restored), MODEL_INSTRUCTION);
}
