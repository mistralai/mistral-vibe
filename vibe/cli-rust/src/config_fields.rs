//! `/config` field views decoded from the app-server response.

use std::collections::BTreeMap;

use serde::Deserialize;
use serde_json::Value;

#[derive(Clone)]
pub struct ConfigField {
    pub name: String,
    /// Readable name; empty from an older server.
    pub label: String,
    /// Settings-screen group; empty from an older server.
    pub group: String,
    /// Save targets whose write would not take effect, with the layer that keeps the value; empty from an older server.
    pub shadowed_by: BTreeMap<String, String>,
    pub popular: bool,
    pub path: String,
    pub raw_value: Value,
    pub kind: String,
    /// False when the admin config sets the value: `/config` shows it read-only.
    pub writable: bool,
    pub overridden: bool,
    pub enum_choices: Vec<String>,
    pub description: String,
    pub value_labels: BTreeMap<String, String>,
    pub layers: Vec<(String, Value)>,
}

impl ConfigField {
    /// The name shown in lists: the readable label, else the config key.
    pub fn title(&self) -> &str {
        if self.label.is_empty() {
            &self.name
        } else {
            &self.label
        }
    }

    /// The layer the value comes from, `default` when no layer sets it.
    pub fn origin(&self) -> &str {
        self.layers.first().map_or("default", |(layer, _)| layer)
    }

    /// The value the defaults layer gives, when the server listed it.
    pub fn default_value(&self) -> Option<&Value> {
        self.layers
            .iter()
            .find(|(layer, _)| layer == "default")
            .map(|(_, value)| value)
    }

    /// The effective value as shown to the user, preferring its human label.
    pub fn display_value(&self) -> String {
        self.labeled(&self.raw_value)
    }

    /// One layer's value as shown to the user, preferring its human label.
    pub fn labeled(&self, value: &Value) -> String {
        value
            .as_str()
            .and_then(|text| self.value_labels.get(text))
            .cloned()
            .unwrap_or_else(|| format_value(value))
    }
}

#[derive(Default)]
pub struct Loaded {
    pub fields: Vec<ConfigField>,
    pub targets: Vec<String>,
    /// Settings-screen groups in display order: `(name, description)`.
    pub groups: Vec<(String, String)>,
    /// Why the read failed; the fields on screen then stay.
    pub error: Option<String>,
}

/// App-server `ConfigFieldsReadResponse`.
#[derive(Deserialize)]
struct WireResponse {
    #[serde(deserialize_with = "crate::utils::json::lenient")]
    fields: Vec<WireField>,
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    targets: Vec<String>,
    #[serde(default, deserialize_with = "crate::utils::json::lenient")]
    groups: Vec<WireGroup>,
}

/// App-server `ConfigFieldGroupWire`.
#[derive(Default, Deserialize)]
#[serde(default)]
struct WireGroup {
    name: String,
    description: String,
}

/// App-server `ConfigFieldWire`.
#[derive(Default, Deserialize)]
#[serde(default, rename_all = "camelCase")]
struct WireField {
    name: String,
    label: String,
    group: String,
    shadowed_by: BTreeMap<String, String>,
    kind: String,
    description: String,
    value: Value,
    path: String,
    popular: bool,
    enum_choices: Vec<String>,
    value_labels: BTreeMap<String, String>,
    #[serde(deserialize_with = "crate::utils::json::lenient")]
    layer_values: Vec<WireLayer>,
}

#[derive(Deserialize)]
struct WireLayer {
    layer: String,
    #[serde(default)]
    value: Value,
}

pub fn parse(result: &Value) -> Loaded {
    let Ok(response) = WireResponse::deserialize(result) else {
        return Loaded {
            error: Some("unexpected config/fields/read response".into()),
            ..Loaded::default()
        };
    };
    Loaded {
        fields: response.fields.into_iter().map(field).collect(),
        targets: response.targets,
        groups: response
            .groups
            .into_iter()
            .map(|group| (group.name, group.description))
            .collect(),
        error: None,
    }
}

fn field(wire: WireField) -> ConfigField {
    let layers: Vec<_> = wire
        .layer_values
        .into_iter()
        .map(|item| (item.layer, item.value))
        .collect();
    ConfigField {
        writable: layers
            .first()
            .is_none_or(|(layer, _)| !matches!(layer.as_str(), "admin" | "managed-toml")),
        overridden: layers.iter().any(|(layer, _)| layer != "default"),
        name: wire.name,
        label: wire.label,
        group: wire.group,
        shadowed_by: wire.shadowed_by,
        popular: wire.popular,
        path: wire.path,
        raw_value: wire.value,
        kind: wire.kind,
        enum_choices: wire.enum_choices,
        description: wire.description,
        value_labels: wire.value_labels,
        layers,
    }
}

pub fn format_value(value: &Value) -> String {
    match value {
        Value::Bool(value) => if *value { "On" } else { "Off" }.to_owned(),
        Value::String(value) if value.is_empty() => "\"\"".to_owned(),
        Value::String(value) => value.clone(),
        Value::Array(values) if values.is_empty() => "none".to_owned(),
        Value::Object(values) if values.is_empty() => "none".to_owned(),
        Value::Array(values) => format!(
            "{} item{}",
            values.len(),
            if values.len() == 1 { "" } else { "s" }
        ),
        Value::Object(values) => format!(
            "{} entr{}",
            values.len(),
            if values.len() == 1 { "y" } else { "ies" }
        ),
        Value::Null => "—".to_owned(),
        Value::Number(value) => value.to_string(),
    }
}
