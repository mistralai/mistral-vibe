//! Mouse pointer shape (Kitty OSC 22).

use std::io::Write;

use crate::app::App;
use crate::mouse::MouseTarget;
use crate::selection;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Shape {
    #[default]
    Default,
    /// Hand: something a click acts on.
    Pointer,
    /// I-beam: editable or selectable text.
    Text,
    /// Closed hand while the transcript scrollbar thumb is being dragged.
    Grabbing,
}

impl Shape {
    fn name(self) -> &'static str {
        match self {
            Shape::Default => "default",
            Shape::Pointer => "pointer",
            Shape::Text => "text",
            Shape::Grabbing => "grabbing",
        }
    }
}

/// Emit the shape the cell under the mouse asks for, when it changed.
pub fn sync(app: &mut App) {
    let shape = shape(app);
    if shape == app.view.pointer_shape {
        return;
    }
    app.view.pointer_shape = shape;
    emit(shape);
}

pub fn emit(shape: Shape) {
    // tmux drops OSC 22 rather than forwarding it.
    static IN_TMUX: std::sync::OnceLock<bool> = std::sync::OnceLock::new();
    if *IN_TMUX.get_or_init(crate::tmux::inside) {
        return;
    }
    let mut out = std::io::stdout();
    let _ = write!(out, "\x1b]22;{}\x07", shape.name());
    let _ = out.flush();
}

/// The shape for the current hover, following what a click there would do.
pub fn shape(app: &mut App) -> Shape {
    if app.view.mouse.is_dragging_scrollbar() {
        return Shape::Grabbing;
    }
    // A drag in flight owns the pointer.
    if app.selection.drag.is_some() {
        return Shape::Text;
    }
    let Some(at) = app.view.mouse_position else {
        return Shape::Default;
    };
    let Some(target) = crate::mouse::target_at(app, at) else {
        return Shape::Default;
    };
    match crate::hover::at(app, at).map(|hover| hover.look) {
        Some(crate::hover::Look::Caret) => return Shape::Text,
        Some(_) => return Shape::Pointer,
        None => {}
    }
    match target {
        MouseTarget::Composer if selection::in_input(app, at) => Shape::Text,
        MouseTarget::Trust => {
            let at = crate::trust_folders::selection_position(app, at);
            match app.view.selection_region.contains(at) {
                true => Shape::Text,
                false => Shape::Default,
            }
        }
        MouseTarget::Onboarding
        | MouseTarget::OnboardingThemeList
        | MouseTarget::OnboardingPreview
        | MouseTarget::OnboardingInputs
            if selection::region::selectable(app, at, selection::RegionId::BottomApp) =>
        {
            Shape::Text
        }
        _ => Shape::Default,
    }
}
