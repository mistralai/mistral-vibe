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
