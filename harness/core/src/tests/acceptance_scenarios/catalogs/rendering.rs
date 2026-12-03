//! How knowledge folders and plugins render as catalog notes.

use super::*;

/// *Prepare*: Catalogs as instructions, with a knowledge folder and a plugin.
/// *Do*: Start a Turn.
/// *Assert*: Each catalog is its own note, in the system prompt's order, and
/// the system prompt holds neither.
#[test]
fn knowledge_folders_and_plugins_are_sent_as_instructions() {
    // Prepare
    let mut config = catalog_config(CatalogPlacement::Instructions, &[]);
    config.capabilities.knowledge_folders = serde_json::from_value(json!([{
        "name": "atlas",
        "description": "Atlas notes.",
        "path": "/knowledge/atlas/KNOWLEDGE.md",
        "access": "read_only",
    }]))
    .expect("knowledge folders deserialize");
    config.plugins = serde_json::from_value(json!([{
        "name": "briefing",
        "description": "Daily briefing.",
        "path": "/plugins/briefing",
    }]))
    .expect("plugins deserialize");
    let mut runtime = SynchronousRuntime::new(config);

    // Do
    start(&mut runtime, "turn", "hello");

    // Assert
    let (messages, _) = runtime.last_model_request();
    let keys = messages
        .iter()
        .filter_map(|message| {
            let text = message["content"][0]["text"].as_str()?;
            let key = text
                .strip_prefix("<Instructions key=\"")?
                .split('"')
                .next()?;
            Some((key, text))
        })
        .collect::<Vec<_>>();
    assert_eq!(
        keys.iter().map(|(key, _)| *key).collect::<Vec<_>>(),
        ["core.knowledge_folders", "core.plugins", "core.connectors"]
    );
    assert!(keys[0].1.contains("<name>atlas</name>"));
    assert!(keys[1].1.contains("<name>briefing</name>"));
    let system = system_text(messages);
    assert!(!system.contains("atlas") && !system.contains("briefing"));
}

/// *Prepare*: Programmatic tools with no listed group and an inventory
/// template that renders whitespace, once with the default placement and once
/// with catalogs as instructions; and a template that renders nothing.
/// *Do*: Start a Turn in each Session.
/// *Assert*: The default system prompt is the one the empty inventory gives,
/// and the instructions Session sends no `core.connectors` note.
#[test]
fn a_blank_inventory_is_left_out() {
    // Prepare
    let blank_inventory = |placement: CatalogPlacement, template: &str| {
        let mut config = catalog_config(placement, &[]);
        config.settings.tools.file_system = serde_json::from_value(json!({"mode": "disabled"}))
            .expect("file system settings deserialize");
        config.settings.tools.command_environment =
            crate::core::testing::CommandEnvironment::Disabled;
        config.settings.tools.bash_timeout = None;
        config.settings.tools.programmatic = serde_json::from_value(json!({
            "sleep": "disabled",
            "max_effects": 128,
            "max_operations": 1024,
            "max_elapsed_ms": 60_000,
            "max_sleep_ms": 30_000,
        }))
        .expect("programmatic settings deserialize");
        config.settings.prompts.programs.tool_groups = template.to_string();
        SynchronousRuntime::new(config)
    };
    let mut blank = blank_inventory(CatalogPlacement::SystemPrompt, "{groups}\n");
    let mut empty = blank_inventory(CatalogPlacement::SystemPrompt, "{groups}");
    let mut instructions = blank_inventory(CatalogPlacement::Instructions, "{groups}\n");

    // Do
    start(&mut blank, "turn", "hello");
    start(&mut empty, "turn", "hello");
    start(&mut instructions, "turn", "hello");

    // Assert
    assert_eq!(
        system_text(blank.last_model_request().0),
        system_text(empty.last_model_request().0)
    );
    assert!(!system_text(blank.last_model_request().0).ends_with('\n'));
    let (messages, _) = instructions.last_model_request();
    assert_eq!(messages.len(), 2);
    assert_eq!(messages[1], model_user_text("hello"));
}
