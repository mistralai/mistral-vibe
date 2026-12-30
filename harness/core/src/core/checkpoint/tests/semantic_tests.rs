use serde_json::{Value, json};

use super::cases::*;
use crate::core::checkpoint::Checkpoint;
use crate::core::hooks::{HookCall, HookPoint};
use crate::core::pending_input::PendingEntry;
use crate::core::step_protocol::Action;
use crate::core::testing::{
    add_always_hook, advance_llm, advance_tool, assistant_text, assistant_tool, awaiting_action_id,
    config, started, started_with, with_threshold,
};
use crate::core::{Message, StoredMessage, TurnState};

#[test]
fn checkpoint_serializes_as_a_flat_v1_document() {
    let state = crate::core::initial_state(config()).unwrap();
    let checkpoint = Checkpoint::capture(&state).unwrap();

    let encoded = serde_json::to_value(&checkpoint).unwrap();

    assert_eq!(
        encoded,
        json!({
            "checkpoint_version": 1,
            "compaction_count": 0,
            "context": {
                "messages": []
            },
            "turn": { "type": "idle" },
            "notifications": []
        })
    );
    assert_eq!(Checkpoint::load(&encoded.to_string()).unwrap(), checkpoint);
}

/// *Prepare*: Encode an earlier capture that keeps steering on the Turn and a model-ready notification that recorded no steering before it.
/// *Do*: Decode and restore the checkpoint through the V1 conversion model, then capture it again.
/// *Assert*: The notification comes before the steering in one queue, readiness and identities are kept, and capture writes the queue.
#[test]
fn earlier_pending_steering_and_ready_notifications_restore_into_one_queue() {
    // Prepare
    let mut checkpoint = checkpoint_with_turn(json!({
        "type": "active",
        "turn_id": "turn-1",
        "iterations": 1,
        "phase": {
            "type": "awaiting_hook",
            "pending": {
                "hook": "pre_llm_call",
                "hook_binding_ids": ["binding-1"],
                "completion_action_id": test_completion_action_id()
            }
        },
        "queued": { "type": "empty" },
        "pending_steer": [{
            "message": {
                "role": "user",
                "content": [{ "type": "text", "text": "steer after the hook" }]
            },
            "source": "history"
        }],
        "model_input_ready": true
    }));
    checkpoint["context"]["messages"] = json!([{
        "message": {
            "role": "user",
            "content": [{ "type": "text", "text": "start work" }]
        },
        "source": "history",
        "turn_index": 0
    }]);
    checkpoint["notifications"] = json!([
        {
            "type": "ready",
            "preceding_steers": 0,
            "notification": {
                "id": "notification-ready",
                "source": {
                    "type": "async_tool",
                    "call_id": "call-1",
                    "status": "completed"
                },
                "level": "info",
                "message": "background work completed"
            }
        },
        { "type": "received", "id": "notification-received" }
    ]);

    // Do
    let restored = Checkpoint::load(&checkpoint.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let recaptured = serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap();

    // Assert
    let TurnState::Active(active) = &restored.turn else {
        panic!("expected active checkpoint");
    };
    assert!(active.model_input_ready);
    let PendingEntry::Notification(notification) = restored.pending_input.entries()[0].entry()
    else {
        panic!("expected notification before steering");
    };
    assert_eq!(notification.id, "notification-ready");
    assert_eq!(
        *restored.pending_input.entries()[1].entry(),
        PendingEntry::Steering(StoredMessage::visible(Message::user_text(
            "steer after the hook"
        )))
    );
    assert_eq!(restored.pending_input.entries().len(), 2);
    let steering = checkpoint["turn"]["pending_steer"].take();
    checkpoint["turn"]["pending_steer"] = json!([]);
    let notifications = checkpoint["notifications"].as_array_mut().unwrap();
    let ready = notifications.remove(0);
    checkpoint["pending_input"] = json!([
        { "type": "notification", "notification": ready["notification"] },
        { "type": "steering", "message": steering[0] }
    ]);
    assert_eq!(recaptured, checkpoint);
}

/// *Prepare*: Start a Turn, so Core waits for the model and holds no pending input.
/// *Do*: Capture a checkpoint and decode it with the field set of a Core that requires `pending_steer`.
/// *Assert*: Capture writes an empty `pending_steer` and no `pending_input`, so that Core can read it.
#[test]
fn active_turn_without_pending_input_stays_readable_by_cores_that_require_pending_steer() {
    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    #[allow(dead_code)]
    struct RequiredPendingSteerCheckpoint {
        checkpoint_version: u8,
        context: Value,
        compaction_count: u64,
        last_reported_context_tokens: Option<u64>,
        estimate_correction: Option<f64>,
        rebuilt_since_reply: Option<bool>,
        turn: RequiredPendingSteerActiveTurn,
        last_finished_turn_id: Option<String>,
        notifications: Value,
    }

    #[derive(serde::Deserialize)]
    #[serde(tag = "type", rename_all = "snake_case", deny_unknown_fields)]
    #[allow(dead_code)]
    enum RequiredPendingSteerActiveTurn {
        Active {
            turn_id: String,
            iterations: u32,
            phase: Value,
            queued: Value,
            pending_steer: Vec<Value>,
            model_input_ready: bool,
            output_limit_retries: Option<u32>,
        },
    }

    // Prepare
    let state = crate::core::testing::started();
    assert!(state.active().is_some());

    // Do
    let encoded = serde_json::to_value(Checkpoint::capture(&state).unwrap()).unwrap();
    let decoded = serde_json::from_value::<RequiredPendingSteerCheckpoint>(encoded.clone());

    // Assert
    assert_eq!(encoded["turn"]["pending_steer"], json!([]));
    assert!(encoded.get("pending_input").is_none());
    let RequiredPendingSteerActiveTurn::Active { pending_steer, .. } = decoded.unwrap().turn;
    assert!(pending_steer.is_empty());
}

/// *Prepare*: An older checkpoint whose context messages carry no Turn index.
/// *Do*: Restore it and capture it again.
/// *Assert*: Each user exchange becomes one Turn, and injected context joins the Turn before it.
#[test]
fn older_checkpoint_messages_restore_into_turn_groups() {
    // Prepare
    let message = |role: &str, text: &str, source: &str| {
        json!({
            "message": {"role": role, "content": [{"type": "text", "text": text}]},
            "source": source
        })
    };
    let mut checkpoint = checkpoint_with_turn(json!({"type": "idle"}));
    checkpoint["context"]["messages"] = json!([
        message("user", "first question", "history"),
        message("assistant", "first answer", "history"),
        message("user", "injected context", "injection"),
        message("user", "second question", "history"),
        message("assistant", "second answer", "history"),
    ]);

    // Do
    let restored = Checkpoint::load(&checkpoint.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let recaptured = serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap();

    // Assert
    let indexes = recaptured["context"]["messages"]
        .as_array()
        .unwrap()
        .iter()
        .map(|message| message["turn_index"].clone())
        .collect::<Vec<_>>();
    assert_eq!(
        indexes,
        vec![json!(0), json!(0), json!(0), json!(1), json!(1)]
    );
}

#[test]
fn derived_identities_are_absent_from_json_and_reconstructed_exactly() {
    let direct_json = restorable_active_tool_checkpoint();
    let direct_state_json = &direct_json["turn"]["phase"]["batch"]["executions"][0];
    assert!(direct_state_json.get("hook_action_id").is_none());
    assert!(direct_state_json["call"].get("action_id").is_none());
    assert!(direct_state_json["call"].get("call_id").is_none());

    let direct_state = Checkpoint::load(&direct_json.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let crate::core::TurnState::Active(active) = &direct_state.turn else {
        panic!("expected active direct-tool checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &active.phase else {
        panic!("expected direct tool batch");
    };
    let crate::core::ToolExecutionState::Direct(pending) = &batch.executions[0].state else {
        panic!("expected pending direct call");
    };
    let crate::core::ExternalCallStage::AwaitingPostHook { hook_action_id, .. } = &pending.stage
    else {
        panic!("expected pending direct post-tool hook");
    };
    let call = &pending.call;
    let direct_action_id = crate::core::tools::external::effect_id_for_operation(
        crate::core::ToolOrigin::TopLevel,
        "call-1",
    );
    assert_eq!(call.call_id, "call-1");
    assert_eq!(call.action_id, direct_action_id);
    assert_eq!(
        hook_action_id,
        &crate::core::hooks::hook_action_id(
            &direct_action_id,
            crate::core::HookPoint::PostToolCall,
        )
    );
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&direct_state).unwrap()).unwrap(),
        direct_json
    );

    let program_json = restorable_pending_program_checkpoint();
    let program_execution_json = &program_json["turn"]["phase"]["batch"]["executions"][0]["execution"]
        ["operations"][0]["execution"];
    assert!(program_execution_json.get("hook_action_id").is_none());
    assert!(program_execution_json["call"].get("action_id").is_none());
    assert!(program_execution_json["call"].get("call_id").is_none());

    let program_state = Checkpoint::load(&program_json.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let crate::core::TurnState::Active(active) = &program_state.turn else {
        panic!("expected active program checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &active.phase else {
        panic!("expected program tool batch");
    };
    let crate::core::ToolExecutionState::ProgramPending { execution, .. } =
        &batch.executions[0].state
    else {
        panic!("expected pending program execution");
    };
    let capture = execution.capture().unwrap();
    let crate::core::features::programmatic_tool_calling::ProgramOperationRecord::ExternalPending {
        id,
        pending,
        ..
    } = &capture.operations()[0].record
    else {
        panic!("expected pending external program operation");
    };
    let program_action_id = crate::core::tools::external::effect_id_for_operation(
        crate::core::ToolOrigin::Programmatic,
        "operation-1",
    );
    assert_eq!(id, "operation-1");
    let crate::core::ExternalCallStage::AwaitingPreHook { hook_action_id, .. } =
        &pending.external.stage
    else {
        panic!("expected pending program pre-tool hook");
    };
    let call = &pending.external.call;
    assert_eq!(call.call_id, "operation-1");
    assert_eq!(call.action_id, program_action_id);
    assert_eq!(
        hook_action_id,
        &crate::core::hooks::hook_action_id(
            &program_action_id,
            crate::core::HookPoint::PreToolCall,
        )
    );
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&program_state).unwrap()).unwrap(),
        program_json
    );
}

#[test]
fn programmatic_calls_validate_against_canonical_runtime_names() {
    let cases = [
        (
            "renamed Runtime built-in",
            "process_start",
            json!({
                "type": "runtime_builtin",
                "name": "process.start",
                "arguments": { "command": "cargo test" }
            }),
            json!({ "command": "cargo test" }),
        ),
        (
            "provided tool",
            "provided_tool::calendar::list_events",
            json!({
                "type": "provided",
                "group_name": "calendar",
                "tool_name": "list_events",
                "arguments": { "calendar_id": "work" }
            }),
            json!({ "calendar_id": "work" }),
        ),
    ];

    for (label, runtime_name, call, arguments) in cases {
        let mut checkpoint = restorable_pending_program_checkpoint();
        let operation = &mut checkpoint["turn"]["phase"]["batch"]["executions"][0]["execution"]["operations"]
            [0];
        operation["function"]["name"] = json!(runtime_name);
        operation["function"]["arguments"] = arguments;
        operation["execution"]["call"] = call;

        let decoded = Checkpoint::load(&checkpoint.to_string()).unwrap();
        let restored = decoded
            .restore(config())
            .unwrap_or_else(|error| panic!("failed to restore {label}: {error}"));

        assert_eq!(
            serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
            checkpoint,
            "changed {label} checkpoint during semantic round trip"
        );
    }
}

#[test]
fn lifecycle_hook_identities_are_reconstructed_from_their_parent() {
    let post_llm_json = restorable_active_candidate_checkpoint();
    assert!(
        post_llm_json["turn"]["phase"]["pending"]
            .get("action_id")
            .is_none()
    );
    let post_llm_state = Checkpoint::load(&post_llm_json.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let crate::core::TurnState::Active(active) = &post_llm_state.turn else {
        panic!("expected active lifecycle-hook checkpoint");
    };
    let crate::core::ActivePhase::AwaitingHook { pending, .. } = &active.phase else {
        panic!("expected pending lifecycle hook");
    };
    let crate::core::PendingLifecycleHook::PostLlmCall {
        action_id,
        completion_action_id,
        ..
    } = pending
    else {
        panic!("expected post-LLM hook");
    };
    assert_eq!(completion_action_id, &test_completion_action_id());
    assert_eq!(
        action_id,
        &crate::core::hooks::hook_action_id(
            completion_action_id,
            crate::core::HookPoint::PostLlmCall,
        )
    );
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&post_llm_state).unwrap()).unwrap(),
        post_llm_json
    );

    let mut wrong_hook_id = post_llm_state.clone();
    let crate::core::TurnState::Active(active) = &mut wrong_hook_id.turn else {
        panic!("expected active lifecycle-hook checkpoint");
    };
    let crate::core::ActivePhase::AwaitingHook {
        pending: crate::core::PendingLifecycleHook::PostLlmCall { action_id, .. },
        ..
    } = &mut active.phase
    else {
        panic!("expected post-LLM hook");
    };
    *action_id = "other-hook".to_string();
    assert!(Checkpoint::capture(&wrong_hook_id).is_err());

    let pre_agent_json = checkpoint_with_turn(json!({
        "type": "active",
        "turn_id": "turn-1",
        "iterations": 0,
        "phase": {
            "type": "awaiting_hook",
            "pending": {
                "hook": "pre_agent_turn",
                "hook_binding_ids": ["binding-1"],
                "user_content": [{ "type": "text", "text": "work" }],
                "previous_turn": { "type": "idle" }
            }
        },
        "queued": { "type": "empty" },
        "pending_steer": [],
        "model_input_ready": false
    }));
    let pre_agent_state = Checkpoint::load(&pre_agent_json.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    let crate::core::TurnState::Active(active) = &pre_agent_state.turn else {
        panic!("expected active pre-agent checkpoint");
    };
    let crate::core::ActivePhase::AwaitingHook {
        pending:
            crate::core::PendingLifecycleHook::PreAgentTurn {
                action_id, turn_id, ..
            },
        ..
    } = &active.phase
    else {
        panic!("expected pre-agent hook");
    };
    assert_eq!(turn_id, &active.turn_id);
    assert_eq!(
        action_id,
        &crate::core::hooks::hook_action_id(&active.turn_id, crate::core::HookPoint::PreAgentTurn,)
    );
    // Older checkpoints carry `previous_turn`; it restores and is no longer written.
    let mut recaptured_json = pre_agent_json.clone();
    recaptured_json["turn"]["phase"]["pending"]
        .as_object_mut()
        .unwrap()
        .remove("previous_turn");
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&pre_agent_state).unwrap()).unwrap(),
        recaptured_json
    );

    let mut legacy_completion_id = restorable_active_candidate_checkpoint();
    legacy_completion_id["turn"]["phase"]["pending"]["completion_action_id"] =
        json!("completion:task:0:1");
    let restored = Checkpoint::load(&legacy_completion_id.to_string())
        .unwrap()
        .restore(config())
        .unwrap();
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
        legacy_completion_id
    );
}

#[test]
fn capture_rejects_noncanonical_derived_tool_identities() {
    let state = Checkpoint::load(&restorable_active_tool_checkpoint().to_string())
        .unwrap()
        .restore(config())
        .unwrap();

    let mut wrong_call_id = state.clone();
    let crate::core::TurnState::Active(active) = &mut wrong_call_id.turn else {
        panic!("expected active checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &mut active.phase else {
        panic!("expected tool batch");
    };
    let crate::core::ToolExecutionState::Direct(pending) = &mut batch.executions[0].state else {
        panic!("expected pending direct hook");
    };
    pending.call.call_id = "other-call".to_string();
    assert!(Checkpoint::capture(&wrong_call_id).is_err());

    let mut wrong_action_id = state.clone();
    let crate::core::TurnState::Active(active) = &mut wrong_action_id.turn else {
        panic!("expected active checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &mut active.phase else {
        panic!("expected tool batch");
    };
    let crate::core::ToolExecutionState::Direct(pending) = &mut batch.executions[0].state else {
        panic!("expected pending direct hook");
    };
    pending.call.action_id = "other-action".to_string();
    assert!(Checkpoint::capture(&wrong_action_id).is_err());

    let mut wrong_hook_action_id = state;
    let crate::core::TurnState::Active(active) = &mut wrong_hook_action_id.turn else {
        panic!("expected active checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &mut active.phase else {
        panic!("expected tool batch");
    };
    let crate::core::ToolExecutionState::Direct(crate::core::testing::PendingExternalCall {
        stage: crate::core::ExternalCallStage::AwaitingPostHook { hook_action_id, .. },
        ..
    }) = &mut batch.executions[0].state
    else {
        panic!("expected pending direct hook");
    };
    *hook_action_id = "other-hook".to_string();
    assert!(Checkpoint::capture(&wrong_hook_action_id).is_err());
}

/// *Prepare*: Take a checkpoint of an active tool batch and add a field a newer build wrote on its first execution.
/// *Do*: Load and restore it, then capture it again.
/// *Assert*: The field comes back on the same execution, and nothing else changes (ADR 0044).
#[test]
fn a_tool_execution_keeps_the_fields_a_newer_build_wrote_on_it() {
    let mut saved = restorable_active_tool_checkpoint();
    saved["turn"]["phase"]["batch"]["executions"][0]["attempt"] = json!(2);

    let restored = Checkpoint::load(&saved.to_string())
        .expect("a newer field on an execution loads")
        .restore(config())
        .expect("the batch restores");
    let crate::core::TurnState::Active(active) = &restored.turn else {
        panic!("expected active checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &active.phase else {
        panic!("expected tool batch");
    };
    let crate::core::ToolExecutionState::Direct(pending) = &batch.executions[0].state else {
        panic!("expected a direct call");
    };
    assert_eq!(
        *pending.stage.unknown(),
        std::collections::BTreeMap::from([("attempt".to_string(), json!(2))]),
        "the execution keeps exactly the field a newer build wrote"
    );
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
        saved
    );
}

/// *Prepare*: Take a checkpoint of a tool waiting for its post-hook, with the time the tool ran
/// and a field a newer build wrote on the same execution.
/// *Do*: Load and restore it, then capture it again.
/// *Assert*: The run time is read as a known field, only the newer field is kept as unknown, and
/// both are written back once.
#[test]
fn a_tool_execution_keeps_its_run_time_apart_from_the_fields_a_newer_build_wrote() {
    let mut saved = restorable_active_tool_checkpoint();
    let execution = &mut saved["turn"]["phase"]["batch"]["executions"][0];
    execution["duration_ms"] = json!(42);
    execution["attempt"] = json!(2);

    let restored = Checkpoint::load(&saved.to_string())
        .expect("a run time and a newer field on an execution load")
        .restore(config())
        .expect("the batch restores");
    let crate::core::TurnState::Active(active) = &restored.turn else {
        panic!("expected active checkpoint");
    };
    let crate::core::ActivePhase::AwaitingToolBatch { batch, .. } = &active.phase else {
        panic!("expected tool batch");
    };
    let crate::core::ToolExecutionState::Direct(pending) = &batch.executions[0].state else {
        panic!("expected a direct call");
    };
    assert_eq!(
        *pending.stage.unknown(),
        std::collections::BTreeMap::from([("attempt".to_string(), json!(2))]),
        "the run time is a known field, not one a newer build wrote"
    );
    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
        saved
    );
}

/// *Prepare*: Automatic compaction, and a hook reading the reply at `post_llm_call` or
/// `post_agent_turn`; a Turn waiting on that hook after a reply reporting its usage.
/// *Do*: Checkpoint, encode, decode and restore under the same configuration.
/// *Assert*: The checkpoint keeps no context reading, and the restored pending hook
/// carries the same Action, with the same context reading, as the one dispatched.
#[test]
fn a_restored_reply_hook_reads_the_context_it_was_dispatched_with() {
    for point in [HookPoint::PostLlmCall, HookPoint::PostAgentTurn] {
        // Prepare
        let mut config = with_threshold(40_000);
        add_always_hook(&mut config, point);
        let step = advance_llm(started_with(config.clone()), assistant_text("done"));
        let dispatched = step.effect.expect("the hook is dispatched");
        let Action::Hook {
            call:
                HookCall::PostLlmCall {
                    context: Some(context),
                    ..
                }
                | HookCall::PostAgentTurn {
                    context: Some(context),
                    ..
                },
            ..
        } = &dispatched
        else {
            panic!("expected a {point:?} hook reading the context, got {dispatched:?}");
        };
        assert_eq!(context.tokens, Some(120), "{point:?}");

        // Do
        let encoded = serde_json::to_value(Checkpoint::capture(&step.state).unwrap()).unwrap();
        let restored = Checkpoint::load(&encoded.to_string())
            .unwrap()
            .restore(config)
            .expect("the checkpoint restores");

        // Assert
        assert_eq!(
            encoded["turn"]["phase"]["pending"].get("context"),
            None,
            "{point:?}"
        );
        assert_eq!(restored.pending_actions(), vec![dispatched], "{point:?}");
    }
}

/// *Prepare*: A program with two calls waits for its first; its checkpoint gets a field a newer
/// build wrote on the program object.
/// *Do*: Restore it, settle the first call so the program runs its next round, and capture again.
/// *Assert*: The next round's checkpoint still holds the field (ADR 0044).
#[test]
fn a_program_keeps_the_fields_a_newer_build_wrote_on_it_across_rounds() {
    // Prepare
    let code = "async function main() { const first = await tools.file_system.read_file({ path: 'first.txt' }); const second = await tools.file_system.read_file({ path: 'second.txt' }); return { first, second }; }";
    let first = advance_llm(
        started(),
        assistant_tool("run_typescript", json!({ "code": code })),
    );
    let mut saved = serde_json::to_value(Checkpoint::capture(&first.state).unwrap()).unwrap();
    saved["turn"]["phase"]["batch"]["executions"][0]["execution"]["saved_by_newer_build"] =
        json!(1);
    let restored = Checkpoint::load(&saved.to_string())
        .expect("a newer field on a program loads")
        .restore(config())
        .expect("the program restores");
    let action_id = awaiting_action_id(&restored);

    // Do
    let second = advance_tool(restored, action_id, json!({ "content": "first" }), None);

    // Assert
    assert!(matches!(
        second.effect,
        Some(Action::RuntimeBuiltinTool { ref call, .. }) if call.arguments["path"] == "second.txt"
    ));
    let recaptured = serde_json::to_value(Checkpoint::capture(&second.state).unwrap()).unwrap();
    assert_eq!(
        recaptured["turn"]["phase"]["batch"]["executions"][0]["execution"]["saved_by_newer_build"],
        json!(1),
        "the program keeps the field a newer build wrote on it"
    );
}
