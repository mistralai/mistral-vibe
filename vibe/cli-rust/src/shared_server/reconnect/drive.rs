//! The reconnect loop: attempts with growing, jittered waits until one lands, one is refused for
//! good, or the window closes.

use std::future::Future;
use std::time::{Duration, Instant};

use tokio::sync::mpsc;

use super::{Failure, ATTEMPT_LIMIT, REFUSALS_BEFORE_FINAL};
use crate::clock;
use crate::shared_server::FallbackReason;

/// The longest wait between two attempts.
pub const MAX_DELAY: Duration = Duration::from_secs(15);

/// The wait before attempt `attempt`: a random share of a second first, so CLIs that lost the
/// same server do not elect at once, then doubling up to `MAX_DELAY`. `jitter` is in `0..=1`.
pub fn delay(attempt: u32, jitter: f64) -> Duration {
    let jitter = jitter.clamp(0.0, 1.0);
    if attempt <= 1 {
        return Duration::from_secs(1).mul_f64(jitter);
    }
    let base = Duration::from_secs(1)
        .saturating_mul(1 << (attempt - 2).min(8))
        .min(MAX_DELAY);
    base.mul_f64(0.5 + jitter / 2.0)
}

/// What the reconnect task tells the event loop.
#[derive(Debug)]
pub enum Progress<T> {
    /// Attempt `attempt` starts, with `left` before the window closes.
    Attempt { attempt: u32, left: Duration },
    /// Attempt `attempt` reconnected and resumed the session.
    Landed { attempt: u32, landed: Box<T> },
    /// No attempt worked; the reason of the last one.
    GaveUp(String),
}

/// The clock, waits and randomness of the loop, so tests run it on their own time.
pub trait Pacer {
    fn now(&mut self) -> Instant;
    fn jitter(&mut self) -> f64;
    fn sleep(&mut self, wait: Duration) -> impl Future<Output = ()> + Send;
}

/// The machine clock and the system RNG.
pub struct RealPacer;

impl Pacer for RealPacer {
    fn now(&mut self) -> Instant {
        clock::real_now()
    }

    fn jitter(&mut self) -> f64 {
        jitter()
    }

    fn sleep(&mut self, wait: Duration) -> impl Future<Output = ()> + Send {
        clock::sleep_real(wait)
    }
}

/// Run attempts until `try_once` lands, fails for good, is refused the same way
/// `REFUSALS_BEFORE_FINAL` times in a row, or the next one would start past `deadline`.
pub async fn drive<T, P, F, Fut>(
    deadline: Instant,
    tx: mpsc::Sender<Progress<T>>,
    mut pacer: P,
    mut try_once: F,
) where
    P: Pacer,
    F: FnMut(u32) -> Fut,
    Fut: Future<Output = Result<T, Failure>>,
{
    let mut reason = "the app server did not come back".to_owned();
    let mut refused: Option<(String, u32)> = None;
    for attempt in 1.. {
        let wait = delay(attempt, pacer.jitter());
        let now = pacer.now();
        if now + wait >= deadline {
            break;
        }
        let left = deadline.saturating_duration_since(now);
        if tx.send(Progress::Attempt { attempt, left }).await.is_err() {
            return;
        }
        pacer.sleep(wait).await;
        let budget = deadline
            .saturating_duration_since(pacer.now())
            .min(ATTEMPT_LIMIT);
        let outcome = match tokio::time::timeout(budget, try_once(attempt)).await {
            Ok(outcome) => outcome,
            Err(_) => Err(out_of_time(pacer.now(), deadline)),
        };
        match outcome {
            Ok(landed) => {
                let landed = Box::new(landed);
                let _ = tx.send(Progress::Landed { attempt, landed }).await;
                return;
            }
            Err(Failure::Fatal(fatal)) => {
                let _ = tx.send(Progress::GaveUp(fatal)).await;
                return;
            }
            Err(Failure::Refused { code, reason: why }) => {
                let streak = match refused.take() {
                    Some((last, streak)) if last == code => streak + 1,
                    _ => 1,
                };
                tracing::info!(
                    attempt,
                    streak,
                    reason = why,
                    "shared app server reconnect refused"
                );
                if streak >= REFUSALS_BEFORE_FINAL {
                    let _ = tx.send(Progress::GaveUp(why)).await;
                    return;
                }
                refused = Some((code, streak));
                reason = why;
            }
            Err(Failure::Retry(retry)) => {
                refused = None;
                tracing::info!(
                    attempt,
                    reason = retry,
                    "shared app server reconnect failed"
                );
                reason = retry;
            }
        }
    }
    let _ = tx.send(Progress::GaveUp(reason)).await;
}

fn out_of_time(now: Instant, deadline: Instant) -> Failure {
    let reason = FallbackReason::NotResponding.why();
    if now < deadline {
        Failure::Retry(reason)
    } else {
        Failure::Fatal(reason)
    }
}

/// A uniform share in `0..=1`, from the system RNG or else this process's id.
pub fn jitter() -> f64 {
    let mut byte = [0u8; 1];
    if getrandom::fill(&mut byte).is_err() {
        byte[0] = std::process::id() as u8;
    }
    f64::from(byte[0]) / 255.0
}
