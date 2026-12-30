use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};

use serde_json::Value;

use super::Checkpoint;
use crate::core::HarnessState;

mod cases;

use cases::fixture_cases;

const CONFIG_SECRET: &str = "fixture configuration must never be checkpointed";
const FIXTURE_DIRECTORY: &str =
    concat!(env!("CARGO_MANIFEST_DIR"), "/tests/fixtures/checkpoints/v1");

struct FixtureCase {
    file_name: &'static str,
    state: HarnessState,
}

#[test]
fn checkpoint_v1_fixtures_match_live_semantic_state() {
    let cases = fixture_cases();

    let rendered = cases
        .iter()
        .map(|case| {
            let checkpoint = Checkpoint::capture(&case.state).unwrap();
            let json = format!("{}\n", serde_json::to_string_pretty(&checkpoint).unwrap());
            (case, checkpoint, json)
        })
        .collect::<Vec<_>>();
    if std::env::var("UPDATE_CHECKPOINT_FIXTURES").as_deref() == Ok("1") {
        fs::create_dir_all(FIXTURE_DIRECTORY).unwrap();
        for (case, _, json) in &rendered {
            fs::write(fixture_path(case.file_name), json).unwrap();
        }
    }

    assert_fixture_inventory(&cases);
    for (case, checkpoint, actual) in rendered {
        let expected = fs::read_to_string(fixture_path(case.file_name)).unwrap_or_else(|error| {
            panic!(
                "failed to read checkpoint fixture {}: {error}; run with UPDATE_CHECKPOINT_FIXTURES=1 to create it",
                case.file_name
            )
        });
        assert_eq!(
            actual, expected,
            "checkpoint fixture {} changed",
            case.file_name
        );

        let decoded = Checkpoint::load(&expected)
            .unwrap_or_else(|error| panic!("fixture {} did not decode: {error}", case.file_name));
        // `checkpoint` is captured from live Rust state with empty `unknown` maps/lists, and
        // `Checkpoint` derives `PartialEq` across every `v1/` type including `unknown`, so this
        // fails if any checked-in fixture key was silently captured as an unknown field.
        assert_eq!(
            decoded, checkpoint,
            "fixture {} decoded differently from live checkpoint",
            case.file_name
        );
        let restored = decoded
            .restore(case.state.config().clone())
            .unwrap_or_else(|error| panic!("fixture {} did not restore: {error}", case.file_name));
        assert_eq!(
            Checkpoint::capture(&restored).unwrap(),
            checkpoint,
            "fixture {} changed after decode and restore",
            case.file_name
        );

        let value: Value = serde_json::from_str(&expected).unwrap();
        assert_checkpoint_boundary(case.file_name, &value);
        if case.file_name == "active-tool-batch.json" {
            assert_tool_derived_identities_are_absent(&value);
        }
    }
}

/// A checkpoint written before the estimate correction existed restores with
/// no correction; a stored factor below 1 is refused.
#[test]
fn checkpoint_estimate_correction_defaults_to_none_and_is_validated() {
    let cases = fixture_cases();
    let case = cases
        .iter()
        .find(|case| case.file_name == "active-awaiting-agent-completion.json")
        .expect("agent completion fixture exists");
    let stored = fs::read_to_string(fixture_path(case.file_name)).unwrap();
    let mut value: Value = serde_json::from_str(&stored).unwrap();
    let root = value.as_object_mut().unwrap();
    assert_eq!(root["estimate_correction"], 1.25);

    root.remove("estimate_correction");
    let older = serde_json::to_string(&value).unwrap();
    let restored = Checkpoint::load(&older)
        .and_then(|checkpoint| checkpoint.restore(case.state.config().clone()))
        .expect("a checkpoint without a correction restores");
    assert_eq!(
        restored.estimate_correction,
        crate::core::features::compaction::EstimateCorrection::NONE
    );

    value["estimate_correction"] = serde_json::json!(0.5);
    let invalid = serde_json::to_string(&value).unwrap();
    let error = Checkpoint::load(&invalid)
        .and_then(|checkpoint| checkpoint.restore(case.state.config().clone()))
        .expect_err("a correction below 1 is refused");
    assert!(error.contains("estimate correction"), "{error}");
}

/// A checkpoint written before the compaction phases named the standalone
/// request under `request`, an in-context resend at attempt 1, and a cut-off
/// retry without the usage of its partial. All restore. A refit after a refusal keeps its phase at any attempt; a cut-off
/// retry that cannot follow its attempt, or a refit limit no request fits, is
/// refused.
#[test]
fn checkpoint_compaction_phase_accepts_the_earlier_shape_and_is_validated() {
    let cases = fixture_cases();
    let restore = |file_name: &str, edit: &dyn Fn(&mut Value)| {
        let case = cases
            .iter()
            .find(|case| case.file_name == file_name)
            .expect("compaction fixture exists");
        let stored = fs::read_to_string(fixture_path(case.file_name)).unwrap();
        let mut value: Value = serde_json::from_str(&stored).unwrap();
        edit(&mut value["turn"]["phase"]["projection"]);
        Checkpoint::load(&serde_json::to_string(&value).unwrap())
            .and_then(|checkpoint| checkpoint.restore(case.state.config().clone()))
    };

    let standalone = restore(
        "active-awaiting-compaction-completion.json",
        &|projection| {
            let phase = projection.as_object_mut().unwrap().remove("phase").unwrap();
            projection["request"] = phase;
        },
    )
    .expect("a standalone request stored under `request` restores");
    let projection = Checkpoint::capture(&standalone).unwrap();
    let projection = serde_json::to_value(projection).unwrap();
    assert_eq!(
        projection["turn"]["phase"]["projection"]["phase"],
        "standalone"
    );

    restore(
        "active-awaiting-compaction-in-context.json",
        &|projection| {
            projection["attempt"] = serde_json::json!(1);
        },
    )
    .expect("an in-context resend at attempt 1 restores");
    restore(
        "active-awaiting-compaction-in-context.json",
        &|projection| {
            projection["attempt"] = serde_json::json!(2);
            projection["refit_limit"] = serde_json::json!(1_000_000);
        },
    )
    .expect("an in-context refit at attempt 2 restores");
    restore(
        "active-awaiting-compaction-completion.json",
        &|projection| projection["attempt"] = serde_json::json!(0),
    )
    .expect("a first standalone request restores");
    let without_usage = restore(
        "active-awaiting-compaction-cut-off-retry.json",
        &|projection| {
            projection["cut_off_retry"]
                .as_object_mut()
                .unwrap()
                .remove("partial_usage");
        },
    )
    .expect("a cut-off retry captured before Core counted its usage restores");
    let recaptured = serde_json::to_value(Checkpoint::capture(&without_usage).unwrap()).unwrap();
    assert_eq!(
        recaptured["turn"]["phase"]["projection"]["cut_off_retry"],
        serde_json::json!({"attempt": 1, "partial": "The user asked to rename the config"})
    );

    for (file_name, edit, expected) in [
        (
            "active-awaiting-compaction-cut-off-retry.json",
            (&|projection: &mut Value| {
                projection["cut_off_retry"]["attempt"] = serde_json::json!(2);
            }) as &dyn Fn(&mut Value),
            "cut-off retry",
        ),
        (
            "active-awaiting-compaction-cut-off-retry.json",
            &|projection: &mut Value| {
                projection["cut_off_retry"]
                    .as_object_mut()
                    .unwrap()
                    .remove("partial");
            },
            "cut-off retry usage needs its partial summary",
        ),
        (
            "active-awaiting-compaction-completion.json",
            &|projection: &mut Value| projection["refit_limit"] = serde_json::json!(0),
            "smallest compaction request",
        ),
        (
            "active-awaiting-compaction-cut-off-retry.json",
            &|projection: &mut Value| {
                projection.as_object_mut().unwrap().remove("cut_off_retry");
            },
            "cut-off retry",
        ),
    ] {
        let error = restore(file_name, edit).expect_err("an invalid phase is refused");
        assert!(error.contains(expected), "{file_name}: {error}");
    }
}

/// *Prepare*: The saved tool batch fixture, with a field a newer build wrote on every object of
/// the batch: the direct pre-hook, pending and post-hook stages with their calls and result,
/// each completed result, the program execution and each of its operations, stages, calls and
/// results. The approval stages are covered by the permission scenarios.
/// *Do*: Load and restore it, then capture it again.
/// *Assert*: Each field is written back on the object it was on (ADR 0044 rule 7).
#[test]
fn every_object_of_a_saved_tool_batch_writes_back_the_fields_a_newer_build_wrote_on_it() {
    let case = fixture_cases()
        .into_iter()
        .find(|case| case.file_name == "active-tool-batch.json")
        .expect("the tool batch case exists");
    let stored = fs::read_to_string(fixture_path(case.file_name)).unwrap();
    let mut saved: Value = serde_json::from_str(&stored).unwrap();
    crate::core::testing::add_a_newer_field_to_every_object(&mut saved["turn"]["phase"]["batch"]);

    let restored = Checkpoint::load(&saved.to_string())
        .and_then(|checkpoint| checkpoint.restore(case.state.config().clone()))
        .expect("the batch restores");

    assert_eq!(
        serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap(),
        saved
    );
}

fn fixture_path(file_name: &str) -> PathBuf {
    Path::new(FIXTURE_DIRECTORY).join(file_name)
}

fn assert_fixture_inventory(cases: &[FixtureCase]) {
    let expected = cases
        .iter()
        .map(|case| case.file_name.to_string())
        .collect::<BTreeSet<_>>();
    let actual = fs::read_dir(FIXTURE_DIRECTORY)
        .unwrap_or_else(|error| {
            panic!(
                "failed to read checkpoint fixture directory: {error}; run with UPDATE_CHECKPOINT_FIXTURES=1 to create it"
            )
        })
        .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
        .filter(|file_name| file_name != "README.md")
        .collect::<BTreeSet<_>>();
    assert_eq!(actual, expected, "checkpoint fixture inventory changed");
}

fn assert_checkpoint_boundary(file_name: &str, value: &Value) {
    let root = value
        .as_object()
        .unwrap_or_else(|| panic!("fixture {file_name} must be a JSON object"));
    let mut expected_root_keys = BTreeSet::from([
        "checkpoint_version".to_string(),
        "compaction_count".to_string(),
        "context".to_string(),
        "notifications".to_string(),
        "turn".to_string(),
    ]);
    for optional in [
        "last_finished_turn_id",
        "last_reported_context_tokens",
        "estimate_correction",
        "rebuilt_since_reply",
        "committed_token_usage",
        "turn_token_usage",
        "pending_input",
    ] {
        if root.contains_key(optional) {
            expected_root_keys.insert(optional.to_string());
        }
    }
    assert_eq!(
        root.keys().cloned().collect::<BTreeSet<_>>(),
        expected_root_keys,
        "fixture {file_name} crossed the semantic checkpoint root boundary"
    );

    let context = root["context"]
        .as_object()
        .unwrap_or_else(|| panic!("fixture {file_name} context must be an object"));
    let mut expected_context_keys = BTreeSet::from(["messages".to_string()]);
    for optional in ["turn_input", "waiting_context"] {
        if context.contains_key(optional) {
            expected_context_keys.insert(optional.to_string());
        }
    }
    assert_eq!(
        context.keys().cloned().collect::<BTreeSet<_>>(),
        expected_context_keys,
        "fixture {file_name} persisted configuration or disposable model-cache state in context"
    );

    let messages = context["messages"]
        .as_array()
        .unwrap_or_else(|| panic!("fixture {file_name} context messages must be an array"));
    for stored in messages {
        assert!(
            matches!(stored["source"].as_str(), Some("history" | "injection")),
            "fixture {file_name} persisted a generated Core message"
        );
    }
    assert!(
        !serde_json::to_string(messages)
            .expect("checkpoint messages serialize")
            .contains(CONFIG_SECRET),
        "fixture {file_name} leaked the current configuration's generated system prompt"
    );
}

fn assert_tool_derived_identities_are_absent(value: &Value) {
    let completed_model_call = value["context"]["messages"]
        .as_array()
        .and_then(|messages| messages.last())
        .and_then(|stored| stored["message"]["content"].as_array())
        .and_then(|parts| parts.iter().find(|part| part["id"] == "direct-completed"))
        .expect("completed fixture call must remain in assistant history");
    assert_eq!(
        completed_model_call["arguments"]["value"]["opaque_payload"]["action_id"], "user data",
        "open JSON payloads must be allowed to use names reserved by checkpoint structure"
    );

    let executions = value["turn"]["phase"]["batch"]["executions"]
        .as_array()
        .expect("tool-batch fixture executions must be an array");
    for execution in executions {
        let state = execution
            .as_object()
            .expect("tool execution state must be an object");
        assert_field_absent(state, "state", "tool execution state");
        assert_field_absent(state, "id", "tool execution state");
        assert_field_absent(state, "name", "tool execution state");
        assert_field_absent(state, "arguments", "tool execution state");
        match state["type"].as_str().expect("tool state type") {
            "direct_awaiting_pre_hook" | "direct_awaiting_post_hook" => {
                assert_field_absent(state, "hook_action_id", "direct tool hook state");
                assert_external_call_has_no_derived_identity(&state["call"]);
            }
            "direct_pending" => assert_external_call_has_no_derived_identity(&state["call"]),
            "program_pending" => {
                let program = state["execution"]
                    .as_object()
                    .expect("program execution must be an object");
                assert_field_absent(program, "code", "program execution");
                assert_field_absent(program, "input", "program execution");
                let operations = state["execution"]["operations"]
                    .as_array()
                    .expect("program operations must be an array");
                for operation in operations {
                    if operation["type"] == "internal" {
                        assert_field_absent(
                            operation
                                .as_object()
                                .expect("internal operation must be an object"),
                            "function",
                            "internal program operation",
                        );
                        continue;
                    }
                    let external = operation["execution"]
                        .as_object()
                        .expect("external program execution must be an object");
                    match external["type"].as_str().expect("external execution type") {
                        "awaiting_pre_hook" | "awaiting_post_hook" => {
                            assert_field_absent(
                                external,
                                "hook_action_id",
                                "program tool hook state",
                            );
                            assert_external_call_has_no_derived_identity(&external["call"]);
                        }
                        "pending" => {
                            assert_external_call_has_no_derived_identity(&external["call"]);
                        }
                        "resolved" | "rejected" => {}
                        state => panic!("unexpected external program fixture state {state:?}"),
                    }
                }
            }
            "completed" => {}
            state => panic!("unexpected tool fixture state {state:?}"),
        }
    }
}

fn assert_external_call_has_no_derived_identity(value: &Value) {
    let call = value
        .as_object()
        .expect("checkpoint external call must be an object");
    for field in ["action_id", "call_id", "origin"] {
        assert_field_absent(call, field, "checkpoint external call");
    }
}

fn assert_field_absent(object: &serde_json::Map<String, Value>, field: &str, label: &str) {
    assert!(!object.contains_key(field), "{label} contains {field:?}");
}

#[test]
fn save_writes_the_latest_version_that_load_reads_back_unchanged() {
    let case = fixture_cases()
        .into_iter()
        .find(|case| case.file_name == "idle-history-notifications.json")
        .expect("the idle history case exists");
    let checkpoint = Checkpoint::capture(&case.state).unwrap();

    let saved = checkpoint.save().unwrap();
    let value: Value = serde_json::from_str(&saved).unwrap();

    assert_eq!(value["checkpoint_version"], 1);
    assert_eq!(Checkpoint::load(&saved).unwrap(), checkpoint);
}

const FUTURE_UNKNOWN_KEY: &str = "_future_unknown";

#[test]
fn checkpoint_v1_fixtures_preserve_injected_unknown_fields_without_leaking() {
    use crate::core::conversation::{
        AllTurns, ForkedContext, ForkedMode, ForkedTurns, SpawnContext,
    };
    use crate::core::session::HarnessSession;
    use crate::core::step_protocol::Action;

    let cases = fixture_cases();
    assert_fixture_inventory(&cases);

    let mut exported_messages = 0usize;
    let mut checked_completion_actions = 0usize;
    let mut checked_hook_actions = 0usize;

    for case in &cases {
        let expected = fs::read_to_string(fixture_path(case.file_name)).unwrap();
        let mut mutated: Value = serde_json::from_str(&expected).unwrap();
        let injected = inject_unknown_fields(&mut mutated, None);
        assert!(
            injected > 0,
            "fixture {} had no checkpoint-owned objects to mutate",
            case.file_name
        );

        let decoded =
            Checkpoint::load(&serde_json::to_string(&mutated).unwrap()).unwrap_or_else(|error| {
                panic!("mutated fixture {} did not load: {error}", case.file_name)
            });
        let session = HarnessSession::restore(case.state.config().clone(), decoded.clone(), 0)
            .unwrap_or_else(|error| {
                panic!(
                    "mutated fixture {} did not restore session: {error}",
                    case.file_name
                )
            });
        let restored = decoded
            .restore(case.state.config().clone())
            .unwrap_or_else(|error| {
                panic!(
                    "mutated fixture {} did not restore: {error}",
                    case.file_name
                )
            });
        let recaptured = serde_json::to_value(Checkpoint::capture(&restored).unwrap()).unwrap();
        assert_eq!(
            recaptured, mutated,
            "fixture {} dropped or altered injected unknown fields",
            case.file_name
        );
        let seed = session
            .export_conversation(SpawnContext::Forked(ForkedContext {
                mode: ForkedMode::Forked,
                turns: ForkedTurns::All(AllTurns::All),
            }))
            .unwrap_or_else(|error| {
                panic!(
                    "mutated fixture {} export_conversation failed: {error}",
                    case.file_name
                )
            });
        exported_messages += seed.messages.len();
        let seed_json = serde_json::to_value(&seed).unwrap();
        assert_json_has_no_key(
            case.file_name,
            "ConversationSeed",
            &seed_json,
            FUTURE_UNKNOWN_KEY,
        );

        for action in restored.pending_actions() {
            match &action {
                Action::Completion { .. } => checked_completion_actions += 1,
                Action::Hook { .. } => checked_hook_actions += 1,
                _ => {}
            }
            let action_json = serde_json::to_value(&action).unwrap();
            assert_json_has_no_key(
                case.file_name,
                "pending Action",
                &action_json,
                FUTURE_UNKNOWN_KEY,
            );
        }
    }

    assert!(
        exported_messages > 0,
        "expected non-empty ConversationSeed exports"
    );
    assert!(
        checked_completion_actions > 0,
        "expected at least one outgoing Action::Completion across fixtures"
    );
    assert!(
        checked_hook_actions > 0,
        "expected at least one outgoing Action::Hook across fixtures"
    );
}

fn is_open_json_field(
    parent_key: Option<&str>,
    parent: &serde_json::Map<String, Value>,
    key: &str,
) -> bool {
    match key {
        "_meta" | "details" | "schema" | "structured_content" | "value" => true,
        // On a model `tool_call` part, `arguments` is the checkpoint-owned tagged enum
        // `CheckpointToolArguments` (whose inner `value` is open JSON). Elsewhere it is open JSON.
        "arguments" => parent.get("type").and_then(Value::as_str) != Some("tool_call"),
        // On `AgentResultTermination`, `output` is open JSON; on `TurnOutcome::Completed` it is
        // an array of MCP content blocks.
        "output" => parent.contains_key("outcome"),
        // On program rejections and `ProgramFailure`, `error` is open JSON; on protocol and agent
        // result failures it is a checkpoint-owned error struct (whose inner `details` is open).
        "error" => {
            parent.get("type").and_then(Value::as_str) == Some("rejected")
                || parent_key == Some("failure")
        }
        _ => false,
    }
}

fn inject_unknown_fields(value: &mut Value, parent_key: Option<&str>) -> usize {
    match value {
        Value::Object(map) => {
            let mut count = 0;
            let keys: Vec<String> = map.keys().cloned().collect();
            for key in keys {
                if is_open_json_field(parent_key, map, &key) {
                    continue;
                }
                if let Some(child) = map.get_mut(&key) {
                    count += inject_unknown_fields(child, Some(&key));
                }
            }
            assert!(
                map.insert(FUTURE_UNKNOWN_KEY.to_string(), serde_json::json!(1))
                    .is_none(),
                "fixture unexpectedly contained {FUTURE_UNKNOWN_KEY}"
            );
            count + 1
        }
        Value::Array(items) => items
            .iter_mut()
            .map(|item| inject_unknown_fields(item, parent_key))
            .sum(),
        _ => 0,
    }
}

fn assert_json_has_no_key(file_name: &str, label: &str, value: &Value, forbidden: &str) {
    match value {
        Value::Object(map) => {
            assert!(
                !map.contains_key(forbidden),
                "fixture {file_name} leaked {forbidden:?} into {label}"
            );
            for child in map.values() {
                assert_json_has_no_key(file_name, label, child, forbidden);
            }
        }
        Value::Array(items) => {
            for item in items {
                assert_json_has_no_key(file_name, label, item, forbidden);
            }
        }
        _ => {}
    }
}
