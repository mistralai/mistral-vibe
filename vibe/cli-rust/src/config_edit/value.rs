//! Config values to and from the editor's draft text.

use serde_json::Value;

pub(super) fn raw_text(value: &Value, kind: &str) -> String {
    match kind {
        "bool" => if value.as_bool().unwrap_or(false) {
            "True"
        } else {
            "False"
        }
        .to_owned(),
        "complex" => serde_json::to_string_pretty(value).unwrap_or_default(),
        "list" => value
            .as_array()
            .map(|items| {
                items
                    .iter()
                    .filter_map(Value::as_str)
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .unwrap_or_default(),
        _ => value
            .as_str()
            .map(str::to_owned)
            // A null scalar (an unknown context window) edits from an empty
            // draft, not from the literal text "null".
            .unwrap_or_else(|| {
                if value.is_null() {
                    String::new()
                } else {
                    value.to_string()
                }
            }),
    }
}

pub(super) fn parse_value(draft: &str, kind: &str) -> Result<Value, String> {
    match kind {
        "bool" => match draft {
            "True" => Ok(Value::Bool(true)),
            "False" => Ok(Value::Bool(false)),
            _ => Err("Expected True or False".to_owned()),
        },
        "int" => draft
            .trim()
            .parse::<i64>()
            .map(|value| Value::Number(value.into()))
            .map_err(|_| "Expected an integer".to_owned()),
        "float" => serde_json::from_str(draft.trim())
            .ok()
            .filter(Value::is_number)
            .ok_or_else(|| "Expected a number".to_owned()),
        "list" => Ok(Value::Array(
            draft
                .lines()
                .map(str::trim)
                .filter(|item| !item.is_empty())
                .map(|item| Value::String(item.to_owned()))
                .collect(),
        )),
        "complex" => serde_json::from_str(draft).map_err(|_| "Expected valid JSON".to_owned()),
        _ => Ok(Value::String(draft.to_owned())),
    }
}
