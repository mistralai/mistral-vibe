use std::fmt;

/// Why the Core refused to produce a transition.
///
/// The variants answer different questions for the caller:
///
/// - `InvalidState` — the command type is known, but it is not legal in the
///   current idle, running, or compacting state.
/// - `InvalidCorrelation` — an action result does not name an action currently
///   pending in Core.
/// - `OutputTypeMismatch` — a steer names an output type other than the active
///   Turn's. Rendered as `invalid_command` with the code `output_type_mismatch`.
/// - `InvalidCommand` — the command is not valid for the current state or
///   carries malformed input. The Core made no state change; the Runtime should
///   reject the command and keep the session.
/// - `InvalidConfiguration` — a create or reconfigure payload failed validation.
///   Also a caller error, but about configuration rather than a turn, and it
///   names the offending field.
/// - `ContextDoesNotFit` — new model facts, or a new compaction model window,
///   that the Session's context cannot continue under. A configuration refusal
///   of its own, so a caller can tell it from a malformed configuration; it
///   names the refused field.
/// - `Invariant` — a Core invariant was violated. This is a Core bug, not client
///   input, and should be triaged as such rather than blamed on the caller.
///
/// The Session Protocol preserves `InvalidState` and `InvalidCorrelation` as
/// typed rejections. The remaining variants render as `invalid_command` today.
///
/// There is deliberately no "which command" tag: `HarnessSession` already knows
/// the command it is applying and reports it as `command_type`, so carrying it
/// here would duplicate state that cannot disagree.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum CoreError {
    QueueFull,
    InvalidState {
        state: crate::core::step_protocol::CommandState,
    },
    InvalidCorrelation {
        received_action_id: String,
        pending_action_ids: Vec<String>,
    },
    InvalidCommand {
        detail: String,
    },
    /// An `invalid_command` with its own code, `output_type_mismatch`, so a
    /// client can tell the caller to wait for the Turn instead.
    OutputTypeMismatch,
    InvalidConfiguration {
        field: &'static str,
        detail: String,
    },
    ContextDoesNotFit {
        field: &'static str,
        detail: String,
    },
    Invariant {
        detail: String,
    },
}

impl CoreError {
    pub(crate) fn invalid_state(state: crate::core::step_protocol::CommandState) -> Self {
        Self::InvalidState { state }
    }

    pub(crate) fn invalid_correlation(
        received_action_id: impl Into<String>,
        pending_action_ids: Vec<String>,
    ) -> Self {
        Self::InvalidCorrelation {
            received_action_id: received_action_id.into(),
            pending_action_ids,
        }
    }

    pub(crate) fn invalid_command(detail: impl Into<String>) -> Self {
        Self::InvalidCommand {
            detail: detail.into(),
        }
    }

    /// A steer names an output type other than the active Turn's.
    pub(crate) fn output_type_mismatch() -> Self {
        Self::OutputTypeMismatch
    }

    pub(crate) fn invalid_configuration(field: &'static str, detail: impl Into<String>) -> Self {
        Self::InvalidConfiguration {
            field,
            detail: detail.into(),
        }
    }

    pub(crate) fn context_does_not_fit(field: &'static str, detail: impl Into<String>) -> Self {
        Self::ContextDoesNotFit {
            field,
            detail: detail.into(),
        }
    }

    pub(crate) fn invariant(detail: impl Into<String>) -> Self {
        Self::Invariant {
            detail: detail.into(),
        }
    }

    /// The client-facing sentence. Never includes the `field` tag, so the
    /// Session Protocol wire message is unchanged.
    pub(crate) fn detail(&self) -> &str {
        match self {
            Self::QueueFull => "pending notification capacity is full",
            Self::InvalidState { .. } => "command is invalid in the current session state",
            Self::InvalidCorrelation { .. } => "command does not correlate with a pending action",
            Self::OutputTypeMismatch => {
                "the active turn has another output_type; send the message without one or wait for the turn to end"
            }
            Self::InvalidCommand { detail }
            | Self::InvalidConfiguration { detail, .. }
            | Self::ContextDoesNotFit { detail, .. }
            | Self::Invariant { detail } => detail,
        }
    }
}

impl fmt::Display for CoreError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(self.detail())
    }
}

/// Why Core did not open a Session: a checkpoint did not restore, or a Session
/// was not created.
///
/// - `Invalid` — the checkpoint, the configuration, the resume cursor or the
///   history is malformed, or the checkpoint breaks a Core invariant.
/// - `InvalidConfiguration` — Core refused the configuration, which names the
///   offending field.
/// - `ContextDoesNotFit` — the Session's context, restored or seeded, cannot
///   continue under the model facts or the compaction model window of the
///   configuration, named by `field`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) enum RestoreError {
    Invalid(String),
    InvalidConfiguration { field: &'static str, detail: String },
    ContextDoesNotFit { field: &'static str, detail: String },
}

impl From<String> for RestoreError {
    fn from(detail: String) -> Self {
        Self::Invalid(detail)
    }
}

impl From<CoreError> for RestoreError {
    fn from(error: CoreError) -> Self {
        match error {
            CoreError::InvalidConfiguration { field, detail } => {
                Self::InvalidConfiguration { field, detail }
            }
            CoreError::ContextDoesNotFit { field, detail } => {
                Self::ContextDoesNotFit { field, detail }
            }
            error => Self::Invalid(error.detail().to_string()),
        }
    }
}

impl fmt::Display for RestoreError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Invalid(detail)
            | Self::InvalidConfiguration { detail, .. }
            | Self::ContextDoesNotFit { detail, .. } => formatter.write_str(detail),
        }
    }
}
