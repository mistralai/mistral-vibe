//! Slash commands: the table, dispatch, and the heavy /stress command.

pub mod agent;
pub mod branch;
pub mod cd;
pub mod clear;
#[allow(clippy::module_inception)]
mod commands;
pub mod compact;
pub mod compact_queue;
mod dispatch;
pub mod event;
pub mod export;
pub mod gate;
pub mod login;
pub mod logout;
pub mod provider_auth;
mod raw;
pub mod reply;
pub mod retry;
pub mod retry_prompt;
pub mod shell;
pub mod simple;
pub mod stress;
pub mod submission;
mod thinking;
pub mod waiting;
pub mod whoami;

pub use commands::{
    argument_hint, builtin, drops_queue, entries, is_side_channel, parse, removed, runs,
    waits_for_jobs, Feature,
};
pub use event::{spawn_session, CommandEvent};
