use crate::core::wire::content::ContentBlock;
use crate::core::wire::message::UnknownFields;
use crate::core::wire::tool::ProtocolError;

/// How a turn ended.
///
/// `Rejected` is distinct from `Completed` because the Core knows why the turn
/// produced no answer. The Session Protocol reports it as a completed turn whose
/// output is the reason, with the stop reason `rejected`.
#[derive(Clone, Debug, PartialEq)]
pub(crate) enum TurnOutcome {
    Completed {
        output: Vec<ContentBlock>,
        unknown: UnknownFields,
    },
    Rejected {
        reason: String,
        unknown: UnknownFields,
    },
    Failed {
        error: ProtocolError,
        /// Keys the `Failed` object itself carries.
        unknown: UnknownFields,
        /// Keys the `error` object carries.
        error_unknown: UnknownFields,
    },
    Interrupted {
        reason: Option<String>,
        unknown: UnknownFields,
    },
}
