use std::borrow::Cow;

use rmcp::model::ImageContent;

use crate::core::config::{ImageDelivery, ImageDeliveryMode};
use crate::core::wire::content::{
    ContentBlock, IMAGE_SOURCE_META_KEY, ImageSource, ResourceContents,
};
use crate::core::wire::message::{AssistantPart, Message, StoredMessage};

/// What a model that takes no image input receives for an image.
pub(crate) const IMAGE_PLACEHOLDER: &str = "[Image]";

/// Where an image placeholder is read. Each place names a resource the way it
/// names every other resource.
#[derive(Clone, Copy, Debug)]
pub(crate) enum ImagePlaceholderStyle {
    /// Model input, for a model without image input: `[Image] [resource: <uri>]`,
    /// the text an omitted image and its resource get there too.
    ModelInput,
    /// The compaction transcript: `[Image] [resource <uri>]`, as the transcript
    /// renders every other resource.
    Transcript,
}

/// The text read in place of an image: `[Image]`, followed by the resource
/// that holds its bytes when `uri` names one.
pub(crate) fn image_placeholder(uri: Option<&str>, style: ImagePlaceholderStyle) -> String {
    match (uri, style) {
        (None, _) => IMAGE_PLACEHOLDER.to_string(),
        (Some(uri), ImagePlaceholderStyle::ModelInput) => {
            format!("{IMAGE_PLACEHOLDER} [resource: {uri}]")
        }
        (Some(uri), ImagePlaceholderStyle::Transcript) => {
            format!("{IMAGE_PLACEHOLDER} [resource {uri}]")
        }
    }
}

/// Returns the messages one completion request sends, decided from the image
/// input of the model that serves it, with the oldest images `omission` names
/// left out. The stored history is never changed.
pub(crate) fn project_model_input_messages(
    messages: &[StoredMessage],
    image_delivery: ImageDeliveryMode,
    mut omission: ImageOmission,
) -> Vec<Message> {
    messages
        .iter()
        .map(|stored| project_model_input_message(&stored.message, image_delivery, &mut omission))
        .collect()
}

/// Returns every message of one completion request: `messages` as the model
/// that serves it reads them, with only the newest images within its limit.
pub(crate) fn project_model_input_request(
    messages: &[StoredMessage],
    image_delivery: ImageDelivery,
) -> Vec<Message> {
    project_model_input_messages(
        messages,
        image_delivery.mode,
        ImageOmission::of(messages, image_delivery),
    )
}

/// The oldest images a request leaves out so that it holds at most
/// `max_images`: the model's provider refuses a request over its limit.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub(crate) struct ImageOmission {
    count: usize,
    max_images: u32,
}

impl ImageOmission {
    /// Leaves no image out.
    pub(crate) const NONE: Self = Self {
        count: 0,
        max_images: 0,
    };

    /// The images `messages` hold over the limit of `image_delivery`, oldest
    /// first. A model without image input gets no image, so none is over.
    ///
    /// Images leave in batches of half the limit, so the start of the request,
    /// and with it the provider's prompt cache, changes once every few image
    /// turns instead of on each one.
    pub(crate) fn of(messages: &[StoredMessage], image_delivery: ImageDelivery) -> Self {
        let Some(max_images) = image_delivery.max_images else {
            return Self::NONE;
        };
        if image_delivery.mode != ImageDeliveryMode::Native {
            return Self::NONE;
        }
        let over = image_total(messages).saturating_sub(max_images.get() as usize);
        let batch = (max_images.get() as usize / 2).max(1);
        Self {
            count: over.div_ceil(batch) * batch,
            max_images: max_images.get(),
        }
    }

    /// The note the model reads in place of the next image, or `None` when
    /// that image stays. The note keeps the resource that holds the image, so
    /// a tool can still open it.
    fn take(&mut self, block: &ContentBlock) -> Option<ContentBlock> {
        if self.count == 0 || !is_image_content(block) {
            return None;
        }
        self.count -= 1;
        let note = format!(
            "[Image omitted: the model reads only the newest images, at most {} per request.]",
            self.max_images
        );
        let uri = match block.block() {
            rmcp::model::ContentBlock::Resource(resource) => {
                embedded_image(&resource.resource).map(|(uri, _, _)| uri)
            }
            _ => ImageSource::of(block).map(|ImageSource::Uri(uri)| uri),
        };
        Some(ContentBlock::text(match uri {
            Some(uri) => format!("{note} [resource: {uri}]"),
            None => note,
        }))
    }
}

/// Returns the block a model receives in place of `block`. The same rule
/// holds wherever the block sits, in a message or a tool result:
///
/// - A model that reads images gets an image as is, and an embedded resource
///   that holds an image as that image, without a source key: its bytes are
///   already there.
/// - A model without image input gets `[Image]` for an image, and `[Image]`
///   followed by its link text for an embedded image or a source image, so it
///   can still open the resource with a tool.
/// - A source image stays as is for a model that reads images: the Runtime
///   puts its bytes in, or sends the link of a web image, whose source is an
///   HTTP(S) URL no resolver reads (ADR 0045).
/// - A resource link stays a link for every model.
///
/// The result borrows `block` unless the rule replaces it.
pub(crate) fn project_model_input_content(
    block: &ContentBlock,
    image_delivery: ImageDeliveryMode,
) -> Cow<'_, ContentBlock> {
    match (image_delivery, block.block()) {
        (ImageDeliveryMode::Native, rmcp::model::ContentBlock::Resource(resource)) => {
            match embedded_image(&resource.resource) {
                Some((_, blob, mime_type)) => {
                    let mut image = ImageContent::new(blob, mime_type.to_ascii_lowercase());
                    image.annotations = resource.annotations.clone();
                    if let ResourceContents::BlobResourceContents { meta, .. } = &resource.resource
                    {
                        image.meta = meta.clone();
                    }
                    if let Some(outer_meta) = &resource.meta {
                        image
                            .meta
                            .get_or_insert_default()
                            .0
                            .extend(outer_meta.0.clone());
                    }
                    if let Some(meta) = &mut image.meta {
                        meta.0.remove(IMAGE_SOURCE_META_KEY);
                    }
                    image.meta.take_if(|meta| meta.0.is_empty());
                    Cow::Owned(rmcp::model::ContentBlock::Image(image).into())
                }
                None => Cow::Borrowed(block),
            }
        }
        (ImageDeliveryMode::WithoutImageInput, rmcp::model::ContentBlock::Image(_)) => {
            Cow::Owned(ContentBlock::text(image_placeholder(
                ImageSource::of(block).map(|ImageSource::Uri(uri)| uri),
                ImagePlaceholderStyle::ModelInput,
            )))
        }
        (ImageDeliveryMode::WithoutImageInput, rmcp::model::ContentBlock::Resource(resource)) => {
            match embedded_image(&resource.resource) {
                Some((uri, _, _)) => Cow::Owned(ContentBlock::text(image_placeholder(
                    Some(uri),
                    ImagePlaceholderStyle::ModelInput,
                ))),
                None => Cow::Borrowed(block),
            }
        }
        _ => Cow::Borrowed(block),
    }
}

/// Whether `block` is an image the model would read as one: an image block, or
/// an embedded resource whose content is an image.
pub(crate) fn is_image_content(block: &ContentBlock) -> bool {
    match block.block() {
        rmcp::model::ContentBlock::Image(_) => true,
        rmcp::model::ContentBlock::Resource(resource) => {
            embedded_image(&resource.resource).is_some()
        }
        _ => false,
    }
}

/// The uri, base64 data and media type of an embedded resource that holds an
/// image.
pub(crate) fn embedded_image(resource: &ResourceContents) -> Option<(&str, &str, &str)> {
    match resource {
        ResourceContents::BlobResourceContents {
            uri,
            blob,
            mime_type: Some(mime_type),
            ..
        } if mime_type
            .get(..6)
            .is_some_and(|prefix| prefix.eq_ignore_ascii_case("image/")) =>
        {
            Some((uri, blob, mime_type))
        }
        _ => None,
    }
}

/// The images `messages` hold, as `is_image_content` counts them: the count
/// the image limit of a request applies to.
pub(crate) fn image_total(messages: &[StoredMessage]) -> usize {
    messages
        .iter()
        .map(|stored| image_count(&stored.message))
        .sum()
}

/// The images `message` holds, as `is_image_content` counts them.
fn image_count(message: &Message) -> usize {
    match message {
        Message::System { content, .. }
        | Message::User { content, .. }
        | Message::Tool { content, .. } => content
            .iter()
            .filter(|block| is_image_content(block))
            .count(),
        Message::Assistant { content, .. } => content
            .iter()
            .filter(|part| matches!(part, AssistantPart::Content(block) if is_image_content(block)))
            .count(),
    }
}

pub(crate) fn project_model_input_message(
    message: &Message,
    image_delivery: ImageDeliveryMode,
    omission: &mut ImageOmission,
) -> Message {
    let mut message = message.clone();
    let mut project = |block: &mut ContentBlock| {
        if let Some(note) = omission.take(block) {
            *block = note;
        } else if let Cow::Owned(projected) = project_model_input_content(block, image_delivery) {
            *block = projected;
        }
    };
    match &mut message {
        Message::System { content, .. }
        | Message::User { content, .. }
        | Message::Tool { content, .. } => content.iter_mut().for_each(&mut project),
        Message::Assistant { content, .. } => {
            for part in content {
                if let AssistantPart::Content(block) = part {
                    project(block);
                }
            }
        }
    }
    message
}
