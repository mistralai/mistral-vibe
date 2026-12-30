//! Replaces older images with notes, for a Runtime whose saved state is over its host's size
//! limit. History and a compaction in progress both go through it.

use crate::core::features::file_system::READ_FILE_TOOL_NAME;
use crate::core::model_context::{for_each_block, omitted_image_note};
use crate::core::model_input_projection::embedded_image;
use crate::core::wire::content::{ContentBlock, is_source_image};
use crate::core::wire::message::{AssistantPart, Message, StoredMessage};

/// The note history keeps in place of an older image whose bytes it no longer holds, so that
/// the state a host saves stays within its size limit. The image may have come inline from a
/// client or from a tool, so the note names no file to read again.
const OLDER_IMAGE_NOTE: &str =
    "[Image omitted: an older image was dropped to keep the conversation small.]";

/// `OLDER_IMAGE_NOTE` for an image read from a file (`read_file`, or a `file://` resource),
/// which the model can read again.
const OLDER_FILE_IMAGE_NOTE: &str = "[Image omitted: an older image was dropped to keep the conversation small. Read the file again to see it.]";

/// Which images an omission replaces: for each message, how many of the images that hold
/// their bytes, in block order. It is chosen once, on the conversation, and applied there and
/// to a compaction in progress, whose summary covers a copy of the conversation's start: both
/// then keep the same images.
#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct OlderImages {
    per_message: Vec<usize>,
}

impl OlderImages {
    /// The images of the messages `omittable` accepts, oldest first, but the newest
    /// `keep_latest`. `omittable` gets each message's index. A source image holds no bytes and
    /// stays.
    pub(crate) fn choose(
        messages: &[StoredMessage],
        keep_latest: usize,
        omittable: impl Fn(usize, &StoredMessage) -> bool,
    ) -> Self {
        let held = messages
            .iter()
            .enumerate()
            .map(|(index, message)| {
                if omittable(index, message) {
                    images_held(&message.message)
                } else {
                    0
                }
            })
            .collect::<Vec<_>>();
        let mut to_omit = held.iter().sum::<usize>().saturating_sub(keep_latest);
        let per_message = held
            .into_iter()
            .map(|count| {
                let omitted = count.min(to_omit);
                to_omit -= omitted;
                omitted
            })
            .collect();
        Self { per_message }
    }

    /// Replaces the chosen images of `messages`, the messages they were chosen on, with notes.
    /// Replacing keeps the message count. Returns how many it replaced.
    pub(crate) fn apply(&self, messages: &mut [StoredMessage]) -> usize {
        messages
            .iter_mut()
            .zip(&self.per_message)
            .map(|(message, count)| omit_first_images(message, *count))
            .sum()
    }

    /// Replaces images of `copy`, messages copied from the start of `conversation`, the
    /// messages the images were chosen on, before any was replaced. A message whose content
    /// still equals the conversation's at its index loses the same images, whatever its Turn
    /// labels: a restore assigns Turn indexes to history alone. Any other message loses every
    /// image it holds, as none is among those the conversation keeps. A generated system
    /// message keeps its own. Returns how many it replaced.
    pub(crate) fn apply_to_copy(
        &self,
        conversation: &[StoredMessage],
        copy: &mut [StoredMessage],
    ) -> usize {
        self.apply_to_copy_inner(conversation, copy, None)
    }

    /// Applies the same choice through the stable conversation indexes a restored compaction
    /// projection recorded. Unlike [`Self::apply_to_copy`], this does not match message content
    /// again: an earlier omission may already have replaced it with a note.
    pub(crate) fn apply_to_aligned_copy(
        &self,
        copy: &mut [StoredMessage],
        conversation_indices: &[Option<usize>],
    ) -> usize {
        self.apply_to_copy_inner(&[], copy, Some(conversation_indices))
    }

    fn apply_to_copy_inner(
        &self,
        conversation: &[StoredMessage],
        copy: &mut [StoredMessage],
        conversation_indices: Option<&[Option<usize>]>,
    ) -> usize {
        copy.iter_mut()
            .enumerate()
            .map(|(index, message)| {
                let count = if let Some(conversation_indices) = conversation_indices {
                    match conversation_indices.get(index).copied().flatten() {
                        Some(original) => self.per_message.get(original).copied().unwrap_or(0),
                        None if message.is_generated_system() => 0,
                        None => images_held(&message.message),
                    }
                } else if conversation
                    .get(index)
                    .is_some_and(|original| original.message == message.message)
                {
                    self.per_message.get(index).copied().unwrap_or(0)
                } else if message.is_generated_system() {
                    0
                } else {
                    images_held(&message.message)
                };
                omit_first_images(message, count)
            })
            .sum()
    }
}

/// Replaces the first `count` images of `message` that hold their bytes with a note. Returns
/// how many it replaced.
fn omit_first_images(message: &mut StoredMessage, count: usize) -> usize {
    if count == 0 {
        return 0;
    }
    let read_from_file = matches!(
        &message.message,
        Message::Tool { name, .. } if name == READ_FILE_TOOL_NAME
    );
    let mut to_omit = count;
    for_each_block(&mut message.message, |block| {
        if to_omit == 0 || !holds_image_bytes(block) {
            return;
        }
        let uri = match block.block() {
            rmcp::model::ContentBlock::Resource(resource) => {
                embedded_image(&resource.resource).map(|(uri, _, _)| uri.to_string())
            }
            _ => None,
        };
        let is_file =
            read_from_file || uri.as_deref().is_some_and(|uri| uri.starts_with("file://"));
        let note = if is_file {
            OLDER_FILE_IMAGE_NOTE
        } else {
            OLDER_IMAGE_NOTE
        };
        *block = omitted_image_note(note, uri.as_deref());
        to_omit -= 1;
    });
    count - to_omit
}

/// How many images of `message` hold their bytes.
pub(crate) fn images_held(message: &Message) -> usize {
    match message {
        Message::System { content, .. }
        | Message::User { content, .. }
        | Message::Tool { content, .. } => content
            .iter()
            .filter(|block| holds_image_bytes(block))
            .count(),
        Message::Assistant { content, .. } => content
            .iter()
            .filter(
                |part| matches!(part, AssistantPart::Content(block) if holds_image_bytes(block)),
            )
            .count(),
    }
}

/// Whether `block` carries image bytes: an image that names no source, or an embedded image
/// resource.
fn holds_image_bytes(block: &ContentBlock) -> bool {
    match block.block() {
        rmcp::model::ContentBlock::Image(_) => !is_source_image(block),
        rmcp::model::ContentBlock::Resource(resource) => {
            embedded_image(&resource.resource).is_some()
        }
        _ => false,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::core::model_context::ModelContext;

    /// A 1x1 PNG: history replaces an image whose header does not parse.
    const PNG_BASE64: &str = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==";

    fn block(value: serde_json::Value) -> ContentBlock {
        serde_json::from_value(value).expect("the content block decodes")
    }

    /// *Prepare*: A context whose earlier Turn holds an image, a source image and an embedded
    /// image resource, and whose running Turn's input holds an image.
    /// *Do*: Omit the older images, keeping none.
    /// *Assert*: The image and the embedded resource become notes, the resource's naming its
    /// URI. The source image, which holds no bytes, and the running Turn's input, which a
    /// restore finds by its content, keep theirs. The message count stays.
    #[test]
    fn omitting_older_images_spares_source_images_and_the_running_turns_input() {
        // Prepare
        let image = block(
            serde_json::json!({"type": "image", "data": PNG_BASE64, "mimeType": "image/png"}),
        );
        let source_image = block(serde_json::json!({
            "type": "image",
            "data": "",
            "mimeType": "image/png",
            "_meta": {"ai.mistral.agents/source": {"version": 1, "type": "uri", "uri": "upload://agents/x"}},
        }));
        let resource = block(serde_json::json!({
            "type": "resource",
            "resource": {"uri": "file:///workspace/a.png", "mimeType": "image/png", "blob": PNG_BASE64},
        }));
        let mut context = ModelContext::new(vec![
            StoredMessage::generated_system(Message::system_text("system")),
            StoredMessage::visible(Message::user(vec![
                image.clone(),
                source_image.clone(),
                resource,
            ])),
            StoredMessage::visible(Message::assistant(vec![AssistantPart::Content(
                ContentBlock::text("seen"),
            )])),
            StoredMessage::visible(Message::user(vec![image.clone()])),
        ]);
        context
            .restore_turn_input(Some(3))
            .expect("the running Turn's input is a user message");

        // Do
        let omitted = context.omit_older_images(0);

        // Assert
        assert_eq!(omitted, 2);
        assert_eq!(context.messages().len(), 4);
        assert_eq!(
            context.messages()[1].message,
            Message::user(vec![
                ContentBlock::text(OLDER_IMAGE_NOTE),
                source_image,
                ContentBlock::text(format!(
                    "{OLDER_FILE_IMAGE_NOTE} [resource: file:///workspace/a.png]"
                )),
            ])
        );
        assert_eq!(context.messages()[3].message, Message::user(vec![image]));
        assert_eq!(context.turn_input(), Some(3));
    }

    /// *Prepare*: A context whose earlier Turn holds an image `read_file` returned and an image
    /// an MCP tool returned.
    /// *Do*: Omit the older images, keeping none.
    /// *Assert*: The read image's note asks the model to read the file again. The MCP tool's
    /// image has no file to read again: its note does not.
    #[test]
    fn omitting_older_images_names_a_file_only_for_an_image_read_from_one() {
        // Prepare
        let image = block(
            serde_json::json!({"type": "image", "data": PNG_BASE64, "mimeType": "image/png"}),
        );
        let mut context = ModelContext::new(vec![
            StoredMessage::generated_system(Message::system_text("system")),
            StoredMessage::visible(Message::tool_success(
                "call-read".into(),
                READ_FILE_TOOL_NAME.into(),
                vec![image.clone()],
            )),
            StoredMessage::visible(Message::tool_success(
                "call-screenshot".into(),
                "browser_screenshot".into(),
                vec![image],
            )),
        ]);

        // Do
        let omitted = context.omit_older_images(0);

        // Assert
        assert_eq!(omitted, 2);
        assert_eq!(
            context.messages()[1].message,
            Message::tool_success(
                "call-read".into(),
                READ_FILE_TOOL_NAME.into(),
                vec![ContentBlock::text(OLDER_FILE_IMAGE_NOTE)],
            )
        );
        assert_eq!(
            context.messages()[2].message,
            Message::tool_success(
                "call-screenshot".into(),
                "browser_screenshot".into(),
                vec![ContentBlock::text(OLDER_IMAGE_NOTE)],
            )
        );
    }

    /// *Prepare*: A conversation with an image in each of three user messages. A copy of it
    /// whose second user message differs only by its Turn index, as after restoring a
    /// checkpoint that recorded none, whose third has other content, and that ends with a
    /// message the conversation does not hold.
    /// *Do*: Choose the older images on the conversation, keeping two, and apply them to the
    /// copy.
    /// *Assert*: The first message loses its image and the second keeps it, as in the
    /// conversation. The changed message and the one the conversation does not hold lose
    /// theirs: the conversation keeps only its own.
    #[test]
    fn a_copy_loses_the_images_the_conversation_drops_and_those_it_does_not_hold() {
        // Prepare
        let image = block(
            serde_json::json!({"type": "image", "data": PNG_BASE64, "mimeType": "image/png"}),
        );
        let conversation = vec![
            StoredMessage::generated_system(Message::system_text("system")),
            StoredMessage::visible(Message::user(vec![image.clone()])),
            StoredMessage::visible(Message::user(vec![image.clone()])),
            StoredMessage::visible(Message::user(vec![image.clone()])),
        ];
        let mut copy = conversation.clone();
        copy[2].turn_index = Some(0);
        copy[3] = StoredMessage::visible(Message::user(vec![
            ContentBlock::text("changed"),
            image.clone(),
        ]));
        copy.push(StoredMessage::visible(Message::user(vec![image.clone()])));
        let older = OlderImages::choose(&conversation, 2, |_, message| {
            !message.is_generated_system()
        });

        // Do
        let omitted = older.apply_to_copy(&conversation, &mut copy);

        // Assert
        assert_eq!(omitted, 3);
        let note = Message::user(vec![ContentBlock::text(OLDER_IMAGE_NOTE)]);
        assert_eq!(copy[1].message, note);
        assert_eq!(copy[2].message, Message::user(vec![image]));
        assert_eq!(
            copy[3].message,
            Message::user(vec![
                ContentBlock::text("changed"),
                ContentBlock::text(OLDER_IMAGE_NOTE),
            ])
        );
        assert_eq!(copy[4].message, note);
    }
}
