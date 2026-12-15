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
    assert!(!has_oidc_tokens_file(home.path()));
}
