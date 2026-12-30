//! The reconnect driver on an injected clock: when attempts land, stop at a refusal, or run out.

use std::future::Future;
use std::time::{Duration, Instant};

use tokio::sync::mpsc;
use vibe_rs::shared_server::heartbeat::STUCK_AFTER;
use vibe_rs::shared_server::reconnect::{
    drive, window, Failure, Pacer, Progress, REFUSALS_BEFORE_FINAL,
};
use vibe_rs::shared_server::FallbackReason;

struct Clocked {
    now: Instant,
}

impl Pacer for Clocked {
    fn now(&mut self) -> Instant {
        self.now
    }

    fn jitter(&mut self) -> f64 {
        0.5
    }

    fn sleep(&mut self, wait: Duration) -> impl Future<Output = ()> + Send {
        self.now += wait;
        std::future::ready(())
    }
}

async fn run(
    span: Duration,
    outcomes: Vec<Result<&'static str, Failure>>,
) -> Vec<Progress<&'static str>> {
    let (tx, mut rx) = mpsc::channel(256);
    let start = Instant::now();
    let mut outcomes = outcomes.into_iter();
    let pacer = Clocked { now: start };
    drive(start + span, tx, pacer, |_| {
        let next = outcomes.next().expect("an outcome per attempt");
        async move { next }
    })
    .await;
    let mut seen = Vec::new();
    while let Ok(progress) = rx.try_recv() {
        seen.push(progress);
    }
    seen
}

fn attempts(seen: &[Progress<&'static str>]) -> Vec<u32> {
    seen.iter()
        .filter_map(|progress| match progress {
            Progress::Attempt { attempt, .. } => Some(*attempt),
            _ => None,
        })
        .collect()
}

#[tokio::test]
async fn the_driver_retries_until_an_attempt_lands() {
    let seen = run(
        Duration::from_secs(60),
        vec![
            Err(Failure::Retry("no server".into())),
            Err(Failure::Retry("session busy".into())),
            Ok("connection"),
        ],
    )
    .await;
    assert_eq!(attempts(&seen), [1, 2, 3]);
    assert!(matches!(
        seen.last(),
        Some(Progress::Landed { attempt: 3, landed }) if **landed == "connection"
    ));
}

#[tokio::test]
async fn the_driver_stops_at_a_final_refusal() {
    let seen = run(
        Duration::from_secs(60),
        vec![Err(Failure::Fatal("gone".into()))],
    )
    .await;
    assert_eq!(attempts(&seen), [1]);
    assert!(matches!(seen.last(), Some(Progress::GaveUp(reason)) if reason == "gone"));
}

#[tokio::test]
async fn the_driver_gives_up_when_the_window_closes_with_the_last_reason() {
    let span = Duration::from_secs(60);
    let outcomes = (1..=64)
        .map(|n| Err(Failure::Retry(format!("try {n}"))))
        .collect();
    let seen = run(span, outcomes).await;
    let tried = attempts(&seen);
    assert!(tried.len() >= 5 && tried.len() < 20, "{tried:?}");
    let last = format!("try {}", tried.len());
    assert!(matches!(seen.last(), Some(Progress::GaveUp(reason)) if *reason == last));
    let lefts: Vec<Duration> = seen
        .iter()
        .filter_map(|progress| match progress {
            Progress::Attempt { left, .. } => Some(*left),
            _ => None,
        })
        .collect();
    assert!(lefts.windows(2).all(|pair| pair[0] > pair[1]), "{lefts:?}");
    assert!(lefts.iter().all(|left| *left <= span));
}

fn refused(code: &str) -> Result<&'static str, Failure> {
    Err(Failure::Refused {
        code: code.into(),
        reason: format!("the shared app server refused this CLI ({code})"),
    })
}

#[tokio::test]
async fn a_refusal_from_a_racy_check_retries_and_the_next_attempt_lands() {
    let seen = run(
        Duration::from_secs(180),
        vec![refused("started_by_a_session"), Ok("connection")],
    )
    .await;
    assert_eq!(attempts(&seen), [1, 2]);
    assert!(matches!(
        seen.last(),
        Some(Progress::Landed { attempt: 2, .. })
    ));
}

#[tokio::test]
async fn the_same_refusal_on_consecutive_attempts_ends_the_reconnect_early() {
    let outcomes = (0..64).map(|_| refused("not_vibe_cli")).collect();
    let seen = run(Duration::from_secs(180), outcomes).await;
    let tried = attempts(&seen);
    assert_eq!(tried.len(), REFUSALS_BEFORE_FINAL as usize, "{tried:?}");
    assert!(matches!(
        seen.last(),
        Some(Progress::GaveUp(reason)) if reason == "the shared app server refused this CLI (not_vibe_cli)"
    ));
}

#[tokio::test]
async fn refusals_broken_by_another_failure_or_another_code_start_over() {
    let seen = run(
        Duration::from_secs(180),
        vec![
            refused("not_vibe_cli"),
            refused("not_vibe_cli"),
            Err(Failure::Retry("no server".into())),
            refused("not_vibe_cli"),
            refused("started_by_a_session"),
            refused("not_vibe_cli"),
            Ok("connection"),
        ],
    )
    .await;
    assert!(matches!(
        seen.last(),
        Some(Progress::Landed { attempt: 7, .. })
    ));
}

struct Paused {
    origin: Instant,
    started: tokio::time::Instant,
}

impl Paused {
    fn new() -> Self {
        Self {
            origin: Instant::now(),
            started: tokio::time::Instant::now(),
        }
    }
}

impl Pacer for Paused {
    fn now(&mut self) -> Instant {
        self.origin + (tokio::time::Instant::now() - self.started)
    }

    fn jitter(&mut self) -> f64 {
        0.5
    }

    fn sleep(&mut self, wait: Duration) -> impl Future<Output = ()> + Send {
        tokio::time::sleep(wait)
    }
}

async fn accepted_and_never_answered(listener: &tokio::net::UnixListener) -> Result<(), Failure> {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    let mut stream =
        tokio::net::UnixStream::connect(listener.local_addr().unwrap().as_pathname().unwrap())
            .await
            .map_err(|error| Failure::Retry(error.to_string()))?;
    stream
        .write_all(b"{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"session/resume\"}\n")
        .await
        .map_err(|error| Failure::Retry(error.to_string()))?;
    let mut answer = Vec::new();
    let _ = stream.read_to_end(&mut answer).await;
    Err(Failure::Retry("the server hung up".into()))
}

fn silent_server() -> (tempfile::TempDir, tokio::net::UnixListener) {
    let dir = tempfile::Builder::new()
        .prefix("vr")
        .tempdir_in("/tmp")
        .unwrap();
    let listener = tokio::net::UnixListener::bind(dir.path().join("s")).unwrap();
    (dir, listener)
}

async fn drive_paused(
    span: Duration,
    try_once: impl FnMut(
        u32,
    ) -> std::pin::Pin<
        Box<dyn Future<Output = Result<&'static str, Failure>> + Send>,
    >,
) -> (Vec<Progress<&'static str>>, Duration) {
    let (tx, mut rx) = mpsc::channel(256);
    let mut pacer = Paused::new();
    let start = pacer.now();
    let began = tokio::time::Instant::now();
    tokio::time::timeout(span * 4, drive(start + span, tx, pacer, try_once))
        .await
        .expect("the reconnect ends by its window, whatever an attempt waits on");
    let took = tokio::time::Instant::now() - began;
    let mut seen = Vec::new();
    while let Ok(progress) = rx.try_recv() {
        seen.push(progress);
    }
    (seen, took)
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn an_attempt_a_server_accepts_and_never_answers_ends_with_the_window() {
    let (_dir, listener) = silent_server();
    let listener = std::sync::Arc::new(listener);
    let span = Duration::from_secs(40);
    let (seen, took) = drive_paused(span, move |_| {
        let listener = listener.clone();
        Box::pin(async move {
            accepted_and_never_answered(&listener)
                .await
                .map(|()| "never")
        })
    })
    .await;
    assert!(took <= span, "{took:?}");
    assert!(
        matches!(
            seen.last(),
            Some(Progress::GaveUp(reason)) if *reason == FallbackReason::NotResponding.why()
        ),
        "{seen:?}"
    );
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn a_hung_attempt_with_window_left_is_retried_and_the_next_one_lands() {
    let (_dir, listener) = silent_server();
    let listener = std::sync::Arc::new(listener);
    let span = window(STUCK_AFTER);
    let (seen, took) = drive_paused(span, move |attempt| {
        let listener = listener.clone();
        Box::pin(async move {
            if attempt == 1 {
                accepted_and_never_answered(&listener)
                    .await
                    .map(|()| "never")
            } else {
                Ok("connection")
            }
        })
    })
    .await;
    assert!(took < span, "{took:?}");
    assert_eq!(attempts(&seen), [1, 2]);
    assert!(matches!(
        seen.last(),
        Some(Progress::Landed { attempt: 2, landed }) if **landed == "connection"
    ));
}
