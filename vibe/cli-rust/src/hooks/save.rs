//! The `hooks/save` params a filled form sends, or why it cannot be sent yet.

use serde_json::{json, Value};

use super::form::Form;
use super::kinds;
use crate::proxy_setup::Field;
use crate::server::{HookEntry, HooksList};

impl Form {
    /// The `hooks/save` params, or why the form cannot be sent yet.
    pub fn request(&self, hooks: &HooksList, cwd: Option<&str>) -> Result<Value, String> {
        let file = self
            .file(hooks)
            .ok_or("No hooks file can be edited here.")?;
        let name = self.name.text.trim();
        if name.is_empty() {
            return Err("Give the hook a name.".into());
        }
        if self.command.text.trim().is_empty() {
            return Err("Write the command the hook runs.".into());
        }
        let timeout = match self.timeout.text.trim() {
            "" => None,
            text => match text.trim_end_matches('s').parse::<f64>() {
                Ok(value) if value > 0.0 && value.is_finite() => Some(value),
                _ => return Err("The timeout is a number of seconds, such as 30.".into()),
            },
        };
        let optional = |field: &Field| Some(field.text.trim().to_owned()).filter(|t| !t.is_empty());
        let hook = HookEntry {
            name: name.to_owned(),
            kind: self.kind().to_owned(),
            command: self.command.text.clone(),
            r#match: optional(&self.r#match),
            timeout,
            strict: self.strict && kinds::allows_strict(self.kind()),
            description: optional(&self.description),
        };
        let mut params = json!({
            "cwd": cwd,
            "path": file.path,
            "expectedVersion": file.version,
            "hook": hook,
        });
        if let Some(original) = &self.editing {
            params["originalName"] = json!(original);
        }
        Ok(params)
    }
}
