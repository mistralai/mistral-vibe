//! Catalog placement when a pre-agent Hook continues the Turn.

use super::*;

/// *Prepare*: A Session created from history, catalogs as instructions, a
/// pre-agent Hook, and no instructions sent while idle.
/// *Do*: Start a Turn and let the Hook continue it.
/// *Assert*: The catalogs come right after the system prompt, ahead of the
/// history, as without the Hook.
#[test]
fn a_pre_agent_hook_keeps_the_first_catalogs_ahead_of_the_history() {
    // Prepare
    let mut config = catalog_config(CatalogPlacement::Instructions, &["review"]);
    config.capabilities.hook_bindings = serde_json::from_value(json!([{
        "id": "review-hook",
        "point": "pre_agent_turn",
        "order": 0,
        "selector": {"type": "always"},
    }]))
    .expect("pre-agent hook config deserializes");
    let mut runtime = SynchronousRuntime::new_with_history(
        config,
        vec![Message::user_text("hello"), assistant_text("hi")],
    );

    // Do
    let hook = runtime
        .apply(
            user_message("turn", "now", "queue"),
            running("turn")
                .dispatch(hook_call(
                    "pre_agent_turn",
                    &["review-hook"],
                    json!({"user_content": [{"type": "text", "text": "now"}]}),
                ))
                .observe(turn_started("turn", "now")),
        )
        .only_action();
    let action = runtime
        .apply(
            hook_completed(
                &hook,
                "pre_agent_turn",
                json!({"type": "continue", "user_content": [{"type": "text", "text": "now"}]}),
            ),
            running("turn")
                .observe(turn_input_settled_committed("turn", "now"))
                .dispatch(llm_call(0)),
        )
        .only_action();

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
            model_user_text("now"),
        ],
    );
}
