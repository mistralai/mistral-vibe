//! One wall-clock deadline for all the program evaluation of one `apply`.
//!
//! Core evaluates programs synchronously on the thread that applies the input.
//! One input can evaluate several rounds: sibling `run_typescript` calls of
//! one completion, the rounds a program settles without the Runtime, and the
//! replays that recover the output of programs an interrupt stops. A Host
//! whose thread has its own deadline needs a bound on all of them together,
//! including the wait for an isolate, not on each one.

use std::cell::Cell;
use std::time::{Duration, Instant};

thread_local! {
    /// When the `apply` running on this thread started, while one runs.
    static APPLY_STARTED: Cell<Option<Instant>> = const { Cell::new(None) };
}

/// When the evaluations of one input must end, and the configured limit the
/// error names.
#[derive(Clone, Copy, Debug)]
pub(crate) struct RoundDeadline {
    limit: Duration,
    at: Instant,
}

impl RoundDeadline {
    /// The deadline `limit` after `started`.
    pub(crate) fn new(started: Instant, limit: Duration) -> Self {
        Self {
            limit,
            at: started + limit,
        }
    }

    /// The deadline of an evaluation in the `apply` running on this thread:
    /// `limit` after that `apply` started. Outside an `apply`, as in
    /// evaluator tests, it starts now.
    pub(crate) fn for_current_apply(limit: Duration) -> Self {
        let started = APPLY_STARTED.with(Cell::get).unwrap_or_else(Instant::now);
        Self::new(started, limit)
    }

    /// The configured limit, which the error message names.
    pub(crate) fn limit(self) -> Duration {
        self.limit
    }

    /// The instant it passes.
    pub(crate) fn at(self) -> Instant {
        self.at
    }

    /// Time left at `now`; zero once the deadline passed.
    pub(crate) fn time_left_at(self, now: Instant) -> Duration {
        self.at.saturating_duration_since(now)
    }

    /// Time left now; zero once the deadline passed.
    pub(crate) fn time_left(self) -> Duration {
        self.time_left_at(Instant::now())
    }
}

/// Marks the start of one `apply` on this thread until it is dropped. Every
/// evaluation in between shares one deadline, counted from this start. A
/// clock started inside another keeps the outer start: the deadline bounds
/// the whole `apply`.
pub(crate) struct ApplyClock {
    previous: Option<Instant>,
}

impl ApplyClock {
    pub(crate) fn start() -> Self {
        let previous = APPLY_STARTED.with(Cell::get);
        if previous.is_none() {
            APPLY_STARTED.with(|started| started.set(Some(Instant::now())));
        }
        Self { previous }
    }
}

impl Drop for ApplyClock {
    fn drop(&mut self) {
        APPLY_STARTED.with(|started| started.set(self.previous));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// *Prepare*: A 300 ms deadline that started at a known instant.
    /// *Do*: Read the time left before, at and after it.
    /// *Assert*: It counts down from the start and stays at zero once passed.
    #[test]
    fn time_left_counts_down_from_the_start() {
        // Prepare
        let started = Instant::now();
        let deadline = RoundDeadline::new(started, Duration::from_millis(300));

        // Do / Assert
        assert_eq!(deadline.time_left_at(started), Duration::from_millis(300));
        assert_eq!(
            deadline.time_left_at(started + Duration::from_millis(200)),
            Duration::from_millis(100)
        );
        assert_eq!(
            deadline.time_left_at(started + Duration::from_millis(300)),
            Duration::ZERO
        );
        assert_eq!(
            deadline.time_left_at(started + Duration::from_secs(5)),
            Duration::ZERO
        );
        assert_eq!(deadline.limit(), Duration::from_millis(300));
    }

    /// *Prepare*: An `apply` clock started on this thread.
    /// *Do*: Take two deadlines from it, then drop the clock and take another.
    /// *Assert*: Both deadlines inside the `apply` end at the same instant;
    /// outside it, a deadline starts when it is taken.
    #[test]
    fn deadlines_in_one_apply_share_its_start() {
        // Prepare
        let limit = Duration::from_millis(300);
        let clock = ApplyClock::start();

        // Do
        let first = RoundDeadline::for_current_apply(limit);
        let second = RoundDeadline::for_current_apply(limit);
        drop(clock);
        let before_outside = Instant::now();
        let outside = RoundDeadline::for_current_apply(limit);

        // Assert
        assert_eq!(first.at(), second.at());
        assert!(outside.at() >= before_outside + limit);
    }

    /// *Prepare*: An `apply` clock started on this thread.
    /// *Do*: Start another clock inside it, take a deadline, drop the inner
    /// clock and take another.
    /// *Assert*: All of them end when the outer `apply` deadline does.
    #[test]
    fn a_clock_inside_an_apply_keeps_the_outer_start() {
        // Prepare
        let limit = Duration::from_millis(300);
        let _outer = ApplyClock::start();
        let outer = RoundDeadline::for_current_apply(limit);

        // Do
        let inner_clock = ApplyClock::start();
        let inner = RoundDeadline::for_current_apply(limit);
        drop(inner_clock);
        let after_inner = RoundDeadline::for_current_apply(limit);

        // Assert
        assert_eq!(inner.at(), outer.at());
        assert_eq!(after_inner.at(), outer.at());
    }
}
