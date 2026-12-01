//! `sanitize_tenant_url`: strict https, a
//! host, no `..` in the raw path, trailing slashes stripped. `url::Url::parse`
//! normalizes `..` away, so the check runs on the raw string between host
//! and query/fragment — that normalization was the root cause
//! of the original bug (Item 1).

use vibe_rs::setup::auth::whoami::sanitize_tenant_url;

#[test]
fn valid_https_urls_are_normalized() {
    for (case, raw, want) in [
        ("origin", "https://api.corp", "https://api.corp"),
        ("trailing /", "https://api.corp/", "https://api.corp"),
        (
            "path",
            "https://api.corp/v1/tenant",
            "https://api.corp/v1/tenant",
        ),
        // `..` in the query string is not a path traversal.
        (
            "query ..",
            "https://api.corp/path?x=..",
            "https://api.corp/path?x=..",
        ),
        ("whitespace", "  https://api.corp  ", "https://api.corp"),
    ] {
        assert_eq!(sanitize_tenant_url(raw), Some(want.into()), "{case}");
    }
}

#[test]
fn unsafe_or_invalid_urls_are_rejected() {
    for (case, raw) in [
        ("dotdot in path", "https://api.corp/path/../admin"),
        ("dotdot before query", "https://api.corp/../admin?x=1"),
        ("dotdot before fragment", "https://api.corp/..#frag"),
        ("http", "http://api.corp"),
        ("unparsable", "not a url"),
        ("hostless https", "https://"),
    ] {
        assert!(sanitize_tenant_url(raw).is_none(), "{case}");
    }
}
