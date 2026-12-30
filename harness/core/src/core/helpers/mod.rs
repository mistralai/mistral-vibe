//! Pure helpers shared by Core modules.

mod agent_message;
mod escape_xml;
mod json_len;
mod normalize_image;
mod prompt_template;
mod schema_errors;
mod strings;

pub(crate) use agent_message::{
    AgentMessageContext, AgentMessageSettings, AgentResultError, AgentResultTermination,
    AgentStopReason, render_agent_message,
};
pub(crate) use escape_xml::escape_xml;
pub(crate) use json_len::json_len;
#[cfg(feature = "python-binding")]
pub(crate) use normalize_image::normalize_image_bytes;
pub(crate) use normalize_image::{
    MAX_IMAGE_BASE64_BYTES, MAX_IMAGE_SIDE_PX, NormalizedImage, normalize_image,
};
pub(crate) use prompt_template::{render_template, validate_template};
pub(crate) use schema_errors::{
    HINT_START, allowed_fields, schema_error_detail, schema_error_detail_with_fields,
    schema_error_detail_without_value,
};
pub(crate) use strings::{
    edit_distance, normalized_similarity_score, single_line, without_line_breaks,
};
