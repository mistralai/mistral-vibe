//! Live probes publish useful partial palettes, never carrying cached slots into a retry.

use super::{Refresh, TIMEOUT};

#[test]
fn out_of_order_replies_publish_the_colors_needed_by_each_theme() {
    let now = crate::clock::real_now();
    let mut refresh = Refresh::default();
    assert!(refresh.begin(now, true, true));
    assert_eq!(
        refresh.record(now, b"4;12;rgb:c/c/c").unwrap().color(12),
        Some([0xcc; 3])
    );
    refresh.record(now, b"4;4;rgb:4/4/4").unwrap();
    assert!(refresh.record(now, b"4;4;rgb:zz/0/0").is_none());
    let dark = refresh.record(now, b"4;0;rgb:0/0/0").unwrap();
    assert_eq!(dark.color(12), Some([0xcc; 3]));
    assert_eq!(dark.color(4), Some([0x44; 3]));
    assert_eq!(dark.color(0), Some([0; 3]));
    assert_eq!(dark.color(6), None);
    let both = refresh.record(now, b"4;6;rgb:6/6/6").unwrap();
    assert!(both.is_complete());
    assert_eq!(both.color(6), Some([0x66; 3]));
    assert!(refresh.record(now + TIMEOUT, b"4;12;rgb:a/a/a").is_none());
}

#[test]
fn a_fresh_reply_replaces_a_delayed_slot_even_after_all_slots_arrive() {
    let mut refresh = Refresh::default();
    let now = crate::clock::real_now();
    assert!(refresh.begin(now, true, true));
    let retry = now + TIMEOUT;
    assert!(refresh.begin(retry, true, true));
    refresh.record(retry, b"4;12;rgb:3/3/3").unwrap();
    for reply in [b"4;0;rgb:0/0/0", b"4;4;rgb:4/4/4", b"4;6;rgb:6/6/6"] {
        refresh.record(retry, reply).unwrap();
    }
    let fresh = refresh.record(retry, b"4;12;rgb:7/7/7").unwrap();
    assert_eq!(fresh.color(12), Some([0x77; 3]));
    // A completed set must not suppress a new focus or theme change inside the window.
    assert!(refresh.begin(retry + TIMEOUT / 2, true, true));
    let new = refresh
        .record(retry + TIMEOUT / 2, b"4;0;rgb:1/1/1")
        .unwrap();
    assert_eq!(new.color(0), Some([0x11; 3]));
    assert_eq!(new.color(12), None);
}

#[test]
fn a_partial_refresh_expires_and_a_retry_does_not_inherit_missing_colors() {
    let mut refresh = Refresh::default();
    let now = crate::clock::real_now();
    assert!(refresh.record(now, b"4;12;rgb:a/a/a").is_none());
    assert!(refresh.begin(now, true, true));
    refresh.record(now, b"4;12;rgb:a/a/a").unwrap();
    assert!(!refresh.begin(now, true, true));

    let later = now + TIMEOUT;
    assert!(refresh.record(later, b"4;4;rgb:a/a/a").is_none());
    assert!(refresh.begin(later, true, true));
    refresh.record(later, b"4;6;rgb:b/b/b").unwrap();
    refresh.record(later, b"4;0;rgb:b/b/b").unwrap();
    let light = refresh.record(later, b"4;4;rgb:b/b/b").unwrap();
    for slot in [0, 4, 6] {
        assert_eq!(light.color(slot), Some([0xbb; 3]));
    }
    assert_eq!(light.color(12), None);
}

#[test]
fn a_direct_truecolor_terminal_can_be_queried_without_a_prior_reply() {
    let now = crate::clock::real_now();
    let mut refresh = Refresh::default();
    assert!(!refresh.begin(now, false, true));
    assert!(!refresh.begin(now, true, false));
    assert!(refresh.record(now, b"4;4;rgb:a/a/a").is_none());
    assert!(refresh.begin(now, true, true));
    assert!(refresh.begin(now + TIMEOUT, true, true));
}
