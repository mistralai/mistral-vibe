use serde::{Deserialize, Deserializer, Serialize, Serializer};
use serde_json::Value;

use crate::core::error::CoreError;

#[cfg(test)]
pub(crate) use rmcp::model::{
    Annotations, AudioContent, EmbeddedResource, Icon, IconTheme, ImageContent, MetaObject,
    Resource, TextContent,
};
pub(crate) use rmcp::model::{ResourceContents, Role};

/// One content block. It wraps rmcp's block and keeps the fields a newer build wrote on it in a
/// checkpoint, as ADR 0044 asks: the checkpoint writes them back. The public form is rmcp's and
/// ignores them.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ContentBlock {
    block: rmcp::model::ContentBlock,
    /// Fields a newer build wrote inside the block, at any depth, written back as they were.
    pub(crate) unknown: Vec<ExtraField>,
}

impl ContentBlock {
    pub(crate) fn text(text: impl Into<String>) -> Self {
        rmcp::model::ContentBlock::text(text).into()
    }

    #[cfg(test)]
    pub(crate) fn image(data: impl Into<String>, mime_type: impl Into<String>) -> Self {
        rmcp::model::ContentBlock::image(data, mime_type).into()
    }

    #[cfg(test)]
    pub(crate) fn audio(data: impl Into<String>, mime_type: impl Into<String>) -> Self {
        rmcp::model::ContentBlock::audio(data, mime_type).into()
    }

    #[cfg(test)]
    pub(crate) fn resource(resource: ResourceContents) -> Self {
        rmcp::model::ContentBlock::resource(resource).into()
    }

    #[cfg(test)]
    pub(crate) fn embedded_text(uri: impl Into<String>, content: impl Into<String>) -> Self {
        rmcp::model::ContentBlock::embedded_text(uri, content).into()
    }

    #[cfg(test)]
    pub(crate) fn resource_link(resource: rmcp::model::Resource) -> Self {
        rmcp::model::ContentBlock::resource_link(resource).into()
    }

    #[cfg(test)]
    pub(crate) fn json<S: Serialize>(json: S) -> Result<Self, rmcp::ErrorData> {
        rmcp::model::ContentBlock::json(json).map(Self::from)
    }

    pub(crate) fn block(&self) -> &rmcp::model::ContentBlock {
        &self.block
    }

    #[cfg(test)]
    pub(crate) fn into_block(self) -> rmcp::model::ContentBlock {
        self.block
    }

    pub(crate) fn block_mut(&mut self) -> &mut rmcp::model::ContentBlock {
        &mut self.block
    }
}

impl From<rmcp::model::ContentBlock> for ContentBlock {
    fn from(block: rmcp::model::ContentBlock) -> Self {
        Self {
            block,
            unknown: Vec::new(),
        }
    }
}

/// One field a newer build wrote inside a content block, at any depth: the path from the block's
/// object to it, and its value. rmcp's nested objects (annotations, icons, resource metadata)
/// have no room for extra fields, so the block keeps them here (ADR 0044 rule 7).
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct ExtraField {
    path: Vec<PathStep>,
    value: serde_json::Value,
}

#[derive(Clone, Debug, PartialEq)]
enum PathStep {
    Key(String),
    Index(usize),
}

/// The optional fields of rmcp's content types that it leaves out when unset (`skip_serializing_if`
/// on `Option`, rmcp 3.9.0: model/content.rs, annotated.rs, resource.rs). A null for one of these is
/// the same as no key; a null for any other key is a field this build does not know, and is kept.
const RMCP_OPTIONAL_KEYS: &[&str] = &[
    "_meta",
    "annotations",
    "audience",
    "priority",
    "lastModified",
    "title",
    "description",
    "mimeType",
    "size",
    "icons",
    "sizes",
    "theme",
];

/// Collects the fields of `input` that `typed` does not write, at any depth. An array is read
/// element by element, as rmcp reads it.
fn collect_extra_fields(
    input: &serde_json::Value,
    typed: &serde_json::Value,
    path: &mut Vec<PathStep>,
    out: &mut Vec<ExtraField>,
) {
    match (input, typed) {
        (serde_json::Value::Object(input), serde_json::Value::Object(typed)) => {
            for (key, value) in input {
                path.push(PathStep::Key(key.clone()));
                match typed.get(key) {
                    Some(typed) => collect_extra_fields(value, typed, path, out),
                    // rmcp leaves out an unset optional field, so an explicit null for one is the
                    // same block as no key (the Python models send `null` for unset fields).
                    None if value.is_null() && RMCP_OPTIONAL_KEYS.contains(&key.as_str()) => {}
                    None => out.push(ExtraField {
                        path: path.clone(),
                        value: value.clone(),
                    }),
                }
                path.pop();
            }
        }
        (serde_json::Value::Array(input), serde_json::Value::Array(typed)) => {
            for (index, value) in input.iter().enumerate() {
                if let Some(typed) = typed.get(index) {
                    path.push(PathStep::Index(index));
                    collect_extra_fields(value, typed, path, out);
                    path.pop();
                }
            }
        }
        _ => {}
    }
}

/// Writes an extra field back at its path, unless the typed form already writes that key.
fn write_extra_field(value: &mut serde_json::Value, path: &[PathStep], extra: &serde_json::Value) {
    let Some((step, rest)) = path.split_first() else {
        return;
    };
    match (step, value) {
        (PathStep::Key(key), serde_json::Value::Object(fields)) => {
            if rest.is_empty() {
                fields.entry(key.clone()).or_insert_with(|| extra.clone());
            } else if let Some(child) = fields.get_mut(key) {
                write_extra_field(child, rest, extra);
            }
        }
        (PathStep::Index(index), serde_json::Value::Array(items)) => {
            if let Some(child) = items.get_mut(*index) {
                write_extra_field(child, rest, extra);
            }
        }
        _ => {}
    }
}

/// The wire form is rmcp's block alone. The Runtime's models forbid unknown fields, so a field a
/// newer build wrote never reaches it: only the checkpoint writes the fields back
/// ([`CheckpointContentBlock`]).
impl Serialize for ContentBlock {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        self.block.serialize(serializer)
    }
}

/// Reads the rmcp block alone. A protocol message never holds a field a newer build wrote (the
/// Runtime's models forbid unknown fields), so only a checkpoint read looks for them
/// ([`CheckpointContentBlock`]).
impl<'de> Deserialize<'de> for ContentBlock {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        rmcp::model::ContentBlock::deserialize(deserializer).map(Self::from)
    }
}

/// A content block as a checkpoint holds it: rmcp's block, with the fields a newer build wrote on
/// it written back as they were. Only checkpoint types hold this form, so only a checkpoint writes
/// the kept fields.
#[derive(Clone, Debug, PartialEq)]
pub(crate) struct CheckpointContentBlock(ContentBlock);

impl CheckpointContentBlock {
    pub(crate) fn capture(block: &ContentBlock) -> Self {
        Self(block.clone())
    }

    pub(crate) fn into_block(self) -> ContentBlock {
        self.0
    }
}

impl Serialize for CheckpointContentBlock {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        if self.0.unknown.is_empty() {
            return self.0.block.serialize(serializer);
        }
        let mut value = serde_json::to_value(&self.0.block).map_err(serde::ser::Error::custom)?;
        for extra in &self.0.unknown {
            write_extra_field(&mut value, &extra.path, &extra.value);
        }
        value.serialize(serializer)
    }
}

/// Reads the rmcp block, and keeps as extra the input fields its typed form does not write.
impl<'de> Deserialize<'de> for CheckpointContentBlock {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let input = serde_json::Value::Object(deserializer.deserialize_map(UniqueFieldsVisitor)?);
        let block =
            rmcp::model::ContentBlock::deserialize(&input).map_err(serde::de::Error::custom)?;
        let typed = serde_json::to_value(&block).map_err(serde::de::Error::custom)?;
        let mut unknown = Vec::new();
        collect_extra_fields(&input, &typed, &mut Vec::new(), &mut unknown);
        Ok(Self(ContentBlock { block, unknown }))
    }
}

/// A content block's object. serde_json's own map keeps the last of two equal keys; a block
/// with two `text` fields is rejected instead, as rmcp rejected it.
struct UniqueFieldsVisitor;

impl<'de> serde::de::Visitor<'de> for UniqueFieldsVisitor {
    type Value = serde_json::Map<String, serde_json::Value>;

    fn expecting(&self, formatter: &mut std::fmt::Formatter) -> std::fmt::Result {
        formatter.write_str("a content block object")
    }

    fn visit_map<A: serde::de::MapAccess<'de>>(self, mut map: A) -> Result<Self::Value, A::Error> {
        let mut fields = serde_json::Map::new();
        while let Some(key) = map.next_key::<String>()? {
            if fields.contains_key(&key) {
                return Err(serde::de::Error::custom(format!("duplicate field `{key}`")));
            }
            let value = map.next_value::<serde_json::Value>()?;
            fields.insert(key, value);
        }
        Ok(fields)
    }
}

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
        let rmcp::model::ContentBlock::Image(image) = block.block() else {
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
    matches!(block.block(), rmcp::model::ContentBlock::Image(image)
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
        .map(|block| match block.block() {
            rmcp::model::ContentBlock::Text(content) => content.text.clone(),
            other => serde_json::to_string(other).unwrap_or_else(|_| format!("{other:?}")),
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
    use rmcp::model::ContentBlock as Block;
    let (annotations, meta) = match block.block_mut() {
        Block::Text(content) => (&mut content.annotations, &mut content.meta),
        Block::Image(content) => {
            content.annotations = None;
            if let Some(meta) = &mut content.meta {
                meta.0.retain(|key, _| key == IMAGE_SOURCE_META_KEY);
            }
            content.meta.take_if(|meta| meta.0.is_empty());
            return;
        }
        Block::Audio(content) => (&mut content.annotations, &mut content.meta),
        Block::ResourceLink(resource) => (&mut resource.annotations, &mut resource.meta),
        Block::Resource(content) => (&mut content.annotations, &mut content.meta),
        _ => return,
    };
    *annotations = None;
    *meta = None;
    if let Block::Resource(content) = block.block_mut() {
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

    /// A block as a checkpoint read gives it, with the fields a newer build wrote.
    fn saved(value: serde_json::Value) -> ContentBlock {
        serde_json::from_value::<CheckpointContentBlock>(value)
            .unwrap()
            .into_block()
    }

    #[test]
    fn a_block_keeps_the_fields_a_newer_build_wrote_on_it() {
        let saved_json = json!({"type": "text", "text": "hello", "priority_hint": {"rank": 2}});

        let block = saved(saved_json.clone());

        assert_eq!(block.unknown.len(), 1);
        assert_eq!(
            serde_json::to_value(CheckpointContentBlock::capture(&block)).unwrap(),
            saved_json
        );
    }

    #[test]
    fn the_wire_form_of_a_saved_block_writes_only_the_mcp_fields() {
        let block = saved(json!({"type": "text", "text": "hello", "priority_hint": {"rank": 2}}));

        assert_eq!(block.unknown.len(), 1);
        assert_eq!(
            serde_json::to_value(&block).unwrap(),
            json!({"type": "text", "text": "hello"})
        );
    }

    #[test]
    fn a_protocol_read_keeps_only_the_mcp_fields() {
        let input = json!({"type": "text", "text": "hello", "priority_hint": {"rank": 2}});

        let block: ContentBlock = serde_json::from_value(input).unwrap();

        assert!(block.unknown.is_empty());
        assert_eq!(
            serde_json::to_value(CheckpointContentBlock::capture(&block)).unwrap(),
            json!({"type": "text", "text": "hello"})
        );
    }

    #[test]
    fn a_nested_mcp_object_keeps_the_fields_a_newer_build_wrote_on_it() {
        let saved_json = json!({
            "type": "resource_link",
            "uri": "resource://report",
            "name": "report",
            "icons": [{"src": "resource://icon", "future": 1}],
            "annotations": {"audience": ["user"], "future": true}
        });

        let block = saved(saved_json.clone());

        assert_eq!(block.unknown.len(), 2);
        assert_eq!(
            serde_json::to_value(CheckpointContentBlock::capture(&block)).unwrap(),
            saved_json
        );
    }

    #[test]
    fn a_null_for_a_known_field_rmcp_leaves_out_is_not_kept() {
        let input = json!({"type": "text", "text": "hello", "annotations": null, "_meta": null});

        let block = saved(input);

        assert!(block.unknown.is_empty());
        assert_eq!(
            serde_json::to_value(&block).unwrap(),
            json!({"type": "text", "text": "hello"})
        );
    }

    #[test]
    fn a_null_for_a_known_icon_field_is_not_kept() {
        let input = json!({
            "type": "resource_link",
            "uri": "file:///a.txt",
            "name": "a",
            "icons": [{"src": "file:///a.png", "sizes": null, "theme": null}]
        });

        let block = saved(input);

        assert!(block.unknown.is_empty());
        assert_eq!(
            serde_json::to_value(&block).unwrap(),
            json!({
                "type": "resource_link",
                "uri": "file:///a.txt",
                "name": "a",
                "icons": [{"src": "file:///a.png"}]
            })
        );
    }

    #[test]
    fn an_unknown_field_set_to_null_is_kept_and_written_back() {
        let input = json!({"type": "text", "text": "hello", "x": null, "annotations": null});

        let block = saved(input);

        assert_eq!(block.unknown.len(), 1);
        assert_eq!(
            serde_json::to_value(CheckpointContentBlock::capture(&block)).unwrap(),
            json!({"type": "text", "text": "hello", "x": null})
        );
    }

    #[test]
    fn a_block_built_in_this_build_writes_only_mcp_fields() {
        let block = ContentBlock::text("hello");

        assert!(block.unknown.is_empty());
        assert_eq!(
            serde_json::to_value(&block).unwrap(),
            json!({"type": "text", "text": "hello"})
        );
    }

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
            blocks[0].block(),
            rmcp::model::ContentBlock::Audio(AudioContent {
                mime_type,
                annotations: Some(Annotations { last_modified, .. }),
                ..
            }) if mime_type == "audio/wav" && last_modified.as_deref() == Some("2026-08-07")
        ));
        assert!(matches!(
            blocks[1].block(),
            rmcp::model::ContentBlock::ResourceLink(Resource {
                mime_type,
                icons: Some(icons),
                ..
            }) if mime_type.as_deref() == Some("application/pdf")
                && icons[0].mime_type.as_deref() == Some("image/png")
        ));
        assert!(matches!(
            blocks[2].block(),
            rmcp::model::ContentBlock::Resource(EmbeddedResource {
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
