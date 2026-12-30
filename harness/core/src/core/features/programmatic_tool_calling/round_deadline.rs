//! The wall-clock deadline of program evaluation rounds.
//!
//! Core evaluates programs synchronously on the thread that applies the input.
//! One input can evaluate several rounds: sibling `run_typescript` calls of
//! one completion, the rounds a program settles without the Runtime, and the
//! replays that recover the output of programs an interrupt stops.
//!
//! Under a round limit (`settings.tools.programmatic.max_round_ms`, which the
//! Workflows host sets), all the rounds of one Host step share one deadline,
//! including the wait for an isolate: a Host whose thread has its own deadline
//! needs a bound on all of them together, not on each one. Without it, each
//! round gets its own deadline, counted from when it starts.

use std::cell::RefCell;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, MutexGuard};
use std::time::{Duration, Instant};

use serde::{Deserialize, Serialize};

use super::round_clock::{RoundClock, Signal};

thread_local! {
    /// The `apply` running on this thread, while one runs: the start of the
    /// Host step it belongs to, and the clock its deadlines are measured on.
    static CURRENT_APPLY: RefCell<Option<ApplyStart>> = const { RefCell::new(None) };
}

#[derive(Clone)]
struct ApplyStart {
    started: Instant,
    clock: RoundClock,
    /// The origin of the deadlines the apply shares.
    origin: u64,
}

/// Tells deadlines apart: each one built anew gets its own origin, and the
/// deadlines an `apply` shares get the apply's.
static NEXT_ORIGIN: AtomicU64 = AtomicU64::new(0);

fn next_origin() -> u64 {
    NEXT_ORIGIN.fetch_add(1, Ordering::Relaxed)
}

/// Why Core stopped a program at its round deadline.
#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum RoundCut {
    /// The program ran until the deadline passed.
    RanPastDeadline,
    /// The deadline passed before the program ran in this round: other work
    /// of the same step, or the wait for an isolate, used it.
    NoTimeLeft,
}

impl RoundCut {
    /// The protocol error code of the cut program's result. Only Core sets
    /// it: a program's own error never gets this code (see
    /// `program_error_code`).
    pub(crate) fn code(self) -> &'static str {
        match self {
            Self::RanPastDeadline => PROGRAM_ROUND_DEADLINE_EXCEEDED_CODE,
            Self::NoTimeLeft => PROGRAM_ROUND_NO_TIME_LEFT_CODE,
        }
    }
}

pub(crate) const PROGRAM_ROUND_DEADLINE_EXCEEDED_CODE: &str = "program_round_deadline_exceeded";
pub(crate) const PROGRAM_ROUND_NO_TIME_LEFT_CODE: &str = "program_round_no_time_left";

/// When the evaluations of one input must end, the configured limit the
/// error names, and the clock both are measured on. Every wait for the
/// deadline goes through it.
#[derive(Clone, Debug)]
pub(crate) struct RoundDeadline {
    limit: Duration,
    at: Instant,
    clock: RoundClock,
    origin: u64,
}

impl RoundDeadline {
    /// A new deadline `limit` after `started`, on `clock`.
    pub(crate) fn new(clock: RoundClock, started: Instant, limit: Duration) -> Self {
        Self {
            limit,
            at: started + limit,
            clock,
            origin: next_origin(),
        }
    }

    /// The deadline of an evaluation in the `apply` running on this thread:
    /// `limit` after the start its [`ApplyClock`] holds, the start of the Host
    /// step. Outside an `apply`, as in evaluator tests, it starts now on the
    /// default clock.
    pub(crate) fn for_current_apply(limit: Duration) -> Self {
        match current_apply() {
            Some(apply) => Self {
                origin: apply.origin,
                ..Self::new(apply.clock, apply.started, limit)
            },
            None => Self::from_now(limit),
        }
    }

    /// A deadline `limit` from now, on the clock of the `apply` running on
    /// this thread, or on the default clock outside one.
    pub(crate) fn from_now(limit: Duration) -> Self {
        let clock = current_apply().map_or_else(RoundClock::default, |apply| apply.clock);
        let now = clock.now();
        Self::new(clock, now, limit)
    }

    /// The configured limit, which the error message names.
    pub(crate) fn limit(&self) -> Duration {
        self.limit
    }

    /// The instant it passes.
    #[cfg(test)]
    pub(crate) fn at(&self) -> Instant {
        self.at
    }

    /// Whether `other` is this deadline: taken from the same `apply`, or
    /// copied from it. Two deadlines from now are two, even when they end at
    /// the same instant.
    pub(crate) fn is_same_as(&self, other: &Self) -> bool {
        self.origin == other.origin && self.at == other.at
    }

    /// Time left at `now`; zero once the deadline passed.
    #[cfg(test)]
    pub(crate) fn time_left_at(&self, now: Instant) -> Duration {
        self.at.saturating_duration_since(now)
    }

    /// Whether the deadline has passed on its clock.
    pub(crate) fn passed(&self) -> bool {
        self.clock.now() >= self.at
    }

    /// Waits on `signal`, whose lock `guard` holds, until it is notified or
    /// the deadline passes (see [`RoundClock::wait_until`]). Returns the guard
    /// and whether the deadline has passed.
    pub(crate) fn wait_until_passed<'a, T: Send + 'static>(
        &self,
        signal: &Arc<Signal<T>>,
        guard: MutexGuard<'a, T>,
    ) -> (MutexGuard<'a, T>, bool) {
        self.clock.wait_until(signal, guard, self.at)
    }
}

fn current_apply() -> Option<ApplyStart> {
    CURRENT_APPLY.with_borrow(Clone::clone)
}

/// Holds the start of the round deadline on this thread, the start of the Host
/// step the running `apply` belongs to, and the clock it is measured on, until
/// it is dropped. Under a round limit, every evaluation in between shares one
/// deadline, counted from this start; without one, each evaluation's deadline
/// starts when it does, on this clock. A clock started inside another keeps
/// the outer start and clock: the deadline bounds the whole `apply`.
pub(crate) struct ApplyClock {
    previous: Option<ApplyStart>,
}

impl ApplyClock {
    #[cfg(test)]
    pub(crate) fn start() -> Self {
        Self::start_at(Instant::now(), RoundClock::real())
    }

    /// A clock that counts from `started`, an earlier instant on `clock`: the
    /// start of the Host step this `apply` belongs to (see [`HostStepClock`]).
    pub(crate) fn start_at(started: Instant, clock: RoundClock) -> Self {
        let previous = current_apply();
        if previous.is_none() {
            CURRENT_APPLY.set(Some(ApplyStart {
                started,
                clock,
                origin: next_origin(),
            }));
        }
        Self { previous }
    }
}

impl Drop for ApplyClock {
    fn drop(&mut self) {
        CURRENT_APPLY.set(self.previous.take());
    }
}

/// The start of the Host step the next `apply` of one Session belongs to.
///
/// A Host can apply several inputs in one step with a deadline of its own, as
/// a Workflows host does when one workflow activation commits several tool
/// results. The Session keys the step on the input's determinism time, which
/// the Workflows host sets to the activation's workflow time: it stays the
/// same for all the inputs of the step and changes between steps. Inputs with
/// the key of the previous one count their deadline from that step's first
/// input, so all their rounds together stay under one limit.
///
/// Two steps with the same key share a start. The deadline then passes
/// earlier than it would otherwise: rounds are cut sooner, never let run past
/// the limit.
#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct HostStepClock {
    current: Option<(u64, Instant)>,
}

impl HostStepClock {
    /// When the step `key` started: the start recorded for its first input
    /// when the previous input had the same key, otherwise `now`, which it
    /// records for the next ones.
    pub(crate) fn start(&mut self, key: u64, now: Instant) -> Instant {
        match self.current {
            Some((current_key, started)) if current_key == key => started,
            _ => {
                self.current = Some((key, now));
                now
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::super::round_clock::ManualClock;
    use super::*;

    /// *Prepare*: A 300 ms deadline that started at a known instant.
    /// *Do*: Read the time left before, at and after it.
    /// *Assert*: It counts down from the start and stays at zero once passed.
    #[test]
    fn time_left_counts_down_from_the_start() {
        // Prepare
        let started = Instant::now();
        let deadline = RoundDeadline::new(RoundClock::real(), started, Duration::from_millis(300));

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
        assert!(first.is_same_as(&second));
        assert!(outside.at() >= before_outside + limit);
    }

    /// *Prepare*: An `apply` on a manual clock that does not move.
    /// *Do*: Take two deadlines from now in it, and two shared by the apply.
    /// *Assert*: The two from now end at the same instant but are two
    /// deadlines, one per round; the two of the apply are one.
    #[test]
    fn deadlines_from_now_are_distinct_even_at_one_instant() {
        // Prepare
        let limit = Duration::from_millis(300);
        let manual = ManualClock::new();
        let _clock = ApplyClock::start_at(manual.now(), manual.clock());

        // Do
        let first = RoundDeadline::from_now(limit);
        let second = RoundDeadline::from_now(limit);
        let shared = RoundDeadline::for_current_apply(limit);
        let shared_again = RoundDeadline::for_current_apply(limit);

        // Assert
        assert_eq!(first.at(), second.at());
        assert!(!first.is_same_as(&second));
        assert!(shared.is_same_as(&shared_again));
        assert!(!shared.is_same_as(&first));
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

    /// *Prepare*: A clock started at an instant 200 ms in the past.
    /// *Do*: Take a deadline inside it, then start another clock inside it.
    /// *Assert*: The deadline counts from the earlier instant, and the inner
    /// clock keeps it.
    #[test]
    fn a_clock_started_at_an_earlier_instant_counts_from_it() {
        // Prepare
        let limit = Duration::from_millis(300);
        let started = Instant::now() - Duration::from_millis(200);
        let _clock = ApplyClock::start_at(started, RoundClock::real());

        // Do
        let deadline = RoundDeadline::for_current_apply(limit);
        let _inner = ApplyClock::start();
        let inner = RoundDeadline::for_current_apply(limit);

        // Assert
        assert_eq!(deadline.at(), started + limit);
        assert_eq!(inner.at(), started + limit);
    }

    /// *Prepare*: A Host step clock and three instants.
    /// *Do*: Start step 7 at the first and second instants, then step 8 at the
    /// third, then step 7 again at the third.
    /// *Assert*: The second input of step 7 keeps the first start; a new key
    /// starts anew, and a key seen before but not just before starts anew too.
    #[test]
    fn inputs_of_one_step_share_its_start() {
        // Prepare
        let mut clock = HostStepClock::default();
        let first = Instant::now();
        let second = first + Duration::from_millis(400);
        let third = first + Duration::from_millis(900);

        // Do / Assert
        assert_eq!(clock.start(7, first), first);
        assert_eq!(clock.start(7, second), first);
        assert_eq!(clock.start(8, third), third);
        assert_eq!(clock.start(7, third), third);
    }

    /// *Prepare*: A Host step clock that started step 7, and a fresh one, as
    /// a Session restored or rebuilt in the middle of the step has.
    /// *Do*: Start step 7 again on both, 1.1 s after its first input.
    /// *Assert*: The live clock keeps the first start; the fresh one starts
    /// the step anew, so the rounds after a rebuild get one more limit.
    #[test]
    fn a_rebuilt_clock_starts_the_same_step_anew() {
        // Prepare
        let first = Instant::now();
        let later = first + Duration::from_millis(1_100);
        let mut live = HostStepClock::default();
        live.start(7, first);
        let mut rebuilt = HostStepClock::default();

        // Do / Assert
        assert_eq!(live.start(7, later), first);
        assert_eq!(rebuilt.start(7, later), later);
    }

    /// *Prepare*: Two inputs of one step, the second 400 ms after the first,
    /// each applied under a clock from the Host step clock.
    /// *Do*: Take a deadline in each apply.
    /// *Assert*: Both end 300 ms after the first input started.
    #[test]
    fn deadlines_of_one_step_end_together() {
        // Prepare
        let limit = Duration::from_millis(300);
        let mut step = HostStepClock::default();
        let first = Instant::now();

        // Do
        let first_deadline = {
            let _clock =
                ApplyClock::start_at(step.start(1_765_800_000_000, first), RoundClock::real());
            RoundDeadline::for_current_apply(limit)
        };
        let second_deadline = {
            let later = first + Duration::from_millis(400);
            let _clock =
                ApplyClock::start_at(step.start(1_765_800_000_000, later), RoundClock::real());
            RoundDeadline::for_current_apply(limit)
        };

        // Assert
        assert_eq!(first_deadline.at(), first + limit);
        assert_eq!(second_deadline.at(), first + limit);
        assert_eq!(
            second_deadline.time_left_at(first + Duration::from_millis(400)),
            Duration::ZERO
        );
    }
}
