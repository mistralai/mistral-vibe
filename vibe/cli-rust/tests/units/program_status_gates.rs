//! Which terminals get the OSC 7501 support query, per platform.

use vibe_rs::program_status::probe_allowed;

#[test]
fn a_windows_console_gets_no_support_query() {
    assert!(!probe_allowed(true, true));
}

#[test]
fn a_unix_terminal_gets_the_support_query_with_its_reports() {
    assert!(probe_allowed(false, true));
}

#[test]
fn no_support_query_where_reports_are_off() {
    for windows in [false, true] {
        assert!(!probe_allowed(windows, false));
    }
}
