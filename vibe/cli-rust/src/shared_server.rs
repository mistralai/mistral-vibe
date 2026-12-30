//! The shared app server's client side (ADR 0023): hello, find, elect, start detached, or fall back.

mod attempt;
pub mod command;
mod connect;
mod elect;
pub mod endpoint;
mod environment;
pub mod gates;
pub mod heartbeat;
pub mod hello;
pub mod host_ids;
pub mod key;
pub mod mode;
pub mod outcome;
#[cfg(windows)]
mod pipe;
pub mod reconnect;
pub mod registry;
pub mod report;
pub mod run_dir;
pub mod server_env;
pub mod spawn;
mod start;
pub mod status;
pub mod stop;
pub mod telemetry;
pub mod terminate;
#[cfg(unix)]
mod unix_detach;
#[cfg(windows)]
pub mod win;

pub use attempt::refusal;
pub use connect::{connect, rendezvous_for, resolved_vibe_home, Attempted, SharedConnection};
pub use elect::{descends_from, parent_pid};
pub use endpoint::SharedEndpoint;
pub use environment::{connection_environment, ConnectionEnvironment};
pub use mode::ServerMode;
pub use outcome::{ConnectReport, FallbackReason, Outcome, SpawnError};
pub use start::{spawn_private, start_server, SharedLaunch, Started};
