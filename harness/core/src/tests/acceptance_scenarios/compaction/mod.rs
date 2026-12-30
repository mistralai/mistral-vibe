//! Compaction scenarios, split by concern; `support` holds the shared builders
//! and matchers.

use super::*;
use crate::core::testing::{
    add_always_hook, agent_request_estimate, assistant_text, compaction_action_id,
    summary_request_estimate,
};
use crate::core::{InputModality, Message};

mod check;
mod cut_off;
mod hook_context;
mod image;
mod instructions;
mod model_instruction;
mod post_compaction;
mod rebuild;
mod refusal;
mod rejected;
mod requests;
mod standalone;
mod summary_envelope;
mod support;
mod turn_labels;
mod usage;

use support::*;
