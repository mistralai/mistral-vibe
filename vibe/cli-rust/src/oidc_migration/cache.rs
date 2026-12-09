//! Cooldown state for the OIDC soft-migration prompt in `cache.toml`.

use crate::utils::cache_store;

pub const CACHE_SECTION: &str = "oidc_migration";
pub const COOLDOWN_UNTIL_KEY: &str = "cooldown_until";
pub const COOLDOWN_SECS: i64 = 7 * 24 * 60 * 60;

/// Pure suppression rule: suppressed while `now_unix` is before `cooldown_until`.
pub fn is_suppressed_state(cooldown_until: Option<i64>, now_unix: i64) -> bool {
    cooldown_until.is_some_and(|until| now_unix < until)
}

/// Whether `cache.toml` suppresses the OIDC migration prompt at `now_unix`.
pub fn is_suppressed(now_unix: i64) -> bool {
    let cooldown_until = cache_store::read_int(CACHE_SECTION, COOLDOWN_UNTIL_KEY);
    is_suppressed_state(cooldown_until, now_unix)
}

/// Suppress the prompt for 7 days from `now_unix`.
pub fn record_cooldown(now_unix: i64) {
    cache_store::write_int(
        CACHE_SECTION,
        COOLDOWN_UNTIL_KEY,
        now_unix.saturating_add(COOLDOWN_SECS),
    );
}
