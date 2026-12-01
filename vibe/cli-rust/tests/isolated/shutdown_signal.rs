//! Shutdown-signal handler installation and signal classification.

use vibe_rs::server::signal;

#[tokio::test]
async fn shutdown_signal_installs_more_than_once() {
    assert!(signal::install().is_ok());
    assert!(signal::install().is_ok());
}

#[cfg(unix)]
#[tokio::test]
async fn wait_reports_distinct_signal_kinds() {
    let mut signals = signal::install().expect("install signals");
    unsafe {
        libc::raise(libc::SIGTERM);
    }
    assert_eq!(signals.wait().await, signal::SignalKind::Terminate);

    unsafe {
        libc::raise(libc::SIGHUP);
    }
    assert_eq!(signals.wait().await, signal::SignalKind::Hangup);

    unsafe {
        libc::raise(libc::SIGINT);
    }
    assert_eq!(signals.wait().await, signal::SignalKind::Interrupt);
}

#[cfg(unix)]
#[tokio::test]
async fn wait_ignoring_interrupt_returns_terminate_or_hangup() {
    let mut signals = signal::install().expect("install signals");
    unsafe {
        libc::raise(libc::SIGINT);
        libc::raise(libc::SIGHUP);
    }
    assert_eq!(
        signals.wait_ignoring_interrupt().await,
        signal::SignalKind::Hangup
    );
}
