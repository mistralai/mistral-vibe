//! The screen-selection fallback: a press no surface selected from selects from the painted frame.

use crate::app::App;
use crate::selection::{self, region};

/// After a target handled a press at `at`: start a screen selection, unless the target selects there itself or a region left the cell out on purpose (padding, gutters, option prefixes, search rows).
pub(super) fn press(app: &mut App, at: (u16, u16)) {
    let claimed = app.selection.press == Some(at)
        && (app
            .selection
            .press_owner
            .is_some_and(|owner| region::get(app, owner).contains(at))
            || region::chrome_at(app, at));
    if app.view.mouse.capture.is_none()
        || app.selection.drag.is_some()
        || claimed
        || !selection::screen::selectable(app, at)
    {
        return;
    }
    selection::screen::press(app, at, super::region_at(app, at));
}
