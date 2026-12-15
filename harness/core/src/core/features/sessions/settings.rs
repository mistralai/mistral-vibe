use serde::{Deserialize, Serialize};

/// Whether the Session offers `tools.sessions`. Experimental: disabled unless
/// the Runtime enables it.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(tag = "mode", rename_all = "snake_case", deny_unknown_fields)]
pub(crate) enum Mode {
    #[default]
    Disabled,
    Enabled,
}

impl Mode {
    pub(crate) fn is_enabled(&self) -> bool {
        matches!(self, Self::Enabled)
    }

    pub(crate) fn is_disabled(&self) -> bool {
        !self.is_enabled()
    }
}
