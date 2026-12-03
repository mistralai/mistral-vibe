use serde_json::Value;

use crate::core::error::CoreError;

#[cfg(test)]
pub(crate) use rmcp::model::{
    Annotations, AudioContent, EmbeddedResource, Icon, IconTheme, ImageContent, MetaObject,
    Resource, TextContent,
};
pub(crate) use rmcp::model::{ContentBlock, ResourceContents, Role};

/// The `_meta` key of a source image: an MCP image whose bytes the Runtime
/// holds. Its value is `{"version": 1, "type": "uri", "uri": ...}`, the
/// image's `data` is empty, and the Runtime puts the bytes in when it builds a
/// completion. Core never reads the bytes and never makes a source image; it
/// keeps the key, projects the image for each model and refuses it in
/// assistant content.
pub(crate) const IMAGE_SOURCE_META_KEY: &str = "ai.mistral.agents/source";

/// The only version of the source value Core reads. A change a reader must
/// understand, such as a page or region, a pinned revision, a sealed reference
/// or a new meaning for `uri`, takes a new version (ADR 0045).
pub(crate) const IMAGE_SOURCE_VERSION: i64 = 1;

/// The source value `type` that names the bytes by a `uri`, the only type
/// version 1 knows. Another way to name the bytes, such as an id, is a new
/// type, not a new version (ADR 0045).
pub(crate) const IMAGE_SOURCE_TYPE_URI: &str = "uri";

/// The value of a source image's `IMAGE_SOURCE_META_KEY`, read as version 1:
/// how it names its bytes, one variant per `type`.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum ImageSource<'a> {
    /// `type` `"uri"`: the URI that names the bytes. Its scheme picks the
    /// Runtime's resolver.
    Uri(&'a str),
}

impl<'a> ImageSource<'a> {
    /// The source `block` names its bytes with, or `None` when it is not an
    /// image that carries the source key. Refuses a source image with data,
    /// and a source value that is not an object, whose `version` is not the
    /// integer 1, whose `type` is not a string version 1 knows, or whose type
    /// `"uri"` value has a `uri` that is not a string that is not blank. A
    /// reader ignores the other fields of a version it knows.
    pub(crate) fn parse(block: &'a ContentBlock) -> Result<Option<Self>, CoreError> {
        let ContentBlock::Image(image) = block else {
            return Ok(None);
        };
        let Some(value) = image
            .meta
            .as_ref()
            .and_then(|meta| meta.0.get(IMAGE_SOURCE_META_KEY))
        else {
            return Ok(None);
        };
        if !image.data.is_empty() {
            return Err(CoreError::invalid_command(format!(
                "an image with {IMAGE_SOURCE_META_KEY} must have empty data"
            )));
        }
        Self::from_value(value).map(Some)
    }

    fn from_value(value: &'a Value) -> Result<Self, CoreError> {
        let refuse =
            |rule: &str| CoreError::invalid_command(format!("{IMAGE_SOURCE_META_KEY} {rule}"));
        let Some(fields) = value.as_object() else {
            return Err(refuse("must be an object"));
        };
        if fields.get("version").and_then(Value::as_i64) != Some(IMAGE_SOURCE_VERSION) {
            return Err(refuse(&format!(
                "must have the integer version {IMAGE_SOURCE_VERSION}"
            )));
        }
        match fields.get("type").and_then(Value::as_str) {
            Some(IMAGE_SOURCE_TYPE_URI) => match fields.get("uri").and_then(Value::as_str) {
                Some(uri) if !uri.trim().is_empty() => Ok(Self::Uri(uri)),
                _ => Err(refuse(&format!(
                    "of type \"{IMAGE_SOURCE_TYPE_URI}\" must have a uri that is not blank"
                ))),
            },
            _ => Err(refuse(&format!(
                "version {IMAGE_SOURCE_VERSION} must have the type \"{IMAGE_SOURCE_TYPE_URI}\""
            ))),
        }
    }

    /// The source of a block Core already holds, which passed `parse` when it
    /// came in.
    pub(crate) fn of(block: &'a ContentBlock) -> Option<Self> {
        Self::parse(block).ok().flatten()
    }
}

/// Whether `block` is an image that carries the source key, valid or not.
pub(crate) fn is_source_image(block: &ContentBlock) -> bool {
    matches!(block, ContentBlock::Image(image)
        if image.meta.as_ref().is_some_and(|meta| meta.0.contains_key(IMAGE_SOURCE_META_KEY)))
}

/// Refuses a source image that does not name its bytes; see
/// `ImageSource::parse`. Any other block passes, the source key included on a
/// block that is not an image.
pub(crate) fn validate_image_sources<'a>(
    content: impl IntoIterator<Item = &'a ContentBlock>,
) -> Result<(), CoreError> {
    content
        .into_iter()
        .try_for_each(|block| ImageSource::parse(block).map(drop))
}

pub(crate) fn text_content(text: impl Into<String>) -> Vec<ContentBlock> {
    vec![ContentBlock::text(text)]
}

pub(crate) fn validate_non_empty_content(
    content: &[ContentBlock],
    label: &str,
) -> Result<(), CoreError> {
    if content.is_empty() {
        return Err(CoreError::invalid_command(format!(
            "{label} must contain at least one content block"
        )));
    }
    Ok(())
}

pub(crate) fn content_blocks_to_text(
    content: &[ContentBlock],
    label: &str,
) -> Result<String, CoreError> {
    validate_non_empty_content(content, label)?;
    let text = content
        .iter()
        .map(|block| match block {
            ContentBlock::Text(content) => content.text.clone(),
            block => serde_json::to_string(block).unwrap_or_else(|_| format!("{block:?}")),
        })
        .collect::<Vec<_>>()
        .join("\n");
    if text.trim().is_empty() {
        return Err(CoreError::invalid_command(format!(
            "{label} must contain non-empty text"
        )));
    }
    Ok(text)
}

/// Removes the fields a model never reads: annotations and `_meta`, the
/// embedded resource's included. An image keeps one `_meta` key, its source,
/// since the Runtime needs it to put the bytes in (ADR 0045). The source value
/// is kept whole, fields Core ignores included, so a Runtime that knows them
/// still reads them.
pub(crate) fn strip_model_hidden_content_fields(block: &mut ContentBlock) {
    let (annotations, meta) = match block {
        ContentBlock::Text(content) => (&mut content.annotations, &mut content.meta),
        ContentBlock::Image(content) => {
            content.annotations = None;
            if let Some(meta) = &mut content.meta {
                meta.0.retain(|key, _| key == IMAGE_SOURCE_META_KEY);
            }
            content.meta.take_if(|meta| meta.0.is_empty());
            return;
        }
        ContentBlock::Audio(content) => (&mut content.annotations, &mut content.meta),
        ContentBlock::ResourceLink(resource) => (&mut resource.annotations, &mut resource.meta),
        ContentBlock::Resource(content) => (&mut content.annotations, &mut content.meta),
        _ => return,
    };
    *annotations = None;
    *meta = None;
    if let ContentBlock::Resource(content) = block {
        match &mut content.resource {
            ResourceContents::TextResourceContents { meta, .. }
            | ResourceContents::BlobResourceContents { meta, .. } => *meta = None,
            _ => {}
        }
    }
}

#[cfg(test)]
mod tests {
    use serde_json::json;

    use super::*;

    #[test]
    fn content_blocks_use_mcp_field_names_and_variants() {
        let blocks = serde_json::from_value::<Vec<ContentBlock>>(json!([
            {
                "type": "audio",
                "data": "YXVkaW8=",
                "mimeType": "audio/wav",
                "annotations": {"audience": ["assistant"], "lastModified": "2026-08-07"}
            },
            {
                "type": "resource_link",
                "uri": "resource://report",
                "name": "report",
                "mimeType": "application/pdf",
                "icons": [{"src": "resource://icon", "mimeType": "image/png"}]
            },
            {
                "type": "resource",
                "resource": {
                    "uri": "resource://text",
                    "mimeType": "text/plain",
                    "text": "hello"
                }
            }
        ]))
        .unwrap();

        assert!(matches!(
            &blocks[0],
            ContentBlock::Audio(AudioContent {
                mime_type,
                annotations: Some(Annotations { last_modified, .. }),
                ..
            }) if mime_type == "audio/wav" && last_modified.as_deref() == Some("2026-08-07")
        ));
        assert!(matches!(
            &blocks[1],
            ContentBlock::ResourceLink(Resource {
                mime_type,
                icons: Some(icons),
                ..
            }) if mime_type.as_deref() == Some("application/pdf")
                && icons[0].mime_type.as_deref() == Some("image/png")
        ));
        assert!(matches!(
            &blocks[2],
            ContentBlock::Resource(EmbeddedResource {
                resource: ResourceContents::TextResourceContents { mime_type, .. },
                ..
            }) if mime_type.as_deref() == Some("text/plain")
        ));
    }

    /// Core reads each source value of the shared case table as every Runtime
    /// does: a valid one names its `uri`, an invalid one is refused.
    #[test]
    fn source_values_follow_the_shared_case_table() {
        let table: serde_json::Value = serde_json::from_str(
            &std::fs::read_to_string(concat!(
                env!("CARGO_MANIFEST_DIR"),
                "/../fixtures/image_source_cases.json"
            ))
            .expect("the shared source case table reads"),
        )
        .expect("the shared source case table is JSON");
        let cases = table["cases"].as_array().expect("the table lists cases");
        assert!(cases.iter().any(|case| case["valid"] == true));
        assert!(cases.iter().any(|case| case["valid"] == false));

        for case in cases {
            let name = case["name"].as_str().expect("each case has a name");
            let block = serde_json::from_value::<ContentBlock>(json!({
                "type": "image",
                "data": case["data"],
                "mimeType": "image/png",
                "_meta": {IMAGE_SOURCE_META_KEY: case["meta_value"]},
            }))
            .unwrap_or_else(|error| panic!("case {name} decodes: {error}"));

            let parsed = ImageSource::parse(&block);

            match case["valid"]
                .as_bool()
                .expect("each case says if it is valid")
            {
                true => assert_eq!(
                    parsed.map(|source| source.map(|ImageSource::Uri(uri)| uri)),
                    Ok(case["uri"].as_str()),
                    "case {name}"
                ),
                false => assert!(parsed.is_err(), "case {name} is refused"),
            }
        }
    }
}
