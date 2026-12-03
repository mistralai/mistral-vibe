use serde::{Deserialize, Serialize};

use crate::core::wire::content::{ContentBlock, validate_image_sources};
use crate::core::wire::message::validate_assistant_content;

/// Content a checkpoint holds outside a stored message or a completion
/// candidate. Restore must pick the rule its source images follow: `restore`
/// for content a Runtime, a user or a tool gave, `restore_assistant` for
/// assistant content.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
#[serde(transparent)]
pub(in crate::core::checkpoint::v1) struct CheckpointContent(Vec<ContentBlock>);

impl CheckpointContent {
    pub(in crate::core::checkpoint::v1) fn capture(content: &[ContentBlock]) -> Self {
        Self(content.to_vec())
    }

    pub(in crate::core::checkpoint::v1) fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// Refuses a source image that does not name its bytes.
    pub(in crate::core::checkpoint::v1) fn restore(
        self,
        container: &str,
    ) -> Result<Vec<ContentBlock>, String> {
        validate_image_sources(&self.0).map_err(|error| format!("{container}: {error}"))?;
        Ok(self.0)
    }

    /// Refuses any source image, well-formed or not.
    pub(in crate::core::checkpoint::v1) fn restore_assistant(
        self,
        container: &str,
    ) -> Result<Vec<ContentBlock>, String> {
        validate_assistant_content(&self.0).map_err(|error| format!("{container}: {error}"))?;
        Ok(self.0)
    }
}
