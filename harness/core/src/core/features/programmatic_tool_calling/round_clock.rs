//! The clock program round deadlines are measured on.
//!
//! A [`RoundDeadline`](super::RoundDeadline) reads the time and waits for it
//! through its clock: the wait for an isolate and the watchdog that stops a
//! running program both end when the deadline passes on that clock. Core runs
//! on the system's monotonic clock. In Core's own tests the default clock is a
//! [`ManualClock`] instead, which moves only when a test advances it: a test
//! states when a deadline passes instead of waiting for real time to pass it,
//! and a deadline the test does not drive never passes, whatever the load.

use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
use std::time::Instant;

/// State that threads wait on, and the condition variable that wakes them
/// when it changes. [`RoundClock::wait_until`] waits on one until an instant.
pub(crate) struct Signal<T> {
    state: Mutex<T>,
    changed: Condvar,
}

impl<T> Signal<T> {
    pub(crate) fn new(state: T) -> Arc<Self> {
        Arc::new(Self {
            state: Mutex::new(state),
            changed: Condvar::new(),
        })
    }

    pub(crate) fn lock(&self) -> MutexGuard<'_, T> {
        // Every holder leaves the state consistent before code that could
        // panic runs, so a poisoned lock is still safe to use.
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// Wakes every thread waiting on this signal.
    pub(crate) fn notify_all(&self) {
        self.changed.notify_all();
    }
}

/// The clock round deadlines are measured on: a cheap handle to the system's
/// monotonic clock, or in tests to a [`ManualClock`].
#[derive(Clone)]
pub(crate) struct RoundClock {
    source: Source,
}

#[derive(Clone)]
enum Source {
    Real,
    #[cfg(test)]
    Manual(Arc<manual::ManualTime>),
}

/// The clock of a Session, and of a deadline taken outside an `apply`: the
/// system's clock.
#[cfg(not(test))]
impl Default for RoundClock {
    fn default() -> Self {
        Self::real()
    }
}

/// In Core's own tests, the clock of a Session and of a deadline taken
/// outside an `apply` is a manual clock that no one advances, so a deadline a
/// test does not drive never passes.
#[cfg(test)]
impl Default for RoundClock {
    fn default() -> Self {
        ManualClock::new().clock()
    }
}

impl RoundClock {
    /// The system's monotonic clock.
    pub(crate) fn real() -> Self {
        Self {
            source: Source::Real,
        }
    }

    pub(crate) fn now(&self) -> Instant {
        match &self.source {
            Source::Real => Instant::now(),
            #[cfg(test)]
            Source::Manual(time) => time.now(),
        }
    }

    /// Waits on `signal`, whose lock `guard` holds, until it is notified or
    /// `at` passes on this clock, like [`Condvar::wait_timeout`]. It can also
    /// wake early, so callers check their state again. Returns the guard and
    /// whether `at` has passed.
    pub(crate) fn wait_until<'a, T: Send + 'static>(
        &self,
        signal: &Arc<Signal<T>>,
        guard: MutexGuard<'a, T>,
        at: Instant,
    ) -> (MutexGuard<'a, T>, bool) {
        match &self.source {
            Source::Real => {
                let now = Instant::now();
                if now >= at {
                    return (guard, true);
                }
                let (guard, _) = signal
                    .changed
                    .wait_timeout(guard, at - now)
                    .unwrap_or_else(PoisonError::into_inner);
                (guard, Instant::now() >= at)
            }
            #[cfg(test)]
            Source::Manual(time) => time.wait_until(signal, guard, at),
        }
    }
}

impl std::fmt::Debug for RoundClock {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(match self.source {
            Source::Real => "RoundClock::Real",
            #[cfg(test)]
            Source::Manual(_) => "RoundClock::Manual",
        })
    }
}

#[cfg(test)]
pub(crate) use manual::ManualClock;

#[cfg(test)]
mod manual {
    use std::any::TypeId;
    use std::sync::{Arc, Condvar, Mutex, MutexGuard, PoisonError};
    use std::time::{Duration, Instant};

    use super::{RoundClock, Signal, Source};

    /// A clock that moves only when the test advances it. A wait on it ends
    /// when the test advances the clock past the wait's instant, or when its
    /// signal is notified, not because real time passed.
    ///
    /// One guard against a hang, as Rust tests have no timeout of their own:
    /// a single wait that lasts [`BACKSTOP`] of real time, such as a
    /// watchdog's when no test advances the clock or a program that should
    /// stop on its own spins on, aborts the test process with a message. It
    /// never moves the clock, so it cannot make a deadline pass for a test.
    /// It aborts rather than panics because the waiting thread is often not
    /// the test's own (a watchdog), and a panic there would leave the program
    /// spinning and the test hanging.
    #[derive(Clone)]
    pub(crate) struct ManualClock {
        time: Arc<ManualTime>,
    }

    pub(super) struct ManualTime {
        started: Instant,
        backstop: Duration,
        /// The thread that made the clock: the test harness names it after
        /// the test, which the abort message then names.
        made_by: Option<String>,
        state: Mutex<ManualState>,
        waiters_changed: Condvar,
    }

    #[derive(Default)]
    struct ManualState {
        elapsed: Duration,
        next_waiter: u64,
        waiters: Vec<Waiter>,
    }

    /// A wait in progress, which an advance wakes.
    struct Waiter {
        id: u64,
        /// The type of state its signal guards, which tells the waits of
        /// different signals apart.
        waits_on: TypeId,
        wake: Arc<dyn Wake>,
    }

    trait Wake: Send + Sync {
        fn wake(&self);
    }

    impl<T: Send> Wake for Signal<T> {
        fn wake(&self) {
            // A waiter checks the time and starts its wait under this lock,
            // so taking it here means the waiter either reads the new time or
            // already waits and gets the notification.
            drop(self.lock());
            self.notify_all();
        }
    }

    /// The real time after which a wait on a manual clock gives up. A wait on
    /// a clock nobody advances lasts as long as its round runs, plus the queue
    /// for the process's one isolate under a loaded machine, so this is in
    /// minutes: only a test that would otherwise hang reaches it.
    pub(crate) const BACKSTOP: Duration = Duration::from_secs(10 * 60);

    impl ManualClock {
        pub(crate) fn new() -> Self {
            Self::with_backstop(BACKSTOP)
        }

        /// A manual clock whose waits give up after `backstop` of real time.
        pub(crate) fn with_backstop(backstop: Duration) -> Self {
            Self {
                time: Arc::new(ManualTime {
                    started: Instant::now(),
                    backstop,
                    made_by: std::thread::current().name().map(str::to_owned),
                    state: Mutex::new(ManualState::default()),
                    waiters_changed: Condvar::new(),
                }),
            }
        }

        /// A handle that reads and waits on this clock.
        pub(crate) fn clock(&self) -> RoundClock {
            RoundClock {
                source: Source::Manual(self.time.clone()),
            }
        }

        pub(crate) fn now(&self) -> Instant {
            self.time.now()
        }

        /// Moves the clock forward by `by` and wakes every wait on it.
        pub(crate) fn advance(&self, by: Duration) {
            let waiters = {
                let mut state = self.time.state();
                state.elapsed += by;
                state
                    .waiters
                    .iter()
                    .map(|waiter| waiter.wake.clone())
                    .collect::<Vec<_>>()
            };
            for waiter in waiters {
                waiter.wake();
            }
        }

        /// Blocks until a thread waits on this clock with a `Signal<T>`, so a
        /// test advances the clock only once that wait has started.
        ///
        /// # Panics
        ///
        /// When no such wait starts within [`BACKSTOP`] of real time.
        pub(crate) fn wait_for_waiter_on<T: 'static>(&self) {
            let waits_on = TypeId::of::<T>();
            let state = self.time.state();
            let (_state, timeout) = self
                .time
                .waiters_changed
                .wait_timeout_while(state, BACKSTOP, |state| {
                    !state
                        .waiters
                        .iter()
                        .any(|waiter| waiter.waits_on == waits_on)
                })
                .unwrap_or_else(PoisonError::into_inner);
            assert!(
                !timeout.timed_out(),
                "no thread waited on the manual clock with a {}",
                std::any::type_name::<T>()
            );
        }
    }

    impl ManualTime {
        pub(super) fn now(&self) -> Instant {
            self.now_in(&self.state())
        }

        fn now_in(&self, state: &ManualState) -> Instant {
            self.started + state.elapsed
        }

        pub(super) fn wait_until<'a, T: Send + 'static>(
            &self,
            signal: &Arc<Signal<T>>,
            guard: MutexGuard<'a, T>,
            at: Instant,
        ) -> (MutexGuard<'a, T>, bool) {
            let id = {
                let mut state = self.state();
                if self.now_in(&state) >= at {
                    return (guard, true);
                }
                let id = state.next_waiter;
                state.next_waiter += 1;
                state.waiters.push(Waiter {
                    id,
                    waits_on: TypeId::of::<T>(),
                    wake: signal.clone(),
                });
                self.waiters_changed.notify_all();
                id
            };
            let (guard, waited) = signal
                .changed
                .wait_timeout(guard, self.backstop)
                .unwrap_or_else(PoisonError::into_inner);
            let mut state = self.state();
            state.waiters.retain(|waiter| waiter.id != id);
            if waited.timed_out() {
                eprintln!(
                    "no test advanced the round clock within {:?} of real time: a wait on the \
                     manual clock made by {} got no wake-up, so a program or wait never ended; \
                     advance the test's ManualClock or fix the stop",
                    self.backstop,
                    self.made_by.as_deref().unwrap_or("an unnamed thread")
                );
                std::process::abort();
            }
            (guard, self.now_in(&state) >= at)
        }

        fn state(&self) -> MutexGuard<'_, ManualState> {
            self.state.lock().unwrap_or_else(PoisonError::into_inner)
        }
    }
}

#[cfg(test)]
mod tests {
    use std::thread;
    use std::time::{Duration, Instant};

    use super::*;

    /// *Prepare*: A manual clock, and a thread that waits on a signal until
    /// 100 ms from now on that clock.
    /// *Do*: Once it waits, advance the clock by 100 ms.
    /// *Assert*: The wait ends and reports the instant passed; the clock reads
    /// 100 ms later, though no such time passed for real.
    #[test]
    fn advancing_past_the_instant_wakes_its_waiter() {
        // Prepare
        let manual = ManualClock::new();
        let clock = manual.clock();
        let started = clock.now();
        let signal = Signal::new(false);

        thread::scope(|scope| {
            let waiter = scope.spawn(|| {
                let guard = signal.lock();
                let (_guard, passed) =
                    clock.wait_until(&signal, guard, started + Duration::from_millis(100));
                passed
            });

            // Do
            manual.wait_for_waiter_on::<bool>();
            manual.advance(Duration::from_millis(100));

            // Assert
            assert!(waiter.join().unwrap());
        });
        assert_eq!(clock.now(), started + Duration::from_millis(100));
    }

    /// *Prepare*: A manual clock, and a thread that waits on a signal until
    /// 100 ms from now on that clock.
    /// *Do*: Once it waits, change the signal's state and notify it.
    /// *Assert*: The wait ends with the new state and reports the instant has
    /// not passed.
    #[test]
    fn a_notify_wakes_its_waiter_before_the_instant() {
        // Prepare
        let manual = ManualClock::new();
        let clock = manual.clock();
        let at = clock.now() + Duration::from_millis(100);
        let signal = Signal::new(false);

        thread::scope(|scope| {
            let waiter = scope.spawn(|| {
                let guard = signal.lock();
                let (guard, passed) = clock.wait_until(&signal, guard, at);
                (*guard, passed)
            });

            // Do
            manual.wait_for_waiter_on::<bool>();
            *signal.lock() = true;
            signal.notify_all();

            // Assert
            assert_eq!(waiter.join().unwrap(), (true, false));
        });
    }

    /// *Prepare*: A manual clock advanced 200 ms, and the real clock.
    /// *Do*: Wait on each until an instant that has already passed on it.
    /// *Assert*: Both waits return at once and report the instant passed.
    #[test]
    fn a_wait_for_a_passed_instant_returns_at_once() {
        // Prepare
        let manual = ManualClock::new();
        let started = manual.now();
        manual.advance(Duration::from_millis(200));
        let real = RoundClock::real();
        let signal = Signal::new(());

        // Do
        let (guard, manual_passed) =
            manual
                .clock()
                .wait_until(&signal, signal.lock(), started + Duration::from_millis(100));
        drop(guard);
        let (_guard, real_passed) = real.wait_until(&signal, signal.lock(), Instant::now());

        // Assert
        assert!(manual_passed);
        assert!(real_passed);
    }

    /// Set in the child process of
    /// [`a_wait_no_test_advances_past_the_backstop_aborts_the_test_process`].
    const FORGOTTEN_ADVANCE_CHILD: &str = "ROUND_CLOCK_FORGOTTEN_ADVANCE_CHILD";

    /// *Prepare*: This test's own binary, run again as a child process that
    /// runs only this test, with a marker in its environment.
    /// *Do*: In the child, wait on a manual clock whose backstop is 20 ms of
    /// real time until an instant a minute away, and never advance the
    /// clock, as a test that forgets to advance it does.
    /// *Assert*: The child does not get a passed deadline from the wait: it
    /// aborts, fails, and says that no test advanced the clock.
    #[test]
    fn a_wait_no_test_advances_past_the_backstop_aborts_the_test_process() {
        if std::env::var_os(FORGOTTEN_ADVANCE_CHILD).is_some() {
            let manual = ManualClock::with_backstop(Duration::from_millis(20));
            let clock = manual.clock();
            let signal = Signal::new(());
            let _ = clock.wait_until(
                &signal,
                signal.lock(),
                clock.now() + Duration::from_secs(60),
            );
            // Reached only when the backstop lets the wait return.
            std::process::exit(0);
        }
        // Prepare
        let module = module_path!()
            .split_once("::")
            .map_or(module_path!(), |(_, path)| path);
        let name =
            format!("{module}::a_wait_no_test_advances_past_the_backstop_aborts_the_test_process");

        // Do
        let child = std::process::Command::new(std::env::current_exe().unwrap())
            .args(["--exact", &name, "--nocapture", "--test-threads=1"])
            .env(FORGOTTEN_ADVANCE_CHILD, "1")
            .output()
            .unwrap();

        // Assert
        let stderr = String::from_utf8_lossy(&child.stderr);
        assert!(!child.status.success(), "{stderr}");
        assert!(
            stderr.contains("no test advanced the round clock"),
            "{stderr}"
        );
    }

    /// *Prepare*: The real clock and an instant 20 ms from now.
    /// *Do*: Wait on a signal no one notifies until the wait reports the
    /// instant passed.
    /// *Assert*: The real clock reads the instant or later.
    #[test]
    fn a_real_wait_ends_once_the_instant_passes() {
        // Prepare
        let clock = RoundClock::real();
        let at = clock.now() + Duration::from_millis(20);
        let signal = Signal::new(());

        // Do
        let mut guard = signal.lock();
        loop {
            let (next, passed) = clock.wait_until(&signal, guard, at);
            guard = next;
            if passed {
                break;
            }
        }

        // Assert
        assert!(clock.now() >= at);
    }
}
