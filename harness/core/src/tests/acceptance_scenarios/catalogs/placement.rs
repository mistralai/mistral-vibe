//! Where the first catalogs and instructions go: ahead of a seeded history as
//! instructions, and unchanged under the default `system_prompt` placement.

use super::*;
use crate::core::testing::message_text;

/// *Prepare*: The same skills, with and without the setting left at its
/// default.
/// *Do*: Start a Turn in each Session.
/// *Assert*: The default sends the catalogs at the end of the system prompt,
/// the connector inventory last, and no catalog message, byte for byte the
/// request of a configuration without the setting.
#[test]
fn the_default_keeps_the_catalogs_in_the_system_prompt() {
    // Prepare
    let default = catalog_config(CatalogPlacement::SystemPrompt, &["review"]);
    let mut omitted = serde_json::to_value(&default).unwrap();
    omitted["settings"]["context"]
        .as_object_mut()
        .unwrap()
        .remove("catalogs");
    let mut with_default = SynchronousRuntime::new(default.clone());
    let mut without = SynchronousRuntime::new(serde_json::from_value(omitted).unwrap());

    // Do
    start(&mut with_default, "turn", "hello");
    start(&mut without, "turn", "hello");

    // Assert
    assert!(
        serde_json::to_value(&default.settings).unwrap()["context"]
            .get("catalogs")
            .is_none()
    );
    let (messages, tools) = with_default.last_model_request();
    assert_eq!((messages, tools), without.last_model_request());
    assert_eq!(messages.len(), 2);
    assert!(system_text(messages).ends_with(&system_prompt_tail(&["review"])));
    assert!(tools.iter().any(|tool| {
        tool["description"]
            .as_str()
            .is_some_and(|text| text.contains("listed in your system prompt"))
    }));
}

/// *Prepare*: Two users of the same product with the same skills, knowledge
/// folder and plugin, and different connectors, catalogs in the system prompt.
/// *Do*: Start a Turn for each.
/// *Assert*: Their system prompts are identical up to the end of the plugins
/// catalog and differ only in the connector inventory that ends them, so the
/// second request reuses the first one's prompt cache up to there.
#[test]
fn users_with_different_connectors_share_the_system_prompt_up_to_the_connector_inventory() {
    // Prepare
    let with_connector = |name: &str| {
        let mut config = catalog_config(CatalogPlacement::SystemPrompt, &["review"]);
        config.capabilities.tool_groups = serde_json::from_value(json!([{
            "name": name,
            "description": format!("{name} tools"),
            "tools": [{
                "name": "search",
                "description": format!("Search {name}"),
                "input_schema": {"type": "object"},
                "exposure": "programmatic",
            }],
        }]))
        .unwrap();
        config.capabilities.knowledge_folders = serde_json::from_value(json!([{
            "name": "atlas",
            "description": "Atlas notes.",
            "path": "/knowledge/atlas/KNOWLEDGE.md",
            "access": "read_only",
        }]))
        .unwrap();
        config.plugins = serde_json::from_value(json!([{
            "name": "briefing",
            "description": "Daily briefing.",
            "path": "/plugins/briefing",
        }]))
        .unwrap();
        config
    };
    let mut ada = SynchronousRuntime::new(with_connector("github"));
    let mut grace = SynchronousRuntime::new(with_connector("linear"));

    // Do
    start(&mut ada, "turn", "hello");
    start(&mut grace, "turn", "hello");

    // Assert
    let split = |runtime: &SynchronousRuntime| {
        let system = system_text(runtime.last_model_request().0);
        let (shared, inventory) = system
            .rsplit_once(
                "

### Searchable connector groups

",
            )
            .expect("the connector inventory ends the system prompt");
        (shared.to_string(), inventory.to_string())
    };
    let (ada_shared, ada_inventory) = split(&ada);
    let (grace_shared, grace_inventory) = split(&grace);
    assert_eq!(ada_shared, grace_shared);
    assert!(ada_shared.ends_with("</available-plugins>"));
    assert!(ada_inventory.contains("- github") && !ada_inventory.contains("- linear"));
    assert!(grace_inventory.contains("- linear") && !grace_inventory.contains("- github"));
}

/// *Prepare*: Two users of the same product with different skills, catalogs
/// as instructions.
/// *Do*: Start a Turn for each.
/// *Assert*: Their system prompts and tools are identical; each request holds
/// the user's catalog as keyed instructions before the user message.
#[test]
fn users_with_different_catalogs_share_the_system_prompt_and_tools() {
    // Prepare
    let mut ada =
        SynchronousRuntime::new(catalog_config(CatalogPlacement::Instructions, &["review"]));
    let mut grace = SynchronousRuntime::new(catalog_config(
        CatalogPlacement::Instructions,
        &["deploy", "audit"],
    ));

    // Do
    let ada_action = start(&mut ada, "turn", "hello");
    let grace_action = start(&mut grace, "turn", "hello");

    // Assert
    ada.assert_last_model_message_update(
        &ada_action,
        "replace",
        &[
            model_system(),
            skills_message(&["review"]),
            connectors_message(true),
            model_user_text("hello"),
        ],
    );
    grace.assert_last_model_message_update(
        &grace_action,
        "replace",
        &[
            model_system(),
            skills_message(&["deploy", "audit"]),
            connectors_message(true),
            model_user_text("hello"),
        ],
    );
    let (ada_messages, ada_tools) = ada.last_model_request();
    let (grace_messages, grace_tools) = grace.last_model_request();
    assert_eq!(ada_messages[0], grace_messages[0]);
    assert_eq!(ada_tools, grace_tools);
    assert!(!system_text(ada_messages).contains("<name>review</name>"));
    assert!(ada_tools.iter().any(|tool| {
        tool["description"]
            .as_str()
            .is_some_and(|text| text.contains("listed in `<available-skills>`"))
    }));
}

/// *Prepare*: A product that rebuilds a Session from its stored history for
/// every user message, without the notes, with catalogs as instructions
/// and its own instructions.
/// *Do*: Send three messages, each in a new Session seeded with the previous
/// history and given the same instructions before its Turn.
/// *Assert*: Each request holds the system prompt, the notes, the seeded
/// history and the new message, so it extends the previous request up to its
/// user message and the prompt cache carries over.
#[test]
fn a_seeded_session_sends_its_first_instructions_before_the_history() {
    // Prepare
    let notes = [
        skills_message(&["review"]),
        connectors_message(true),
        note("product.user", "lang: fr"),
    ];
    let mut history = Vec::new();
    let mut previous: Option<Vec<Value>> = None;

    for (index, (text, answer)) in [("hello", "hi"), ("deploy it", "deployed"), ("now?", "done")]
        .into_iter()
        .enumerate()
    {
        // Do
        let mut runtime = SynchronousRuntime::new_with_history(
            catalog_config(CatalogPlacement::Instructions, &["review"]),
            history.clone(),
        );
        runtime.apply(upsert("product.user", "lang: fr"), idle());
        let turn_id = format!("turn-{index}");
        let action = start(&mut runtime, &turn_id, text);

        // Assert
        let mut expected = vec![model_system()];
        expected.extend(notes.iter().cloned());
        for message in &history {
            expected.push(match message {
                Message::User { .. } => model_user_text(&message_text(message)),
                _ => model_assistant_text(&message_text(message)),
            });
        }
        expected.push(model_user_text(text));
        runtime.assert_last_model_message_update(&action, "replace", &expected);
        let messages = runtime.last_model_request().0.to_vec();
        assert_eq!(messages.len(), expected.len());
        if let Some(previous) = previous {
            assert_eq!(&messages[..previous.len()], previous.as_slice());
        }
        previous = Some(messages);
        history.push(Message::user_text(text));
        history.push(assistant_text(answer));
    }
}

/// *Prepare*: A Session seeded with a finished Turn whose instructions were
/// placed before the history, then a Turn.
/// *Do*: Change the instructions and start a Turn.
/// *Assert*: The change is appended before the new message.
#[test]
fn a_change_to_live_instructions_still_appends() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        catalog_config(CatalogPlacement::Instructions, &["review"]),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    runtime.apply(upsert("product.user", "lang: fr"), idle());
    run_turn(&mut runtime, "first", "again", "ok");

    // Do
    runtime.apply(upsert("product.user", "lang: en"), idle());
    let second = start(&mut runtime, "second", "now");

    // Assert
    runtime.assert_last_model_message_update(
        &second,
        "append",
        &[
            model_assistant_text("ok"),
            overwrite_note("product.user", "lang: en"),
            model_user_text("now"),
        ],
    );
    assert_eq!(
        runtime.last_model_request().0[3],
        note("product.user", "lang: fr")
    );
}

/// *Prepare*: Default settings, a context message, then instructions, all
/// before the Session's first Turn.
/// *Do*: Start the Turn.
/// *Assert*: Both come before the Turn's input in the order they arrived,
/// as when catalogs had no setting.
#[test]
fn the_default_keeps_first_instructions_in_arrival_order() {
    // Prepare
    let mut runtime = SynchronousRuntime::new(config());
    runtime.apply(context_message("ctx A"), idle());
    runtime.apply(upsert("product.style", "terse"), idle());

    // Do
    let action = start(&mut runtime, "turn", "go");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            model_context_text("ctx A"),
            note("product.style", "terse"),
            model_user_text("go"),
        ],
    );
}

/// *Prepare*: Default settings, a Session created from history, given
/// instructions before its first Turn.
/// *Do*: Start the Turn.
/// *Assert*: The instructions follow the history, right before the Turn's
/// input, as when catalogs had no setting.
#[test]
fn the_default_sends_a_seeded_session_first_instructions_after_the_history() {
    // Prepare
    let mut runtime = SynchronousRuntime::new_with_history(
        config(),
        vec![Message::user_text("hello"), assistant_text("hi")],
    );
    runtime.apply(upsert("product.style", "terse"), idle());

    // Do
    let action = start(&mut runtime, "turn", "again");

    // Assert
    runtime.assert_last_model_message_update(
        &action,
        "replace",
        &[
            model_system(),
            model_user_text("hello"),
            model_assistant_text("hi"),
            note("product.style", "terse"),
            model_user_text("again"),
        ],
    );
}
