//! A compaction during a Turn collapses the conversation into one group, labelled with the
//! running Turn.

use super::super::turn_labels::labelled_messages;
use super::*;

fn export_all(runtime: &SynchronousRuntime) -> Value {
    runtime.export_conversation(json!({"mode": "forked", "turns": "all"}))
}

/// The Turn IDs of the exported messages, in order.
fn turn_ids(seed: &Value) -> Vec<Value> {
    labelled_messages(seed)
        .into_iter()
        .map(|labelled| labelled[1].clone())
        .collect()
}

/// The Turn group indexes of the exported messages, in order.
fn turn_indexes(seed: &Value) -> Vec<Value> {
    labelled_messages(seed)
        .into_iter()
        .map(|labelled| labelled[0].clone())
        .collect()
}

/// *Prepare*: History from before any Turn, too large for the next Turn's request.
/// *Do*: Start `turn-continued`, which compacts before its model call, then let it end.
/// *Assert*: The compacted group, the Turn's own messages included, carries `turn-continued`,
/// the Turn running when the compaction ran, also after the Turn ends.
#[test]
fn a_compaction_during_a_turn_labels_its_group_with_the_running_turn() {
    // Prepare
    let turn_id = "turn-continued";
    let mut runtime = runtime_needing_compaction("current request");
    let compaction = start_continued_turn(&mut runtime, turn_id);

    // Do
    let resumed = runtime
        .apply(
            summary_completion(&compaction, "keep the current request"),
            running(turn_id)
                .dispatch(llm_call(0))
                .observe(context_compacted(
                    turn_id,
                    &compaction,
                    "keep the current request",
                )),
        )
        .only_action();
    let during_turn = export_all(&runtime);
    runtime.finish_turn_with_text(turn_id, &resumed, "done");
    let after_turn = export_all(&runtime);

    // Assert
    let ids = turn_ids(&during_turn);
    assert!(!ids.is_empty());
    assert!(ids.iter().all(|id| id == turn_id), "{ids:?}");
    assert!(turn_indexes(&during_turn).iter().all(|index| index == 0));
    let ids = turn_ids(&after_turn);
    assert_eq!(ids.len(), turn_ids(&during_turn).len() + 1);
    assert!(ids.iter().all(|id| id == turn_id), "{ids:?}");
    assert!(turn_indexes(&after_turn).iter().all(|index| index == 0));
}
