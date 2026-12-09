//! The shared app server's label of the client holding a session: `leaseHolder.client` and `held_by_another_connection`'s `data.holder`.

use serde::Deserialize;
use serde_json::Value;

use super::types::RpcError;

/// Each part `None` when the server could not tell.
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct HolderLabel {
    pub client_pid: Option<u32>,
    pub executable: Option<String>,
    pub terminal: Option<String>,
}

impl HolderLabel {
    /// A lease holder's `client`, or a refusal's `holder`; `None` when absent or torn.
    pub fn from_value(value: Option<&Value>) -> Option<Self> {
        value
            .filter(|value| value.is_object())
            .and_then(|value| Self::deserialize(value).ok())
    }

    /// The holder a `held_by_another_connection` refusal names, all parts unknown when it names none.
    pub fn of_refusal(rpc: &RpcError) -> Option<Self> {
        let data = rpc.data.as_ref()?;
        let held = rpc.code() == "conflict"
            && data.get("reason").and_then(Value::as_str) == Some("held_by_another_connection");
        held.then(|| Self::from_value(data.get("holder")).unwrap_or_default())
    }

    /// `ttys003 · vibe-rs · pid 41234`, from the parts known; empty when none is.
    pub fn describe(&self) -> String {
        [
            self.terminal.clone(),
            self.executable.clone(),
            self.client_pid.map(|pid| format!("pid {pid}")),
        ]
        .into_iter()
        .flatten()
        .filter(|part| !part.is_empty())
        .collect::<Vec<_>>()
        .join(" · ")
    }
}
