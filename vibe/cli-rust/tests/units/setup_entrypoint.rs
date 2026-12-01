//! The entrypoint `vibe-acp --setup` passes through `VIBE_SETUP_ENTRYPOINT`.
use vibe_rs::startup::is_acp_setup;

#[test]
fn only_setup_with_the_acp_value_reports_the_acp_entrypoint() {
    for (case, setup, env, want) in [
        ("setup reports acp", true, Some("acp"), true),
        ("unset env keeps the default", true, None, false),
        ("env ignored outside setup", false, Some("acp"), false),
        ("unknown values ignored", true, Some("vscode"), false),
    ] {
        assert_eq!(is_acp_setup(setup, env), want, "{case}");
    }
}
