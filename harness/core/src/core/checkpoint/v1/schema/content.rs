use serde::{Deserialize, Serialize};

use crate::core::wire::content::{CheckpointContentBlock, ContentBlock, validate_image_sources};
use crate::core::wire::message::validate_assistant_content;

/// Content a checkpoint holds outside a stored message or a completion
/// candidate. Restore must pick the rule its source images follow: `restore`
/// for content a Runtime, a user or a tool gave, `restore_assistant` for
/// assistant content.
#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
#[serde(transparent)]
pub(in crate::core::checkpoint::v1) struct CheckpointContent(Vec<CheckpointContentBlock>);

impl CheckpointContent {
    pub(in crate::core::checkpoint::v1) fn capture(content: &[ContentBlock]) -> Self {
        Self(
            content
                .iter()
                .map(CheckpointContentBlock::capture)
                .collect(),
        )
    }

    pub(in crate::core::checkpoint::v1) fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// The blocks without a source-image check, for tool results and program failures, which
    /// no check has covered.
    pub(in crate::core::checkpoint::v1) fn into_blocks_unchecked(self) -> Vec<ContentBlock> {
        into_blocks(self.0)
    }

    /// Refuses a source image that does not name its bytes.
    pub(in crate::core::checkpoint::v1) fn restore(
        self,
        container: &str,
    ) -> Result<Vec<ContentBlock>, String> {
        let blocks = into_blocks(self.0);
        validate_image_sources(&blocks).map_err(|error| format!("{container}: {error}"))?;
        Ok(blocks)
    }

    /// Refuses any source image, well-formed or not.
    pub(in crate::core::checkpoint::v1) fn restore_assistant(
        self,
        container: &str,
    ) -> Result<Vec<ContentBlock>, String> {
        let blocks = into_blocks(self.0);
        validate_assistant_content(&blocks).map_err(|error| format!("{container}: {error}"))?;
        Ok(blocks)
    }
}

/// The blocks a checkpoint restores, out of the form that holds the fields a newer build kept.
pub(in crate::core::checkpoint::v1) fn into_blocks(
    blocks: Vec<CheckpointContentBlock>,
) -> Vec<ContentBlock> {
    blocks
        .into_iter()
        .map(CheckpointContentBlock::into_block)
        .collect()
}
