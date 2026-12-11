//! The instructions limit and the summary room check leave the catalogs out
//! of the Runtime instructions count.

use super::*;
use crate::core::{HarnessSettings, RestoreError};

/// *Prepare*: A finished Turn whose live skills catalog takes about 10,000
/// tokens, under the default 16,000-token instructions limit.
/// *Do*: Set about 10,000 tokens of Runtime instructions, then about 17,000.
/// *Assert*: Core admits the first, although with the catalog the live notes
/// would exceed the limit: the catalogs do not count toward it. It refuses
/// the second, which exceeds the limit on its own.
#[test]
fn the_instructions_limit_counts_only_runtime_instructions() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(large_catalog_config(10_000));
    run_turn(&mut runtime, "first", "hello", "hi");

    // Do / Assert
    runtime.apply(upsert("product.plan", &text_of_tokens(10_000)), idle());
    runtime.reject(
        upsert("product.plan", &text_of_tokens(17_000)),
        invalid_command(
            "instructions cannot be admitted: the instructions would take about \
             17033 tokens, over the limit of 16000",
        ),
    );
}

/// *Prepare*: A finished Turn without automatic compaction, a live skills
/// catalog of about 12,000 tokens and about 12,000 tokens of Runtime
/// instructions.
/// *Do*: Reconfigure to automatic compaction at 40,000 tokens.
/// *Assert*: Core accepts it: the room for a summary counts the catalogs once,
/// in the system prompt, not again as instructions.
#[test]
fn settings_count_the_catalogs_once_when_checking_room_for_a_summary() {
    // Prepare
    let config = large_catalog_config(12_000);
    let mut settings = serde_json::to_value(&config.settings).unwrap();
    let mut runtime = SynchronousRuntime::new(config);
    run_turn(&mut runtime, "first", "hello", "hi");
    runtime.apply(upsert("product.plan", &text_of_tokens(12_000)), idle());
    settings["context"]["compaction"] = json!({"mode": "automatic"});
    let facts = &mut settings["context"]["model_facts"];
    facts["compaction_threshold"] = json!(40_000);
    facts["compaction_threshold_max"] = json!(40_000);
    facts["context_window"] = json!(40_001);

    // Do / Assert
    runtime.reconfigure_settings(serde_json::from_value(settings).unwrap(), idle());
}

/// Automatic compaction at `threshold` tokens, as reconfigured settings.
fn settings_with_threshold(config: &HarnessConfig, threshold: u64) -> HarnessSettings {
    let mut settings = serde_json::to_value(&config.settings).unwrap();
    settings["context"]["compaction"] = json!({"mode": "automatic"});
    let facts = &mut settings["context"]["model_facts"];
    facts["compaction_threshold"] = json!(threshold);
    facts["compaction_threshold_max"] = json!(threshold);
    facts["context_window"] = json!(threshold + 1);
    serde_json::from_value(settings).unwrap()
}

/// *Prepare*: A finished Turn with catalogs as instructions, no skills, no
/// automatic compaction, and about 12,000 tokens of Runtime instructions.
/// *Do*: In one reconfiguration, add a skills catalog of about 12,000 tokens
/// and automatic compaction at 24,000 tokens, which the Runtime instructions
/// fit on their own but not with the catalog.
/// *Assert*: Core refuses it: the room for a summary counts the catalogs, in
/// the system prompt.
#[test]
fn settings_still_count_the_catalogs_when_checking_room_for_a_summary() {
    // Prepare
    let large = large_catalog_config(12_000);
    let settings = settings_with_threshold(&large, 24_000);
    let mut runtime = SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &[]));
    run_turn(&mut runtime, "first", "hello", "hi");
    runtime.apply(upsert("product.plan", &text_of_tokens(12_000)), idle());

    // Do / Assert
    runtime.reject(
        json!({"type": "reconfigure", "changes": [
            {"type": "capabilities", "value": {"skills": large.capabilities.skills}},
            {"type": "settings", "value": settings},
        ]}),
        invalid_configuration(
            "settings.context",
            "the Session's instructions do not fit the new settings: the instructions would \
             take about 12033 tokens and leave no room for a compaction summary under the \
             compaction threshold of 24000",
        ),
    );
}

/// *Prepare*: A finished Turn with catalogs as instructions and no skills.
/// *Do*: In one reconfiguration, add a skills catalog of about 30,000 tokens
/// and automatic compaction at 24,000 tokens.
/// *Assert*: Core refuses it on the threshold and names that setting, so a
/// Runtime can tell the user which setting to change.
#[test]
fn a_catalog_larger_than_the_threshold_refuses_the_reconfiguration() {
    // Prepare
    let large = large_catalog_config(30_000);
    let settings = settings_with_threshold(&large, 24_000);
    let mut runtime = SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &[]));
    run_turn(&mut runtime, "first", "hello", "hi");

    // Do / Assert
    runtime.reject(
        json!({"type": "reconfigure", "changes": [
            {"type": "capabilities", "value": {"skills": large.capabilities.skills}},
            {"type": "settings", "value": settings},
        ]}),
        invalid_configuration(
            "settings.context.model_facts.compaction_threshold",
            "token threshold cannot fit the generated system prompt, tool catalog, and \
             compaction prompt",
        ),
    );
}

/// *Prepare*: Catalogs as instructions, automatic compaction at 24,000
/// tokens, and a skills catalog of about 30,000 tokens.
/// *Do*: Create the Session.
/// *Assert*: Creation fails on the threshold: the compaction budget counts the
/// catalogs in the system prompt, wherever they go.
#[test]
fn a_catalog_larger_than_the_threshold_fails_session_creation() {
    // Prepare
    let mut config = large_catalog_config(30_000);
    config.settings = settings_with_threshold(&config, 24_000);

    // Do
    let Err(error) = crate::core::initial_state(config) else {
        panic!("a catalog over the threshold rejects session creation");
    };

    // Assert
    assert_eq!(
        RestoreError::from(error),
        RestoreError::InvalidConfiguration {
            field: "settings.context.model_facts.compaction_threshold",
            detail: "token threshold cannot fit the generated system prompt, tool catalog, and \
                     compaction prompt"
                .to_string(),
        }
    );
}
