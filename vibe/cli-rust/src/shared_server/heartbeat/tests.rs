//! The stuck threshold, and its contract with the Python server's self-check.

use std::time::{Duration, SystemTime};

use super::{
    is_stuck, stuck_after, untouched_for, MISSED_SELF_CHECKS, SELF_CHECK_ENV, SELF_CHECK_INTERVAL,
    STUCK_AFTER,
};
use crate::shared_server::endpoint::SharedEndpoint;
use crate::shared_server::spawn::REPLACE_STUCK_ENV;

#[test]
fn only_an_endpoint_untouched_for_four_self_checks_is_stuck() {
    assert!(!is_stuck(None, STUCK_AFTER));
    assert!(!is_stuck(Some(Duration::from_secs(17)), STUCK_AFTER));
    let just_inside = STUCK_AFTER - Duration::from_secs(1);
    assert!(!is_stuck(Some(just_inside), STUCK_AFTER));
    assert!(is_stuck(Some(STUCK_AFTER), STUCK_AFTER));
}

#[test]
fn a_longer_self_check_interval_from_the_environment_stretches_the_threshold() {
    assert_eq!(stuck_after(None), STUCK_AFTER);
    assert_eq!(stuck_after(Some("garbage")), STUCK_AFTER);
    assert_eq!(stuck_after(Some("50")), STUCK_AFTER);
    assert_eq!(stuck_after(Some("90000")), Duration::from_secs(360));
}

#[test]
fn the_threshold_and_its_variables_match_the_python_server() {
    assert_eq!(SELF_CHECK_INTERVAL, Duration::from_secs(30));
    assert_eq!(MISSED_SELF_CHECKS, 4);
    assert_eq!(STUCK_AFTER, SELF_CHECK_INTERVAL * MISSED_SELF_CHECKS);
    assert_eq!(SELF_CHECK_ENV, "VIBE_SHARED_APP_SERVER_SELF_CHECK_MS");
    assert_eq!(REPLACE_STUCK_ENV, "VIBE_SHARED_APP_SERVER_REPLACE_STUCK_MS");
}

#[test]
fn an_endpoint_has_the_age_of_its_last_touch_and_none_when_missing_or_ahead() {
    let dir = tempfile::Builder::new()
        .prefix("hb")
        .tempdir_in("/tmp")
        .unwrap();
    let socket = dir.path().join("k.sock");
    let address = SharedEndpoint::Socket(socket.clone());
    assert_eq!(untouched_for(&address, SystemTime::now()), None);
    let _listener = std::os::unix::net::UnixListener::bind(&socket).unwrap();
    let later = SystemTime::now() + Duration::from_secs(600);
    assert!(untouched_for(&address, later).is_some_and(|age| age >= Duration::from_secs(599)));
    let earlier = SystemTime::now() - Duration::from_secs(60);
    assert_eq!(untouched_for(&address, earlier), None);
    let published = SharedEndpoint::Published(socket);
    assert_eq!(untouched_for(&published, later), None);
}
