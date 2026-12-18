//! What the editor warns about: a save target that changes nothing, a change a click would drop.

use crate::app::{App, Severity};
use crate::hints::key;
use crate::ui::notice::Notice;

/// The layer that keeps the value when the save target holds it, as the server decides, so a save there changes nothing.
pub fn shadowed_by(app: &App) -> Option<String> {
    let screen = &app.config_screen;
    let edit = screen.edit.as_ref()?;
    let target = screen.targets.get(edit.target)?;
    edit.field.shadowed_by.get(target).cloned()
}

/// Leave the editor for a click elsewhere: an unchanged draft closes, a changed one stays and says how to save or discard it. True when it closed.
pub fn leave(app: &mut App) -> bool {
    let screen = &mut app.config_screen;
    let Some(edit) = screen.edit.as_ref() else {
        return true;
    };
    if edit.draft == edit.opened {
        screen.edit = None;
        return true;
    }
    let save = match super::is_multiline(&edit.field) && super::choices(&edit.field).is_empty() {
        true => key::CTRL_S,
        false => key::ENTER,
    };
    let message = format!("Unsaved changes: {save} to save, {} to discard", key::ESC);
    screen.status = Some(Notice::new(Severity::Warning, &message, None));
    false
}
