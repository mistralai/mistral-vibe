pub(super) mod candidate;

use super::lifecycle_hooks::PendingLifecycleHook;

pub(in crate::core::turn) enum AgentCompletionPlan {
    AwaitCompletion { action_id: String },
    AwaitPreLlmHook { pending: Box<PendingLifecycleHook> },
}
