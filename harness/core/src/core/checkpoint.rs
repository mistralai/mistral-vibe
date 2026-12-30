use serde::{Deserialize, Serialize};

use crate::core::config::{ContextSettings, HarnessConfig};
use crate::core::error::RestoreError;
use crate::core::state::HarnessState;

mod v1;

#[cfg(test)]
mod fixture_tests;

#[cfg(test)]
mod tests;

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(transparent)]
pub(crate) struct Checkpoint(CheckpointVersion);

#[derive(Clone, Debug, Serialize, PartialEq)]
#[serde(untagged)]
enum CheckpointVersion {
    V1(v1::CheckpointV1),
}

impl Checkpoint {
    pub(crate) fn capture(state: &HarnessState) -> Result<Self, String> {
        v1::CheckpointV1::capture(state).map(|checkpoint| Self(CheckpointVersion::V1(checkpoint)))
    }

    /// Restores the checkpoint under `config` without a move.
    #[cfg(test)]
    pub(crate) fn restore(self, config: HarnessConfig) -> Result<HarnessState, String> {
        self.restore_moved_from(config, None)
            .map_err(|error| error.to_string())
    }

    /// Restores the checkpoint under `config`. With `moved_from`, the context
    /// settings the checkpoint was taken under, the Session first moves to
    /// `config` by the rule a reconfiguration applies.
    pub(crate) fn restore_moved_from(
        self,
        config: HarnessConfig,
        moved_from: Option<&ContextSettings>,
    ) -> Result<HarnessState, RestoreError> {
        match self.0 {
            CheckpointVersion::V1(checkpoint) => checkpoint.restore(config, moved_from),
        }
    }
}

#[derive(Deserialize)]
struct CheckpointVersionProbe {
    checkpoint_version: u64,
}

/// The `checkpoint_version` of the saved checkpoint `value` when a newer build
/// saved it, in a version this build does not restore, so a Runtime can tell it
/// from a damaged one before it restores it. `None` for any other value: one
/// this build restores, an older or a damaged one, which `Checkpoint::load`
/// refuses as before.
pub(crate) fn checkpoint_requires_newer_reader(value: &str) -> Option<u64> {
    let version = serde_json::from_str::<CheckpointVersionProbe>(value)
        .ok()?
        .checkpoint_version;
    (version > u64::from(v1::CHECKPOINT_VERSION)).then_some(version)
}

/// `checkpoint_requires_newer_reader` for the checkpoint JSON that `reader` yields, which is not
/// kept: the version it holds when it is newer, `None` for any other checkpoint, including one
/// that is damaged as JSON, and the error of a read that failed, which says nothing about the
/// checkpoint.
pub(crate) fn checkpoint_requires_newer_reader_from<R: std::io::Read>(
    reader: R,
) -> std::io::Result<Option<u64>> {
    let mut probe = serde_json::Deserializer::from_reader(reader);
    let version = match CheckpointVersionProbe::deserialize(&mut probe) {
        Ok(found) => match probe.end() {
            Ok(()) => Some(found.checkpoint_version),
            Err(error) if error.is_io() => return Err(error.into()),
            Err(_) => None,
        },
        Err(error) if error.is_io() => return Err(error.into()),
        Err(_) => None,
    };
    Ok(version.filter(|version| *version > u64::from(v1::CHECKPOINT_VERSION)))
}

impl Checkpoint {
    /// Reads a saved checkpoint: the only reader. A version this build does not
    /// read is refused before any field of the checkpoint is read.
    pub(crate) fn load(value: &str) -> Result<Self, String> {
        let version: CheckpointVersionProbe = serde_json::from_str(value)
            .map_err(|error| format!("invalid session checkpoint JSON: {error}"))?;
        match version.checkpoint_version {
            version if version == u64::from(v1::CHECKPOINT_VERSION) => serde_json::from_str(value)
                .map(|checkpoint| Self(CheckpointVersion::V1(checkpoint)))
                .map_err(|error| format!("invalid session checkpoint JSON: {error}")),
            version => Err(format!("unsupported session checkpoint version {version}")),
        }
    }

    /// The saved form of the checkpoint: the latest version. The only writer.
    pub(crate) fn save(&self) -> Result<String, String> {
        serde_json::to_string(self).map_err(|error| error.to_string())
    }
}
