//! The `/status` "Model & Provider" section renderer and read fallback.

use serde_json::json;

use vibe_rs::commands::provider_auth::{attach, literal, render_provider_auth_section};

fn view(model: &str, provider: &str, api_base: Option<&str>) -> serde_json::Value {
    let mut view = json!({
        "modelDisplayName": model,
        "providerName": provider,
    });
    if let Some(base) = api_base {
        view["apiBase"] = json!(base);
    }
    view
}

#[test]
fn renders_model_provider_and_api_base() {
    let text = render_provider_auth_section(&view(
        "Claude Sonnet",
        "anthropic",
        Some("https://api.anthropic.com/v1"),
    ));
    assert_eq!(
        text,
        "## Model & Provider\n\n\
         - **Model**: Claude Sonnet\n\
         - **Provider**: anthropic\n\
         - **API base**: https\\://api\\.anthropic\\.com/v1"
    );
}

#[test]
fn invalid_api_base_without_displayable_value() {
    let text = render_provider_auth_section(&view("Claude Sonnet", "anthropic", None));
    assert!(text.contains("- **API base**: Invalid API URL"));
}

#[test]
fn dynamic_values_render_literally_not_as_markup() {
    let text = render_provider_auth_section(&view(
        "Model [bold]",
        "not-a-tag",
        Some("https://api.example.com/v1"),
    ));
    assert!(text.contains("- **Model**: Model \\[bold\\]"));
    assert!(text.contains("- **Provider**: not-a-tag"));
}

#[test]
fn strikethrough_pairs_render_literally() {
    let text = render_provider_auth_section(&view("Model ~~x~~", "anthropic", None));
    assert!(text.contains("- **Model**: Model \\~\\~x\\~\\~"));
}

#[test]
fn control_characters_render_as_one_line_and_a_space() {
    // A newline must not start a new markdown line; U+0085 (C1) is a control
    // character too and must not survive into the rendered line.
    let injected = render_provider_auth_section(&view("Bad\n- **injected**", "anthropic", None));
    assert!(injected.contains("- **Model**: Bad - \\*\\*injected\\*\\*"));
    assert!(!injected.contains("\n- **injected**"));

    let nel = render_provider_auth_section(&view("Bad\u{85}Name", "anthropic", None));
    assert!(nel.contains("- **Model**: Bad Name"));
}

#[test]
fn escaped_values_leave_nothing_to_structure() {
    // The escaper's safety depends on the parser's feature set, so this pins
    // the parser the UI renders with: a value carrying every construct it
    // understands must parse to one plain paragraph, not structure.
    let hostile = "*em* **strong** `code` [link](https://evil.example) \
                   ![image](https://evil.example) ~~struck~~ <b> &amp; #hash \
                   www.evil.example https://evil.example ftp://evil.example \
                   user@evil.example back\\_slash";
    let blocks = vibe_rs::ui::markdown::parse(&format!("prefix {}", literal(hostile)));
    let [block] = &blocks[..] else {
        panic!("expected one block, got {}", blocks.len());
    };
    let vibe_rs::ui::markdown::Block::Paragraph(inline) = block else {
        panic!("expected a paragraph");
    };
    let rendered: String = inline.iter().map(|(c, _, _)| *c).collect();
    assert_eq!(rendered, format!("prefix {hostile}"));
    assert!(
        inline
            .iter()
            .all(|(_, style, _)| style.add_modifier.is_empty()),
        "structured styling survived escaping"
    );
}

#[test]
fn a_failed_or_authless_read_keeps_statistics_only() {
    for (case, read) in [
        ("failed read", Err(anyhow::anyhow!("connection closed"))),
        ("response without auth", Ok(json!({"unexpected": true}))),
    ] {
        let text = attach("## Agent Statistics".to_owned(), read);
        assert_eq!(text, "## Agent Statistics", "{case}");
    }
}

#[test]
fn successful_read_appends_the_section() {
    let text = attach(
        "## Agent Statistics".to_owned(),
        Ok(json!({"auth": {
            "modelDisplayName": "Claude Sonnet",
            "providerName": "anthropic",
            "apiBase": "https://api.anthropic.com/v1",
        }})),
    );
    assert!(text.starts_with("## Agent Statistics\n## Model & Provider"));
    assert!(text.contains("- **Model**: Claude Sonnet"));
}

/// A `$VIBE_HOME/.env` path under the test process's real home, so the `~`
/// abbreviation is exercised without assuming a fixed home directory.
fn home_env_file_path() -> String {
    let home = std::env::var("HOME")
        .or_else(|_| std::env::var("USERPROFILE"))
        .expect("HOME or USERPROFILE is set");
    format!("{home}/.vibe/.env")
}

fn auth_view(auth_kind: &str, sources: serde_json::Value) -> serde_json::Value {
    let mut view = view(
        "Claude Sonnet",
        "anthropic",
        Some("https://api.anthropic.com/v1"),
    );
    view["authKind"] = json!(auth_kind);
    view["apiKeyEnvVar"] = json!("ANTHROPIC_API_KEY");
    view["envFilePath"] = json!(home_env_file_path());
    view["sources"] = sources;
    view
}

fn source(kind: &str, state: &str) -> serde_json::Value {
    json!({"kind": kind, "state": state})
}

#[test]
fn api_key_sources_render_as_a_credential_line_or_precedence_list() {
    for (case, sources, want) in [
        (
            "single in-use source",
            json!([source("os_keyring", "in_use")]),
            "- **Credential (ANTHROPIC\\_API\\_KEY)**: OS keyring",
        ),
        (
            "cli oidc session label",
            json!([source("cli_oidc", "in_use")]),
            "- **Credential (ANTHROPIC\\_API\\_KEY)**: CLI OIDC session",
        ),
        (
            "multiple sources",
            json!([
                source("process_env", "in_use"),
                source("vibe_home_env_file", "available"),
                source("os_keyring", "available"),
            ]),
            "- **Credential (ANTHROPIC\\_API\\_KEY)**:\n  1. Process environment · currently in use\n  2. ~/\\.vibe/\\.env\n  3. OS keyring",
        ),
        (
            "unavailable source keeps its marker",
            json!([
                source("process_env", "in_use"),
                source("vibe_home_env_file", "unavailable"),
            ]),
            "  2. ~/\\.vibe/\\.env · unavailable",
        ),
        (
            "single unavailable source is a one-entry list",
            json!([source("os_keyring", "unavailable")]),
            "  1. OS keyring · unavailable",
        ),
        // The server may grow a source kind this client does not know; the raw value is shown rather than dropped or mislabeled.
        (
            "unknown source kind renders literally",
            json!([source("mystery_source", "available")]),
            "- **Credential (ANTHROPIC\\_API\\_KEY)**:\n  1. mystery\\_source",
        ),
        (
            "no source available",
            json!([]),
            "- **Credential (ANTHROPIC\\_API\\_KEY)**: no source available",
        ),
    ] {
        let text = render_provider_auth_section(&auth_view("api_key", sources));
        assert!(text.contains(want), "{case}: {text}");
    }
}

const SHELL_OVERRIDE_NOTE: &str = "- **Note**: ANTHROPIC\\_API\\_KEY is set in your shell and overrides the key saved by setup\\. Remove it from your shell and restart Vibe to use the saved key\\.";

#[test]
fn a_shell_key_over_a_saved_key_says_the_saved_one_is_unused() {
    for (case, sources) in [
        (
            "saved in the keyring",
            json!([
                source("process_env", "in_use"),
                source("os_keyring", "available")
            ]),
        ),
        (
            "saved in .env",
            json!([
                source("process_env", "in_use"),
                source("vibe_home_env_file", "available"),
            ]),
        ),
        (
            "saved in .env, the keyring behind it",
            json!([
                source("process_env", "in_use"),
                source("vibe_home_env_file", "available"),
                {"kind": "os_keyring", "state": "available", "sameAsInUse": true},
            ]),
        ),
    ] {
        let text = render_provider_auth_section(&auth_view("api_key", sources));
        assert!(text.ends_with(SHELL_OVERRIDE_NOTE), "{case}: {text}");
    }
}

#[test]
fn a_shell_key_over_a_key_setup_holds_says_the_held_one_is_unused() {
    let text = render_provider_auth_section(&auth_view(
        "api_key",
        json!([
            source("process_env", "in_use"),
            {"kind": "process_env", "state": "available", "heldBySetup": true},
            source("os_keyring", "available"),
        ]),
    ));
    assert!(text.contains("2. Kept in memory by setup"), "{text}");
    assert!(
        text.ends_with(
            "- **Note**: ANTHROPIC\\_API\\_KEY is set in your shell and overrides the key \
             you entered\\. Remove it from your shell and restart Vibe; sign in again \
             if that key is not used\\."
        ),
        "{text}"
    );
}

#[test]
fn no_shell_override_note_without_a_saved_key_or_a_shell_key() {
    let held = json!({"kind": "process_env", "state": "in_use", "heldBySetup": true});
    for (case, sources) in [
        ("shell key alone", json!([source("process_env", "in_use")])),
        (
            "saved key in use",
            json!([
                source("os_keyring", "in_use"),
                source("vibe_home_env_file", "available")
            ]),
        ),
        (
            "saved store unreadable",
            json!([
                source("process_env", "in_use"),
                source("os_keyring", "unavailable"),
            ]),
        ),
        (
            "key held by setup",
            json!([held, source("os_keyring", "available")]),
        ),
        (
            "saved copy of the shell's own key",
            json!([
                source("process_env", "in_use"),
                {"kind": "vibe_home_env_file", "state": "available", "sameAsInUse": true},
            ]),
        ),
        (
            ".env holds the shell's key, only the keyring differs",
            json!([
                source("process_env", "in_use"),
                {"kind": "vibe_home_env_file", "state": "available", "sameAsInUse": true},
                source("os_keyring", "available"),
            ]),
        ),
        (
            "setup holds the shell's key, a store differs",
            json!([
                source("process_env", "in_use"),
                {"kind": "process_env", "state": "available", "heldBySetup": true, "sameAsInUse": true},
                source("vibe_home_env_file", "available"),
            ]),
        ),
        (
            ".env unreadable, the keyring differs",
            json!([
                source("process_env", "in_use"),
                source("vibe_home_env_file", "unavailable"),
                source("os_keyring", "available"),
            ]),
        ),
    ] {
        let text = render_provider_auth_section(&auth_view("api_key", sources));
        assert!(!text.contains("**Note**"), "{case}: {text}");
    }
}

#[test]
fn a_key_setup_holds_is_not_named_the_process_environment() {
    let held = json!({"kind": "process_env", "state": "in_use", "heldBySetup": true});
    let text = render_provider_auth_section(&auth_view(
        "api_key",
        json!([held, source("vibe_home_env_file", "available")]),
    ));
    assert!(
        text.contains("  1. Kept in memory by setup · currently in use"),
        "{text}"
    );
    assert!(!text.contains("Process environment"), "{text}");
}

#[test]
fn none_auth_omits_the_credential_line() {
    let mut view = view("Devstral", "llamacpp", Some("http://127.0.0.1:8080/v1"));
    view["authKind"] = json!("none");
    let text = render_provider_auth_section(&view);
    assert!(!text.contains("Credential"), "{text}");
}

#[test]
fn missing_auth_kind_omits_the_credential_line() {
    // An older server's view carries no `authKind`; the section degrades to
    // the increment-1 shape rather than guessing a source list.
    let text = render_provider_auth_section(&view("Claude Sonnet", "anthropic", None));
    assert!(!text.contains("Credential"), "{text}");
}

#[test]
fn provider_resolved_credentials_render_when_they_are_read() {
    for (kind, model, provider, want) in [
        (
            "credential_command",
            "Claude Bedrock",
            "bedrock",
            "- **Credential**: the provider's `credential_command` · run on request",
        ),
        (
            "aws_environment",
            "Claude Bedrock",
            "bedrock",
            "- **Credential**: AWS credentials from `AWS_ACCESS_KEY_ID` · read on request",
        ),
        (
            "google_adc",
            "Claude Vertex",
            "vertex",
            "- **Credential**: Google Application Default Credentials · resolved on request",
        ),
    ] {
        let mut view = view(model, provider, None);
        view["authKind"] = json!(kind);
        let text = render_provider_auth_section(&view);
        assert!(text.contains(want), "{kind}: {text}");
    }
}

#[test]
fn env_file_path_outside_home_renders_the_absolute_path() {
    let mut view = auth_view("api_key", json!([source("vibe_home_env_file", "in_use")]));
    view["envFilePath"] = json!("/etc/vibe/.env");
    let text = render_provider_auth_section(&view);
    assert!(
        text.contains("- **Credential (ANTHROPIC\\_API\\_KEY)**: /etc/vibe/\\.env"),
        "{text}"
    );
}

#[test]
fn cli_oidc_with_ignored_shell_api_key_renders_note() {
    let mut view = auth_view("api_key", json!([source("cli_oidc", "in_use")]));
    view["apiKeyEnvVar"] = json!("MISTRAL_API_KEY");
    view["shellApiKeyIgnored"] = json!(true);
    let text = render_provider_auth_section(&view);
    assert!(
        text.contains("- **Credential (MISTRAL\\_API\\_KEY)**: CLI OIDC session"),
        "{text}"
    );
    assert!(
        text.contains(
            "- **Note**: MISTRAL\\_API\\_KEY is set in your shell but ignored \
             (run `/logout` or set `VIBE_AUTH_MECHANISM=api_key` to use it)\\."
        ),
        "{text}"
    );

    // Without shellApiKeyIgnored, no note appears.
    view["shellApiKeyIgnored"] = json!(false);
    let quiet = render_provider_auth_section(&view);
    assert!(!quiet.contains("**Note**"), "{quiet}");
}

#[test]
fn env_file_path_renders_literally() {
    // `VIBE_HOME` is user-controlled: markdown punctuation in the path must
    // reach the screen as those characters, not as injected structure.
    let mut view = auth_view("api_key", json!([source("vibe_home_env_file", "in_use")]));
    view["envFilePath"] = json!("/tmp/[x](https://evil)/.env");
    let text = render_provider_auth_section(&view);
    assert!(
        text.contains(
            "- **Credential (ANTHROPIC\\_API\\_KEY)**: /tmp/\\[x\\](https\\://evil)/\\.env"
        ),
        "{text}"
    );
}
