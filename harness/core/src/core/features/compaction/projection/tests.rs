use super::*;
use crate::core::config::ImageDeliveryMode;
use crate::core::features::compaction::context::truncate_middle_to_tokens;
use crate::core::features::compaction::overflow::EstimateCorrection;
use crate::core::prompt::PromptSettings;
use crate::core::wire::message::{AssistantPart, AssistantSemanticPart, ToolArguments};

fn prompts() -> Prompts {
    PromptSettings::default().compaction
}

fn budget(token_threshold: Option<u64>) -> CompactionBudget {
    CompactionBudget {
        token_threshold,
        image_delivery: ImageDeliveryMode::Native,
        image_cost: crate::core::testing::test_model_facts().image_cost,
    }
}

fn system() -> StoredMessage {
    StoredMessage::generated_system(Message::system_text("agent system prompt"))
}

fn user(text: impl Into<String>) -> StoredMessage {
    StoredMessage::visible(Message::user_text(text.into()))
}

fn reply(text: &str, calls: &[(&str, &str)]) -> StoredMessage {
    let mut parts = vec![AssistantPart::Content(ContentBlock::text(text))];
    parts.extend(calls.iter().map(|(id, name)| {
        AssistantPart::Semantic(AssistantSemanticPart::ToolCall {
            unknown: Default::default(),
            id: id.to_string(),
            name: name.to_string(),
            arguments: ToolArguments::Json {
                unknown: Default::default(),
                raw: "{}".to_string(),
                value: serde_json::json!({}),
            },
            meta: None,
        })
    }));
    StoredMessage::visible(Message::assistant(parts))
}

fn result(id: &str, name: &str, text: impl Into<String>) -> StoredMessage {
    StoredMessage::visible(Message::tool(
        id.to_string(),
        name.to_string(),
        ToolOutcome::Success,
        vec![ContentBlock::text(text.into())],
        None,
    ))
}

/// An earlier exchange, then a reply with two tool calls whose results
/// came back, then a steer from the user.
fn history() -> Vec<StoredMessage> {
    vec![
        system(),
        user(format!("Fix the parser {}", "a".repeat(4_000))),
        reply("Reading.", &[("call-0", "read_file")]),
        result("call-0", "read_file", "b".repeat(8_000)),
        reply("Running both.", &[("call-1", "bash"), ("call-2", "grep")]),
        result("call-1", "bash", "c".repeat(40_000)),
        result("call-2", "grep", "d".repeat(40_000)),
        user("also check the tests"),
    ]
}

fn fitted(fit: CompactionProjectionFit) -> CompactionProjection {
    let CompactionProjectionFit::Fitted(projection) = fit else {
        panic!("the projection fits");
    };
    projection
}

fn initial(canonical: &[StoredMessage], token_threshold: Option<u64>) -> CompactionProjection {
    fitted(
        CompactionProjection::initial(
            canonical,
            system(),
            "",
            &[],
            budget(token_threshold),
            &prompts(),
        )
        .expect("projection is valid"),
    )
}

fn in_context() -> CompactionProjection {
    initial(
        &[system(), user("Fix the parser"), reply("Done.", &[])],
        None,
    )
}

fn last_text(projection: &CompactionProjection) -> Option<String> {
    let message = serde_json::to_value(&projection.model_messages().last()?.message).ok()?;
    (message["role"] == "user")
        .then(|| message["content"][0]["text"].as_str().map(str::to_string))
        .flatten()
}

fn estimate(projection: &CompactionProjection) -> u64 {
    projection
        .request_estimate(&[], budget(None))
        .expect("estimate")
}

/// The refit limit after `projection`'s request was refused, as the turn
/// computes it.
fn refit_limit(projection: &CompactionProjection) -> u64 {
    EstimateCorrection::refit_limit(estimate(projection))
}

fn image(data: &str) -> ContentBlock {
    serde_json::from_value(serde_json::json!({
        "type": "image",
        "data": data,
        "mimeType": "image/png",
    }))
    .expect("the image decodes")
}

fn image_data(messages: &[StoredMessage]) -> std::collections::BTreeSet<String> {
    fn collect(value: &serde_json::Value, images: &mut std::collections::BTreeSet<String>) {
        match value {
            serde_json::Value::Object(object) => {
                if object.get("type") == Some(&serde_json::json!("image"))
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

fn omit_from_both(
    projection: &CompactionProjection,
    conversation: &[StoredMessage],
    keep_latest: usize,
    omittable: impl Fn(usize, &StoredMessage) -> bool,
) -> (CompactionProjection, Vec<StoredMessage>) {
    let older = OlderImages::choose(conversation, keep_latest, omittable);
    let mut next_conversation = conversation.to_vec();
    older.apply(&mut next_conversation);
    let next_projection = match projection
        .without_older_images(&older, conversation, &[], budget(None), &prompts())
        .expect("the projection refits")
    {
        CompactionImageOmission::Refitted { projection, .. } => projection,
        CompactionImageOmission::Unchanged => projection.clone(),
        CompactionImageOmission::TooLarge => panic!("the projection fits without a size limit"),
    };
    (next_projection, next_conversation)
}

#[test]
fn a_compaction_starts_in_context_and_sends_the_projection() {
    let projection = in_context();
    assert_eq!(projection.phase(), &CompactionPhase::InContext);
    assert_eq!(projection.attempt(), 0);
    assert_eq!(projection.model_messages(), projection.messages());
}

#[test]
fn the_in_context_request_is_the_last_accepted_input_and_its_reply() {
    let canonical = history();
    let projection = initial(&canonical, None);
    let request = projection.model_messages();
    // The prefix is the request that produced the reply, then the reply,
    // byte for byte, so the provider can serve it from its cache.
    assert_eq!(
        serde_json::to_string(&request[..5]).unwrap(),
        serde_json::to_string(&canonical[..5]).unwrap()
    );
    // One placeholder per tool call of the reply, paired by ID and name,
    // in call order; the real results and the steer stay out.
    let placeholders = &request[5..request.len() - 1];
    let paired = placeholders
        .iter()
        .map(|stored| match &stored.message {
            Message::Tool {
                tool_call_id,
                name,
                content,
                ..
            } => {
                assert!(stored.is_injected());
                assert_eq!(
                    content,
                    &vec![ContentBlock::text(prompts().tool_result_placeholder)]
                );
                (tool_call_id.as_str(), name.as_str())
            }
            other => panic!("expected a placeholder result, got {other:?}"),
        })
        .collect::<Vec<_>>();
    assert_eq!(paired, [("call-1", "bash"), ("call-2", "grep")]);
    let request_text = serde_json::to_string(request).unwrap();
    assert!(!request_text.contains(&"c".repeat(100)));
    assert!(!request_text.contains("also check the tests"));
    validate_prompt(request).expect("the request ends with the compaction prompt");
}

#[test]
fn a_reply_without_tool_calls_gets_no_placeholder() {
    let projection = in_context();
    assert_eq!(projection.model_messages().len(), 4);
    assert!(
        !projection
            .model_messages()
            .iter()
            .any(|stored| matches!(stored.message, Message::Tool { .. }))
    );
}

#[test]
fn a_history_without_a_reply_starts_standalone() {
    let projection = initial(&[system(), user("Fix the parser")], None);
    assert_eq!(projection.phase(), &CompactionPhase::Standalone);
    assert_eq!(projection.attempt(), 0);
    assert_eq!(projection.request_kind(), CompactionRequestKind::Standalone);
}

#[test]
fn the_in_context_request_removes_the_oldest_history_to_fit() {
    let canonical = history();
    let full = estimate(&initial(&canonical, None));
    let projection = initial(&canonical, Some(full - 1));
    assert_eq!(projection.phase(), &CompactionPhase::InContext);
    assert!(estimate(&projection) < full - 1);
    // The oldest exchange went, with its call and result together; the
    // reply and its placeholders stayed.
    let text = serde_json::to_string(projection.model_messages()).unwrap();
    assert!(!text.contains("call-0"));
    assert!(text.contains("call-1") && text.contains("call-2"));
}

#[test]
fn an_in_context_request_over_the_budget_at_its_minimal_size_goes_standalone() {
    let canonical = vec![
        system(),
        user("Fix the parser"),
        reply(&"e".repeat(20_000), &[("call-1", "bash")]),
    ];
    let projection = initial(&canonical, Some(2_000));
    assert_eq!(projection.phase(), &CompactionPhase::Standalone);
    assert_eq!(projection.attempt(), 0);
    assert!(estimate(&projection) < 2_000);
}

#[test]
fn a_failed_in_context_request_falls_back_to_standalone() {
    let standalone = in_context()
        .after_failure(&[], budget(None), &prompts())
        .expect("standalone renders")
        .expect("standalone follows in-context");
    assert_eq!(standalone.phase(), &CompactionPhase::Standalone);
    assert_eq!(standalone.request_kind(), CompactionRequestKind::Standalone);
    assert_eq!(standalone.attempt(), 1);
    assert_eq!(standalone.model_messages().len(), 2);
}

#[test]
fn nothing_follows_a_failed_standalone_or_cut_off_retry_request() {
    let prompts = prompts();
    let standalone = in_context()
        .after_failure(&[], budget(None), &prompts)
        .unwrap()
        .unwrap();
    assert!(
        standalone
            .after_failure(&[], budget(None), &prompts)
            .unwrap()
            .is_none()
    );
    let retry = standalone
        .after_cut_off(None, &[], budget(None), &prompts)
        .unwrap()
        .unwrap();
    assert!(
        retry
            .after_failure(&[], budget(None), &prompts)
            .unwrap()
            .is_none()
    );
}

#[test]
fn a_cut_off_summary_is_asked_for_again_with_the_instruction() {
    let prompts = prompts();
    for start in [
        in_context(),
        in_context()
            .after_failure(&[], budget(None), &prompts)
            .unwrap()
            .unwrap(),
    ] {
        let attempt = start.attempt();
        let retry = start
            .after_cut_off(partial("partial"), &[], budget(None), &prompts)
            .unwrap()
            .expect("a first cut-off is retried");
        assert_eq!(
            retry.phase(),
            &CompactionPhase::CutOffRetry {
                unknown: Default::default(),
                attempt: 1,
                partial: partial("partial"),
            }
        );
        assert_eq!(retry.attempt(), attempt + 1);
        assert_eq!(retry.request_kind(), CompactionRequestKind::Standalone);
        assert_eq!(last_text(&retry), Some(prompts.cut_off_retry.clone()));
    }
}

#[test]
fn an_empty_cut_off_text_is_no_partial() {
    let retry = in_context()
        .after_cut_off(partial("  \n"), &[], budget(None), &prompts())
        .unwrap()
        .unwrap();
    assert_eq!(
        retry.phase(),
        &CompactionPhase::CutOffRetry {
            unknown: Default::default(),
            attempt: 1,
            partial: None,
        }
    );
}

#[test]
fn a_cut_off_retry_cut_off_again_has_no_retry_left() {
    let prompts = prompts();
    let retry = in_context()
        .after_cut_off(partial("partial"), &[], budget(None), &prompts)
        .unwrap()
        .unwrap();
    assert!(
        retry
            .after_cut_off(partial("a longer partial"), &[], budget(None), &prompts)
            .unwrap()
            .is_none()
    );
}

#[test]
fn the_longer_partial_is_kept() {
    assert_eq!(
        longer(partial("short"), partial("much longer")),
        partial("much longer")
    );
    assert_eq!(
        longer(partial("much longer"), partial("short")),
        partial("much longer")
    );
    assert_eq!(longer(None, partial("new")), partial("new"));
    assert_eq!(longer(partial("old"), None), partial("old"));
}

#[test]
fn a_refused_in_context_request_is_refitted_in_the_same_phase() {
    let prompts = prompts();
    let projection = initial(&history(), Some(1_000_000));
    let limit = refit_limit(&projection);
    // The budget the grown correction leaves is still above the refused
    // request: the refusal itself bounds the refit.
    let refit = projection
        .after_refusal(limit, &[], budget(Some(1_000_000)), &prompts)
        .unwrap()
        .expect("a smaller in-context request fits");
    assert_eq!(refit.phase(), &CompactionPhase::InContext);
    assert_eq!(refit.attempt(), 1);
    assert_eq!(refit.refit_limit(), Some(limit));
    assert!(estimate(&refit) < limit);
    let text = serde_json::to_string(refit.model_messages()).unwrap();
    assert!(!text.contains("call-0"));
    assert!(text.contains("call-1") && text.contains("call-2"));

    // A smaller budget from the grown correction bounds it too.
    let smaller = projection
        .after_refusal(limit, &[], budget(Some(limit / 2)), &prompts)
        .unwrap()
        .unwrap();
    assert!(estimate(&smaller) < limit / 2);

    // A later refusal never raises the limit a earlier one set.
    let again = refit
        .after_refusal(limit * 2, &[], budget(Some(1_000_000)), &prompts)
        .unwrap()
        .unwrap();
    assert_eq!(again.refit_limit(), Some(limit));
}

#[test]
fn an_in_context_request_refused_at_its_minimal_size_goes_standalone() {
    let prompts = prompts();
    let projection = initial(
        &[
            system(),
            user("Fix the parser"),
            reply(&"e".repeat(20_000), &[("call-1", "bash")]),
        ],
        Some(1_000_000),
    );
    let refused = estimate(&projection);
    let standalone = projection
        .after_refusal(
            refit_limit(&projection),
            &[],
            budget(Some(1_000_000)),
            &prompts,
        )
        .unwrap()
        .expect("the standalone request is smaller");
    // Nothing older than the reply can go, so the refit is standalone, with
    // the long reply truncated in its transcript.
    assert_eq!(standalone.phase(), &CompactionPhase::Standalone);
    assert_eq!(standalone.attempt(), 1);
    assert!(estimate(&standalone) < refused);
}

#[test]
fn a_standalone_request_is_refitted_until_its_minimal_size_is_refused() {
    let prompts = prompts();
    let mut projection = initial(&history(), Some(1_000_000))
        .after_failure(&[], budget(Some(1_000_000)), &prompts)
        .unwrap()
        .unwrap();
    let mut refusals = 0;
    loop {
        let refused = estimate(&projection);
        let Some(refit) = projection
            .after_refusal(
                refit_limit(&projection),
                &[],
                budget(Some(1_000_000)),
                &prompts,
            )
            .unwrap()
        else {
            break;
        };
        assert_eq!(refit.phase(), &CompactionPhase::Standalone);
        assert!(estimate(&refit) < refused);
        projection = refit;
        refusals += 1;
    }
    // Each refusal shrinks the request by at least a quarter, so the
    // refits reach the smallest request quickly.
    assert!(refusals < 20, "{refusals} refits");
    // The last request sent kept only the newest part of the transcript.
    let text = serde_json::to_string(projection.model_messages()).unwrap();
    assert!(!text.contains(&"a".repeat(4_000)));
}

#[test]
fn a_refused_cut_off_retry_keeps_its_phase_and_partial() {
    let prompts = prompts();
    let retry = initial(&history(), Some(1_000_000))
        .after_cut_off(partial("partial"), &[], budget(Some(1_000_000)), &prompts)
        .unwrap()
        .unwrap();
    let refit = retry
        .after_refusal(refit_limit(&retry), &[], budget(Some(1_000_000)), &prompts)
        .unwrap()
        .unwrap();
    assert_eq!(refit.phase(), retry.phase());
    assert_eq!(last_text(&refit), Some(prompts.cut_off_retry.clone()));
    assert!(estimate(&refit) < estimate(&retry));
}

#[test]
fn restore_renders_the_phase_and_rejects_an_impossible_attempt() {
    let prompts = prompts();
    let projection = in_context();
    let restore = |attempt, phase, refit_limit| {
        CompactionProjection::restore(
            projection.messages().to_vec(),
            attempt,
            phase,
            refit_limit,
            &[],
            budget(None),
            &prompts,
        )
    };
    let retry = fitted(
        restore(
            2,
            CompactionPhase::CutOffRetry {
                unknown: Default::default(),
                attempt: 1,
                partial: None,
            },
            None,
        )
        .unwrap(),
    );
    assert_eq!(last_text(&retry), Some(prompts.cut_off_retry.clone()));
    // A first request starts standalone without a reply, and a refusal
    // refits in context at a later attempt.
    assert!(restore(0, CompactionPhase::Standalone, None).is_ok());
    assert!(restore(2, CompactionPhase::InContext, None).is_ok());
    assert!(
        restore(
            1,
            CompactionPhase::CutOffRetry {
                unknown: Default::default(),
                attempt: 2,
                partial: None,
            },
            None,
        )
        .is_err()
    );
    assert!(
        restore(
            0,
            CompactionPhase::CutOffRetry {
                unknown: Default::default(),
                attempt: 1,
                partial: None,
            },
            None,
        )
        .is_err()
    );
    // No request fits a zero limit.
    assert!(matches!(
        restore(1, CompactionPhase::Standalone, Some(0)).unwrap(),
        CompactionProjectionFit::TooLarge
    ));
}

#[test]
fn restore_refits_under_the_recorded_refit_limit() {
    let prompts = prompts();
    let projection = initial(&history(), Some(1_000_000));
    let refit = projection
        .after_refusal(
            refit_limit(&projection),
            &[],
            budget(Some(1_000_000)),
            &prompts,
        )
        .unwrap()
        .unwrap();
    let restored = fitted(
        CompactionProjection::restore(
            refit.messages().to_vec(),
            refit.attempt(),
            refit.phase().clone(),
            refit.refit_limit(),
            &[],
            budget(Some(1_000_000)),
            &prompts,
        )
        .unwrap(),
    );
    assert_eq!(restored, refit);
}

/// *Prepare*: An in-context compaction, carrying a checkpoint field this version does not
/// know, whose history holds two images in an earlier user message.
/// *Do*: Drop its older images, keeping the newest one; then again on a projection without
/// images.
/// *Assert*: The oldest image becomes a note in what the summary covers and in the request
/// it sends; the phase, attempt and unknown checkpoint fields stay. Without images there is
/// nothing to replace.
#[test]
fn a_compaction_drops_its_older_images_and_refits_its_request() {
    // Prepare
    let image = serde_json::from_value::<ContentBlock>(serde_json::json!({
        "type": "image",
        "data": "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==",
        "mimeType": "image/png",
    }))
    .expect("the image decodes");
    let conversation = [
        system(),
        StoredMessage::visible(Message::user(vec![
            ContentBlock::text("Compare these"),
            image.clone(),
            image.clone(),
        ])),
        reply("They differ.", &[]),
    ];
    let projection = initial(&conversation, None)
        .with_unknown([("from_a_newer_harness".to_string(), serde_json::json!(true))].into());
    let older = OlderImages::choose(&conversation, 1, |_, message| {
        !message.is_generated_system()
    });

    // Do
    let CompactionImageOmission::Refitted {
        projection: dropped,
        omitted,
    } = projection
        .without_older_images(&older, &conversation, &[], budget(None), &prompts())
        .expect("the projection refits")
    else {
        panic!("an image was replaced");
    };
    let unchanged = in_context()
        .without_older_images(&older, &conversation, &[], budget(None), &prompts())
        .expect("the projection refits");

    // Assert
    assert_eq!(omitted, 1);
    let Message::User { content, .. } = &dropped.messages()[1].message else {
        panic!("the first message after the system prompt is the user's");
    };
    assert!(matches!(
        content[1].block(),
        rmcp::model::ContentBlock::Text(_)
    ));
    assert_eq!(content[2], image);
    assert_eq!(dropped.model_messages(), dropped.messages());
    assert_eq!(dropped.phase(), projection.phase());
    assert_eq!(dropped.attempt(), projection.attempt());
    assert_eq!(dropped.unknown(), projection.unknown());
    assert!(matches!(unchanged, CompactionImageOmission::Unchanged));
}

/// *Prepare*: A current, unfitted checkpoint projection whose generated system, reply and prompt
/// are followed by two omission rungs.
/// *Do*: Derive its restore alignment and omit the older, then the remaining, image from history
/// and the projection.
/// *Assert*: Every restore keeps the positional Core path, and both copies retain exactly the
/// same image after each rung.
#[test]
fn a_normal_checkpoint_keeps_positional_coverage_across_omission_rungs() {
    const RED: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg==";
    const BLUE: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    let conversation = vec![
        system(),
        StoredMessage::visible(Message::user(vec![ContentBlock::text("old"), image(RED)])),
        reply("old answer", &[]),
        StoredMessage::visible(Message::user(vec![ContentBlock::text("new"), image(BLUE)])),
        reply("new answer", &[]),
    ];
    let projection = initial(&conversation, None);
    assert_eq!(
        CompactionProjection::restored_conversation_indices(projection.messages(), &conversation),
        None,
        "a normal checkpoint must not enter legacy content alignment"
    );

    let (projection, conversation) = omit_from_both(&projection, &conversation, 1, |_, message| {
        !message.is_generated_system()
    });
    let expected = [BLUE.to_string()].into();
    assert_eq!(image_data(&conversation), expected);
    assert_eq!(image_data(projection.messages()), expected);
    assert_eq!(
        CompactionProjection::restored_conversation_indices(projection.messages(), &conversation),
        None,
        "an omitted normal checkpoint still has positional coverage"
    );

    let (projection, conversation) = omit_from_both(&projection, &conversation, 0, |_, message| {
        !message.is_generated_system()
    });
    assert!(image_data(&conversation).is_empty());
    assert!(image_data(projection.messages()).is_empty());
    assert_eq!(
        CompactionProjection::restored_conversation_indices(projection.messages(), &conversation),
        None
    );
}

/// *Prepare*: A legacy removal-fitted request whose latest sent user was cut by the old fitter,
/// shifting a later tool result that holds the newest image.
/// *Do*: Restore its canonical alignment and omit the older image while keeping the newest.
/// *Assert*: The truncated user maps to its original canonical position and the shifted tool
/// result keeps the same newest image as history and the rendered request.
#[test]
fn a_legacy_latest_user_truncation_preserves_the_shifted_newest_image() {
    const RED: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg==";
    const BLUE: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";
    let long_text = "word ".repeat(1_000);
    let truncated_text = truncate_middle_to_tokens(&long_text, 32);
    assert!(truncated_text.contains("tokens truncated here for size"));
    let call = reply("Reading.", &[("call-1", "read_file")]);
    let tool = StoredMessage::visible(Message::tool(
        "call-1".to_string(),
        "read_file".to_string(),
        ToolOutcome::Success,
        vec![ContentBlock::text("result"), image(BLUE)],
        None,
    ));
    let conversation = vec![
        system(),
        StoredMessage::visible(Message::user(vec![ContentBlock::text("old"), image(RED)])),
        reply("Old answer.", &[]),
        user(long_text.clone()),
        call.clone(),
        tool.clone(),
    ];
    let prompts = prompts();
    let legacy = vec![
        system(),
        user(truncated_text),
        call,
        tool,
        prompt_message(prompts.in_context.as_deref(), ""),
    ];

    assert!(is_truncated_user_message(
        &legacy[1].message,
        &conversation[3].message
    ));
    assert!(!is_truncated_user_message(
        &user("arbitrary replacement").message,
        &conversation[3].message
    ));
    let prefix_only = truncate_middle_to_tokens(&long_text, 1);
    assert!(!prefix_only.contains("truncated here for size"));
    assert!(is_truncated_user_message(
        &user(prefix_only).message,
        &conversation[3].message
    ));

    let indices = CompactionProjection::restored_conversation_indices(&legacy, &conversation)
        .expect("the verified latest-user cut has stable canonical coverage");
    assert_eq!(indices, vec![None, Some(3), Some(4), Some(5), None]);
    let projection = fitted(
        CompactionProjection::restore(
            legacy,
            0,
            CompactionPhase::InContext,
            None,
            &[],
            budget(None),
            &prompts,
        )
        .unwrap(),
    )
    .with_conversation_indices(Some(indices.into_boxed_slice()));

    let (projection, conversation) = omit_from_both(&projection, &conversation, 1, |_, message| {
        !message.is_generated_system()
    });
    let expected = [BLUE.to_string()].into();
    assert_eq!(image_data(&conversation), expected);
    assert_eq!(image_data(projection.messages()), expected);
    assert_eq!(image_data(projection.model_messages()), expected);
}

/// *Prepare*: A visible and an injected waiting-context user have identical content and image,
/// but only the visible user is omittable. A legacy fitted projection retains the visible one.
/// *Do*: Restore its alignment and omit with the waiting tail protected.
/// *Assert*: Source-aware coverage maps the visible message to canonical history, not to the
/// newer identical injection; the projection drops that image while the waiting copy keeps it.
#[test]
fn a_legacy_repeated_message_does_not_capture_waiting_context() {
    const RED: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGMAAQAABQABDQottAAAAABJRU5ErkJggg==";
    let repeated = || Message::user(vec![ContentBlock::text("repeat"), image(RED)]);
    let visible = StoredMessage::visible(repeated());
    let waiting = StoredMessage::injected(repeated());
    let conversation = vec![system(), visible.clone(), reply("Done.", &[]), waiting];
    let prompts = prompts();
    let legacy = vec![
        system(),
        visible,
        prompt_message(prompts.in_context.as_deref(), ""),
    ];

    let indices = CompactionProjection::restored_conversation_indices(&legacy, &conversation)
        .expect("History and Injection make the repeated content unambiguous");
    assert_eq!(indices, vec![None, Some(1), None]);
    let projection = fitted(
        CompactionProjection::restore(
            legacy,
            0,
            CompactionPhase::InContext,
            None,
            &[],
            budget(None),
            &prompts,
        )
        .unwrap(),
    )
    .with_conversation_indices(Some(indices.into_boxed_slice()));

    let waiting_from = conversation.len() - 1;
    let (projection, conversation) =
        omit_from_both(&projection, &conversation, 0, |index, message| {
            !message.is_generated_system() && index < waiting_from
        });
    assert!(image_data(&conversation[1..2]).is_empty());
    assert_eq!(image_data(&conversation[3..]), [RED.to_string()].into());
    assert!(image_data(projection.messages()).is_empty());
    assert!(image_data(projection.model_messages()).is_empty());
}

/// A cut-off text without usage; `None` when it is empty.
fn partial(text: &str) -> Option<PartialSummary> {
    PartialSummary::new(Some(text.to_string()), None)
}
