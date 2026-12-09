//! The one argument check of a tool call. Direct calls, program calls and
//! pre-tool hook results all use it; each words a rejection for its reader.

use serde_json::Value;
use serde_json::json;

use crate::core::helpers::{schema_error_detail, schema_error_detail_without_value};
use crate::core::tools::external::RuntimeBuiltinToolName;

/// What the model reads before a JSON Schema rejection of a direct call.
pub(crate) const SCHEMA_REJECTION_PREFIX: &str =
    "tool arguments do not satisfy the declared input schema: ";

/// Why a tool's arguments were rejected.
#[derive(Debug)]
pub(crate) enum ArgumentsRejection<'a> {
    /// The tool's JSON Schema rejected the arguments. `explained` is the
    /// tool's own sentence for this error, if it has one.
    Schema {
        error: jsonschema::ValidationError<'a>,
        explained: Option<String>,
    },
    /// A rule the schema cannot state, checked after the schema passed.
    Domain(String),
    /// The JSON Schema itself does not compile.
    InvalidSchema(String),
}

impl ArgumentsRejection<'_> {
    /// The rejection as one line of text, without a caller's prefix.
    pub(crate) fn detail(&self, schema: &Value) -> String {
        match self {
            Self::Schema {
                explained: Some(explained),
                ..
            } => explained.clone(),
            Self::Schema { error, .. } => schema_error_detail(schema, error),
            Self::Domain(message) => message.clone(),
            Self::InvalidSchema(error) => format!("invalid Core-owned JSON Schema: {error}"),
        }
    }

    /// The rejection as one line of text that quotes none of the rejected
    /// values, for arguments that a hook rather than the model wrote. A tool's
    /// own sentence for a schema error can quote them, so it is not used; a
    /// rule the schema cannot state names the value it refuses.
    pub(crate) fn detail_without_values(&self, schema: &Value) -> String {
        match self {
            Self::Schema { error, .. } => schema_error_detail_without_value(schema, error),
            rejection => rejection.detail(schema),
        }
    }
}

/// Checks a tool call's arguments against the tool's JSON Schema, the one
/// source of its structural rules. A built-in tool may word a schema error in
/// its own sentence, and may check rules the schema cannot state once the
/// schema passes. `tool` is `None` for app-provided tools.
///
/// A Runtime takes every tool's arguments as a JSON object, so any other value
/// is rejected first, even when the tool's schema does not say
/// `"type": "object"`.
pub(crate) fn validate_arguments<'a>(
    tool: Option<RuntimeBuiltinToolName>,
    schema: &Value,
    arguments: &'a Value,
    agent_types: &[String],
) -> Result<(), ArgumentsRejection<'a>> {
    if !arguments.is_object() {
        // Only a value that is not an object builds this validator, so its error is
        // worded as any schema error.
        validate_json_schema(&json!({"type": "object"}), arguments)?;
    }
    validate_json_schema(schema, arguments).map_err(|rejection| match rejection {
        ArgumentsRejection::Schema { error, .. } => ArgumentsRejection::Schema {
            explained: tool.and_then(|tool| tool.explain_schema_error(schema, &error)),
            error,
        },
        rejection => rejection,
    })?;
    match tool {
        Some(tool) => tool
            .check_domain(arguments, agent_types)
            .map_err(ArgumentsRejection::Domain),
        None => Ok(()),
    }
}

/// The JSON Schema check alone, also used for a built-in tool's output.
pub(crate) fn validate_json_schema<'a>(
    schema: &Value,
    value: &'a Value,
) -> Result<(), ArgumentsRejection<'a>> {
    let validator = jsonschema::draft7::options()
        .should_validate_formats(true)
        .build(schema)
        .map_err(|error| ArgumentsRejection::InvalidSchema(error.to_string()))?;
    validator
        .validate(value)
        .map_err(|error| ArgumentsRejection::Schema {
            error,
            explained: None,
        })
}

/// Keywords that let an object schema accept fields its `properties` does not
/// list, or declare fields outside it. A schema with any of them is checked as
/// it is: its `properties` alone cannot tell a misspelt field from a valid one.
/// The list spans drafts (`unevaluatedProperties` and `dependentSchemas` are
/// 2019-09 and later): an MCP server's schema may follow any of them.
const OPEN_OBJECT_KEYWORDS: &[&str] = &[
    "additionalProperties",
    "patternProperties",
    "propertyNames",
    "unevaluatedProperties",
    "dependencies",
    "dependentSchemas",
    "allOf",
    "anyOf",
    "oneOf",
    "not",
    "if",
    "$ref",
];

/// The schema a pre-tool hook's arguments are checked against: `schema`, with
/// only the top-level fields it declares and those the model sent allowed.
///
/// An app's tool schema rarely says `"additionalProperties": false`, and the
/// app then drops a field it does not declare. Checked against such a schema,
/// a hook that misspells `dry_run` as `dryrun` would run the tool for real,
/// silently. The fields the model sent stay allowed, so a hook that passes the
/// model's arguments on behaves as the call would without it. Only top-level
/// fields are checked. `None` when the schema is checked as it is: it has no
/// `properties` object, or uses a keyword of [`OPEN_OBJECT_KEYWORDS`]. An empty
/// `properties` closes it: a tool without arguments takes none from a hook.
pub(crate) fn hook_arguments_schema(schema: &Value, model_arguments: &Value) -> Option<Value> {
    let object = schema.as_object()?;
    let mut properties = object.get("properties")?.as_object()?.clone();
    if OPEN_OBJECT_KEYWORDS
        .iter()
        .any(|keyword| object.contains_key(*keyword))
    {
        return None;
    }
    for field in model_arguments
        .as_object()
        .into_iter()
        .flat_map(|sent| sent.keys())
    {
        properties.entry(field.clone()).or_insert(Value::Bool(true));
    }
    let mut closed = object.clone();
    closed.insert("properties".to_string(), Value::Object(properties));
    closed.insert("additionalProperties".to_string(), Value::Bool(false));
    Some(Value::Object(closed))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn hook_arguments_schema_leaves_open_schemas_as_they_are() {
        let field = json!({"type": "string"});
        for (keyword, value) in [
            ("additionalProperties", json!(true)),
            ("patternProperties", json!({"^x_": field})),
            ("propertyNames", json!({"pattern": "^(a|x_.*)$"})),
            ("unevaluatedProperties", json!(false)),
            ("dependencies", json!({"a": ["b"]})),
            ("dependentSchemas", json!({"a": {}})),
            ("allOf", json!([{}])),
            ("anyOf", json!([{}])),
            ("oneOf", json!([{}])),
            ("not", json!({})),
            ("if", json!({})),
            ("$ref", json!("#/definitions/a")),
        ] {
            let schema = json!({"type": "object", "properties": {"a": field}, keyword: value});
            assert_eq!(
                hook_arguments_schema(&schema, &json!({})),
                None,
                "{keyword}"
            );
        }
        for schema in [
            json!({"type": "object"}),
            json!(true),
            json!({"properties": true}),
        ] {
            assert_eq!(hook_arguments_schema(&schema, &json!({})), None, "{schema}");
        }
    }

    #[test]
    fn hook_arguments_schema_allows_the_declared_fields_and_those_the_model_sent() {
        let schema = json!({"type": "object", "properties": {"a": {"type": "string"}}});

        let closed = hook_arguments_schema(&schema, &json!({"note": 1})).unwrap();

        assert_eq!(
            closed,
            json!({
                "type": "object",
                "properties": {"a": {"type": "string"}, "note": true},
                "additionalProperties": false,
            })
        );
    }
}
