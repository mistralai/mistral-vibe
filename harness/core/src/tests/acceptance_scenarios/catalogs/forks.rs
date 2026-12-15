//! Catalogs and first instructions in forked and seeded child Sessions.

use super::*;

/// *Prepare*: A parent's finished Turn, exported for a child whose catalogs
/// are instructions.
/// *Do*: Give the child instructions and start its first Turn.
/// *Assert*: The child's catalogs and instructions come right after its
/// system prompt, ahead of the parent's conversation, as for any Session
/// created from history.
#[test]
fn a_seeded_child_sends_its_notes_before_the_parent_conversation() {
    // Prepare
    let mut parent = SynchronousRuntime::new(config());
    run_turn(&mut parent, "parent", "hello", "hi");
    let seed = parent.export_conversation(json!({"mode": "forked", "turns": "all"}));
    let mut child_config = catalog_config(CatalogPlacement::Instructions, &["review"]);
    child_config.task_id = "child".into();
    let mut child = SynchronousRuntime::new_with_conversation(child_config, seed);

    // Do
    child.apply(upsert("product.user", "lang: fr"), idle());
    let action = start(&mut child, "child", "report");

    // Assert
    child.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            note("product.user", "lang: fr"),
            model_user_text("hello"),
            model_assistant_text("hi"),
            model_user_text("report"),
        ],
    );
}

/// *Prepare*: Default settings, a Session created from history, given
/// instructions before its first Turn, which then finishes.
/// *Do*: Fork a child with the latest Turn and start its first Turn.
/// *Assert*: The instructions belong to the parent's first Turn, so the child
/// receives them with that Turn, as when catalogs had no setting.
#[test]
fn the_default_forks_a_seeded_parent_first_instructions_with_its_first_turn() {
    // Prepare
    let mut parent = SynchronousRuntime::new_with_history(
        config(),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    parent.apply(upsert("product.style", "terse"), idle());
    run_turn(&mut parent, "parent", "again", "ok");

    // Do
    let seed = parent.export_conversation(json!({"mode": "forked", "turns": 1}));
    let mut child_config = config();
    child_config.task_id = "child".into();
    let mut child = SynchronousRuntime::new_with_conversation(child_config, seed);
    let action = start(&mut child, "child", "report");

    // Assert
    child.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            note("product.style", "terse"),
            model_user_text("again"),
            model_assistant_text("ok"),
            model_user_text("report"),
        ],
    );
}

/// *Prepare*: Catalogs as instructions, a Session created from history, given
/// instructions before its first Turn, which then finishes.
/// *Do*: Fork a child with the latest Turn and start its first Turn.
/// *Assert*: The instructions were placed ahead of the history and belong to
/// its first Turn, so a fork that leaves that Turn out leaves them out too;
/// the child receives its own catalogs and none of the parent's.
#[test]
fn a_fork_of_fewer_turns_leaves_out_instructions_placed_before_the_history() {
    // Prepare
    let mut parent = SynchronousRuntime::new_with_history(
        catalog_config(CatalogPlacement::Instructions, &["review"]),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    parent.apply(upsert("product.style", "terse"), idle());
    run_turn(&mut parent, "parent", "again", "ok");

    // Do
    let seed = parent.export_conversation(json!({"mode": "forked", "turns": 1}));
    let mut child_config = catalog_config(CatalogPlacement::Instructions, &["deploy"]);
    child_config.task_id = "child".into();
    let mut child = SynchronousRuntime::new_with_conversation(child_config, seed);
    let action = start(&mut child, "child", "report");

    // Assert
    child.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            skills_message(&["deploy"]),
            connectors_message(true),
            model_user_text("again"),
            model_assistant_text("ok"),
            model_user_text("report"),
        ],
    );
}

/// *Prepare*: A parent with catalogs as instructions and a finished Turn.
/// *Do*: Fork a child with every Turn, its catalogs also as instructions,
/// and start its first Turn.
/// *Assert*: The child sends its own catalogs once; the parent's catalogs are
/// not copied into the conversation.
#[test]
fn a_forked_child_receives_only_its_own_catalogs() {
    // Prepare
    let mut parent =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    parent.apply(upsert("product.user", "lang: fr"), idle());
    run_turn(&mut parent, "parent", "hello", "hi");

    // Do
    let seed = parent.export_conversation(json!({"mode": "forked", "turns": "all"}));
    let mut child_config = catalog_config(CatalogPlacement::Instructions, &["review"]);
    child_config.task_id = "child".into();
    let mut child = SynchronousRuntime::new_with_conversation(child_config, seed);
    let action = start(&mut child, "child", "report");

    // Assert
    child.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            note("product.user", "lang: fr"),
            model_user_text("hello"),
            model_assistant_text("hi"),
            model_user_text("report"),
        ],
    );
}

/// *Prepare*: A parent that set instructions under a key before a finished
/// Turn, exported with every Turn into a new Session.
/// *Do*: Replace the key's text in the new Session and start a Turn, then
/// remove the key and start another.
/// *Assert*: The new Session holds the key, so the change reads as an
/// overwrite of the copied text, and the removal says it no longer applies.
#[test]
fn a_seeded_session_holds_the_copied_instructions_under_their_keys() {
    // Prepare
    let mut parent = SynchronousRuntime::new(config());
    parent.apply(upsert("product.style", "terse"), idle());
    run_turn(&mut parent, "parent", "hello", "hi");
    let seed = parent.export_conversation(json!({"mode": "forked", "turns": "all"}));
    let mut child_config = config();
    child_config.task_id = "child".into();
    let mut child = SynchronousRuntime::new_with_conversation(child_config, seed);

    // Do
    child.apply(upsert("product.style", "verbose"), idle());
    let overwritten = start(&mut child, "first", "report");

    // Assert
    child.assert_last_model_message_update(
        &overwritten,
        "replace",
        &[
            model_system(),
            note("product.style", "terse"),
            model_user_text("hello"),
            model_assistant_text("hi"),
            overwrite_note("product.style", "verbose"),
            model_user_text("report"),
        ],
    );

    // Do
    child.finish_turn_with_text("first", &overwritten, "done");
    child.apply(
        json!({"type": "instructions_delete", "key": "product.style"}),
        idle(),
    );
    let deleted = start(&mut child, "second", "again");

    // Assert
    child.assert_last_model_message_update(
        &deleted,
        "append",
        &[
            model_assistant_text("done"),
            model_context_text("Instructions `product.style` no longer apply."),
            model_user_text("again"),
        ],
    );
}

/// *Prepare*: A parent that set instructions under a key after its finished
/// Turn, exported with every Turn into a new Session, the note without its
/// Turn group, as a Runtime appends the notes set after a fork's cut.
/// *Do*: Start and finish the new Session's first Turn, then export its latest
/// Turn.
/// *Assert*: The note waited for that Turn, as on the parent: the Turn's
/// group starts with it.
#[test]
fn a_seeded_note_without_a_turn_group_waits_for_the_next_turn() {
    // Prepare
    let mut parent = SynchronousRuntime::new(config());
    run_turn(&mut parent, "parent", "hello", "hi");
    parent.apply(upsert("product.style", "terse"), idle());
    let mut seed = parent.export_conversation(json!({"mode": "forked", "turns": "all"}));
    let last = seed["messages"]
        .as_array_mut()
        .and_then(|messages| messages.last_mut())
        .and_then(Value::as_object_mut)
        .expect("the seed ends with the note");
    assert_eq!(last["instructions"]["key"], "product.style");
    last.remove("turn_index");
    last.remove("turn_id");
    let mut child_config = config();
    child_config.task_id = "child".into();
    let mut child = SynchronousRuntime::new_with_conversation(child_config, seed);

    // Do
    let action = start(&mut child, "first", "report");
    child.finish_turn_with_text("first", &action, "done");
    let latest = child.export_conversation(json!({"mode": "forked", "turns": 1}));

    // Assert
    let keys = latest["messages"]
        .as_array()
        .expect("the export lists messages")
        .iter()
        .map(|message| message["instructions"]["key"].as_str())
        .collect::<Vec<_>>();
    assert_eq!(keys, [Some("product.style"), None, None]);
}
