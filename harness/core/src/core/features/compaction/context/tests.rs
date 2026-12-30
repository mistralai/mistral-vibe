use super::*;
use rstest::rstest;

use super::super::{CompactionPhase, CompactionProjection, CompactionProjectionFit};
use crate::core::prompt::PromptSettings;
use crate::core::wire::content::{
    CheckpointContentBlock, MetaObject, ResourceContents, TextContent,
};
use crate::core::wire::message::{
    AssistantPart, AssistantSemanticPart, InstructionsNote, ToolArguments, ToolOutcome,
    UnknownFields,
};

const TRUNCATION_MARKER_END: &str = " tokens truncated here for size</system>";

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

fn system(text: impl Into<String>) -> StoredMessage {
    StoredMessage::generated_system(Message::system_text(text.into()))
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

/// A request and an earlier exchange the summary covers, then the last
/// reply with two tool results of about 10k tokens each, then a steer.
fn history(request: &str, steer: &str) -> Vec<StoredMessage> {
    vec![
        system("agent system prompt"),
        user(request),
        reply("Reading.", &[("call-0", "read_file")]),
        result("call-0", "read_file", "b".repeat(8_000)),
        reply("Running both.", &[("call-1", "bash"), ("call-2", "grep")]),
        result("call-1", "bash", "c".repeat(40_000)),
        result("call-2", "grep", "d".repeat(40_000)),
        user(steer),
    ]
}

fn rebuild_with_turn_input(
    canonical: &[StoredMessage],
    turn_input: Option<usize>,
    system_message: StoredMessage,
    summary: Summary<'_>,
    token_threshold: Option<u64>,
) -> Option<Rebuilt> {
    let prompts = prompts();
    fitted_replacement(
        canonical,
        turn_input,
        system_message,
        summary,
        &[],
        budget(token_threshold),
        &RebuildTexts::new(&prompts),
    )
    .expect("the rebuild is estimated")
}

fn rebuild_with(
    canonical: &[StoredMessage],
    system_message: StoredMessage,
    summary: Summary<'_>,
    token_threshold: Option<u64>,
) -> Option<Rebuilt> {
    rebuild_with_turn_input(canonical, None, system_message, summary, token_threshold)
}

fn rebuild(
    canonical: &[StoredMessage],
    summary: &str,
    token_threshold: Option<u64>,
) -> Option<Rebuilt> {
    rebuild_with(
        canonical,
        system("agent system prompt"),
        Summary::Complete(summary),
        token_threshold,
    )
}

fn rebuild_cut_off(
    canonical: &[StoredMessage],
    partial: &str,
    token_threshold: Option<u64>,
) -> Option<Rebuilt> {
    rebuild_with(
        canonical,
        system("agent system prompt"),
        Summary::CutOff(partial),
        token_threshold,
    )
}

fn size(messages: &[StoredMessage]) -> u64 {
    estimate(messages, &[], budget(None)).expect("the messages are estimated")
}

fn text(stored: &StoredMessage) -> String {
    let Message::User { content, .. } = &stored.message else {
        panic!("a user message: {stored:?}");
    };
    content_blocks_to_text(content, "user message").expect("the message has text")
}

fn reduction(rebuilt: &Rebuilt) -> &Reduction {
    rebuilt.reduction.as_ref().expect("the rebuild is reduced")
}

/// The summary text the rebuilt history holds, between its delimiters.
fn held_summary(rebuilt: &Rebuilt) -> String {
    let message = rebuilt
        .messages
        .iter()
        .map(text_or_empty)
        .find(|text| text.contains(COMPACTION_SUMMARY_OPEN))
        .expect("the rebuild holds the summary");
    message
        .split(&format!("{COMPACTION_SUMMARY_OPEN}\n"))
        .nth(1)
        .and_then(|rest| rest.strip_suffix(&format!("\n{COMPACTION_SUMMARY_CLOSE}")))
        .expect("the summary is delimited")
        .to_string()
}

fn text_or_empty(stored: &StoredMessage) -> String {
    match &stored.message {
        Message::User { content, .. } => {
            content_blocks_to_text(content, "user message").unwrap_or_default()
        }
        _ => String::new(),
    }
}

fn summary_lines(count: usize) -> String {
    (0..count)
        .map(|line| format!("summary line {line}"))
        .collect::<Vec<_>>()
        .join("\n")
}

/// The tokens a cut summary may take: the share of the room the fixed
/// parts, the note and the omitted line leave.
fn cut_share(canonical: &[StoredMessage], token_threshold: u64) -> u64 {
    let note = noted("", &prompts().summary_cut_note);
    let (summarized, _) = split_at_last_reply(canonical, None);
    let carried = collect_user_messages(
        summarized,
        carry_tokens(
            &system("agent system prompt"),
            &[],
            &[],
            budget(Some(token_threshold)),
        )
        .expect("the carry is estimated"),
        ImageDeliveryMode::Native,
        budget(None).image_cost,
    )
    .expect("the carry is collected");
    let mut minimal = rebuilt_history_head(system("agent system prompt"), &[], &carried, &note);
    minimal.push(view_message(&prompts().reduced_view_omitted));
    (token_threshold - size(&minimal) - 1) * TRUNCATED_SUMMARY_SHARE / 100
}

fn text_tokens(text: &str) -> u64 {
    size(&[view_message(text)]) - size(&[view_message("")])
}

#[test]
fn without_a_threshold_everything_after_the_last_reply_goes_back() {
    let canonical = history("Fix the parser", "also check the tests");
    let rebuilt = rebuild(&canonical, "summary", None).expect("no threshold always fits");

    assert!(rebuilt.reduction.is_none());
    assert!(rebuilt.summary_cut.is_none());
    assert_eq!(rebuilt.messages[2].message, canonical[1].message);
    assert_eq!(&rebuilt.messages[4..], &canonical[4..]);
}

#[test]
fn a_rebuild_under_the_threshold_is_not_reduced() {
    let canonical = history("Fix the parser", "also check the tests");
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt = rebuild(&canonical, "summary", Some(size(&whole) + 1)).expect("the rebuild fits");

    assert!(rebuilt.reduction.is_none());
    assert!(rebuilt.summary_cut.is_none());
    assert_eq!(rebuilt.messages, whole);
}

#[test]
fn the_carried_messages_stay_whole_while_the_exchange_is_reduced() {
    let mut canonical = history("Fix the parser", "also check the tests");
    canonical.insert(1, user("First, read the grammar"));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 12_000)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).reduced_messages, 3);
    assert_eq!(rebuilt.messages[2], canonical[1]);
    assert_eq!(rebuilt.messages[3], canonical[2]);
    assert!(held_summary(&rebuilt) == "summary");
}

#[test]
fn the_carry_is_at_most_a_quarter_of_the_room_and_at_most_20k_tokens() {
    let request = format!("Fix the parser {}", "a".repeat(400_000));
    let canonical = history(&request, "also check the tests");

    let unbounded = rebuild(&canonical, "summary", None).expect("no threshold always fits");
    let carried = text(&unbounded.messages[2]);
    assert!(carried.starts_with("Fix the parser"));
    assert!(carried.contains(TRUNCATION_MARKER_END));
    assert!(text_tokens(&carried) <= USER_CARRY_TOKENS as u64 + 20);

    let preamble = size(&rebuilt_history_head(system("agent system prompt"), &[], &[], "")[..2]);
    let rebuilt = rebuild(&canonical, "summary", Some(40_000)).expect("the rebuild fits");
    let carried = text(&rebuilt.messages[2]);
    assert!(carried.starts_with("Fix the parser"));
    assert!(carried.contains(TRUNCATION_MARKER_END));
    let quarter = (40_000 - preamble) / 4;
    assert!(
        text_tokens(&carried) <= quarter + 20,
        "{}",
        text_tokens(&carried)
    );
    assert!(
        text_tokens(&carried) >= quarter - 20,
        "{}",
        text_tokens(&carried)
    );
}

fn image_request() -> StoredMessage {
    StoredMessage::visible(Message::user(vec![
        ContentBlock::text("Fix what this screenshot shows"),
        ContentBlock::image("aW1hZ2U=", "image/png"),
    ]))
}

#[test]
fn a_text_message_is_left_out_of_a_carry_with_no_budget() {
    let image_cost = budget(None).image_cost;
    let collect = |messages: &[StoredMessage]| {
        collect_user_messages(messages, 0, ImageDeliveryMode::Native, image_cost)
            .expect("the carry is collected")
    };

    assert!(collect(&[user("Fix the parser")]).is_empty());
    assert_eq!(collect(&[image_request()]), vec![image_request()]);
}

#[test]
fn a_cut_message_stays_within_the_carry_budget_with_its_framing() {
    let image_cost = budget(None).image_cost;
    let estimate = |messages: &[StoredMessage]| {
        messages
            .iter()
            .map(|stored| {
                estimate_user_message_tokens(stored, ImageDeliveryMode::Native, image_cost)
                    .expect("the message is estimated")
            })
            .sum::<usize>()
    };
    let requests = [
        user(format!("Fix the parser {}", "a".repeat(4_000))),
        user(format!("Fix the parser {}", "\"\n".repeat(2_000))),
        user("\u{0}".repeat(8_000)),
    ];

    for request in requests {
        for max_tokens in [1, 5, 12, 30, 64, 200] {
            let carried = collect_user_messages(
                std::slice::from_ref(&request),
                max_tokens,
                ImageDeliveryMode::Native,
                image_cost,
            )
            .expect("the carry is collected");
            assert_eq!(carried.len(), usize::from(max_tokens >= 30));
            assert!(
                estimate(&carried) <= max_tokens,
                "{} > {max_tokens}",
                estimate(&carried)
            );
        }
    }
}

#[test]
fn a_cut_message_keeps_the_fields_a_newer_build_wrote_on_it() {
    let image_cost = budget(None).image_cost;
    let saved_block = |fields: serde_json::Value| {
        let mut block = serde_json::json!({
            "type": "text",
            "text": format!("Fix the parser {}", "a".repeat(2_000)),
        });
        block
            .as_object_mut()
            .unwrap()
            .extend(fields.as_object().unwrap().clone());
        serde_json::from_value::<CheckpointContentBlock>(block)
            .expect("a saved text block with fields this build does not know")
            .into_block()
    };
    let blocks = vec![
        saved_block(serde_json::json!({"block_saved_by_newer_build": "first"})),
        saved_block(serde_json::json!({
            "block_saved_by_newer_build": "second",
            "only_on_the_second_block": 2,
        })),
    ];
    let mut message_unknown = UnknownFields::new();
    message_unknown.insert(
        "message_saved_by_newer_build".to_string(),
        serde_json::json!("kept"),
    );
    let mut request = StoredMessage::visible(Message::User {
        unknown: message_unknown.clone(),
        content: blocks,
        context: false,
    });
    request.unknown.insert(
        "saved_by_newer_build".to_string(),
        serde_json::json!({"priority": 2}),
    );

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        30,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("expected one carried message, got {carried:?}");
    };
    assert_ne!(cut.message, request.message, "the message was cut");
    assert_eq!(cut.unknown, request.unknown);
    let Message::User {
        unknown, content, ..
    } = &cut.message
    else {
        panic!("expected a user message, got {cut:?}");
    };
    assert_eq!(unknown, &message_unknown);
    let [cut_block] = content.as_slice() else {
        panic!("expected a single text block, got {content:?}");
    };
    let saved = serde_json::to_value(CheckpointContentBlock::capture(cut_block)).unwrap();
    assert_eq!(saved["block_saved_by_newer_build"], "first");
    assert_eq!(saved["only_on_the_second_block"], 2);
}

#[test]
fn the_latest_message_cut_to_fit_keeps_the_fields_a_newer_build_wrote_on_it() {
    let image_cost = budget(None).image_cost;
    let mut message_unknown = UnknownFields::new();
    message_unknown.insert(
        "message_saved_by_newer_build".to_string(),
        serde_json::json!("kept"),
    );
    let request = StoredMessage::visible(Message::User {
        unknown: message_unknown.clone(),
        content: vec![ContentBlock::text(format!(
            "Fix the parser {}",
            "a".repeat(4_000)
        ))],
        context: false,
    });
    let messages = vec![system("agent system prompt"), request, reply("Done.", &[])];
    let full_size = size(&messages);
    let short_size = size(&[
        messages[0].clone(),
        user("Fix the parser"),
        messages[2].clone(),
    ]);
    let threshold = short_size + (full_size - short_size) / 4;

    let fitted = fit_latest_user_message_to_budget(
        &messages,
        &[],
        threshold,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("fit succeeds")
    .expect("user message fits after cut");

    let Message::User { unknown, .. } = &fitted[1].message else {
        panic!("expected a user message, got {:?}", fitted[1]);
    };
    assert_ne!(
        fitted[1].message, messages[1].message,
        "the message was cut"
    );
    assert_eq!(unknown, &message_unknown);
}

#[test]
fn an_image_over_the_carry_budget_is_carried_whole_when_the_rebuild_fits() {
    let mut canonical = history("unused", "also check the tests");
    canonical[1] = image_request();
    let token_threshold = 20_000;
    let carry = carry_tokens(
        &system("agent system prompt"),
        &[],
        &[],
        budget(Some(token_threshold)),
    )
    .expect("the carry is estimated");
    assert!(
        estimate_user_message_tokens(
            &canonical[1],
            ImageDeliveryMode::Native,
            budget(None).image_cost
        )
        .expect("the image is estimated")
            > carry
    );

    let rebuilt = rebuild(&canonical, "summary", Some(token_threshold)).expect("the rebuild fits");

    assert_eq!(rebuilt.messages[2], canonical[1]);
    assert!(rebuilt.reduction.is_some());
    assert!(size(&rebuilt.messages) < token_threshold);
}

/// *Prepare*: A request holding a long text file as an embedded resource,
/// the reply to it, and a later short request.
/// *Do*: Rebuild under a threshold the file is over.
/// *Assert*: The file is not an image: it is left to the summary like long
/// text, and the rebuild fits.
#[test]
fn an_embedded_text_resource_over_the_carry_budget_is_left_to_the_summary() {
    let report = StoredMessage::visible(Message::user(vec![ContentBlock::resource(
        ResourceContents::TextResourceContents {
            uri: "file:///tmp/report.txt".to_string(),
            mime_type: Some("text/plain".to_string()),
            text: "word ".repeat(60_000),
            meta: None,
        },
    )]));
    let canonical = vec![
        system("agent system prompt"),
        report.clone(),
        reply("Noted.", &[]),
        user("Summarize it."),
        user("Give the answer."),
    ];
    let image_cost = budget(None).image_cost;

    assert!(
        collect_user_messages(&[report], 0, ImageDeliveryMode::Native, image_cost)
            .expect("the carry is collected")
            .is_empty()
    );
    let rebuilt = rebuild(&canonical, "summary", Some(28_000)).expect("the rebuild fits");
    assert_eq!(&rebuilt.messages[3..], &canonical[2..]);
    assert!(size(&rebuilt.messages) < 28_000);
}

#[test]
fn an_image_no_rebuild_can_fit_is_refused() {
    let mut canonical = history("unused", "also check the tests");
    canonical[1] = image_request();

    assert!(rebuild(&canonical, "summary", Some(8_000)).is_none());
}

#[test]
fn the_exchange_is_reduced_before_the_later_messages() {
    let canonical = history("Fix the parser", "also check the tests");
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 12_000)).expect("the rebuild fits");

    assert_eq!(
        reduction(&rebuilt),
        &Reduction {
            reduced_messages: 3,
            view: Some("clipped"),
            turn_message_reduced: true,
            cut_messages: 0,
        }
    );
    assert!(rebuilt.summary_cut.is_none());
    let [.., view, steer] = rebuilt.messages.as_slice() else {
        panic!("the rebuild ends with the view and the steer");
    };
    let view = text(view);
    assert!(view.starts_with(&prompts().reduced_view_header));
    assert!(view.contains("\nbash()\ngrep()\n<OK> ccc"));
    assert!(!view.contains("Running both."));
    assert_eq!(steer, canonical.last().expect("a steer"));
}

#[test]
fn a_later_message_is_cut_in_place_when_the_exchange_alone_is_not_enough() {
    let steer = format!("also check the tests {}", "e".repeat(40_000));
    let canonical = history("Fix the parser", &steer);
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;
    let threshold = size(&whole) - 25_000;

    let rebuilt = rebuild(&canonical, "summary", Some(threshold)).expect("the rebuild fits");

    assert!(size(&rebuilt.messages) < threshold);
    assert_eq!(
        reduction(&rebuilt),
        &Reduction {
            reduced_messages: 4,
            view: Some("clipped"),
            turn_message_reduced: true,
            cut_messages: 1,
        }
    );
    let [.., view, cut] = rebuilt.messages.as_slice() else {
        panic!("the rebuild ends with the view and the cut steer");
    };
    let view = text(view);
    assert!(view.contains("\nbash()\ngrep()\n<OK> ccc"));
    assert!(!view.contains("UserMessage"));
    let steer_message = canonical.last().expect("a steer");
    assert_eq!(cut.source, steer_message.source);
    assert_eq!(cut.turn_index, steer_message.turn_index);
    let cut = text(cut);
    assert!(cut.starts_with("also check the tests eee"));
    assert!(cut.contains(" tokens truncated here for size</system>"));
    assert!(
        cut.len() > steer.len() * 2 / 5,
        "the cut keeps most of the room left: {} of {} bytes",
        cut.len(),
        steer.len()
    );
    let mut next = rebuilt.messages.clone();
    next.push(user("a short steer sent after the cut ".repeat(12)));
    assert!(
        size(&next) < threshold,
        "a short steer after the cut still fits: {} of {threshold}",
        size(&next)
    );
}

#[rstest]
#[case::the_newest_is_large(SHORT_STEER, LARGE_STEER, 1)]
#[case::only_an_older_one_is_large(LARGE_STEER, SHORT_STEER, 0)]
#[case::both_are_large(OTHER_LARGE_STEER, LARGE_STEER, 1)]
fn the_newest_message_a_cut_can_fit_is_cut_and_the_others_stay_whole(
    #[case] older: &str,
    #[case] newer: &str,
    #[case] cut_position: usize,
) {
    let older = steer_text(older);
    let newer = steer_text(newer);
    let mut canonical = history("Fix the parser", &older);
    canonical.push(user(newer.as_str()));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;
    let threshold = size(&whole) - 25_000;

    let rebuilt = rebuild(&canonical, "summary", Some(threshold)).expect("the rebuild fits");

    assert!(size(&rebuilt.messages) < threshold);
    assert_eq!(
        reduction(&rebuilt),
        &Reduction {
            reduced_messages: 4,
            view: Some("clipped"),
            turn_message_reduced: true,
            cut_messages: 1,
        }
    );
    let [.., view, first, second] = rebuilt.messages.as_slice() else {
        panic!("the rebuild ends with the view and both messages");
    };
    assert!(text(view).starts_with(&prompts().reduced_view_header));
    let texts = [text(first), text(second)];
    let sources = [&older, &newer];
    assert_eq!(texts[1 - cut_position], *sources[1 - cut_position]);
    let cut = &texts[cut_position];
    assert!(cut.starts_with(&sources[cut_position][..24]));
    assert!(cut.contains(" tokens truncated here for size</system>"));
}

const SHORT_STEER: &str = "short";
const LARGE_STEER: &str = "large";
const OTHER_LARGE_STEER: &str = "other large";

/// A short steer, or a steer of about 10k tokens named by `kind`.
fn steer_text(kind: &str) -> String {
    match kind {
        SHORT_STEER => "a short steer".to_string(),
        _ => format!("the {kind} message {}", "e".repeat(40_000)),
    }
}

#[test]
fn a_context_message_after_the_reply_is_never_the_one_cut_and_kept() {
    let context = format!("the context message {}", "e".repeat(40_000));
    let mut canonical = history("Fix the parser", "a short steer");
    canonical.push(StoredMessage::injected(Message::context(vec![
        ContentBlock::text(context.as_str()),
    ])));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;
    let threshold = size(&whole) - 25_000;

    let rebuilt = rebuild(&canonical, "summary", Some(threshold)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).cut_messages, 0);
    assert!(
        rebuilt
            .messages
            .iter()
            .all(|stored| !text_or_empty(stored).starts_with("the context message")),
        "the context message goes into the view: {:?}",
        rebuilt.messages.last()
    );
}

#[test]
fn a_cut_keeps_more_than_the_clip_of_the_users_own_text() {
    let steer = format!("also check the tests {}", "e".repeat(40_000));
    let canonical = history("Fix the parser", &steer);
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;
    let with_cut = rebuild(&canonical, "summary", Some(size(&whole) - 25_000))
        .expect("the rebuild fits")
        .messages;
    let without_the_steer = size(&with_cut[..with_cut.len() - 1]);

    for extra in 1..=80 {
        let rebuilt = rebuild(&canonical, "summary", Some(without_the_steer + extra))
            .expect("the rebuild fits");
        let kept = rebuilt
            .messages
            .iter()
            .map(text_or_empty)
            .find(|text| text.starts_with("also check the tests"));
        if let Some(kept) = kept {
            let marker = truncation_marker_chars(&kept);
            assert!(marker > 0, "a kept cut has its marker: {kept:?}");
            assert!(
                kept.chars().count() - marker > CLIPPED_CHARS,
                "{extra} tokens of room keep only {kept:?}"
            );
        }
    }
}

#[test]
fn a_cut_that_keeps_no_more_than_the_clip_is_not_made() {
    let steer = format!("also check the tests {}", "e".repeat(40_000));
    let canonical = history("Fix the parser", &steer);
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;
    let with_cut = rebuild(&canonical, "summary", Some(size(&whole) - 25_000))
        .expect("the rebuild fits")
        .messages;
    let without_the_steer = size(&with_cut[..with_cut.len() - 1]);
    let room_for_a_prefix = without_the_steer + 20;

    let rebuilt =
        rebuild(&canonical, "summary", Some(room_for_a_prefix)).expect("the rebuild fits");

    assert!(
        rebuilt
            .messages
            .iter()
            .all(|stored| !text_or_empty(stored).starts_with("also check the tests")),
        "no bare prefix of the steer is kept: {:?}",
        rebuilt.messages.last()
    );
}

#[test]
fn a_summary_too_long_for_the_room_is_cut_to_the_share_at_a_line_end_with_the_note() {
    let canonical = history("Fix the parser", "also check the tests");
    let summary = summary_lines(20_000);

    let rebuilt = rebuild(&canonical, &summary, Some(2_000)).expect("the cut summary fits");

    assert!(size(&rebuilt.messages) < 2_000);
    assert_eq!(
        reduction(&rebuilt),
        &Reduction {
            reduced_messages: 4,
            view: Some(OMITTED_LEVEL),
            turn_message_reduced: true,
            cut_messages: 0,
        }
    );
    assert_eq!(
        text(rebuilt.messages.last().expect("the omitted line")),
        prompts().reduced_view_omitted
    );
    assert_eq!(rebuilt.summary, summary);
    let held = held_summary(&rebuilt);
    let cut = held
        .strip_suffix(&noted("", &prompts().summary_cut_note))
        .expect("the note follows the cut summary");
    assert!(summary.starts_with(&format!("{cut}\n")));
    let share = cut_share(&canonical, 2_000);
    let line = text_tokens("\nsummary line 19999");
    assert!(text_tokens(cut) <= share && text_tokens(cut) + line > share);
    assert_eq!(
        rebuilt.summary_cut,
        Some(SummaryCut {
            cause: SummaryCutCause::TooLong,
            summary_bytes: summary.len(),
            kept_bytes: cut.len(),
        })
    );
}

#[test]
fn a_cut_off_summary_that_fits_is_kept_whole_with_the_note() {
    let canonical = history("Fix the parser", "also check the tests");
    let partial = "Fixed the lexer.\nNow on the";
    let whole = rebuild(&canonical, partial, None).expect("fits").messages;

    for token_threshold in [None, Some(size(&whole) + 100)] {
        let rebuilt =
            rebuild_cut_off(&canonical, partial, token_threshold).expect("the rebuild fits");

        assert_eq!(
            held_summary(&rebuilt),
            noted(partial, &prompts().summary_cut_note)
        );
        assert!(rebuilt.reduction.is_none());
        assert_eq!(&rebuilt.messages[4..], &canonical[4..]);
        assert_eq!(
            rebuilt.summary_cut,
            Some(SummaryCut {
                cause: SummaryCutCause::CutOff,
                summary_bytes: partial.len(),
                kept_bytes: partial.len(),
            })
        );
    }
}

#[test]
fn a_long_cut_off_summary_is_cut_to_the_share_and_the_items_after_it_give_way() {
    let canonical = history("Fix the parser", "also check the tests");
    let partial = summary_lines(20_000);

    let rebuilt = rebuild_cut_off(&canonical, &partial, Some(6_000)).expect("the rebuild fits");

    assert!(size(&rebuilt.messages) < 6_000);
    let held = held_summary(&rebuilt);
    let cut = held
        .strip_suffix(&noted("", &prompts().summary_cut_note))
        .expect("the note follows the cut summary");
    assert!(partial.starts_with(&format!("{cut}\n")));
    let share = cut_share(&canonical, 6_000);
    let line = text_tokens("\nsummary line 19999");
    assert!(text_tokens(cut) <= share && text_tokens(cut) + line > share);
    assert_eq!(reduction(&rebuilt).reduced_messages, 3);
    assert_eq!(rebuilt.messages.last(), canonical.last());
    let cut_facts = rebuilt.summary_cut.as_ref().expect("the summary is cut");
    assert_eq!(cut_facts.cause, SummaryCutCause::CutOff);
    assert_eq!(cut_facts.kept_bytes, cut.len());
}

#[test]
fn a_huge_task_message_keeps_its_carry_and_the_new_tool_results_give_way() {
    let request = format!("Fix the parser {}", "a".repeat(400_000));
    let canonical = vec![
        system("agent system prompt"),
        user(&request),
        reply("Running both.", &[("call-1", "bash"), ("call-2", "grep")]),
        result("call-1", "bash", "c".repeat(100_000)),
        result("call-2", "grep", "d".repeat(100_000)),
        user("also check the tests"),
    ];
    let preamble = size(&rebuilt_history_head(system("agent system prompt"), &[], &[], "")[..2]);
    let quarter = (60_000 - preamble) / 4;

    let rebuilt = rebuild(&canonical, "summary", Some(60_000)).expect("the rebuild fits");

    assert!(size(&rebuilt.messages) < 60_000);
    let carried = text(&rebuilt.messages[2]);
    assert!(carried.starts_with("Fix the parser"));
    assert!(
        text_tokens(&carried) >= quarter - 20,
        "{}",
        text_tokens(&carried)
    );
    assert_eq!(held_summary(&rebuilt), "summary");
    assert_eq!(reduction(&rebuilt).reduced_messages, 3);
    assert_eq!(rebuilt.messages.last(), canonical.last());
}

#[test]
fn fixed_parts_over_the_threshold_cannot_be_rebuilt() {
    let canonical = history("Fix the parser", "also check the tests");
    let huge_system = system("s".repeat(80_000));
    let prompts = prompts();

    assert!(rebuild(&canonical, "summary", Some(15_000)).is_some());
    for summary in [Summary::Complete("summary"), Summary::CutOff("summary")] {
        assert!(rebuild_with(&canonical, huge_system.clone(), summary, Some(15_000)).is_none());
    }
    assert!(
        !minimum_replacement_fits(
            &canonical,
            None,
            huge_system,
            &[],
            budget(Some(15_000)),
            &prompts,
        )
        .expect("the rebuild is estimated")
    );
}

#[test]
fn a_line_end_cut_falls_back_to_a_character_boundary() {
    assert_eq!(cut_at_line_end("one\ntwo\nthree", 9), "one\ntwo");
    assert_eq!(cut_at_line_end("one\ntwo\nthree", 100), "one\ntwo\nthree");
    assert_eq!(cut_at_line_end("abcdé", 5), "abcd");
}

#[test]
fn a_compaction_that_may_start_fits_any_summary() {
    let canonical = history("Fix the parser", "also check the tests");
    let prompts = prompts();
    let long_summary = summary_lines(5_000);
    let start = size(&rebuilt_history_head(
        system("agent system prompt"),
        &[],
        &[],
        "",
    ));
    // The tightest thresholds that let a compaction start.
    let mut started = 0;
    for token_threshold in start..start + 2_000 {
        if started == 50 {
            break;
        }
        let may_start = minimum_replacement_fits(
            &canonical,
            None,
            system("agent system prompt"),
            &[],
            budget(Some(token_threshold)),
            &prompts,
        )
        .expect("the rebuild is estimated");
        if !may_start {
            continue;
        }
        started += 1;
        for summary in [
            Summary::Complete(&long_summary),
            Summary::CutOff(&long_summary),
            Summary::Complete("x"),
        ] {
            assert!(
                rebuild_with(
                    &canonical,
                    system("agent system prompt"),
                    summary,
                    Some(token_threshold)
                )
                .is_some(),
                "threshold {token_threshold}"
            );
        }
    }
    assert_eq!(started, 50, "the tightest thresholds are checked");
}

fn upserted(text: &str, key: &str) -> StoredMessage {
    StoredMessage::instructions(
        InstructionsNote::Upsert {
            key: key.to_string(),
            unknown: Default::default(),
        },
        text.to_string(),
    )
}

fn removed(key: &str) -> StoredMessage {
    StoredMessage::instructions(
        InstructionsNote::Delete {
            key: key.to_string(),
            unknown: Default::default(),
        },
        format!("{key} no longer applies"),
    )
}

#[test]
fn only_the_newest_note_of_each_live_key_follows_the_system_prompt() {
    let mut canonical = history("Fix the parser", "also check the tests");
    canonical.push(upserted("branch: main", "repository"));
    canonical.push(upserted("plan: draft", "plan"));
    canonical.push(upserted("branch: release", "repository"));

    let rebuilt = rebuild(&canonical, "summary", None).expect("fits");

    assert_eq!(
        &rebuilt.messages[1..3],
        &canonical[canonical.len() - 2..],
        "the live notes follow the system prompt in the order of their last update"
    );
    assert!(
        rebuilt.messages[3..]
            .iter()
            .all(|stored| stored.instructions.is_none())
    );
    assert_eq!(rebuilt.messages.last(), canonical.get(canonical.len() - 4));
}

#[test]
fn a_removed_key_leaves_nothing_after_the_last_reply() {
    let mut canonical = history("Fix the parser", "also check the tests");
    canonical.insert(1, upserted("plan: draft", "plan"));
    canonical.push(upserted("plan: final", "plan"));
    canonical.push(removed("plan"));

    let rebuilt = rebuild(&canonical, "summary", None).expect("fits");

    assert!(
        rebuilt
            .messages
            .iter()
            .all(|stored| stored.instructions.is_none())
    );
    assert_eq!(rebuilt.messages.last(), canonical.get(canonical.len() - 3));
}

#[test]
fn instructions_after_the_last_reply_are_not_reduced() {
    let mut canonical = history("Fix the parser", "also check the tests");
    canonical.insert(1, upserted("branch: main", "repository"));
    canonical.push(upserted("branch: release", "repository"));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 12_000)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).reduced_messages, 3);
    assert_eq!(
        &rebuilt.messages[1],
        canonical.last().expect("instructions")
    );
    let [.., view, steer] = rebuilt.messages.as_slice() else {
        panic!("the rebuild ends with the view and the steer");
    };
    assert!(text(view).starts_with(&prompts().reduced_view_header));
    assert_eq!(steer, &canonical[canonical.len() - 2]);
    assert_eq!(
        rebuilt
            .messages
            .iter()
            .filter(|stored| stored.instructions.is_some())
            .count(),
        1
    );
}

#[test]
fn instructions_are_a_fixed_part_when_the_summary_is_cut() {
    let mut canonical = history("Fix the parser", "also check the tests");
    canonical.insert(1, upserted("branch: main", "repository"));
    canonical.push(upserted("plan: draft", "plan"));

    let rebuilt =
        rebuild(&canonical, &summary_lines(20_000), Some(2_000)).expect("the cut summary fits");

    assert_eq!(
        reduction(&rebuilt),
        &Reduction {
            reduced_messages: 4,
            view: Some(OMITTED_LEVEL),
            turn_message_reduced: true,
            cut_messages: 0,
        }
    );
    assert_eq!(
        &rebuilt.messages[1..3],
        &[
            canonical[1].clone(),
            canonical.last().expect("instructions").clone()
        ]
    );
    let [.., summary, omitted] = rebuilt.messages.as_slice() else {
        panic!("the rebuild ends with the summary and the omitted line");
    };
    assert!(text(summary).contains(COMPACTION_SUMMARY_OPEN));
    assert_eq!(text(omitted), prompts().reduced_view_omitted);
}

#[test]
fn instructions_count_toward_the_fixed_parts() {
    let mut canonical = history("Fix the parser", "also check the tests");
    canonical.insert(1, upserted(&"k".repeat(80_000), "repository"));
    let prompts = prompts();

    assert!(rebuild(&canonical, "summary", Some(15_000)).is_none());
    assert!(
        !minimum_replacement_fits(
            &canonical,
            None,
            system("agent system prompt"),
            &[],
            budget(Some(15_000)),
            &prompts,
        )
        .expect("the rebuild is estimated")
    );
}

#[test]
fn instructions_shrink_the_user_carry() {
    let request = format!("Fix the parser {}", "a".repeat(400_000));
    let plain = history(&request, "also check the tests");
    let mut with_instructions = plain.clone();
    let context = upserted(&"k".repeat(16_000), "repository");
    with_instructions.insert(1, context.clone());

    let without = rebuild(&plain, "summary", Some(40_000)).expect("the rebuild fits");
    let with = rebuild(&with_instructions, "summary", Some(40_000)).expect("the rebuild fits");

    let carried_without = text_tokens(&text(&without.messages[2]));
    assert_eq!(with.messages[1], context);
    let carried_with = text_tokens(&text(&with.messages[3]));
    let instructions_share = size(std::slice::from_ref(&context)) / USER_CARRY_ROOM_SHARE;
    assert!(
        carried_without - carried_with >= instructions_share - 20,
        "{carried_without} {carried_with} {instructions_share}"
    );
}

fn meta_object(value: serde_json::Value) -> MetaObject {
    MetaObject(
        value
            .as_object()
            .expect("meta must be a JSON object")
            .clone(),
    )
}

fn text_block_with_meta(text: impl Into<String>, meta: Option<MetaObject>) -> ContentBlock {
    let mut block = TextContent::new(text);
    block.meta = meta;
    rmcp::model::ContentBlock::Text(block).into()
}

fn omitted_block(text: impl Into<String>) -> ContentBlock {
    text_block_with_meta(
        text,
        Some(meta_object(serde_json::json!({ "core.omitFromCut": true }))),
    )
}

fn identity_meta() -> MetaObject {
    meta_object(serde_json::json!({
        "client.inputId": "session-1/cmd-1",
        "client_message_id": "user-1",
        "client.fromSession": { "sessionId": "starter-1", "role": "starter" },
    }))
}

fn single_cut_text(stored: &StoredMessage) -> (&TextContent, bool) {
    let Message::User {
        content, context, ..
    } = &stored.message
    else {
        panic!("expected a user message, got {stored:?}");
    };
    let [content_block] = content.as_slice() else {
        panic!("expected a single text block, got {content:?}");
    };
    let Some(block) = content_block.block().as_text() else {
        panic!("expected a single text block, got {content:?}");
    };
    (block, *context)
}

#[rstest]
#[case::regular(false)]
#[case::context(true)]
fn a_cut_carried_message_keeps_its_block_meta_and_context(#[case] context: bool) {
    let image_cost = budget(None).image_cost;
    let request = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: vec![text_block_with_meta(
            format!("Fix the parser {}", "a".repeat(4_000)),
            Some(identity_meta()),
        )],
        context,
    });

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("one carried message, got {carried:?}");
    };
    let (block, kept_context) = single_cut_text(cut);
    assert_ne!(cut.message, request.message, "the message is cut");
    assert!(block.text.starts_with("Fix the parser"), "{}", block.text);
    assert!(block.text.contains(TRUNCATION_MARKER_END), "{}", block.text);
    assert_eq!(block.meta, Some(identity_meta()));
    assert_eq!(kept_context, context);
}

#[rstest]
#[case::after_user_block(
    vec![
        text_block_with_meta(format!("Fix the parser {}", "a".repeat(4_000)), Some(identity_meta())),
        omitted_block("OMITTED_BLOCK_PAYLOAD"),
    ],
    "Fix the parser",
    None,
)]
#[case::before_user_block(
    vec![
        omitted_block("OMITTED_BLOCK_PAYLOAD"),
        text_block_with_meta(format!("Fix the parser {}", "a".repeat(4_000)), Some(identity_meta())),
    ],
    "Fix the parser",
    None,
)]
#[case::between_user_blocks(
    vec![
        text_block_with_meta("First part", Some(identity_meta())),
        omitted_block(format!("OMITTED_BLOCK_PAYLOAD {}", "x".repeat(4_000))),
        text_block_with_meta("final part", None),
    ],
    "First part",
    Some("final part"),
)]
fn a_cut_carried_message_omits_marked_blocks(
    #[case] content: Vec<ContentBlock>,
    #[case] expected_prefix: &str,
    #[case] expected_suffix: Option<&str>,
) {
    let image_cost = budget(None).image_cost;
    let request = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content,
        context: false,
    });

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("one carried message, got {carried:?}");
    };
    let (block, kept_context) = single_cut_text(cut);
    assert!(!kept_context);
    assert!(
        !block.text.contains("OMITTED_BLOCK_PAYLOAD"),
        "{}",
        block.text
    );
    assert!(block.text.starts_with(expected_prefix), "{}", block.text);
    if let Some(suffix) = expected_suffix {
        assert!(block.text.ends_with(suffix), "{}", block.text);
    }
    assert_eq!(block.meta, Some(identity_meta()));
}

#[rstest]
#[case::identity_on_second_block(
    vec![
        text_block_with_meta(format!("Prepended rewrite {}", "a".repeat(2_000)), None),
        text_block_with_meta(format!("Original request {}", "b".repeat(2_000)), Some(identity_meta())),
    ],
    Some(identity_meta()),
)]
#[case::first_seen_key_wins_across_retained_blocks(
    vec![
        text_block_with_meta(
            format!("First block {}", "a".repeat(2_000)),
            Some(meta_object(serde_json::json!({
                "shared": "from-first",
                "onlyFirst": 1,
            }))),
        ),
        omitted_block("OMITTED_BLOCK_PAYLOAD"),
        text_block_with_meta(
            format!("Second block {}", "b".repeat(2_000)),
            Some(meta_object(serde_json::json!({
                "shared": "from-second",
                "client.inputId": "session-1/cmd-2",
            }))),
        ),
    ],
    Some(meta_object(serde_json::json!({
        "shared": "from-first",
        "onlyFirst": 1,
        "client.inputId": "session-1/cmd-2",
    }))),
)]
#[case::no_retained_meta_returns_none(
    vec![
        text_block_with_meta(format!("Plain user text {}", "a".repeat(4_000)), None),
        omitted_block("OMITTED_BLOCK_PAYLOAD"),
    ],
    None,
)]
fn a_cut_carried_message_merges_retained_block_meta(
    #[case] content: Vec<ContentBlock>,
    #[case] expected_meta: Option<MetaObject>,
) {
    let image_cost = budget(None).image_cost;
    let request = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content,
        context: false,
    });

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("one carried message, got {carried:?}");
    };
    let (block, _) = single_cut_text(cut);
    assert_eq!(block.meta, expected_meta);
}

#[test]
fn a_cut_carried_message_keeps_blocks_with_omit_from_cut_false() {
    let image_cost = budget(None).image_cost;
    let kept_meta = meta_object(serde_json::json!({ "core.omitFromCut": false }));
    let request = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: vec![
            text_block_with_meta("Keep this prefix", Some(kept_meta.clone())),
            text_block_with_meta("a".repeat(4_000), None),
        ],
        context: false,
    });

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("one carried message, got {carried:?}");
    };
    let (block, _) = single_cut_text(cut);
    assert!(block.text.starts_with("Keep this prefix"), "{}", block.text);
    assert_eq!(block.meta, Some(kept_meta));
}

#[test]
fn omitted_block_overflow_still_carries_older_fitting_user_message() {
    let image_cost = budget(None).image_cost;
    let older = user("First, inspect the parser");
    let newer = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: vec![
            text_block_with_meta("Then fix the bug", Some(identity_meta())),
            omitted_block("x".repeat(4_000)),
        ],
        context: false,
    });

    let carried = collect_user_messages(
        &[older.clone(), newer],
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    assert_eq!(carried.len(), 2, "expected both messages, got {carried:?}");
    assert_eq!(carried[0], older);
    let (block, kept_context) = single_cut_text(&carried[1]);
    assert!(!kept_context);
    assert_eq!(block.text, "Then fix the bug");
    assert_eq!(block.meta, Some(identity_meta()));
}

#[test]
fn omitted_only_user_message_falls_back_to_unfiltered_blocks_and_stays_in_context() {
    let image_cost = budget(None).image_cost;
    let omitted_meta = meta_object(serde_json::json!({
        "core.omitFromCut": true,
        "client.inputId": "only-omitted",
    }));
    let omitted_only = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: vec![text_block_with_meta(
            format!("Only omitted text {}", "a".repeat(4_000)),
            Some(omitted_meta.clone()),
        )],
        context: false,
    });

    let carried = collect_user_messages(
        std::slice::from_ref(&omitted_only),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("omitted-only message must still be carried, got {carried:?}");
    };
    let (block, _) = single_cut_text(cut);
    assert!(
        block.text.starts_with("Only omitted text"),
        "{}",
        block.text
    );
    assert!(block.text.contains(TRUNCATION_MARKER_END), "{}", block.text);
    assert_eq!(block.meta, Some(omitted_meta.clone()));

    let canonical = vec![
        system("agent system prompt"),
        omitted_only,
        reply("Understood.", &[]),
    ];
    let full_size = size(&[
        canonical[0].clone(),
        canonical[1].clone(),
        canonical[2].clone(),
        prompt_message(None, ""),
    ]);
    let short_size = size(&[
        canonical[0].clone(),
        user("Only omitted text"),
        canonical[2].clone(),
        prompt_message(None, ""),
    ]);
    let threshold = short_size + (full_size - short_size) / 2;
    let fit = CompactionProjection::initial(
        &canonical,
        system("agent system prompt"),
        "",
        &[],
        budget(Some(threshold)),
        &prompts(),
    )
    .expect("projection fits");

    let CompactionProjectionFit::Fitted(projection) = fit else {
        panic!("expected fitted projection");
    };
    assert_eq!(*projection.phase(), CompactionPhase::InContext);
    let (projected_block, _) = single_cut_text(&projection.model_messages()[1]);
    assert!(
        projected_block.text.starts_with("Only omitted text"),
        "{}",
        projected_block.text
    );
    assert_eq!(projected_block.meta, Some(omitted_meta));
}

#[test]
fn image_with_omitted_block_is_not_cut_and_newest_stays_whole() {
    let image_cost = budget(None).image_cost;
    let request = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: vec![
            ContentBlock::text("Inspect this screenshot"),
            ContentBlock::image("aW1hZ2U=", "image/png"),
            omitted_block("x".repeat(4_000)),
        ],
        context: false,
    });

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    assert_eq!(carried, vec![request.clone()]);

    let history = vec![system("agent system prompt"), request, reply("Seen.", &[])];
    let fitted =
        fit_latest_user_message_to_budget(&history, &[], 64, ImageDeliveryMode::Native, image_cost)
            .expect("fit completes");
    assert_eq!(fitted, None);
}

#[rstest]
#[case::regular(false)]
#[case::context(true)]
fn fit_latest_user_message_to_budget_preserves_meta_context_and_omits_marked_blocks(
    #[case] context: bool,
) {
    let image_cost = budget(None).image_cost;
    let request = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: vec![
            text_block_with_meta(format!("Fix the parser {}", "a".repeat(4_000)), None),
            omitted_block("OMITTED_BLOCK_PAYLOAD"),
            text_block_with_meta("Keep trailing note", Some(identity_meta())),
        ],
        context,
    });
    let messages = vec![system("agent system prompt"), request, reply("Done.", &[])];
    let full_size = size(&messages);
    let short_size = size(&[
        messages[0].clone(),
        user("Fix the parser"),
        messages[2].clone(),
    ]);
    let threshold = short_size + (full_size - short_size) / 4;

    let fitted = fit_latest_user_message_to_budget(
        &messages,
        &[],
        threshold,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("fit succeeds")
    .expect("user message fits after cut");

    let (block, kept_context) = single_cut_text(&fitted[1]);
    assert_eq!(kept_context, context);
    assert!(
        !block.text.contains("OMITTED_BLOCK_PAYLOAD"),
        "{}",
        block.text
    );
    assert!(block.text.starts_with("Fix the parser"), "{}", block.text);
    assert!(block.text.ends_with("Keep trailing note"), "{}", block.text);
    assert_eq!(block.meta, Some(identity_meta()));
}

#[rstest]
#[case::two_empty_retained_blocks(vec![
    ContentBlock::text(""),
    ContentBlock::text(""),
    omitted_block(format!("Only real text {}", "a".repeat(4_000))),
])]
#[case::whitespace_only_retained_block(vec![
    ContentBlock::text("   \t  "),
    omitted_block(format!("Only real text {}", "a".repeat(4_000))),
])]
fn empty_or_whitespace_retained_blocks_fall_back_to_all_blocks(#[case] content: Vec<ContentBlock>) {
    let image_cost = budget(None).image_cost;
    let request = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content,
        context: false,
    });

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("expected one carried message, got {carried:?}");
    };
    let (block, _) = single_cut_text(cut);
    assert!(
        block.text.contains("Only real text"),
        "expected fallback to unfiltered blocks, got {:?}",
        block.text
    );
    assert!(block.text.contains(TRUNCATION_MARKER_END), "{}", block.text);
}

#[test]
fn whitespace_only_unmarked_message_keeps_existing_cut_behavior() {
    let image_cost = budget(None).image_cost;
    let request = user(" ".repeat(4_000));

    let carried = collect_user_messages(
        std::slice::from_ref(&request),
        64,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    let [cut] = carried.as_slice() else {
        panic!("expected one carried message, got {carried:?}");
    };
    let (block, _) = single_cut_text(cut);
    assert!(block.text.contains(TRUNCATION_MARKER_END), "{}", block.text);
}

#[test]
fn unmarked_multi_block_overflow_stops_carrying_older_messages() {
    let image_cost = budget(None).image_cost;
    let older = user("Older request");
    let newer = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: (0..12)
            .map(|index| ContentBlock::text(format!("p{index}")))
            .collect(),
        context: false,
    });
    let joined = StoredMessage::visible(Message::user_text(
        (0..12)
            .map(|index| format!("p{index}"))
            .collect::<Vec<_>>()
            .join("\n"),
    ));
    let whole_cost =
        estimate_user_message_tokens(&newer, ImageDeliveryMode::Native, image_cost).unwrap();
    let joined_cost =
        estimate_user_message_tokens(&joined, ImageDeliveryMode::Native, image_cost).unwrap();
    let older_cost =
        estimate_user_message_tokens(&older, ImageDeliveryMode::Native, image_cost).unwrap();
    let max_tokens = whole_cost - 1;
    assert!(
        joined_cost + older_cost <= max_tokens,
        "test setup requires joined + older ({} + {}) <= budget ({max_tokens}) < whole ({whole_cost})",
        joined_cost,
        older_cost
    );

    let carried = collect_user_messages(
        &[older, newer],
        max_tokens,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    assert_eq!(
        carried.len(),
        1,
        "unmarked overflow must stop carry, got {carried:?}"
    );
    let (block, _) = single_cut_text(&carried[0]);
    assert_eq!(block.text, text(&joined));
}

#[test]
fn omitted_only_cut_updates_remaining_budget_for_older_messages() {
    let image_cost = budget(None).image_cost;
    let oldest = user("Oldest message that exceeds remaining budget");
    let middle = user("Middle message that fits");
    let newest_plain = user("Newest short");
    let newest = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: vec![
            ContentBlock::text("Newest short"),
            omitted_block("x".repeat(4_000)),
        ],
        context: false,
    });
    let newest_cut_cost =
        estimate_user_message_tokens(&newest_plain, ImageDeliveryMode::Native, image_cost).unwrap();
    let middle_cost =
        estimate_user_message_tokens(&middle, ImageDeliveryMode::Native, image_cost).unwrap();
    let max_tokens = newest_cut_cost + middle_cost;

    let carried = collect_user_messages(
        &[oldest, middle.clone(), newest],
        max_tokens,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    assert_eq!(carried, vec![middle, newest_plain]);
}

#[test]
fn fallback_to_all_blocks_on_omitted_only_overflow_stops_carry() {
    let image_cost = budget(None).image_cost;
    let older = user("Older request");
    let newer = StoredMessage::visible(Message::User {
        unknown: Default::default(),
        content: (0..12)
            .map(|index| omitted_block(format!("o{index}")))
            .collect(),
        context: false,
    });
    let joined = StoredMessage::visible(Message::user_text(
        (0..12)
            .map(|index| format!("o{index}"))
            .collect::<Vec<_>>()
            .join("\n"),
    ));
    let whole_cost =
        estimate_user_message_tokens(&newer, ImageDeliveryMode::Native, image_cost).unwrap();
    let joined_cost =
        estimate_user_message_tokens(&joined, ImageDeliveryMode::Native, image_cost).unwrap();
    let older_cost =
        estimate_user_message_tokens(&older, ImageDeliveryMode::Native, image_cost).unwrap();
    let max_tokens = whole_cost - 1;
    assert!(
        joined_cost + older_cost <= max_tokens,
        "test setup requires joined + older ({} + {}) <= budget ({max_tokens}) < whole ({whole_cost})",
        joined_cost,
        older_cost
    );

    let carried = collect_user_messages(
        &[older, newer],
        max_tokens,
        ImageDeliveryMode::Native,
        image_cost,
    )
    .expect("the carry is collected");

    assert_eq!(
        carried.len(),
        1,
        "fallback to all blocks must stop carry, got {carried:?}"
    );
    let (block, _) = single_cut_text(&carried[0]);
    assert_eq!(block.text, text(&joined));
}

#[test]
fn a_context_message_before_a_request_goes_into_the_view_before_the_request_is_cut() {
    let request = format!("the new request {}", "f".repeat(40_000));
    let mut canonical = history("Fix the parser", "unused");
    canonical[7] = StoredMessage::injected(Message::context(vec![ContentBlock::text(
        "k".repeat(16_000),
    )]));
    canonical.push(user(request.as_str()));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 21_000)).expect("the rebuild fits");

    assert_eq!(
        reduction(&rebuilt),
        &Reduction {
            reduced_messages: 4,
            view: Some("clipped"),
            turn_message_reduced: true,
            cut_messages: 0,
        }
    );
    let [.., view, last] = rebuilt.messages.as_slice() else {
        panic!("the rebuild ends with the view and the request");
    };
    assert!(text(view).contains("kkk"), "the context goes into the view");
    assert_eq!(text(last), request, "the request stays whole");
}

/// A text attachment, as an embedded text resource of `chars` filler
/// characters between its start and its end, with metadata inside and out.
fn attachment(name: &str, chars: usize) -> ContentBlock {
    let rmcp::model::ContentBlock::Resource(mut embedded) =
        ContentBlock::resource(ResourceContents::TextResourceContents {
            uri: format!("file:///tmp/{name}.txt"),
            mime_type: Some("text/plain".to_string()),
            text: format!("{name} starts {} {name} ends", "r".repeat(chars)),
            meta: Some(meta_object(serde_json::json!({ "inner": name }))),
        })
        .into_block()
    else {
        unreachable!("a resource block");
    };
    embedded.meta = Some(meta_object(serde_json::json!({ "outer": name })));
    rmcp::model::ContentBlock::Resource(embedded).into()
}

/// The attachment `block` holds: its URI, its text and its metadata inside and out.
fn attachment_parts(
    block: &ContentBlock,
) -> (&str, &str, Option<&MetaObject>, Option<&MetaObject>) {
    let rmcp::model::ContentBlock::Resource(embedded) = block.block() else {
        panic!("an attachment stays an attachment: {block:?}");
    };
    let ResourceContents::TextResourceContents {
        uri, text, meta, ..
    } = &embedded.resource
    else {
        panic!("an attachment keeps its text: {embedded:?}");
    };
    (
        uri.as_str(),
        text.as_str(),
        meta.as_ref(),
        embedded.meta.as_ref(),
    )
}

#[rstest]
#[case::one_large(&[("report", 40_000)], &[true])]
#[case::two_large(&[("report", 40_000), ("log", 40_000)], &[true, true])]
#[case::a_large_and_a_small(&[("report", 40_000), ("notes", 200)], &[true, false])]
fn a_new_message_with_text_attachments_keeps_its_text_and_has_the_large_ones_cut(
    #[case] files: &[(&str, usize)],
    #[case] cut: &[bool],
) {
    let mut content = vec![ContentBlock::text("Summarize the attached files.")];
    content.extend(files.iter().map(|(name, chars)| attachment(name, *chars)));
    let mut canonical = history("Fix the parser", "unused");
    canonical[7] = StoredMessage::visible(Message::user(content.clone()));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;
    let threshold = size(&whole) - 25_000;

    let rebuilt = rebuild(&canonical, "summary", Some(threshold)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).cut_messages, 1);
    let Some(Message::User { content: kept, .. }) =
        rebuilt.messages.last().map(|last| &last.message)
    else {
        panic!("the rebuild ends with the cut message");
    };
    assert_eq!(kept.len(), content.len());
    assert_eq!(kept[0], content[0], "the message keeps its own text whole");
    for (((kept, sent), (name, _)), cut) in kept[1..].iter().zip(&content[1..]).zip(files).zip(cut)
    {
        let (uri, text, inner, outer) = attachment_parts(kept);
        let (_, sent_text, sent_inner, sent_outer) = attachment_parts(sent);
        assert_eq!(uri, format!("file:///tmp/{name}.txt"));
        assert_eq!((inner, outer), (sent_inner, sent_outer));
        assert!(text.starts_with(&format!("{name} starts")));
        assert!(text.ends_with(&format!("{name} ends")));
        assert_eq!(text != sent_text, *cut, "{name} is cut: {cut}");
        assert_eq!(
            text.contains(" tokens truncated here for size</system>"),
            *cut
        );
    }
    let mut next = rebuilt.messages.clone();
    next.push(user("a short steer sent after the cut ".repeat(12)));
    assert!(
        size(&next) < threshold,
        "a short steer after the cut still fits"
    );
}

#[test]
fn a_new_message_with_an_attachment_leaves_out_the_blocks_omitted_from_a_cut() {
    let hook_context = text_block_with_meta(
        "h".repeat(40_000),
        Some(meta_object(serde_json::json!({ "core.omitFromCut": true }))),
    );
    let mut canonical = history("Fix the parser", "unused");
    canonical[7] = StoredMessage::visible(Message::user(vec![
        ContentBlock::text("Summarize the attached report."),
        hook_context,
        attachment("report", 40_000),
    ]));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 25_000)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).cut_messages, 1);
    let Some(Message::User { content, .. }) = rebuilt.messages.last().map(|last| &last.message)
    else {
        panic!("the rebuild ends with the cut message");
    };
    let [first, report] = content.as_slice() else {
        panic!("the hook context is left out: {content:?}");
    };
    let rmcp::model::ContentBlock::Text(text) = first.block() else {
        panic!("the hook context is left out: {content:?}");
    };
    assert_eq!(text.text, "Summarize the attached report.");
    assert!(attachment_parts(report).1.starts_with("report starts"));
}

#[test]
fn a_new_message_whose_attachments_are_empty_is_not_left_with_them_alone() {
    let mut canonical = history("Fix the parser", "unused");
    canonical[7] = StoredMessage::visible(Message::user(vec![
        text_block_with_meta(
            "h".repeat(40_000),
            Some(meta_object(serde_json::json!({ "core.omitFromCut": true }))),
        ),
        ContentBlock::resource(ResourceContents::TextResourceContents {
            uri: "file:///tmp/empty.txt".to_string(),
            mime_type: Some("text/plain".to_string()),
            text: String::new(),
            meta: None,
        }),
    ]));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 25_000)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).cut_messages, 0);
    assert!(
        text(rebuilt.messages.last().expect("a view")).starts_with(&prompts().reduced_view_header)
    );
}

#[test]
fn a_new_message_with_an_attachment_and_an_image_goes_into_the_view() {
    let mut canonical = history("Fix the parser", "unused");
    canonical[7] = StoredMessage::visible(Message::user(vec![
        ContentBlock::text("Summarize the attached report."),
        attachment("report", 40_000),
        ContentBlock::image("aW1hZ2U=", "image/png"),
    ]));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 25_000)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).cut_messages, 0);
    assert!(
        text(rebuilt.messages.last().expect("a view")).starts_with(&prompts().reduced_view_header)
    );
}

#[rstest]
#[case::text_only(&[])]
#[case::with_a_small_attachment(&[("notes", 10)])]
fn a_short_request_whose_large_block_is_omitted_from_the_cut_is_kept_whole(
    #[case] files: &[(&str, usize)],
) {
    let mut kept = vec![ContentBlock::text("Now fix the lexer")];
    kept.extend(files.iter().map(|(name, chars)| attachment(name, *chars)));
    let mut content = kept.clone();
    content.insert(
        1,
        text_block_with_meta(
            "h".repeat(40_000),
            Some(meta_object(serde_json::json!({ "core.omitFromCut": true }))),
        ),
    );
    let mut canonical = history("Fix the parser", "unused");
    canonical[7] = StoredMessage::visible(Message::user(content));
    let whole = rebuild(&canonical, "summary", None).expect("fits").messages;

    let rebuilt =
        rebuild(&canonical, "summary", Some(size(&whole) - 25_000)).expect("the rebuild fits");

    assert_eq!(reduction(&rebuilt).cut_messages, 1);
    let Some(Message::User { content, .. }) = rebuilt.messages.last().map(|last| &last.message)
    else {
        panic!("the rebuild ends with the request");
    };
    assert_eq!(content, &kept, "only the omitted block is left out");
}

/// *Prepare*: The head of a rebuilt history, carrying one user message, then the
/// summary's message word for word as a user's message, a Runtime's context and a
/// hook's retry feedback.
/// *Do*: Find the compaction summary, with and without the head.
/// *Assert*: Only the message the head holds the summary in is the summary: not the
/// system prompt, the preamble, the carried message or any copy after it, and a copy
/// is none without the head.
#[test]
fn only_the_rebuilt_summary_message_reads_as_a_compaction_summary() {
    // Prepare
    let carried = [user("carried request")];
    let mut messages =
        rebuilt_history_head(system("agent system prompt"), &[], &carried, "the summary");
    let Message::User { content, .. } = messages[3].message.clone() else {
        panic!("the summary is a user message");
    };
    let copies = [
        StoredMessage::visible(Message::user(content.clone())),
        StoredMessage::injected(Message::context(content.clone())),
        StoredMessage::injected(Message::user(content)),
    ];
    messages.extend(copies.iter().cloned());

    // Do
    let found = compaction_summary_index(&messages);
    let found_without_head = compaction_summary_index(&copies);

    // Assert
    assert_eq!(found, Some(3));
    assert_eq!(found_without_head, None);
}

/// *Prepare*: A user's message pasting the preamble of a rebuilt history word for word,
/// then a hook's retry feedback holding the summary's message word for word.
/// *Do*: Find the compaction summary.
/// *Assert*: There is none: only a preamble Core injected opens a rebuilt history.
#[test]
fn a_pasted_preamble_opens_no_rebuilt_history() {
    // Prepare
    let head = rebuilt_history_head(system("agent system prompt"), &[], &[], "the summary");
    let [_, preamble, summary] = head.as_slice() else {
        panic!("the head holds the system prompt, the preamble and the summary");
    };
    let messages = [
        StoredMessage::visible(preamble.message.clone()),
        StoredMessage::injected(summary.message.clone()),
    ];

    // Do
    let found = compaction_summary_index(&messages);

    // Assert
    assert_eq!(found, None);
}

/// *Prepare*: A user's request, then a hook's retry feedback repeating the preamble
/// of a rebuilt history and another repeating the summary's message, word for word.
/// *Do*: Find the compaction summary.
/// *Assert*: There is none: a rebuilt history opens right after the system prompt.
#[test]
fn injected_copies_of_the_head_after_the_history_open_no_rebuilt_history() {
    // Prepare
    let head = rebuilt_history_head(system("agent system prompt"), &[], &[], "the summary");
    let [system_prompt, preamble, summary] = head.as_slice() else {
        panic!("the head holds the system prompt, the preamble and the summary");
    };
    let messages = [
        system_prompt.clone(),
        user("a request"),
        StoredMessage::injected(preamble.message.clone()),
        StoredMessage::injected(summary.message.clone()),
    ];

    // Do
    let found = compaction_summary_index(&messages);

    // Assert
    assert_eq!(found, None);
}

/// *Prepare*: A rebuilt history carrying a Turn's input, whose request the provider
/// then rejected, so a note in injected context replaced the input in place.
/// *Do*: Find the compaction summary.
/// *Assert*: It is still the summary's message, after the note.
#[test]
fn a_carried_input_replaced_by_a_rejection_note_keeps_the_summary() {
    // Prepare
    let carried = [user("an earlier request"), user("the rejected request")];
    let mut messages =
        rebuilt_history_head(system("agent system prompt"), &[], &carried, "the summary");
    messages[3] = StoredMessage::injected(Message::context(vec![ContentBlock::text(
        "The provider rejected this request.",
    )]));

    // Do
    let found = compaction_summary_index(&messages);

    // Assert
    assert_eq!(found, Some(4));
}

#[test]
fn prompt_requires_an_injected_nonempty_user_message() {
    assert!(validate_prompt(&[user("ordinary user input")]).is_err());
    assert!(validate_prompt(&[system("wrong role")]).is_err());
    assert!(validate_prompt(&[prompt_message(Some("  "), "")]).is_err());
    let prompt = prompt_message(
        Some("Mention <extra_compaction_instructions> here"),
        "keep this",
    );
    assert_eq!(
        prompt_extra_instructions(&[prompt]).unwrap().as_deref(),
        Some("keep this")
    );
}

#[test]
fn zero_reply_oversized_context_input_is_cut_in_place_preserving_metadata() {
    let mut text_block =
        TextContent::new(format!("START_MARKER {} END_MARKER", "x".repeat(40_000)));
    text_block.meta = Some(meta_object(serde_json::json!({ "origin": "child" })));
    let mut block = ContentBlock::from(rmcp::model::ContentBlock::Text(text_block));
    let mut raw_block = serde_json::to_value(CheckpointContentBlock::capture(&block)).unwrap();
    raw_block["extra_block"] = serde_json::json!(1);
    block = serde_json::from_value::<CheckpointContentBlock>(raw_block)
        .unwrap()
        .into_block();
    let mut context_input = StoredMessage::injected(Message::User {
        content: vec![block],
        context: true,
        unknown: [(String::from("extra_msg"), serde_json::json!("kept"))]
            .into_iter()
            .collect(),
    });
    context_input
        .unknown
        .insert("extra_stored".to_string(), serde_json::json!(true));
    let canonical = vec![system("agent system prompt"), context_input];
    let whole = rebuild_with_turn_input(
        &canonical,
        Some(1),
        system("agent system prompt"),
        Summary::Complete("summary"),
        None,
    )
    .expect("fits")
    .messages;
    let threshold = size(&whole) - 5_000;

    let rebuilt = rebuild_with_turn_input(
        &canonical,
        Some(1),
        system("agent system prompt"),
        Summary::Complete("summary"),
        Some(threshold),
    )
    .expect("cut in place fits");

    assert_eq!(
        reduction(&rebuilt),
        &Reduction {
            reduced_messages: 1,
            view: None,
            cut_messages: 1,
            turn_message_reduced: false,
        }
    );
    let RebuiltTurnInput::Kept(idx) = rebuilt.turn_input else {
        panic!(
            "turn_input should survive cut, got {:?}",
            rebuilt.turn_input
        );
    };
    assert_eq!(idx, rebuilt.messages.len() - 1);
    let cut = &rebuilt.messages[idx];
    assert_eq!(cut.source, StoredMessageSource::Injection);
    assert_eq!(
        cut.unknown.get("extra_stored"),
        Some(&serde_json::json!(true))
    );
    let Message::User {
        content,
        context,
        unknown,
    } = &cut.message
    else {
        panic!("expected cut user message: {cut:?}");
    };
    assert!(*context);
    assert_eq!(unknown.get("extra_msg"), Some(&serde_json::json!("kept")));
    assert_eq!(content.len(), 1);
    let saved_block = serde_json::to_value(CheckpointContentBlock::capture(&content[0])).unwrap();
    assert_eq!(saved_block["extra_block"], serde_json::json!(1));
    let rmcp::model::ContentBlock::Text(cut_text) = content[0].block() else {
        panic!("expected text block");
    };
    assert!(cut_text.text.starts_with("START_MARKER"));
    assert!(cut_text.text.ends_with("END_MARKER"));
    assert!(
        cut_text
            .text
            .contains(" tokens truncated here for size</system>")
    );
    assert_eq!(
        cut_text.meta.as_ref().and_then(|meta| meta.get("origin")),
        Some(&serde_json::json!("child"))
    );
}

#[test]
fn after_reply_oversized_context_input_cuts_in_place_after_sidecar_messages_enter_view() {
    let mut sidecar_context = StoredMessage::injected(Message::context(vec![ContentBlock::text(
        format!("SIDECAR_CTX {}", "k".repeat(16_000)),
    )]));
    sidecar_context.turn_index = Some(2);
    let mut sidecar_notification = StoredMessage::injected(Message::user_text(format!(
        "SIDECAR_NOTE {}",
        "n".repeat(16_000)
    )));
    sidecar_notification.turn_index = Some(2);
    let mut context_input = StoredMessage::injected(Message::context(vec![ContentBlock::text(
        format!("CTX_START {} CTX_END", "z".repeat(40_000)),
    )]));
    context_input.turn_index = Some(2);
    let mut canonical = history("Fix the parser", "unused");
    for stored in &mut canonical[1..7] {
        stored.turn_index = Some(1);
    }
    canonical[7] = sidecar_context;
    canonical.push(sidecar_notification);
    canonical.push(context_input);
    let turn_input_idx = canonical.len() - 1;
    let whole = rebuild_with_turn_input(
        &canonical,
        Some(turn_input_idx),
        system("agent system prompt"),
        Summary::Complete("summary"),
        None,
    )
    .expect("fits")
    .messages;
    let threshold = size(&whole) - 34_000;

    let rebuilt = rebuild_with_turn_input(
        &canonical,
        Some(turn_input_idx),
        system("agent system prompt"),
        Summary::Complete("summary"),
        Some(threshold),
    )
    .expect("cut in place fits");

    let red = reduction(&rebuilt);
    assert_eq!(red.cut_messages, 1);
    assert!(!red.turn_message_reduced);
    assert_eq!(
        rebuilt.turn_input,
        RebuiltTurnInput::Kept(rebuilt.messages.len() - 1)
    );
    let [.., view, cut] = rebuilt.messages.as_slice() else {
        panic!("expected view then cut context input");
    };
    let view_text = text(view);
    assert!(
        view_text.contains("ContextMessage: SIDECAR_CTX"),
        "sidecar context should be labelled ContextMessage in view: {view_text}"
    );
    assert!(
        view_text.contains("RuntimeNotification: SIDECAR_NOTE"),
        "sidecar notification should be labelled RuntimeNotification in view: {view_text}"
    );
    assert!(matches!(cut.message, Message::User { context: true, .. }));
    assert!(text(cut).starts_with("CTX_START"));
    assert!(text(cut).ends_with("CTX_END"));
    assert!(text(cut).contains(" tokens truncated here for size</system>"));
}

#[test]
fn reduced_view_renders_shape_labels_for_user_context_and_runtime_notification() {
    let mut canonical = history("Fix the parser", "unused");
    canonical[7] = user("u".repeat(16_000));
    canonical.push(StoredMessage::injected(Message::context(vec![
        ContentBlock::text("c".repeat(16_000)),
    ])));
    canonical.push(StoredMessage::injected(Message::user_text(
        "n".repeat(16_000),
    )));
    canonical.push(user("final request"));

    // Pick a tight threshold where clipped cannot fit all 6 reduced messages
    // alongside the final request, forcing shape level.
    let head = rebuilt_history_head(
        system("agent system prompt"),
        &[],
        &[user("Fix the parser")],
        "summary",
    );
    let mut base = head;
    base.push(user("final request"));
    let threshold = size(&base) + 120;

    let rebuilt = rebuild(&canonical, "summary", Some(threshold)).expect("fits at shape");

    let red = reduction(&rebuilt);
    assert_eq!(red.view, Some("shape"));
    let [.., view, last] = rebuilt.messages.as_slice() else {
        panic!("expected view then final request");
    };
    assert_eq!(text(last), "final request");
    let view_text = text(view);
    let lines: Vec<&str> = view_text.lines().collect();
    assert!(lines.contains(&"UserMessage"), "{view_text}");
    assert!(lines.contains(&"ContextMessage"), "{view_text}");
    assert!(lines.contains(&"RuntimeNotification"), "{view_text}");
}

#[test]
fn uncuttable_image_context_input_sets_turn_message_reduced_and_clears_turn_input() {
    let mut earlier_user = user("earlier request");
    earlier_user.turn_index = Some(1);
    let mut earlier_reply = reply("earlier answer", &[]);
    earlier_reply.turn_index = Some(1);
    let mut image_context_input = StoredMessage::injected(Message::context(vec![
        ContentBlock::text(format!("IMG_CTX {}", "x".repeat(4_000))),
        ContentBlock::image("aW1hZ2U=", "image/png"),
    ]));
    image_context_input.turn_index = Some(2);
    let canonical = vec![
        system("agent system prompt"),
        earlier_user.clone(),
        earlier_reply,
        image_context_input.clone(),
    ];
    let head = rebuilt_history_head(
        system("agent system prompt"),
        &[],
        &[earlier_user],
        "summary",
    );
    let mut with_input = head.clone();
    with_input.push(image_context_input);
    // Leave room for the summary and reduced view, but not for the image
    // context input itself, so it enters the view instead of staying verbatim.
    let threshold = size(&head) + 250;
    assert!(threshold < size(&with_input));

    let rebuilt = rebuild_with_turn_input(
        &canonical,
        Some(3),
        system("agent system prompt"),
        Summary::Complete("summary"),
        Some(threshold),
    )
    .expect("fits with reduced view");

    let red = reduction(&rebuilt);
    assert_eq!(red.cut_messages, 0);
    assert!(
        red.turn_message_reduced,
        "reducing the Turn's ContextInput into the view must set turn_message_reduced"
    );
    assert_eq!(rebuilt.turn_input, RebuiltTurnInput::Reduced);
    let view = rebuilt.messages.last().expect("view message");
    assert!(
        text(view).contains("ContextMessage: IMG_CTX"),
        "image ContextInput should render under ContextMessage in the view: {}",
        text(view)
    );
    assert!(
        text(view).contains("[Image]"),
        "image block should render as [Image] in the view: {}",
        text(view)
    );

    let mut model_context = crate::core::model_context::ModelContext::new(canonical);
    model_context
        .restore_turn_input(Some(3))
        .expect("context input is a valid turn_input");
    model_context.replace_with_compacted(rebuilt.messages, rebuilt.turn_input);
    assert_eq!(
        model_context.turn_input(),
        None,
        "RebuiltTurnInput::Reduced clears turn_input instead of falling back to carried_input"
    );
}
