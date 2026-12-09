//! Pure-logic helpers not tied to rendering.

/// True when driven by the e2e replay harness (`VIBE_REPLAY_FIXTURE`).
pub fn is_replaying() -> bool {
    std::env::var_os("VIBE_REPLAY_FIXTURE").is_some()
}

pub fn replay_now_ms() -> Option<u64> {
    if !is_replaying() {
        return None;
    }
    std::env::var("VIBE_REPLAY_NOW_MS").ok()?.parse().ok()
}

/// Epoch milliseconds; the frozen replay clock under the e2e harness.
pub fn now_ms() -> u64 {
    replay_now_ms().unwrap_or_else(|| {
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |value| value.as_millis() as u64)
    })
}

/// `default`, or the milliseconds in env var `name`: a seam tests use to set a timeout.
pub fn timeout_or_env(name: &str, default: std::time::Duration) -> std::time::Duration {
    let ms = std::env::var(name).ok().and_then(|ms| ms.parse().ok());
    ms.map_or(default, std::time::Duration::from_millis)
}

/// Unix seconds now, or 0 when the clock is before the epoch.
pub fn now_unix() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|duration| duration.as_secs() as i64)
        .unwrap_or(0)
}

pub mod bytes;
pub mod cache_store;
pub mod clean;
pub mod datetime;
pub mod env;
pub mod file_index;
pub mod file_match;
pub mod fuzzy;
pub mod graphemes;
pub mod history_manager;
pub mod history_persist;
pub mod input_edit;
pub mod json;
pub mod local_file;
pub mod paths;
pub mod scroll;
pub mod settle;
pub mod startup_cache;
pub mod system_proxy;
pub mod text;
pub mod text_diff;
pub mod tls;
pub mod transcript_cache;
pub mod whats_new_cache;
