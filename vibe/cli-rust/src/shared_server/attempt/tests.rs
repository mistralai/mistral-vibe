//! How a failed connect maps to an election attempt.

use std::io;

use super::{unreached, Attempt};
use crate::shared_server::hello::HelloFailure;
use crate::shared_server::report::endpoint_closed;

#[test]
fn a_pipe_that_stays_busy_is_not_answering_for_the_election_but_closed_for_stop() {
    assert!(matches!(unreached(&HelloFailure::Busy), Attempt::NoAnswer));
    assert!(endpoint_closed(&HelloFailure::Busy));
}

#[test]
fn a_closed_or_missing_endpoint_is_no_server() {
    for kind in [io::ErrorKind::NotFound, io::ErrorKind::ConnectionRefused] {
        let failure = HelloFailure::Io(io::Error::from(kind));
        assert!(matches!(unreached(&failure), Attempt::NoServer));
        assert!(endpoint_closed(&failure));
    }
}

#[test]
fn another_users_endpoint_is_the_wrong_owner_and_a_timeout_is_no_answer() {
    assert!(matches!(
        unreached(&HelloFailure::OtherUser(0)),
        Attempt::WrongOwner
    ));
    assert!(matches!(
        unreached(&HelloFailure::NotOurServer("another pid".into())),
        Attempt::WrongOwner
    ));
    assert!(matches!(
        unreached(&HelloFailure::TimedOut),
        Attempt::NoAnswer
    ));
}
