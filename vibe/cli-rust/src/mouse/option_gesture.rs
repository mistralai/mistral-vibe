//! Clicks on an option list drawn inside a selectable text region.

use crossterm::event::{MouseButton, MouseEvent, MouseEventKind};

use crate::app::App;
use crate::option_list::{ClickRule, OptionList};
use crate::selection::{self, Granularity, RegionId, Release};

/// How many cells a click may drift on its option (trackpads, touch taps) before it becomes a text selection.
const CLICK_DRIFT: u16 = 2;

/// Route a left press, drag or release on `list` inside `owner`'s text: a press
/// on the highlighted option is a confirm click, never a double-click word
/// selection. A release on the pressed option within `CLICK_DRIFT` cells of the
/// press clicks and drops the text it selected; a longer drag, one that leaves
/// the option, or a double-click word selection selects text instead.
pub fn option_gesture<R: ClickRule>(
    app: &mut App,
    event: MouseEvent,
    owner: RegionId,
    list: fn(&mut App) -> &mut OptionList<R>,
) -> Option<R::Click> {
    let at = (event.column, event.row);
    match event.kind {
        MouseEventKind::Down(MouseButton::Left) => {
            let options = list(app);
            if options.press(at) == Some(options.selected()) {
                app.selection.chain = Default::default();
            }
            selection::press_owned(app, at, owner);
            None
        }
        MouseEventKind::Drag(MouseButton::Left) => {
            if drifted(app, at) {
                list(app).cancel();
            } else {
                list(app).drag(at);
            }
            selection::drag(app, at);
            None
        }
        MouseEventKind::Up(MouseButton::Left) => {
            let drifted = drifted(app, at);
            let multi_click = app.selection.granularity != Granularity::Char;
            let selected = matches!(selection::release(app), Release::Selected);
            if drifted || (selected && multi_click) {
                list(app).cancel();
                return None;
            }
            let click = list(app).release(at);
            if click.is_some() && selected {
                selection::clear_region(app, owner);
            }
            click
        }
        _ => None,
    }
}

/// Whether the pointer left its press cell by more than a click's drift.
fn drifted(app: &App, at: (u16, u16)) -> bool {
    app.selection
        .press
        .is_some_and(|press| press.0.abs_diff(at.0).max(press.1.abs_diff(at.1)) > CLICK_DRIFT)
}
