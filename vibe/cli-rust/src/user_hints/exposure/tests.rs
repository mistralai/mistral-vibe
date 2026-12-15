//! Budget tests with a controlled wall clock and a reusable cache document.

use super::{record, DocumentMut, DAY_MS, HOUR_MS};

#[test]
fn profile_budget_survives_reloads_and_applies_to_different_tips() {
    let t = 100 * DAY_MS;
    let mut doc: DocumentMut = "[feedback]\nlast_shown_at = 42\n".parse().unwrap();
    assert!(record(&mut doc, "branch", t));
    let mut doc = doc.to_string().parse().unwrap();
    assert!(!record(&mut doc, "sessions", t + HOUR_MS - 1));
    assert!(record(&mut doc, "sessions", t + HOUR_MS));
    assert!(record(&mut doc, "rewind", t + 2 * HOUR_MS));
    assert!(!record(&mut doc, "copy", t + DAY_MS - 1));
    assert!(record(&mut doc, "copy", t + DAY_MS));
    assert_eq!(doc["feedback"]["last_shown_at"].as_integer(), Some(42));
}

#[test]
fn a_tip_retires_after_three_views_even_on_separate_days() {
    let mut doc = DocumentMut::new();
    for day in 1..=3 {
        assert!(record(&mut doc, "branch", day * DAY_MS));
    }
    let mut doc = doc.to_string().parse().unwrap();
    assert!(!record(&mut doc, "branch", 4 * DAY_MS));
    assert!(record(&mut doc, "sessions", 4 * DAY_MS));
}

#[test]
fn a_clock_rollback_does_not_open_the_budget() {
    let mut doc = DocumentMut::new();
    assert!(record(&mut doc, "branch", DAY_MS));
    assert!(!record(&mut doc, "sessions", DAY_MS - 1));
}
