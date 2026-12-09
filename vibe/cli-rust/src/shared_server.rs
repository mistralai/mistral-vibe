//! The shared app server's client side (ADR 0023): hello, find, elect, start detached, or fall back.

#[cfg(unix)]
mod attempt;
pub mod command;
#[cfg(unix)]
mod connect;
#[cfg(unix)]
mod elect;
mod environment;
pub mod gates;
pub mod hello;
pub mod host_ids;
pub mod key;
pub mod outcome;
pub mod registry;
pub mod report;
#[cfg(unix)]
pub mod run_dir;
#[cfg(unix)]
pub mod spawn;
mod start;
#[cfg(unix)]
pub mod status;
#[cfg(unix)]
pub mod stop;
pub mod telemetry;
#[cfg(unix)]
pub mod terminate;

#[cfg(unix)]
pub use attempt::refusal;
#[cfg(unix)]
pub use connect::{connect, endpoint_for, resolved_vibe_home, Attempted, SharedConnection};
#[cfg(unix)]
pub use elect::parent_pid;
pub use environment::{connection_environment, ConnectionEnvironment};
pub use outcome::{ConnectReport, FallbackReason, Outcome};
pub use start::{start_server, SharedLaunch, Started};
