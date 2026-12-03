//! Catalogs across compaction and checkpoint restores.

use super::*;

/// *Prepare*: Two finished Turns with catalogs as instructions, the
/// catalog changed between them.
/// *Do*: Compact manually, then start a Turn.
/// *Assert*: Only the newest catalogs are carried, right after the system
/// prompt.
#[test]
fn compaction_carries_the_newest_catalog() {
    // Prepare
    let mut runtime =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    run_turn(&mut runtime, "first", "hello", "hi");
    replace_skills(&mut runtime, &["deploy"], "first", "hi");
    run_turn(&mut runtime, "second", "deploy it", "deployed");

    // Do
    compact_idle(&mut runtime, "said hi, deployed");
    let next = start(&mut runtime, "third", "what next?");

    // Assert
    runtime.assert_last_model_message_update(
        &next,
        "replace",
        &[
            model_system(),
            connectors_message(true),
            skills_message(&["deploy"]),
            model_user_text(PREAMBLE),
            model_user_text("hello"),
            model_user_text("deploy it"),
            model_user_text(
                "</previous_user_messages>\n\nHere is a summary of what has happened so far:\n\n<compaction_summary>\nsaid hi, deployed\n</compaction_summary>",
            ),
            model_assistant_text("deployed"),
            model_user_text("what next?"),
        ],
    );
}

/// *Prepare*: A finished Turn with catalogs as instructions.
/// *Do*: Restore the checkpoint with the same skills, start a Turn; then
/// restore it with other skills and start a Turn.
/// *Assert*: The same skills append nothing. Other skills append a newer
/// catalog message before the new user message, and the system prompt is
/// unchanged.
#[test]
fn a_restore_appends_only_changed_catalogs() {
    // Prepare
    let mut runtime =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    run_turn(&mut runtime, "first", "hello", "hi");
    let (before, _) = runtime.last_model_request();
    let system = before[0].clone();

    // Do
    runtime.restart_from_checkpoint();
    let same = start(&mut runtime, "second", "again");

    // Assert
    runtime.assert_last_model_message_update(
        &same,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            model_user_text("hello"),
            model_assistant_text("hi"),
            model_user_text("again"),
        ],
    );

    // Do
    runtime.finish_turn_with_text("second", &same, "ok");
    runtime.restart_from_checkpoint_with_config(catalog_config(
        CatalogPlacement::Instructions,
        &["deploy"],
    ));
    let moved = start(&mut runtime, "third", "now");

    // Assert
    runtime.assert_last_model_message_update(
        &moved,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            model_user_text("hello"),
            model_assistant_text("hi"),
            model_user_text("again"),
            model_assistant_text("ok"),
            skills_overwrite(&["deploy"]),
            model_user_text("now"),
        ],
    );
    assert_eq!(runtime.last_model_request().0[0], system);
}

/// *Prepare*: A Session created from history, catalogs as instructions,
/// given instructions before its first Turn, then restored from its
/// checkpoint.
/// *Do*: Set instructions under a second key and start a Turn.
/// *Assert*: The restored Session has still run no Turn, so the second note
/// joins the first ones ahead of the history, as without the restore.
#[test]
fn a_session_restored_before_its_first_turn_keeps_its_notes_before_the_history() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        catalog_config(CatalogPlacement::Instructions, &["review"]),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    runtime.apply(upsert("product.user", "lang: fr"), idle());
    runtime.restart_from_checkpoint();

    // Do
    runtime.apply(upsert("product.project", "Atlas"), idle());
    let action = start(&mut runtime, "first", "now");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            note("product.user", "lang: fr"),
            note("product.project", "Atlas"),
            model_user_text("hello"),
            model_assistant_text("hi"),
            model_user_text("now"),
        ],
    );
}

/// Compacts the idle Session.
fn compact_idle(runtime: &mut SynchronousRuntime, summary: &str) {
    let action = runtime
        .apply(
            json!({"type": "compact", "extra_instructions": ""}),
            compacting("manual").dispatch(compaction_call("manual", 0, 1)),
        )
        .only_action();
    runtime.apply(
        text_completion(&action, &format!("<summary>{summary}</summary>")),
        idle().observe(json!({
            "type": "context_compacted",
            "turn_id": null,
            "action_id": action_id(&action),
            "compaction_id": action["compaction_id"],
            "attempt": action["attempt"],
            "trigger": "manual",
            "summary": summary,
            "usage": {"input_tokens": 0, "output_tokens": 20, "total_tokens": 20, "cached_input_tokens": 0, "cache_write_tokens": 0, "reasoning_tokens": 0},
        })),
    );
}

/// *Prepare*: A finished Turn with catalogs as instructions.
/// *Do*: Reconfigure the skills, compact before any Turn, then start a Turn.
/// *Assert*: Compaction carries the new skills catalog right after the system
/// prompt, and the Turn appends no catalog note after the compacted prefix.
#[test]
fn an_idle_compaction_carries_the_reconfigured_catalog() {
    // Prepare
    let mut runtime =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    run_turn(&mut runtime, "first", "hello", "hi");

    // Do
    replace_skills(&mut runtime, &["review", "deploy"], "first", "hi");
    compact_idle(&mut runtime, "said hi");
    let next = start(&mut runtime, "second", "what next?");

    // Assert
    runtime.assert_last_model_message_update(
        &next,
        "replace",
        &[
            model_system(),
            connectors_message(true),
            skills_message(&["review", "deploy"]),
            model_user_text(PREAMBLE),
            model_user_text("hello"),
            model_user_text(
                "</previous_user_messages>\n\nHere is a summary of what has happened so far:\n\n<compaction_summary>\nsaid hi\n</compaction_summary>",
            ),
            model_assistant_text("hi"),
            model_user_text("what next?"),
        ],
    );
}

/// *Prepare*: A finished Turn with catalogs as instructions.
/// *Do*: Reconfigure catalogs back to the system prompt, compact before any
/// Turn, then start a Turn.
/// *Assert*: Compaction carries no catalog note, and the catalogs are only in
/// the system prompt.
#[test]
fn an_idle_compaction_after_switching_to_the_system_prompt_carries_no_catalog_note() {
    // Prepare
    let config = catalog_config(CatalogPlacement::Instructions, &["review"]);
    let mut settings = config.settings.clone();
    settings.context.catalogs = CatalogPlacement::SystemPrompt;
    let mut runtime = SynchronousRuntime::new(config);
    run_turn(&mut runtime, "first", "hello", "hi");

    // Do
    runtime.reconfigure_settings(
        settings,
        completed("first", vec![json!({"type": "text", "text": "hi"})]),
    );
    compact_idle(&mut runtime, "said hi");
    let next = start(&mut runtime, "second", "what next?");

    // Assert
    runtime.assert_last_model_message_update(
        &next,
        "replace",
        &[
            model_system(),
            model_user_text(PREAMBLE),
            model_user_text("hello"),
            model_user_text(
                "</previous_user_messages>\n\nHere is a summary of what has happened so far:\n\n<compaction_summary>\nsaid hi\n</compaction_summary>",
            ),
            model_assistant_text("hi"),
            model_user_text("what next?"),
        ],
    );
    assert!(
        system_text(runtime.last_model_request().0).ends_with(&system_prompt_tail(&["review"]))
    );
}
