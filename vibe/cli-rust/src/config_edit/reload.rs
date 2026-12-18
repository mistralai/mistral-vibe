//! An open editor across a settings reload: it follows the reloaded field and its save layer.

use crate::app::App;

/// Point the open editor at the reloaded field and at `layer`, its save target before the reload.
/// An unchanged draft reopens on the new value; the editor closes when its field or layer is gone.
pub fn reloaded(app: &mut App, layer: Option<Option<String>>) {
    let Some(layer) = layer else { return };
    let screen = &mut app.config_screen;
    let target = layer.and_then(|name| screen.targets.iter().position(|target| *target == name));
    let field = screen.edit.as_ref().and_then(|edit| {
        screen
            .fields
            .iter()
            .find(|field| field.name == edit.field.name)
            .cloned()
    });
    let (Some(target), Some(field)) = (target, field) else {
        screen.edit = None;
        return;
    };
    let unchanged = screen
        .edit
        .as_ref()
        .is_some_and(|edit| edit.draft == edit.opened);
    if unchanged {
        super::open(app, field);
    } else if let Some(edit) = app.config_screen.edit.as_mut() {
        edit.field = field;
    }
    if let Some(edit) = app.config_screen.edit.as_mut() {
        edit.target = target;
        edit.targets.select(target);
    }
}
