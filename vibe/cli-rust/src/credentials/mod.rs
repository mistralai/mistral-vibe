//! The client-side read-only credential read model:
//! env, dotenv, and OS keyring reads. Writes stay server-side through
//! setup/store-credential — no set/delete surface lives here.

pub mod dotenv;
pub mod keyring;
pub mod oidc;

/// Credential carried by client-owned first-party requests (audio/TTS).
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum RequestCredential {
    ApiKey(String),
    Oidc,
}

/// Resolve the request credential for `env_key` on an initialized connection:
/// when `env_key == "MISTRAL_API_KEY"`, follows the server-bound auth
/// mechanism on `client` (falling back to the rollout flag only for older
/// servers that omit `cliAuthMechanism`), then reads process env and keyring.
pub fn resolve_request_credential(
    env_key: &str,
    client: Option<&crate::server::Client>,
) -> Option<RequestCredential> {
    if env_key == "MISTRAL_API_KEY" && oidc::uses_oidc_for_client(client) {
        // Optimistic: the server's handshake decides whether a session is stored.
        return Some(RequestCredential::Oidc);
    }
    resolve_local_api_key(env_key).map(RequestCredential::ApiKey)
}

/// A non-empty process env value first (empty reads as absent), then the OS
/// keyring — the single
/// `ai.mistral.vibe` service only; the legacy `vibe` migration stays on the
/// server path.
pub fn resolve_api_key(env_key: &str) -> Option<String> {
    resolve_local_api_key(env_key)
}

/// Resolve an API key directly from process env and the OS keyring, without
/// consulting OIDC mode.
pub fn resolve_local_api_key(env_key: &str) -> Option<String> {
    if env_key.is_empty() {
        return None;
    }
    if let Some(value) = std::env::var_os(env_key).filter(|value| !value.is_empty()) {
        // A present value is present even when it is not UTF-8.
        return Some(value.to_string_lossy().into_owned());
    }
    keyring::get_api_key_from_keyring(env_key)
}

/// Whether `MISTRAL_API_KEY` resolves at all (env or keyring): the cheap
/// pre-spawn probe that lets a
/// normal launch skip the pre-session `setup/status` and overlap the child
/// boot with the first draw. A positive probe never decides the key IS
/// valid: it only skips the pre-session check and defers to the session
/// handshake's typed missing-key verdict — the universal backstop that
/// session start, resume, continue, and fork all raise server-side.
pub fn default_key_present() -> bool {
    if resolve_local_api_key("MISTRAL_API_KEY").is_some() || oidc::has_stored_oidc_session() {
        return true;
    }
    // When VIBE_ACTIVE_MODEL is set, the active provider may not need a key
    // (e.g. local). Be optimistic: draw first, let the handshake's typed
    // MissingApiKey verdict be the universal backstop.
    if std::env::var_os("VIBE_ACTIVE_MODEL").is_some_and(|v| !v.is_empty()) {
        return true;
    }
    false
}
