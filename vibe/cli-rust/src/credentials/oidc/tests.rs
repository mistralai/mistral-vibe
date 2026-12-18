use super::*;

fn write(home: &Path, file_name: &str, entries: serde_json::Value) {
    let payload = json!({"version": 1, "entries": entries});
    std::fs::write(home.join(file_name), payload.to_string()).unwrap();
}

#[test]
fn detects_plain_and_sealed_bundles_in_their_own_files() {
    let home = tempfile::tempdir().unwrap();
    assert!(!has_oidc_tokens_file(home.path()));
    assert!(!has_sealed_oidc_tokens_file(home.path()));

    write(
        home.path(),
        "oidc_tokens.sealed.json",
        json!({"cli-oidc:v1:sealed-tokens": "bm9uY2UrY2lwaGVydGV4dA=="}),
    );
    assert!(has_sealed_oidc_tokens_file(home.path()));
    assert!(!has_oidc_tokens_file(home.path()));

    write(
        home.path(),
        "oidc_tokens.json",
        json!({"cli-oidc:v1:tokens": "{\"access_token\":\"a\"}"}),
    );
    assert!(has_oidc_tokens_file(home.path()));
}

#[test]
fn ignores_an_empty_sealed_entry_or_another_file_version() {
    let home = tempfile::tempdir().unwrap();
    write(
        home.path(),
        "oidc_tokens.sealed.json",
        json!({"cli-oidc:v1:sealed-tokens": ""}),
    );
    assert!(!has_sealed_oidc_tokens_file(home.path()));

    let payload = json!({"version": 2, "entries": {"cli-oidc:v1:sealed-tokens": "x"}});
    std::fs::write(
        home.path().join("oidc_tokens.sealed.json"),
        payload.to_string(),
    )
    .unwrap();
    assert!(!has_sealed_oidc_tokens_file(home.path()));
}

#[test]
fn detects_a_released_plaintext_overflow_bundle() {
    let home = tempfile::tempdir().unwrap();
    write(
        home.path(),
        "oidc_tokens.json",
        json!({"cli-oidc:v1:tokens:overflow": "{\"access_token\":\"a\"}"}),
    );
    assert!(has_overflow_oidc_tokens_file(home.path()));
    assert!(has_sealed_or_migratable_oidc_tokens(home.path()));
    assert!(!has_oidc_tokens_file(home.path()));
    assert!(!has_fallback_oidc_tokens_file(home.path()));
}

#[test]
fn detects_auto_mode_fallback_bundle() {
    let home = tempfile::tempdir().unwrap();
    write(
        home.path(),
        "oidc_tokens.json",
        json!({"cli-oidc:v1:tokens:fallback": "{\"access_token\":\"a\"}"}),
    );
    assert!(has_fallback_oidc_tokens_file(home.path()));
    assert!(!has_oidc_tokens_file(home.path()));
}

#[test]
fn allows_fallback_probe_only_on_macos_over_ssh() {
    assert!(allows_macos_ssh_fallback(true, true));
    assert!(!allows_macos_ssh_fallback(true, false));
    assert!(!allows_macos_ssh_fallback(false, true));
    assert!(!allows_macos_ssh_fallback(false, false));
}

#[test]
fn allows_auto_fallback_probe_on_linux_and_macos_over_ssh_only() {
    assert!(allows_auto_fallback(true, false, false));
    assert!(allows_auto_fallback(true, false, true));
    assert!(allows_auto_fallback(false, true, true));
    assert!(!allows_auto_fallback(false, true, false));
    assert!(!allows_auto_fallback(false, false, true));
    assert!(!allows_auto_fallback(false, false, false));
}

#[test]
fn sign_out_pending_marker_suppresses_legacy_overflow_on_windows_only() {
    let home_a = tempfile::tempdir().unwrap();
    let home_b = tempfile::tempdir().unwrap();
    let local_app_data = tempfile::tempdir().unwrap();
    let local_dir = local_app_data.path().as_os_str();
    write(
        home_b.path(),
        "oidc_tokens.json",
        json!({"cli-oidc:v1:tokens:overflow": "{\"access_token\":\"a\"}"}),
    );
    let marker = local_app_data
        .path()
        .join("MistralVibe")
        .join("oidc_tokens.sign_out_pending");
    std::fs::create_dir_all(marker.parent().unwrap()).unwrap();
    std::fs::write(&marker, "1\n").unwrap();

    // Per-user marker in %LOCALAPPDATA% is visible across VIBE_HOME directories on Windows.
    assert!(has_sign_out_pending_marker_on(
        Some(home_a.path()),
        Some(local_dir),
        true
    ));
    assert!(has_sign_out_pending_marker_on(
        Some(home_b.path()),
        Some(local_dir),
        true
    ));
    assert!(!has_sealed_or_migratable_oidc_tokens_on(
        home_b.path(),
        Some(local_dir),
        true
    ));

    // Off Windows, a stray marker never hides a primary keyring or overflow bundle.
    assert!(!has_sign_out_pending_marker_on(
        Some(home_b.path()),
        Some(local_dir),
        false
    ));
    assert!(has_sealed_or_migratable_oidc_tokens_on(
        home_b.path(),
        Some(local_dir),
        false
    ));

    // A fresh sealed bundle still reads positive on Windows even while the marker exists.
    write(
        home_b.path(),
        "oidc_tokens.sealed.json",
        json!({"cli-oidc:v1:sealed-tokens": "sealed-value"}),
    );
    assert!(has_sealed_or_migratable_oidc_tokens_on(
        home_b.path(),
        Some(local_dir),
        true
    ));
}

#[test]
fn sign_out_pending_marker_falls_back_to_vibe_home_when_localappdata_is_unset_or_blank() {
    let home = tempfile::tempdir().unwrap();
    assert_eq!(
        sign_out_pending_path_from(Some(home.path()), None),
        Some(home.path().join("oidc_tokens.sign_out_pending"))
    );
    assert_eq!(
        sign_out_pending_path_from(Some(home.path()), Some(OsStr::new("   "))),
        Some(home.path().join("oidc_tokens.sign_out_pending"))
    );

    std::fs::write(home.path().join("oidc_tokens.sign_out_pending"), "1\n").unwrap();
    assert!(has_sign_out_pending_marker_on(
        Some(home.path()),
        None,
        true
    ));
    assert!(has_sign_out_pending_marker_on(
        Some(home.path()),
        Some(OsStr::new("")),
        true
    ));
    assert!(!has_sign_out_pending_marker_on(
        Some(home.path()),
        None,
        false
    ));
}
