use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "mode", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Mode {
    Disabled,
    Enabled {
        /// The Runtime's policy: a process's end starts a Turn in this idle agent.
        #[serde(default, skip_serializing_if = "std::ops::Not::not")]
        ends_wake_idle_agent: bool,
    },
}

impl Mode {
    #[cfg(test)]
    pub(crate) const ENABLED: Self = Self::Enabled {
        ends_wake_idle_agent: false,
    };

    pub(crate) fn is_enabled(self) -> bool {
        matches!(self, Self::Enabled { .. })
    }

    /// Whether a process that ends after the final answer starts a new Turn here.
    pub(crate) fn ends_wake_idle_agent(self) -> bool {
        matches!(
            self,
            Self::Enabled {
                ends_wake_idle_agent: true
            }
        )
    }

    pub(crate) fn changes_system_prompt(self, next: Self) -> bool {
        self != next
    }
}
