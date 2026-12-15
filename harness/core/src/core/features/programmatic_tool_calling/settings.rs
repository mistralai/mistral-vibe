use std::time::Duration;

use serde::{Deserialize, Serialize};

use crate::core::error::CoreError;

/// Longest one evaluation round runs when `max_round_ms` is omitted.
pub(crate) const DEFAULT_ROUND_DEADLINE: Duration = Duration::from_secs(2);

/// An on/off switch whose omission means enabled, so settings recorded before
/// the switch existed keep their tools.
#[derive(Clone, Copy, Debug, Default, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub(crate) enum Switch {
    #[default]
    Enabled,
    Disabled,
}

impl Switch {
    pub(crate) fn is_enabled(&self) -> bool {
        matches!(self, Self::Enabled)
    }
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(deny_unknown_fields)]
pub(crate) struct Settings {
    /// Whether the Session exposes `run_typescript` and the `tools.<group>.<function>` catalog,
    /// with `search_tool_functions` when the catalog has more than `tools.self`.
    #[serde(default, skip_serializing_if = "Switch::is_enabled")]
    pub mode: Switch,
    /// Whether the programmatic catalog includes `tools.self.sleep`.
    #[serde(default, skip_serializing_if = "Switch::is_enabled")]
    pub sleep: Switch,
    pub max_effects: u32,
    pub max_operations: u32,
    /// Time budget of one program: wall-clock time, paused while an
    /// operation waits for an approval or a hook.
    pub max_elapsed_ms: u64,
    pub max_sleep_ms: u64,
    /// Longest one evaluation round runs, validation replays included, before
    /// Core stops the program. A round runs synchronously on the thread that applies the input, so a
    /// Host whose thread has its own deadline sets this below it. Omitted
    /// means `DEFAULT_ROUND_DEADLINE`, which is also the largest value.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub max_round_ms: Option<u64>,
}

impl Settings {
    pub(crate) fn is_enabled(&self) -> bool {
        self.mode.is_enabled()
    }

    pub(crate) fn offers_sleep(&self) -> bool {
        self.mode.is_enabled() && self.sleep.is_enabled()
    }

    /// The execution deadline of one evaluation round.
    pub(crate) fn round_deadline(&self) -> Duration {
        self.max_round_ms
            .map_or(DEFAULT_ROUND_DEADLINE, Duration::from_millis)
    }

    pub(crate) fn validate(&self) -> Result<(), CoreError> {
        if self.max_round_ms.is_some_and(|max_round_ms| {
            max_round_ms == 0 || u128::from(max_round_ms) > DEFAULT_ROUND_DEADLINE.as_millis()
        }) {
            return Err(CoreError::invalid_configuration(
                "settings.tools.programmatic.max_round_ms",
                "settings.tools.programmatic.max_round_ms must be between 1 and 2000",
            ));
        }
        if self.max_sleep_ms == 0 {
            return Err(CoreError::invalid_configuration(
                "settings.tools.programmatic.max_sleep_ms",
                "settings.tools.programmatic.max_sleep_ms must be greater than zero",
            ));
        }
        if self.max_elapsed_ms == 0 {
            return Err(CoreError::invalid_configuration(
                "settings.tools.programmatic.max_elapsed_ms",
                "settings.tools.programmatic.max_elapsed_ms must be greater than zero",
            ));
        }
        if self.max_effects == 0 {
            return Err(CoreError::invalid_configuration(
                "settings.tools.programmatic.max_effects",
                "settings.tools.programmatic.max_effects must be greater than zero",
            ));
        }
        if self.max_operations == 0 {
            return Err(CoreError::invalid_configuration(
                "settings.tools.programmatic.max_operations",
                "settings.tools.programmatic.max_operations must be greater than zero",
            ));
        }
        if self.max_operations < self.max_effects {
            return Err(CoreError::invalid_configuration(
                "settings.tools.programmatic.max_operations",
                "settings.tools.programmatic.max_operations must be greater than or equal to settings.tools.programmatic.max_effects",
            ));
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use super::*;

    fn settings(max_round_ms: Option<u64>) -> Settings {
        Settings {
            mode: Switch::Enabled,
            sleep: Switch::Enabled,
            max_effects: 128,
            max_operations: 1024,
            max_elapsed_ms: 60_000,
            max_sleep_ms: 30_000,
            max_round_ms,
        }
    }

    /// *Prepare*: Settings with each kind of round deadline.
    /// *Do*: Validate them and read the deadline.
    /// *Assert*: Omitted means the default, and 1..=2000 ms is accepted as given.
    #[rstest]
    #[case::omitted(None, DEFAULT_ROUND_DEADLINE)]
    #[case::shortest(Some(1), Duration::from_millis(1))]
    #[case::below_default(Some(1_000), Duration::from_millis(1_000))]
    #[case::default(Some(2_000), DEFAULT_ROUND_DEADLINE)]
    fn accepts_round_deadlines_up_to_the_default(
        #[case] max_round_ms: Option<u64>,
        #[case] expected: Duration,
    ) {
        let settings = settings(max_round_ms);

        settings.validate().unwrap();

        assert_eq!(settings.round_deadline(), expected);
    }

    /// *Prepare*: Settings whose round deadline is zero or above the default.
    /// *Do*: Validate them.
    /// *Assert*: Validation names `max_round_ms`.
    #[rstest]
    #[case::zero(0)]
    #[case::above_default(2_001)]
    fn rejects_round_deadlines_outside_the_range(#[case] max_round_ms: u64) {
        let error = settings(Some(max_round_ms)).validate().unwrap_err();

        assert!(error.to_string().contains("max_round_ms"), "{error}");
    }

    /// *Prepare*: Settings recorded before `max_round_ms` existed.
    /// *Do*: Deserialize and serialize them again.
    /// *Assert*: The field is omitted both ways, so recorded settings keep their bytes.
    #[test]
    fn an_omitted_round_deadline_is_not_serialized() {
        let recorded = serde_json::json!({
            "max_effects": 128,
            "max_operations": 1024,
            "max_elapsed_ms": 60_000,
            "max_sleep_ms": 30_000,
        });

        let settings: Settings = serde_json::from_value(recorded.clone()).unwrap();

        assert_eq!(settings, self::settings(None));
        assert_eq!(serde_json::to_value(&settings).unwrap(), recorded);
    }
}
