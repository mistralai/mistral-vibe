//! Keeping catalog notes in sync: changes, unchanged resends, core keys,
//! ordering against Runtime context, and switching back to the system prompt.

use super::*;

/// *Prepare*: A finished Turn with one skill, catalogs as instructions.
/// *Do*: Reconfigure to another skill set, start a Turn; reconfigure to the
/// same set again, start a Turn; then remove every skill and start a Turn.
/// *Assert*: The change appends a `core.skills` overwrite note and leaves the
/// system prompt and earlier messages as they were. The unchanged set appends
/// nothing. The empty set appends the deletion note; it also removes the
/// `skill` tool and its guidance, so only then does the system prompt change.
#[test]
fn a_catalog_change_appends_a_keyed_message() {
    // Prepare
    let mut runtime =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    run_turn(&mut runtime, "first", "hello", "hi");
    let (before, _) = runtime.last_model_request();
    let before = before.to_vec();

    // Do
    replace_skills(&mut runtime, &["review", "deploy"], "first", "hi");
    let second = start(&mut runtime, "second", "deploy it");

    // Assert
    runtime.assert_last_model_message_update(
        &second,
        "append",
        &[
            model_assistant_text("hi"),
            skills_overwrite(&["review", "deploy"]),
            model_user_text("deploy it"),
        ],
    );
    let after = runtime.last_model_request().0.to_vec();
    assert_eq!(&after[..before.len()], before.as_slice());
    runtime.finish_turn_with_text("second", &second, "deployed");

    // Do
    replace_skills(&mut runtime, &["review", "deploy"], "second", "deployed");
    let third = start(&mut runtime, "third", "again");

    // Assert
    let (messages, _) = runtime.last_model_request();
    assert_eq!(messages.len(), 9);
    runtime.assert_last_model_message_update(
        &third,
        "append",
        &[model_assistant_text("deployed"), model_user_text("again")],
    );
    runtime.finish_turn_with_text("third", &third, "done");

    // Do
    replace_skills(&mut runtime, &[], "third", "done");
    let fourth = start(&mut runtime, "fourth", "plain");

    // Assert: the last skill takes the `skill` tool and its guidance with it,
    // so the system prompt changes too; the inventory no longer names `skill`.
    let deleted = model_context_text("Instructions `core.skills` no longer apply.");
    let (messages, _) = runtime.last_model_request();
    assert!(!system_text(messages).contains("## Available Skills"));
    assert_eq!(&messages[1..after.len()], &after[1..]);
    runtime.assert_last_model_message_update(
        &fourth,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            model_user_text("hello"),
            model_assistant_text("hi"),
            skills_overwrite(&["review", "deploy"]),
            model_user_text("deploy it"),
            model_assistant_text("deployed"),
            model_user_text("again"),
            model_assistant_text("done"),
            deleted,
            connectors_overwrite(false),
            model_user_text("plain"),
        ],
    );
}

/// *Prepare*: Catalogs as instructions, Runtime instructions, and a
/// finished Turn.
/// *Do*: Resend the same instructions, then send changed ones.
/// *Assert*: The unchanged catalogs append nothing; the identical resend is
/// still delivered as an overwrite, as ADR 0038 says, and so is the change.
#[test]
fn unchanged_catalogs_append_nothing_and_runtime_resends_are_delivered() {
    // Prepare
    let mut runtime =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    runtime.apply(upsert("product.user", "lang: fr"), idle());
    run_turn(&mut runtime, "first", "hello", "hi");

    // Do
    runtime.apply(upsert("product.user", "lang: fr"), idle());
    let second = start(&mut runtime, "second", "again");

    // Assert
    runtime.assert_last_model_message_update(
        &second,
        "append",
        &[
            model_assistant_text("hi"),
            overwrite_note("product.user", "lang: fr"),
            model_user_text("again"),
        ],
    );
    runtime.finish_turn_with_text("second", &second, "ok");

    // Do
    runtime.apply(upsert("product.user", "lang: en"), idle());

    // Assert
    let changed = overwrite_note("product.user", "lang: en");
    let third = start(&mut runtime, "third", "now");
    runtime.assert_last_model_message_update(
        &third,
        "append",
        &[model_assistant_text("ok"), changed, model_user_text("now")],
    );
}

/// *Prepare*: Catalogs as instructions and a finished Turn.
/// *Do*: Set and remove core keys in any letter case and with either
/// separator, then set a key that only starts like one.
/// *Assert*: Every core key is refused, and the look-alike without a
/// separator is not.
#[test]
fn core_keys_are_refused_in_any_case_and_separator() {
    // Prepare
    let mut runtime =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    run_turn(&mut runtime, "first", "hello", "hi");
    let refused = invalid_command(
        "instructions keys starting with 'core.' or 'core:', in any letter case, \
         are reserved for the harness",
    );

    // Do / Assert
    for key in ["core.skills", "Core.skills", "CORE:skills", "core:x"] {
        runtime.reject(upsert(key, "forged"), refused.clone());
        runtime.reject(
            json!({"type": "instructions_delete", "key": key}),
            refused.clone(),
        );
    }
    runtime.apply(upsert("corex.skills", "allowed"), idle());
}

/// *Prepare*: Catalogs as instructions, Runtime instructions and a finished
/// Turn.
/// *Do*: Reconfigure the skills, then send a context message; in a second
/// Session, reconfigure the skills, then delete the live Runtime key. Start a
/// Turn in each.
/// *Assert*: The `core.skills` overwrite note comes before the Runtime note,
/// since Core syncs the catalogs before it adds the context.
#[test]
fn a_catalog_change_comes_before_runtime_context_sent_after_it() {
    let runtime_notes = [
        (context_message("ctx"), model_context_text("ctx")),
        (
            json!({"type": "instructions_delete", "key": "product.user"}),
            model_context_text("Instructions `product.user` no longer apply."),
        ),
    ];
    for (command, runtime_note) in runtime_notes {
        // Prepare
        let mut runtime =
            SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
        runtime.apply(upsert("product.user", "lang: fr"), idle());
        run_turn(&mut runtime, "first", "hello", "hi");

        // Do
        replace_skills(&mut runtime, &["review", "deploy"], "first", "hi");
        runtime.apply(command, idle());
        let second = start(&mut runtime, "second", "now");

        // Assert
        runtime.assert_last_model_message_update(
            &second,
            "append",
            &[
                model_assistant_text("hi"),
                skills_overwrite(&["review", "deploy"]),
                runtime_note,
                model_user_text("now"),
            ],
        );
    }
}

/// *Prepare*: A finished Turn with catalogs as instructions.
/// *Do*: Reconfigure catalogs back to the system prompt and start a Turn.
/// *Assert*: The system prompt ends with the catalogs again, and a removal
/// note for each catalog key comes before the new message, so no catalog is
/// sent twice as live instructions.
#[test]
fn switching_back_to_the_system_prompt_removes_the_catalog_notes() {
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
    let action = start(&mut runtime, "second", "now");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            model_user_text("hello"),
            model_assistant_text("hi"),
            model_context_text("Instructions `core.skills` no longer apply."),
            model_context_text("Instructions `core.connectors` no longer apply."),
            model_user_text("now"),
        ],
    );
    assert!(
        system_text(runtime.last_model_request().0).ends_with(&system_prompt_tail(&["review"]))
    );
}

/// *Prepare*: A finished Turn with the catalogs in the system prompt.
/// *Do*: Reconfigure catalogs to instructions and start a Turn.
/// *Assert*: The system prompt loses the catalogs, and each catalog is
/// appended as instructions before the new message, after the history.
#[test]
fn switching_to_instructions_moves_the_catalogs_into_notes() {
    // Prepare
    let config = catalog_config(CatalogPlacement::SystemPrompt, &["review"]);
    let mut settings = config.settings.clone();
    settings.context.catalogs = CatalogPlacement::Instructions;
    let mut runtime = SynchronousRuntime::new(config);
    run_turn(&mut runtime, "first", "hello", "hi");

    // Do
    runtime.reconfigure_settings(
        settings,
        completed("first", vec![json!({"type": "text", "text": "hi"})]),
    );
    let action = start(&mut runtime, "second", "now");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            model_user_text("hello"),
            model_assistant_text("hi"),
            skills_message(&["review"]),
            connectors_message(true),
            model_user_text("now"),
        ],
    );
    let system = system_text(runtime.last_model_request().0);
    assert!(!system.contains(&skills_catalog(&["review"])));
    assert!(!system.contains(&connectors_text(true)));
}

/// *Prepare*: A new Session with catalogs as instructions.
/// *Do*: Reject an empty queued `context_input`, then start Turn 1 with a
/// non-empty queued `context_input`.
/// *Assert*: The rejected empty input leaves no catalog notes behind; the
/// accepted queued `context_input` syncs `core.skills` and `core.connectors`
/// before the context input while keeping them out of `messages[0]`.
#[test]
fn a_queued_context_input_turn_syncs_catalog_notes_from_idle() {
    // Prepare
    let mut runtime =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));

    // Do: empty queued context_input with nothing waiting must reject without syncing notes.
    runtime.reject(
        json!({
            "type": "context_input",
            "turn_id": "turn-empty",
            "mode": "queue",
        }),
        json!({
            "code": "invalid_command",
            "error": {
                "code": "invalid_command",
                "message": "context input without content needs notifications or context waiting for the turn",
                "retryable": false,
                "details": null,
            },
        }),
    );

    // Do: queued context_input with content starts Turn 1 and syncs catalogs first.
    let completion = runtime
        .apply(
            json!({
                "type": "context_input",
                "turn_id": "turn-ctx",
                "mode": "queue",
                "content": [{"type": "text", "text": "CI failed on main"}],
            }),
            running("turn-ctx").dispatch(llm_call(0)).observe(json!({
                "type": "turn_started",
                "turn_id": "turn-ctx",
                "content": [{"type": "text", "text": "CI failed on main"}],
                "input_kind": "context",
            })),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            model_context_text("CI failed on main"),
        ],
    );
    let system = system_text(runtime.last_model_request().0);
    assert!(!system.contains(&skills_catalog(&["review"])));
    assert!(!system.contains(&connectors_text(true)));
}

/// *Prepare*: A finished Turn with catalogs as instructions.
/// *Do*: Reconfigure catalogs back to the system prompt, admit a notification,
/// and start Turn 2 via an empty queued `context_input` (matching process-end wake).
/// *Assert*: Core withdraws the `core.*` catalog notes before starting Turn 2 so
/// the catalogs are not duplicated across `messages[0]` and User instructions.
#[test]
fn switching_catalog_placement_before_a_notification_context_input_syncs_notes() {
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
    let notice = json!({
        "type": "notification",
        "notification": {
            "id": "proc-1",
            "source": {
                "type": "background_process",
                "process_id": "proc-1",
                "status": "completed",
                "exit_code": 0,
            },
            "level": "info",
            "message": "Build finished",
            "content": [],
        },
    });
    runtime.apply(
        notice.clone(),
        completed("first", vec![json!({"type": "text", "text": "hi"})]).observe(json!({
            "type": "notification_received",
            "notification": observed_notification(&notice),
        })),
    );
    let completion = runtime
        .apply(
            json!({
                "type": "context_input",
                "turn_id": "second",
                "mode": "queue",
            }),
            running("second")
                .dispatch(llm_call(0))
                .observe(json!({
                    "type": "turn_started",
                    "turn_id": "second",
                    "content": [],
                    "input_kind": "context",
                }))
                .observe(notification_delivered(
                    "second",
                    observed_notification(&notice),
                )),
        )
        .only_action();

    // Assert
    runtime.assert_last_model_message_update(
        &completion,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            model_user_text("hello"),
            model_assistant_text("hi"),
            model_notifications(&[&notice]),
            model_context_text("Instructions `core.skills` no longer apply."),
            model_context_text("Instructions `core.connectors` no longer apply."),
        ],
    );
    assert!(
        system_text(runtime.last_model_request().0).ends_with(&system_prompt_tail(&["review"]))
    );
}
