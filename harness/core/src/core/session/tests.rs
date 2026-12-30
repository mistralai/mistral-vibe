use serde_json::json;

use super::*;
use crate::core::UserMessageMode;
use crate::core::config::{ProvidedToolDefinition, ProvidedToolExposure, ToolGroupDefinition};
use crate::core::conversation::{ConversationMessage, ConversationSource};
use crate::core::step_protocol::{
    DeterminismContext, HarnessActionDirective, HarnessApplyResult, HarnessConfigurationChange,
    HarnessInput, HarnessNextAction, ModelMessageUpdate, ModelToolCatalogUpdate,
};
use crate::core::wire::content::ContentBlock;

/// *Prepare*: A valid, nonempty conversation seed and valid, nonempty initial history.
/// *Do*: Create a session with both.
/// *Assert*: Creation is refused for supplying both, not for an invalid input, so the
/// child's history has one source.
#[test]
fn creation_rejects_both_a_conversation_seed_and_initial_history() {
    // Prepare
    let seed = ConversationSeed {
        messages: vec![ConversationMessage {
            message: Message::user_text("inherited request"),
            turn_index: Some(0),
            turn_id: None,
            source: ConversationSource::History,
            instructions: None,
        }],
    };
    let initial_history = vec![Message::user_text("plain initial history")];

    // Do
    let result = HarnessSession::create_with_conversation(
        crate::core::testing::config(),
        initial_history,
        Some(seed),
        None,
    );

    // Assert
    assert_eq!(
        result.err(),
        Some(RestoreError::Invalid(
            "initial history and conversation seed cannot both be supplied".to_string()
        ))
    );
}

/// A seed of a user message of about 75,000 tokens and its answer.
fn large_conversation_seed() -> ConversationSeed {
    let message = |message, turn_index| ConversationMessage {
        message,
        turn_index: Some(turn_index),
        turn_id: None,
        source: ConversationSource::History,
        instructions: None,
    };
    ConversationSeed {
        messages: vec![
            message(Message::user_text(large_text()), 0),
            message(crate::core::testing::assistant_text("Noted."), 0),
        ],
    }
}

///
/// *Prepare*: A conversation seed of about 75,000 tokens, and a 32,000-token model with
/// compaction disabled.
/// *Do*: Create a Session from the seed on the default model, then on the small model.
/// *Assert*: The default model takes the seed. The small model is refused with
/// `ContextDoesNotFit` on its model facts, since nothing would shrink the context.
///
#[test]
fn a_seed_its_model_cannot_carry_is_refused_at_creation() {
    // Prepare
    let mut small = small_model_config();
    small.settings.context.compaction =
        crate::core::features::compaction::CompactionPolicy::Disabled;

    // Do
    let fits = HarnessSession::create_with_conversation(
        crate::core::testing::config(),
        Vec::new(),
        Some(large_conversation_seed()),
        None,
    );
    let refused = HarnessSession::create_with_conversation(
        small,
        Vec::new(),
        Some(large_conversation_seed()),
        None,
    );

    // Assert
    assert!(fits.is_ok(), "{:?}", fits.err());
    let Err(RestoreError::ContextDoesNotFit { field, detail }) = refused else {
        panic!(
            "expected the model facts to be refused, got {:?}",
            refused.err()
        );
    };
    assert_eq!(field, "settings.context.model_facts");
    assert!(
        detail.starts_with(
            "the Session's context cannot move to a model with a 32000-token context window \
             and compaction disabled: "
        ),
        "{detail}"
    );
}

/// A seed past a 32,000-token model's compaction threshold.
fn seed_past_small_model_threshold() -> ConversationSeed {
    let message = |message| ConversationMessage {
        message,
        turn_index: Some(0),
        turn_id: None,
        source: ConversationSource::History,
        instructions: None,
    };
    ConversationSeed {
        messages: vec![
            message(Message::user_text("word ".repeat(20_000))),
            message(crate::core::testing::assistant_text("Read.")),
        ],
    }
}

/// `small_model_config` with a separate compaction model of `context_window`
/// tokens and a summary budget of half of it.
fn small_model_with_compaction_window(context_window: u64) -> HarnessConfig {
    let mut config = small_model_config();
    config.settings.context.compaction_model_window =
        Some(crate::core::config::CompactionModelWindow {
            context_window,
            summary_budget: context_window / 2,
        });
    config
}

///
/// *Prepare*: A seed past a 32,000-token model's compaction threshold.
/// *Do*: Create a Session from it on that model with a 64,000-token compaction model,
/// then with a 500-token compaction model.
/// *Assert*: The first is created. The second is refused with `ContextDoesNotFit` on the
/// compaction model's window, since the compaction would fit on the agent model.
///
#[test]
fn a_seed_its_compaction_model_cannot_compact_is_refused_by_its_own_field() {
    // Prepare
    let seed = seed_past_small_model_threshold();

    // Do
    let fits = HarnessSession::create_with_conversation(
        small_model_with_compaction_window(64_000),
        Vec::new(),
        Some(seed.clone()),
        None,
    );
    let refused = HarnessSession::create_with_conversation(
        small_model_with_compaction_window(500),
        Vec::new(),
        Some(seed),
        None,
    );

    // Assert
    assert!(fits.is_ok(), "{:?}", fits.err());
    let Err(RestoreError::ContextDoesNotFit { field, detail }) = refused else {
        panic!(
            "expected the compaction window to be refused, got {:?}",
            refused.err()
        );
    };
    assert_eq!(field, "settings.context.compaction_model_window");
    assert!(
        detail.starts_with(
            "the Session's context cannot move to a compaction model with a 500-token \
             context window: "
        ),
        "{detail}"
    );
}

fn input(input_id: u64, command: HarnessCommand) -> HarnessInput {
    HarnessInput {
        protocol_version: STEP_PROTOCOL_VERSION,
        input_id,
        determinism: DeterminismContext {
            time_unix_ms: 1_700_000_000_000 + input_id,
            random_seed: input_id as u32,
        },
        command,
    }
}

///
/// *Prepare*: A session with model context has an exhausted tool-catalog revision.
/// *Do*: Reconfigure its capabilities so Core must commit a changed tool catalog.
/// *Assert*: The command is rejected without committing candidate state or consuming the input.
///
#[test]
fn tool_catalog_revision_overflow_rejects_without_committing_candidate() {
    // Prepare
    let mut session = HarnessSession::create(crate::core::testing::config()).unwrap();
    assert!(matches!(
        session.apply(input(
            1,
            HarnessCommand::ContextMessage {
                content: vec![ContentBlock::text("background")],
            },
        )),
        HarnessApplyResult::Accepted { .. }
    ));
    session.state.tool_catalog.revision = u64::MAX;
    let previous_state = session.state.clone();
    let previous_inspection = session.inspect();
    let mut capabilities = session.state.config().capabilities.clone();
    capabilities.tool_groups.push(ToolGroupDefinition {
        name: "workspace".to_string(),
        description: "Workspace tools".to_string(),
        metadata: None,
        icon_url: None,
        skills: Vec::new(),
        tools: vec![ProvidedToolDefinition {
            name: "lookup".to_string(),
            description: "Lookup".to_string(),
            input_schema: json!({ "type": "object" }),
            output_schema: None,
            exposure: ProvidedToolExposure::Direct,
            direct_name: None,
        }],
    });

    // Do
    let result = session.apply(input(
        2,
        HarnessCommand::Reconfigure {
            changes: vec![HarnessConfigurationChange::Capabilities {
                value: capabilities,
            }],
        },
    ));

    // Assert
    let HarnessApplyResult::Rejected {
        rejection: HarnessCommandRejection::InvalidCommand { error },
    } = result
    else {
        panic!("expected an invalid-command rejection, got {result:?}")
    };
    assert_eq!(error.message, "model tool catalog revision overflowed");
    assert_eq!(session.state, previous_state);
    assert_eq!(session.inspect(), previous_inspection);
}

///
/// *Prepare*: A new session.
/// *Do*: Apply a user message, which changes the conversation but not the
/// configuration.
/// *Assert*: The accepted state keeps the same compiled configuration instead of
/// a copy of it.
///
#[test]
fn a_command_that_keeps_the_configuration_shares_it() {
    // Prepare
    let mut session = HarnessSession::create(crate::core::testing::config()).unwrap();
    let previous = session.state.clone();

    // Do
    let result = session.apply(input(
        1,
        HarnessCommand::UserMessage {
            turn_id: "turn-1".to_string(),
            content: vec![ContentBlock::text("hello")],
            mode: UserMessageMode::Queue,
            output_type: None,
        },
    ));

    // Assert
    assert!(matches!(result, HarnessApplyResult::Accepted { .. }));
    assert!(std::sync::Arc::ptr_eq(
        &session.state.compiled,
        &previous.compiled
    ));
}

/// Settings with automatic compaction on a 262,144-token model.
fn automatic_compaction_config() -> HarnessConfig {
    let mut config = crate::core::testing::config();
    config.settings.context.compaction =
        crate::core::features::compaction::CompactionPolicy::Automatic;
    config
}

/// The same settings on a 32,000-token model.
fn small_model_config() -> HarnessConfig {
    let mut config = automatic_compaction_config();
    let facts = &mut config.settings.context.model_facts;
    facts.context_window = 32_000;
    facts.compaction_threshold = 16_000;
    facts.compaction_threshold_max = 24_000;
    config
}

fn large_text() -> String {
    "word ".repeat(60_000)
}

/// A Session whose newest message is a large result of a tool the model asked for.
fn session_ending_in_large_tool_result() -> HarnessSession {
    HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user_text("Read the log."),
            crate::core::testing::assistant_tool("read_log", json!({})),
            Message::tool_success_text("call-1".into(), "read_log".into(), large_text()),
        ],
    )
    .unwrap()
}

/// Restores `session`'s checkpoint under `config`, moved there from the
/// large model it was taken on.
fn moved_to(session: &HarnessSession, config: HarnessConfig) -> Result<HarnessSession, String> {
    HarnessSession::restore_moved_from(
        config,
        session.checkpoint().unwrap(),
        0,
        Some(&automatic_compaction_config().settings.context),
    )
    .map_err(|error| error.to_string())
}

///
/// *Prepare*: A Session with a short exchange, checkpointed on a large model.
/// *Do*: Restore it on a 32,000-token model and move it there.
/// *Assert*: The move is accepted, because the context is below the new threshold.
///
#[test]
fn context_below_the_new_threshold_fits_a_smaller_model() {
    // Prepare
    let session = HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user_text("Hello."),
            crate::core::testing::assistant_text("Hi."),
        ],
    )
    .unwrap();

    // Do
    let result = moved_to(&session, small_model_config()).map(drop);

    // Assert
    assert_eq!(result, Ok(()));
}

///
/// *Prepare*: A Session whose only request is larger than a 32,000-token model's threshold.
/// *Do*: Restore it on that model and move it there.
/// *Assert*: The move is accepted, because the next Turn's compaction can drop that history.
///
#[test]
fn context_the_next_turn_can_compact_fits_a_smaller_model() {
    // Prepare
    let session = HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user_text(large_text()),
            crate::core::testing::assistant_text("Noted."),
        ],
    )
    .unwrap();

    // Do
    let result = moved_to(&session, small_model_config()).map(drop);

    // Assert
    assert_eq!(result, Ok(()));
}

///
/// *Prepare*: A Session ending in a tool result larger than a 32,000-token model's threshold.
/// *Do*: Restore it on that model and move it there.
/// *Assert*: The move is accepted, because the next Turn's compaction shows that result
/// reduced.
///
#[test]
fn a_tool_result_larger_than_a_smaller_model_fits_it() {
    // Prepare
    let session = session_ending_in_large_tool_result();

    // Do
    let result = moved_to(&session, small_model_config()).map(drop);

    // Assert
    assert_eq!(result, Ok(()));
}

/// A Session ending in a large tool result whose provider counted its
/// requests at eight times their estimate: on a 32,000-token model, the
/// compaction budgets that correction leaves are smaller than the system
/// prompt and tools.
fn session_measured_far_above_its_estimate() -> HarnessSession {
    let mut session = session_ending_in_large_tool_result();
    session.state.estimate_correction = crate::core::testing::correction(8.0);
    session
}

///
/// *Prepare*: A Session ending in a large tool result.
/// *Do*: Check a move onto a 32,000-token model, counting its requests at eight times
/// their estimate.
/// *Assert*: The check refuses, naming the new window, because that count leaves no
/// room for the compaction the next Turn would start. A move resets the correction, so
/// this guards a count the Session measured some other way.
///
#[test]
fn context_no_compaction_can_fit_is_refused() {
    // Prepare
    let session = session_measured_far_above_its_estimate();
    let state = &session.state;

    // Do
    let result = crate::core::validate_model_switch(
        &small_model_config(),
        state.resolved_tools(),
        state.context.messages(),
        crate::core::features::compaction::RequestMeasurements::of(state),
    );

    // Assert
    let error = result.expect_err("context no compaction can fit is refused");
    assert!(
        matches!(
            error,
            CoreError::ContextDoesNotFit {
                field: "settings.context.model_facts",
                ..
            }
        ),
        "{error:?}"
    );
    assert!(
        error.detail().starts_with(
            "the Session's context cannot move to a model with a 32000-token context window \
             and a compaction threshold of 16000: "
        ),
        "{error:?}"
    );
}

///
/// *Prepare*: A Session whose requests were counted at eight times their estimate.
/// *Do*: Restore it on a 32,000-token model and move it there.
/// *Assert*: The move is accepted and the correction starts over, as a reconfiguration
/// onto that model does, because the correction measured the old model.
///
#[test]
fn restoring_onto_a_smaller_model_measures_the_context_afresh() {
    // Prepare
    let session = session_measured_far_above_its_estimate();

    // Do
    let restored = moved_to(&session, small_model_config());

    // Assert
    let restored = restored.expect("the move is accepted");
    assert_eq!(
        restored.state.estimate_correction,
        crate::core::features::compaction::EstimateCorrection::NONE
    );
}

///
/// *Prepare*: A Session whose requests were counted at 1.5 times their estimate.
/// *Do*: Restore it on the same model and move it there.
/// *Assert*: The move is accepted and keeps the correction, because the model facts
/// it measured are unchanged.
///
#[test]
fn restoring_onto_the_same_model_keeps_the_correction() {
    // Prepare
    let mut session = session_ending_in_large_tool_result();
    session.state.estimate_correction = crate::core::testing::correction(1.5);

    // Do
    let restored = moved_to(&session, automatic_compaction_config());

    // Assert
    let restored = restored.expect("the move is accepted");
    assert_eq!(
        restored.state.estimate_correction,
        crate::core::testing::correction(1.5)
    );
}

///
/// *Prepare*: A Session with a short exchange, its requests counted at 30 times their
/// estimate, and a compaction it has started but not yet requested.
/// *Do*: Restore it on a model with a 4,800-token compaction threshold, moved there
/// from the large model.
/// *Assert*: The restore succeeds with the correction starting over, because the
/// pending compaction is fitted to the new model only after the move resets the
/// correction the old model measured. Restored without the move, the old correction
/// leaves the compaction no room.
///
#[test]
fn a_pending_compaction_is_fitted_after_the_move() {
    // Prepare
    let mut session = HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user_text("Hello."),
            crate::core::testing::assistant_text("Hi."),
        ],
    )
    .unwrap();
    session.state.estimate_correction = crate::core::testing::correction(30.0);
    let started = session.apply(input(
        1,
        HarnessCommand::Compact {
            extra_instructions: String::new(),
        },
    ));
    assert!(
        matches!(started, HarnessApplyResult::Accepted { .. }),
        "{started:?}"
    );
    let mut config = automatic_compaction_config();
    let facts = &mut config.settings.context.model_facts;
    facts.context_window = 4_801;
    facts.compaction_threshold = 4_800;
    facts.compaction_threshold_max = 4_800;

    // Do
    let moved = moved_to(&session, config.clone());
    let unmoved = HarnessSession::restore(config, session.checkpoint().unwrap(), 0);

    // Assert
    let moved = moved.expect("the moved restore succeeds");
    assert_eq!(
        moved.state.estimate_correction,
        crate::core::features::compaction::EstimateCorrection::NONE
    );
    assert!(
        unmoved.is_err(),
        "the unmoved restore keeps the old correction"
    );
}

///
/// *Prepare*: A Session whose requests were counted at eight times their estimate.
/// *Do*: Reconfigure its settings onto a 32,000-token model.
/// *Assert*: The command is accepted and the correction starts over, because it measured
/// the old model: the check sees the size the next Turn's check will see.
///
#[test]
fn reconfiguring_onto_a_smaller_model_measures_the_context_afresh() {
    // Prepare
    let mut session = session_measured_far_above_its_estimate();

    // Do
    let result = session.apply(input(
        1,
        HarnessCommand::Reconfigure {
            changes: vec![HarnessConfigurationChange::Settings {
                value: Box::new(small_model_config().settings),
            }],
        },
    ));

    // Assert
    assert!(
        matches!(result, HarnessApplyResult::Accepted { .. }),
        "{result:?}"
    );
    assert_eq!(
        session.state.estimate_correction,
        crate::core::features::compaction::EstimateCorrection::NONE
    );
}

/// A Session with a short exchange whose provider, on the large model,
/// reported a context of 100,000 tokens.
fn session_reported_large_on_the_old_model() -> HarnessSession {
    let mut session = HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user_text("Hello."),
            crate::core::testing::assistant_text("Hi."),
        ],
    )
    .unwrap();
    session.state.last_reported_context_tokens = Some(100_000);
    session
}

///
/// *Prepare*: A Session without compaction whose request is larger than a 32,000-token window.
/// *Do*: Restore it on that model, also without compaction, and move it there.
/// *Assert*: The move refuses the model facts, naming the new window, because nothing can
/// shrink the context.
///
#[test]
fn context_larger_than_a_smaller_window_without_compaction_is_refused() {
    // Prepare
    let session = HarnessSession::create_with_history(
        crate::core::testing::config(),
        vec![
            Message::user_text(large_text()),
            crate::core::testing::assistant_text("Noted."),
        ],
    )
    .unwrap();
    let mut config = small_model_config();
    config.settings.context.compaction =
        crate::core::features::compaction::CompactionPolicy::Disabled;

    // Do
    let result = HarnessSession::restore_moved_from(
        config,
        session.checkpoint().unwrap(),
        0,
        Some(&crate::core::testing::config().settings.context),
    )
    .map(drop);

    // Assert
    let Err(RestoreError::ContextDoesNotFit { field, detail }) = result else {
        panic!("expected the model facts to be refused, got {result:?}")
    };
    assert_eq!(field, "settings.context.model_facts");
    assert!(
        detail.starts_with(
            "the Session's context cannot move to a model with a 32000-token context window \
             and compaction disabled: "
        ),
        "{detail}"
    );
}

///
/// *Prepare*: A Core invariant error, a Core configuration error and a context that does
/// not fit.
/// *Do*: Convert each to a restore error.
/// *Assert*: The invariant error becomes `Invalid` with the same detail; the configuration
/// error and the context that does not fit keep their kind, field and detail.
///
#[test]
fn core_errors_convert_to_restore_errors_keeping_a_configuration_field() {
    // Prepare
    let invariant = CoreError::invariant("checkpoint breaks an invariant");
    let configuration = CoreError::invalid_configuration(
        "settings.context.instructions",
        "instructions limits are invalid",
    );
    let unfit =
        CoreError::context_does_not_fit("settings.context.model_facts", "context does not fit");

    // Do
    let invalid = RestoreError::from(invariant);
    let refused = RestoreError::from(configuration);
    let does_not_fit = RestoreError::from(unfit);

    // Assert
    assert_eq!(
        invalid,
        RestoreError::Invalid("checkpoint breaks an invariant".to_string())
    );
    assert_eq!(
        refused,
        RestoreError::InvalidConfiguration {
            field: "settings.context.instructions",
            detail: "instructions limits are invalid".to_string(),
        }
    );
    assert_eq!(
        does_not_fit,
        RestoreError::ContextDoesNotFit {
            field: "settings.context.model_facts",
            detail: "context does not fit".to_string(),
        }
    );
}

/// A Session whose answered user message holds two images, 16,384 tokens
/// at the fixed image cost.
fn session_with_two_answered_images() -> HarnessSession {
    HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user(vec![
                ContentBlock::text("Fix what these screenshots show."),
                ContentBlock::image("aW1hZ2U=", "image/png"),
                ContentBlock::image("aW1hZ2U=", "image/png"),
            ]),
            crate::core::testing::assistant_text("Done."),
        ],
    )
    .unwrap()
}

///
/// *Prepare*: A Session whose newest user message holds images larger than a
/// 32,000-token model's threshold.
/// *Do*: Restore it on that model, which takes images, and move it there.
/// *Assert*: The move refuses, naming the new window, because the next Turn's compaction
/// keeps that message whole and cannot fit it.
///
#[test]
fn images_a_smaller_image_model_cannot_hold_refuse_the_move() {
    // Prepare
    let session = session_with_two_answered_images();

    // Do
    let result = moved_to(&session, small_model_config()).map(drop);

    // Assert
    let error = result.expect_err("images over the new threshold are refused");
    assert!(
        error.starts_with(
            "the Session's context cannot move to a model with a 32000-token context window \
             and a compaction threshold of 16000: "
        ),
        "{error}"
    );
}

///
/// *Prepare*: A Session past a 32,000-token model's threshold, whose separate
/// compaction model has a 32,000-token window.
/// *Do*: Move it to the same agent model with a compaction model whose window is
/// 500 tokens.
/// *Assert*: The move refuses, naming the compaction model's window and field, not
/// the agent model's, because only the compaction model changed.
///
#[test]
fn a_compaction_window_no_compaction_can_fit_is_refused_by_its_own_field() {
    // Prepare
    let session = HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user_text("word ".repeat(20_000)),
            crate::core::testing::assistant_text("Read."),
        ],
    )
    .unwrap();
    let mut current = small_model_config();
    current.settings.context.compaction_model_window =
        Some(crate::core::config::CompactionModelWindow {
            context_window: 32_000,
            summary_budget: 24_000,
        });
    let mut next = current.clone();
    next.settings.context.compaction_model_window =
        Some(crate::core::config::CompactionModelWindow {
            context_window: 500,
            summary_budget: 250,
        });

    // Do
    let result = HarnessSession::restore_moved_from(
        next,
        session.checkpoint().unwrap(),
        0,
        Some(&current.settings.context),
    )
    .map(drop);

    // Assert
    let Err(RestoreError::ContextDoesNotFit { field, detail }) = result else {
        panic!("a compaction window no compaction fits is refused: {result:?}");
    };
    assert_eq!(field, "settings.context.compaction_model_window");
    assert!(
        detail.starts_with(
            "the Session's context cannot move to a compaction model with a 500-token \
             context window: "
        ),
        "{detail}"
    );
}

///
/// *Prepare*: A Session whose newest user message, sent after the model's last reply,
/// holds images larger than a 32,000-token model's threshold.
/// *Do*: Restore it on that model, which takes images, and move it there.
/// *Assert*: The move is accepted. The carry only takes messages from before the last
/// reply, so the next Turn's compaction shows that message reduced, its images as
/// placeholders, and warns that it did.
///
#[test]
fn images_the_model_has_not_answered_yet_do_not_refuse_the_move() {
    // Prepare
    let session = HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user_text("Hello."),
            crate::core::testing::assistant_text("Hi."),
            Message::user(vec![
                ContentBlock::text("Fix what these screenshots show."),
                ContentBlock::image("aW1hZ2U=", "image/png"),
                ContentBlock::image("aW1hZ2U=", "image/png"),
            ]),
        ],
    )
    .unwrap();

    // Do
    let result = moved_to(&session, small_model_config()).map(drop);

    // Assert
    assert_eq!(result, Ok(()));
}

///
/// *Prepare*: The same Session.
/// *Do*: Restore it on a 32,000-token model without image input and move it there.
/// *Assert*: The move is accepted, because that model reads each image as a placeholder.
///
#[test]
fn images_never_refuse_a_move_to_a_model_without_image_input() {
    // Prepare
    let session = session_with_two_answered_images();
    let mut config = small_model_config();
    config.settings.context.model_facts.input_modalities =
        vec![crate::core::config::InputModality::Text];

    // Do
    let result = moved_to(&session, config).map(drop);

    // Assert
    assert_eq!(result, Ok(()));
}

///
/// *Prepare*: A short exchange whose provider reported a 100,000-token context on the
/// large model.
/// *Do*: Restore it on a 32,000-token model and move it there.
/// *Assert*: The move forgets the reported size, which measured the old model, so the
/// next Turn does not compact a context far below the new threshold.
///
#[test]
fn restoring_onto_a_smaller_model_forgets_the_old_reported_size() {
    // Prepare
    let session = session_reported_large_on_the_old_model();

    // Do
    let restored = moved_to(&session, small_model_config());

    // Assert
    let restored = restored.expect("the move is accepted");
    assert_eq!(restored.state.last_reported_context_tokens, None);
    assert!(
        !crate::core::features::compaction::model_input_reaches_compaction_threshold(
            &restored.state
        )
        .unwrap()
    );
}

///
/// *Prepare*: A short exchange whose provider reported a 100,000-token context.
/// *Do*: Restore it on the same model and move it there.
/// *Assert*: The move keeps the reported size, because the model facts it measured are
/// unchanged.
///
#[test]
fn restoring_onto_the_same_model_keeps_the_reported_size() {
    // Prepare
    let session = session_reported_large_on_the_old_model();

    // Do
    let restored = moved_to(&session, automatic_compaction_config());

    // Assert
    let restored = restored.expect("the move is accepted");
    assert_eq!(restored.state.last_reported_context_tokens, Some(100_000));
}

///
/// *Prepare*: A short exchange whose provider reported a 100,000-token context and
/// whose next request a Runtime counted at 150,000 tokens, both on the large model.
/// *Do*: Reconfigure its settings onto a 32,000-token model.
/// *Assert*: The command is accepted and forgets both counts, which measured the old
/// model, so the next Turn does not compact a context far below the new threshold.
///
#[test]
fn reconfiguring_onto_a_smaller_model_forgets_the_old_counts() {
    // Prepare
    let mut session = session_reported_large_on_the_old_model();
    crate::core::features::compaction::record_exact_request_tokens(&mut session.state, 150_000);

    // Do
    let result = session.apply(input(
        1,
        HarnessCommand::Reconfigure {
            changes: vec![HarnessConfigurationChange::Settings {
                value: Box::new(small_model_config().settings),
            }],
        },
    ));

    // Assert
    assert!(
        matches!(result, HarnessApplyResult::Accepted { .. }),
        "{result:?}"
    );
    assert_eq!(session.state.last_reported_context_tokens, None);
    assert_eq!(session.state.exact_request_tokens, None);
    assert!(
        !crate::core::features::compaction::model_input_reaches_compaction_threshold(
            &session.state
        )
        .unwrap()
    );
}

/// The large-model settings under other system instructions and another
/// iteration limit: a configuration that differs from both models' outside its
/// context settings.
fn config_differing_outside_its_context() -> HarnessConfig {
    let mut config = automatic_compaction_config();
    config.system_instructions = "Answer in French.".into();
    config.settings.turn.max_iterations = Some(3);
    config
}

///
/// *Prepare*: A short exchange whose provider reported a 100,000-token context and whose
/// requests were counted at 1.5 times their estimate, under a configuration whose system
/// instructions and iteration limit differ from those of the configurations it moves to.
/// *Do*: Move it onto the same model and onto a 32,000-token model, each in two ways:
/// restore its checkpoint moved from its context settings alone, and reconfigure the live
/// Session, which holds its whole configuration.
/// *Assert*: Both ways keep the same measurements: the same model keeps them, and the
/// smaller one starts them over. The move rule reads nothing of the configuration a
/// Session moves from but its context settings, so a restore needs only those.
///
#[test]
fn a_move_from_the_context_settings_alone_matches_a_reconfiguration_from_the_whole_config() {
    for (next, reported, correction) in [
        (
            automatic_compaction_config(),
            Some(100_000),
            crate::core::testing::correction(1.5),
        ),
        (
            small_model_config(),
            None,
            crate::core::features::compaction::EstimateCorrection::NONE,
        ),
    ] {
        // Prepare
        let previous = config_differing_outside_its_context();
        let mut session = HarnessSession::create_with_history(
            previous.clone(),
            vec![
                Message::user_text("Hello."),
                crate::core::testing::assistant_text("Hi."),
            ],
        )
        .unwrap();
        session.state.last_reported_context_tokens = Some(100_000);
        session.state.estimate_correction = crate::core::testing::correction(1.5);
        let checkpoint = session.checkpoint().unwrap();

        // Do
        let restored = HarnessSession::restore_moved_from(
            next.clone(),
            checkpoint,
            0,
            Some(&previous.settings.context),
        )
        .expect("the move is accepted");
        let reconfigured = session.apply(input(
            1,
            HarnessCommand::Reconfigure {
                changes: vec![
                    HarnessConfigurationChange::SystemInstructions {
                        value: next.system_instructions.clone(),
                    },
                    HarnessConfigurationChange::Settings {
                        value: Box::new(next.settings.clone()),
                    },
                ],
            },
        ));

        // Assert
        assert!(
            matches!(reconfigured, HarnessApplyResult::Accepted { .. }),
            "{reconfigured:?}"
        );
        assert_eq!(session.state.config(), restored.state.config());
        assert_eq!(restored.state.last_reported_context_tokens, reported);
        assert_eq!(restored.state.estimate_correction, correction);
        assert_eq!(
            restored.state.last_reported_context_tokens,
            session.state.last_reported_context_tokens
        );
        assert_eq!(
            restored.state.estimate_correction,
            session.state.estimate_correction
        );
        assert_eq!(
            restored.state.rebuilt_since_reply,
            session.state.rebuilt_since_reply
        );
    }
}

fn context_message(text: &str) -> HarnessCommand {
    HarnessCommand::ContextMessage {
        content: vec![ContentBlock::text(text)],
    }
}

fn checkpoint_after_two_inputs(config: HarnessConfig) -> Checkpoint {
    let mut session = HarnessSession::create(config).unwrap();
    for input_id in 1..=2 {
        assert!(matches!(
            session.apply(input(input_id, context_message("background"))),
            HarnessApplyResult::Accepted { .. }
        ));
    }
    session.checkpoint().unwrap()
}

///
/// *Prepare*: A session accepted two inputs and produced a checkpoint the Runtime stored beside its own input cursor.
/// *Do*: Restore that checkpoint at the recorded cursor and send both a consumed ID and the next one.
/// *Assert*: The restored session reports the cursor, rejects what the Runtime already consumed, and continues the sequence.
///
#[test]
fn restore_resumes_the_input_sequence_the_runtime_recorded() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());

    // Do
    let mut restored = HarnessSession::restore(config, checkpoint, 2).unwrap();
    let consumed = restored.apply(input(2, context_message("already accepted")));
    let next = restored.apply(input(3, context_message("resumed")));

    // Assert
    assert!(matches!(
        consumed,
        HarnessApplyResult::Rejected {
            rejection: HarnessCommandRejection::StaleInput {
                received_input_id: 2,
                last_accepted_input_id: 2,
            },
        }
    ));
    assert!(matches!(next, HarnessApplyResult::Accepted { .. }));
    assert_eq!(restored.inspect().last_input_id, 3);
}

///
/// *Prepare*: A checkpoint is restored at a cursor a previous resident session reached.
/// *Do*: Take the first turn of the resumed session.
/// *Assert*: The completion carries a full model-input replacement, because the checkpoint restores no delivery caches.
///
#[test]
fn a_resumed_session_still_opens_with_a_full_model_input_replacement() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());
    let mut restored = HarnessSession::restore(config, checkpoint, 2).unwrap();

    // Do
    let result = restored.apply(input(
        3,
        HarnessCommand::UserMessage {
            turn_id: "turn-resumed".to_string(),
            content: vec![ContentBlock::text("carry on")],
            mode: UserMessageMode::Queue,
            output_type: None,
        },
    ));

    // Assert
    let HarnessApplyResult::Accepted { transition } = result else {
        panic!("expected the resumed input to be accepted, got {result:?}")
    };
    let HarnessNextAction::Actions { directives } = &transition.next else {
        panic!("expected the turn to dispatch a completion")
    };
    let [
        HarnessActionDirective::Dispatch {
            action: Action::Completion { model_input, .. },
        },
    ] = directives.as_slice()
    else {
        panic!("expected a single dispatched completion, got {directives:?}")
    };
    assert!(matches!(
        model_input.messages,
        ModelMessageUpdate::Replace { .. }
    ));
    assert!(matches!(
        model_input.tool_catalog,
        ModelToolCatalogUpdate::Replace { .. }
    ));
}

///
/// *Prepare*: A checkpoint and a resumed cursor one past the largest ID the wire can carry.
/// *Do*: Restore the checkpoint at that cursor.
/// *Assert*: The restore fails rather than seating a session whose next ID cannot round-trip through JSON.
///
#[test]
fn restore_rejects_a_resumed_input_id_outside_the_json_safe_range() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());

    // Do
    let result = HarnessSession::restore(config, checkpoint, 9_007_199_254_740_992);

    // Assert
    let Err(error) = result else {
        panic!("expected the restore to reject a cursor outside the JSON safe range")
    };
    assert_eq!(error, "resumed input ID must be a JSON safe integer");
}

///
/// *Prepare*: A session resumed at the largest input ID the wire can carry.
/// *Do*: Send the input that would follow it.
/// *Assert*: The sequence reports itself exhausted instead of advancing past a JSON safe integer.
///
#[test]
fn a_session_resumed_at_the_json_safe_limit_reports_an_exhausted_sequence() {
    // Prepare
    let config = crate::core::testing::config();
    let checkpoint = checkpoint_after_two_inputs(config.clone());
    let mut restored = HarnessSession::restore(config, checkpoint, 9_007_199_254_740_991).unwrap();
    let mut overflowing = input(1, context_message("one too many"));
    overflowing.input_id = 9_007_199_254_740_992;

    // Do
    let result = restored.apply(overflowing);

    // Assert
    let HarnessApplyResult::Rejected {
        rejection: HarnessCommandRejection::InvalidCommand { error },
    } = result
    else {
        panic!("expected an invalid-command rejection, got {result:?}")
    };
    assert_eq!(error.message, "input ID sequence is exhausted");
}

///
/// *Prepare*: A Session on a large model with about 10,000 tokens of instructions, under its limit.
/// *Do*: Restore it on a 32,000-token model, whose instructions limit is 10% of a 16,000-token threshold, and move it there.
/// *Assert*: The move succeeds: the limit only bounds instructions that grow, and the instructions still leave room for a summary, so the Session opens and its instructions can be removed.
///
#[test]
fn a_move_over_the_instructions_limit_with_room_for_a_summary_succeeds() {
    // Prepare
    let mut session = HarnessSession::create(automatic_compaction_config()).unwrap();
    let admitted = session.apply(input(
        1,
        HarnessCommand::InstructionsUpsert {
            key: "repository".to_string(),
            content: "k".repeat(40_000),
        },
    ));
    assert!(matches!(admitted, HarnessApplyResult::Accepted { .. }));

    // Do
    let mut moved = moved_to(&session, small_model_config()).expect("the move succeeds");

    // Assert
    let deleted = moved.apply(input(
        1,
        HarnessCommand::InstructionsDelete {
            key: "repository".to_string(),
        },
    ));
    assert!(matches!(deleted, HarnessApplyResult::Accepted { .. }));
}

///
/// *Prepare*: A Session on a large model with a Turn running and about 15,500 tokens of instructions waiting for it.
/// *Do*: Restore it on a 32,000-token model, with a 16,000-token compaction threshold, and move it there.
/// *Assert*: The move refuses: the instructions waiting for the Turn leave no room for a summary under the new threshold, so every compaction would fail.
///
#[test]
fn a_move_whose_instructions_leave_no_room_for_a_summary_is_refused() {
    // Prepare
    let mut session = HarnessSession::create(automatic_compaction_config()).unwrap();
    let started = session.apply(input(
        1,
        HarnessCommand::UserMessage {
            turn_id: "turn-1".to_string(),
            content: vec![ContentBlock::text("hello")],
            mode: UserMessageMode::Queue,
            output_type: None,
        },
    ));
    assert!(matches!(started, HarnessApplyResult::Accepted { .. }));
    let deferred = session.apply(input(
        2,
        HarnessCommand::InstructionsUpsert {
            key: "repository".to_string(),
            content: "k".repeat(62_000),
        },
    ));
    assert!(matches!(deferred, HarnessApplyResult::Accepted { .. }));
    assert!(session.state.active().is_some());

    // Do
    let result = moved_to(&session, small_model_config()).map(drop);

    // Assert
    let error = result.expect_err("instructions with no room for a summary are refused");
    assert!(
        error.contains(
            "the Session's instructions do not fit the new settings: the instructions would \
             take about 15532 tokens and leave no room for a compaction summary"
        ),
        "{error}"
    );
}

fn queue_turn(turn_id: &str, text: &str) -> HarnessCommand {
    HarnessCommand::UserMessage {
        turn_id: turn_id.to_string(),
        content: vec![ContentBlock::text(text)],
        mode: UserMessageMode::Queue,
        output_type: None,
    }
}

fn steer(turn_id: &str, text: &str) -> HarnessCommand {
    HarnessCommand::UserMessage {
        turn_id: turn_id.to_string(),
        content: vec![ContentBlock::text(text)],
        mode: UserMessageMode::Steer,
        output_type: None,
    }
}

fn process_notification(id: &str) -> HarnessCommand {
    use crate::core::features::notifications::{
        Notification, NotificationLevel, NotificationSource, ProcessTerminalStatus,
    };
    HarnessCommand::Notification {
        notification: Notification {
            unknown: Default::default(),
            id: id.to_string(),
            source: NotificationSource::BackgroundProcess {
                unknown: Default::default(),
                process_id: "process".to_string(),
                status: ProcessTerminalStatus::Completed,
                exit_code: None,
            },
            level: NotificationLevel::Info,
            message: "done".to_string(),
            content: Vec::new(),
        },
    }
}

fn stop_completion(action_id: String, text: &str) -> HarnessCommand {
    use crate::core::wire::completion::{
        CompletionFinishReason, CompletionResult, CompletionResultPart,
    };
    HarnessCommand::CompletionSucceeded {
        action_id,
        result: CompletionResult {
            parts: vec![CompletionResultPart::Content(ContentBlock::text(text))],
            finish_reason: CompletionFinishReason::Stop,
            usage: crate::core::testing::test_usage(),
        },
    }
}

fn dispatched_completion(result: HarnessApplyResult) -> (String, ModelMessageUpdate) {
    let HarnessApplyResult::Accepted { transition } = result else {
        panic!("expected accepted transition, got {result:?}");
    };
    let HarnessNextAction::Actions { directives } = transition.next else {
        panic!("expected dispatched actions, got {:?}", transition.next);
    };
    let [
        HarnessActionDirective::Dispatch {
            action:
                Action::Completion {
                    effect_id,
                    model_input,
                    ..
                },
        },
    ] = directives.as_slice()
    else {
        panic!("expected a single completion dispatch, got {directives:?}");
    };
    (effect_id.clone(), model_input.messages.clone())
}

///
/// *Prepare*: A Turn whose first completion is out, then context, a steer, a notification and
/// more context, all admitted before the model's next call.
/// *Do*: Read `pending_model_input()`, complete the first completion, and then finish the Turn.
/// *Assert*: Nothing is pending while idle; during the Turn `pending_model_input()` is read-only
/// and matches the exact order Core appends to the next completion (modulo the notification);
/// committing drains it and finishing the Turn leaves it empty.
///
#[test]
fn pending_model_input_matches_commit_order_and_drains_on_commit_and_finish() {
    // Prepare
    let mut session = HarnessSession::create(crate::core::testing::config()).unwrap();
    assert!(session.pending_model_input().is_empty());

    let (first_action_id, _) =
        dispatched_completion(session.apply(input(1, queue_turn("turn-1", "tidy the docs"))));
    for (input_id, command) in [
        (2, context_message("alone")),
        (3, steer("turn-1", "only the README")),
        (4, process_notification("process-done")),
        (5, context_message("after the steer")),
    ] {
        let result = session.apply(input(input_id, command));
        assert!(
            matches!(result, HarnessApplyResult::Accepted { .. }),
            "{result:?}"
        );
    }
    let before = session.inspect();

    // Do
    let pending = session.pending_model_input();

    // Assert read-only & expected pending messages before commit
    assert_eq!(
        pending,
        vec![
            Message::User {
                unknown: Default::default(),
                content: vec![ContentBlock::text("alone")],
                context: true,
            },
            Message::user_text("only the README"),
            Message::User {
                unknown: Default::default(),
                content: vec![ContentBlock::text("after the steer")],
                context: true,
            },
        ]
    );
    assert_eq!(
        serde_json::to_value(session.inspect()).unwrap(),
        serde_json::to_value(before).unwrap()
    );

    // Complete the first completion -> commits pending input in order and dispatches second completion
    let (second_action_id, next_messages) = dispatched_completion(
        session.apply(input(6, stop_completion(first_action_id, "First reply."))),
    );
    assert!(session.pending_model_input().is_empty());

    let ModelMessageUpdate::Append { messages, .. } = next_messages else {
        panic!("expected appended model messages on second completion, got {next_messages:?}");
    };
    assert_eq!(messages.len(), 5, "{messages:?}");
    assert!(matches!(messages[0], Message::Assistant { .. }));
    assert_eq!(messages[1], pending[0]);
    assert_eq!(messages[2], pending[1]);
    assert!(matches!(
        &messages[3],
        Message::User { content, .. } if content.iter().any(|block| matches!(
            block.block(),
            rmcp::model::ContentBlock::Text(text) if text.text.contains("process")
        ))
    ));
    assert_eq!(messages[4], pending[2]);

    // Queue context that does not extend the Turn, then finish -> finish_turn drains it
    let late = session.apply(input(7, context_message("late context")));
    assert!(
        matches!(late, HarnessApplyResult::Accepted { .. }),
        "{late:?}"
    );
    assert_eq!(
        session.pending_model_input(),
        vec![Message::User {
            unknown: Default::default(),
            content: vec![ContentBlock::text("late context")],
            context: true,
        }]
    );
    assert!(session.state.has_pending_model_input());

    let finished = session.apply(input(8, stop_completion(second_action_id, "Done.")));
    assert!(
        matches!(finished, HarnessApplyResult::Accepted { .. }),
        "{finished:?}"
    );
    assert!(session.state.active().is_none());
    assert!(session.pending_model_input().is_empty());
    assert!(!session.state.has_pending_model_input());
}

#[test]
fn pending_model_input_drains_context_and_steering_on_interrupt() {
    let mut session = HarnessSession::create(crate::core::testing::config()).unwrap();
    let _ = dispatched_completion(session.apply(input(1, queue_turn("turn-1", "tidy the docs"))));
    for (input_id, command) in [
        (2, context_message("before steer")),
        (3, steer("turn-1", "only the README")),
        (4, context_message("after steer")),
    ] {
        let result = session.apply(input(input_id, command));
        assert!(
            matches!(result, HarnessApplyResult::Accepted { .. }),
            "{result:?}"
        );
    }
    assert_eq!(session.pending_model_input().len(), 3);
    assert!(session.state.has_pending_model_input());

    let interrupted = session.apply(input(
        5,
        HarnessCommand::Interrupt {
            expected_turn_id: "turn-1".to_string(),
            reason: Some("cancelled".to_string()),
        },
    ));
    assert!(
        matches!(interrupted, HarnessApplyResult::Accepted { .. }),
        "{interrupted:?}"
    );
    assert!(session.state.active().is_none());
    assert!(session.pending_model_input().is_empty());
    assert!(!session.state.has_pending_model_input());

    let _ = dispatched_completion(session.apply(input(6, queue_turn("turn-2", "fresh start"))));
    assert!(session.pending_model_input().is_empty());
}

#[test]
fn pending_model_input_is_empty_for_idle_session_with_queued_notification() {
    let mut session = HarnessSession::create(crate::core::testing::config()).unwrap();
    let result = session.apply(input(1, process_notification("idle-done")));
    assert!(
        matches!(result, HarnessApplyResult::Accepted { .. }),
        "{result:?}"
    );

    assert!(session.state.has_pending_model_input());
    assert!(session.pending_model_input().is_empty());
}

#[test]
fn pending_model_input_tracks_context_buffered_during_pre_agent_hook_and_drains_on_commit() {
    use crate::core::hooks::{HookPoint, HookResult, PreAgentTurnOutput};

    let mut config = crate::core::testing::config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreAgentTurn);
    let mut session = HarnessSession::create(config).unwrap();

    let started = session.apply(input(1, queue_turn("turn-1", "tidy the docs")));
    let HarnessApplyResult::Accepted { transition } = started else {
        panic!("expected turn start to be accepted, got {started:?}");
    };
    let HarnessNextAction::Actions { directives } = transition.next else {
        panic!("expected hook dispatch, got {:?}", transition.next);
    };
    let [
        HarnessActionDirective::Dispatch {
            action: Action::Hook { effect_id, .. },
        },
    ] = directives.as_slice()
    else {
        panic!("expected a single pre-agent hook dispatch, got {directives:?}");
    };
    let hook_action_id = effect_id.clone();

    assert!(session.pending_model_input().is_empty());

    let accepted = session.apply(input(2, context_message("hook context")));
    assert!(
        matches!(accepted, HarnessApplyResult::Accepted { .. }),
        "{accepted:?}"
    );
    let expected_context = Message::User {
        unknown: Default::default(),
        content: vec![ContentBlock::text("hook context")],
        context: true,
    };
    assert_eq!(
        session.pending_model_input(),
        vec![expected_context.clone()]
    );

    let (_, model_messages) = dispatched_completion(session.apply(input(
        3,
        HarnessCommand::HookCompleted {
            action_id: hook_action_id,
            result: HookResult::PreAgentTurn(PreAgentTurnOutput::Continue {
                user_content: vec![ContentBlock::text("tidy the docs")],
            }),
        },
    )));
    assert!(session.pending_model_input().is_empty());

    let ModelMessageUpdate::Replace { messages, .. } = model_messages else {
        panic!("expected full model input on first completion, got {model_messages:?}");
    };
    assert_eq!(
        &messages[messages.len() - 2..],
        &[expected_context, Message::user_text("tidy the docs")]
    );
}

/// A checkpoint of `session` whose turn object holds a field a newer build wrote.
fn with_a_newer_field_on_its_turn(session: &HarnessSession) -> Checkpoint {
    let mut saved = serde_json::to_value(session.checkpoint().unwrap()).unwrap();
    saved["turn"]["saved_by_newer_build"] = json!(1);
    Checkpoint::load(&saved.to_string()).expect("a newer field on an idle turn loads")
}

fn turn_field_saved_by_newer_build(session: &HarnessSession) -> serde_json::Value {
    serde_json::to_value(session.checkpoint().unwrap()).unwrap()["turn"]["saved_by_newer_build"]
        .clone()
}

/// *Prepare*: An idle Session restored from a checkpoint whose turn holds a field a newer build
/// wrote.
/// *Do*: Give it context, which leaves it idle.
/// *Assert*: The next checkpoint still holds the field (ADR 0044).
#[test]
fn an_idle_session_given_context_keeps_the_fields_a_newer_build_wrote_on_its_turn() {
    // Prepare
    let config = crate::core::testing::config();
    let saved = with_a_newer_field_on_its_turn(&HarnessSession::create(config.clone()).unwrap());
    let mut restored = HarnessSession::restore(config, saved, 0).unwrap();

    // Do
    let result = restored.apply(input(1, context_message("background")));

    // Assert
    assert!(matches!(result, HarnessApplyResult::Accepted { .. }));
    assert_eq!(turn_field_saved_by_newer_build(&restored), json!(1));
}

/// *Prepare*: An idle Session with context, restored from a checkpoint whose turn holds a field
/// a newer build wrote.
/// *Do*: Rewind its conversation to the start.
/// *Assert*: The next checkpoint still holds the field (ADR 0044).
#[test]
fn an_idle_session_rewound_keeps_the_fields_a_newer_build_wrote_on_its_turn() {
    // Prepare
    let config = crate::core::testing::config();
    let mut session = HarnessSession::create(config.clone()).unwrap();
    session.apply(input(1, context_message("background")));
    let mut restored =
        HarnessSession::restore(config, with_a_newer_field_on_its_turn(&session), 1).unwrap();

    // Do
    restored
        .rewind_conversation(
            serde_json::from_value(json!({"user_messages": 0, "context_messages": 0})).unwrap(),
        )
        .expect("an idle conversation rewinds");

    // Assert
    assert_eq!(turn_field_saved_by_newer_build(&restored), json!(1));
}

/// *Prepare*: An idle Session on a 32,000-token model whose provider counted its requests at
/// eight times their estimate, so no compaction request fits, restored from a checkpoint whose
/// turn holds a field a newer build wrote.
/// *Do*: Ask for a compaction, which cannot start and leaves the Session idle.
/// *Assert*: The next checkpoint still holds the field (ADR 0044).
#[test]
fn an_idle_session_whose_compaction_cannot_start_keeps_the_fields_a_newer_build_wrote_on_its_turn()
{
    // Prepare
    let config = small_model_config();
    let mut session = HarnessSession::create(config.clone()).unwrap();
    session.state.estimate_correction = crate::core::testing::correction(8.0);
    let saved = with_a_newer_field_on_its_turn(&session);
    let mut restored = HarnessSession::restore(config, saved, 0).unwrap();

    // Do
    let result = restored.apply(input(
        1,
        HarnessCommand::Compact {
            extra_instructions: String::new(),
        },
    ));

    // Assert
    assert!(
        matches!(result, HarnessApplyResult::Accepted { .. }),
        "{result:?}"
    );
    assert!(matches!(restored.state.turn, TurnState::Idle { .. }));
    assert_eq!(turn_field_saved_by_newer_build(&restored), json!(1));
}

/// *Prepare*: A Session whose turn, asked for a typed answer, waits on its pre-agent hook,
/// restored from a checkpoint whose turn, queued-turn and output-type objects each hold a field a
/// newer build wrote.
/// *Do*: The hook lets the turn go on.
/// *Assert*: The next checkpoint still holds each field: the turn past its hook is the same turn,
/// with the same queued-turn and output-type objects (ADR 0044).
#[test]
fn a_turn_past_its_pre_agent_hook_keeps_the_fields_a_newer_build_wrote_on_it() {
    use crate::core::hooks::{HookPoint, HookResult, PreAgentTurnOutput, hook_action_id};

    // Prepare
    let mut config = crate::core::testing::config();
    crate::core::testing::add_always_hook(&mut config, HookPoint::PreAgentTurn);
    let mut session = HarnessSession::create(config.clone()).unwrap();
    session.apply(input(
        1,
        HarnessCommand::UserMessage {
            turn_id: "turn-1".to_string(),
            content: vec![ContentBlock::text("tidy the docs")],
            mode: UserMessageMode::Queue,
            output_type: Some(crate::core::wire::user_message::OutputType {
                name: "Summary".to_string(),
                schema: json!({"type": "object"}),
            }),
        },
    ));
    let mut saved = serde_json::to_value(session.checkpoint().unwrap()).unwrap();
    for object in ["/turn", "/turn/queued", "/turn/output_type"] {
        saved.pointer_mut(object).unwrap()["saved_by_newer_build"] = json!(1);
    }
    let saved = Checkpoint::load(&saved.to_string()).expect("the newer fields load");
    let mut restored = HarnessSession::restore(config, saved, 1).unwrap();

    // Do
    let result = restored.apply(input(
        2,
        HarnessCommand::HookCompleted {
            action_id: hook_action_id("turn-1", HookPoint::PreAgentTurn),
            result: HookResult::PreAgentTurn(PreAgentTurnOutput::Continue {
                user_content: vec![ContentBlock::text("tidy the docs")],
            }),
        },
    ));

    // Assert
    assert!(
        matches!(result, HarnessApplyResult::Accepted { .. }),
        "{result:?}"
    );
    assert!(matches!(restored.state.turn, TurnState::Active(_)));
    let next = serde_json::to_value(restored.checkpoint().unwrap()).unwrap();
    for object in ["/turn", "/turn/queued", "/turn/output_type"] {
        assert_eq!(
            next.pointer(object).unwrap()["saved_by_newer_build"],
            json!(1),
            "{object}"
        );
    }
}

/// *Prepare*: A pending compaction whose removal-fitted request keeps the newest image but not
/// the older exchange. Save its fitted request as the projection messages, as an older checkpoint
/// did, and restore it over the full conversation.
/// *Do*: Omit older images while keeping the newest one.
/// *Assert*: History, the projection and its rendered request keep the same newest image; the
/// shifted legacy projection does not mistake that image for an image the conversation dropped.
#[test]
fn a_legacy_fitted_projection_keeps_the_same_newest_image_as_history() {
    fn image_data(messages: &[StoredMessage]) -> std::collections::BTreeSet<String> {
        fn collect(value: &serde_json::Value, images: &mut std::collections::BTreeSet<String>) {
            match value {
                serde_json::Value::Object(object) => {
                    if object.get("type") == Some(&json!("image"))
                        && let Some(data) = object.get("data").and_then(|data| data.as_str())
                    {
                        images.insert(data.to_string());
                    }
                    for value in object.values() {
                        collect(value, images);
                    }
                }
                serde_json::Value::Array(values) => {
                    for value in values {
                        collect(value, images);
                    }
                }
                _ => {}
            }
        }
        let mut images = std::collections::BTreeSet::new();
        collect(&serde_json::to_value(messages).unwrap(), &mut images);
        images
    }

    // Prepare
    let red = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg==";
    let blue = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    let image = |data: &str| {
        serde_json::from_value::<ContentBlock>(json!({
            "type": "image",
            "data": data,
            "mimeType": "image/png",
        }))
        .expect("the image decodes")
    };
    let mut config = automatic_compaction_config();
    config.settings.context.compaction_model_window =
        Some(crate::core::config::CompactionModelWindow {
            context_window: 131_072,
            summary_budget: 65_536,
        });
    let mut session = HarnessSession::create_with_history(
        config.clone(),
        vec![
            Message::user(vec![ContentBlock::text(large_text()), image(red)]),
            crate::core::testing::assistant_text("The old answer."),
            Message::user(vec![ContentBlock::text("Compare the newest."), image(blue)]),
            crate::core::testing::assistant_text("The newest answer."),
        ],
    )
    .unwrap();
    let started = session.apply(input(
        1,
        HarnessCommand::Compact {
            extra_instructions: String::new(),
        },
    ));
    assert!(
        matches!(started, HarnessApplyResult::Accepted { .. }),
        "{started:?}"
    );
    let projection = session.state.pending_compaction().unwrap().projection();
    assert!(
        projection.model_messages().len() < projection.messages().len(),
        "the request must genuinely be removal-fitted"
    );
    assert_eq!(
        image_data(projection.model_messages()),
        [blue.to_string()].into()
    );

    let mut saved = serde_json::to_value(session.checkpoint().unwrap()).unwrap();
    let checkpoint_messages = saved
        .pointer("/turn/projection/messages")
        .and_then(|messages| messages.as_array())
        .unwrap()
        .clone();
    let canonical = projection.messages();
    let mut canonical_from = 0;
    let mut legacy_messages = Vec::new();
    for fitted in projection
        .model_messages()
        .iter()
        .filter(|message| !message.is_generated_system())
    {
        let offset = canonical[canonical_from..]
            .iter()
            .position(|candidate| candidate == fitted)
            .expect("removal fitting keeps canonical messages unchanged");
        let canonical_index = canonical_from + offset;
        legacy_messages.push(checkpoint_messages[canonical_index - 1].clone());
        canonical_from = canonical_index + 1;
    }
    saved["turn"]["projection"]["messages"] = json!(legacy_messages);
    let checkpoint = Checkpoint::load(&saved.to_string()).expect("the legacy checkpoint loads");
    let mut restored = HarnessSession::restore(config, checkpoint, 0).unwrap();
    assert_eq!(restored.held_image_count(), 2);

    // Do
    let omitted = restored.omit_older_images(1).unwrap();

    // Assert
    let expected = [blue.to_string()].into();
    assert_eq!(omitted, 1, "only history's older image is replaced");
    assert_eq!(restored.held_image_count(), 1);
    assert_eq!(image_data(restored.state.context.messages()), expected);
    let projection = restored.state.pending_compaction().unwrap().projection();
    assert_eq!(image_data(projection.messages()), expected);
    assert_eq!(image_data(projection.model_messages()), expected);
}

/// *Prepare*: A pending compaction over one user message holding two images. Its request
/// budget temporarily shrinks so far that the refitted request cannot fit.
/// *Do*: Ask to omit older images while keeping the newest one, then restore the budget and
/// repeat the same request, as the Runtime's size-reduction ladder does.
/// *Assert*: The un-fittable attempt changes neither history nor projection. The later attempt
/// omits the oldest image from both and keeps the newest image in both.
#[test]
fn an_unfitted_image_omission_leaves_history_and_projection_atomic() {
    // Prepare
    let png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    let image = || {
        serde_json::from_value::<ContentBlock>(json!({
            "type": "image",
            "data": png,
            "mimeType": "image/png",
        }))
        .expect("the image decodes")
    };
    let mut session = HarnessSession::create_with_history(
        automatic_compaction_config(),
        vec![
            Message::user(vec![image(), image(), ContentBlock::text("compare these")]),
            crate::core::testing::assistant_text("They differ."),
        ],
    )
    .unwrap();
    let started = session.apply(input(
        1,
        HarnessCommand::Compact {
            extra_instructions: String::new(),
        },
    ));
    assert!(
        matches!(started, HarnessApplyResult::Accepted { .. }),
        "{started:?}"
    );
    assert!(session.state.pending_compaction().is_some());
    session.state.estimate_correction = crate::core::testing::correction(1_000_000_000.0);
    let before = serde_json::to_value(session.checkpoint().unwrap()).unwrap();

    // Do
    let unfitted = session.omit_older_images(1).unwrap();
    let after_unfitted = serde_json::to_value(session.checkpoint().unwrap()).unwrap();

    // Assert
    assert_eq!(unfitted, 0, "an un-fittable projection is a no-op");
    assert_eq!(after_unfitted, before, "neither copy changes");
    assert_eq!(session.held_image_count(), 2);

    // Do: the next ladder step retries with the original budget.
    session.state.estimate_correction = crate::core::features::compaction::EstimateCorrection::NONE;
    let omitted = session.omit_older_images(1).unwrap();
    let checkpoint = serde_json::to_value(session.checkpoint().unwrap())
        .unwrap()
        .to_string();

    // Assert
    assert_eq!(omitted, 2, "one image is replaced in each copy");
    assert_eq!(
        session.held_image_count(),
        1,
        "only canonical history is counted"
    );
    assert_eq!(
        checkpoint.matches(png).count(),
        2,
        "history and projection both keep the newest image"
    );
}
