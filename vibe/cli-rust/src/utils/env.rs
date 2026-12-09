//! Environment variables the app server also reads.

/// A boolean as pydantic reads one, so the CLI agrees with the app server's
/// environment layer, which ignores any other value with a warning. `None`
/// for any other value, empty and padded ones included.
pub fn read_bool(value: &str) -> Option<bool> {
    match value.to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" | "t" | "y" => Some(true),
        "0" | "false" | "no" | "off" | "f" | "n" => Some(false),
        _ => None,
    }
}
