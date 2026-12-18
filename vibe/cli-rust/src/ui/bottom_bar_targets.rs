//! The bottom bar's click targets: its gauges and links, as the last frame painted them.

use ratatui::layout::Rect;

use super::bottom_bar::BarLink;
use crate::app::App;

/// Whether `at` is on the footer's context gauge; a click there toggles `/context`, a side-channel read that also runs while a turn generates.
pub fn tokens_at(app: &App, at: (u16, u16)) -> bool {
    gauge_at(app, app.view.footer_tokens_area, at)
}

/// Whether `at` is on the footer's usage gauge; a click there toggles `/usage`, which also runs while a turn generates.
pub fn usage_at(app: &App, at: (u16, u16)) -> bool {
    gauge_at(app, app.view.footer_usage_area, at)
}

pub(super) fn gauge_at(app: &App, gauge: Rect, at: (u16, u16)) -> bool {
    use crate::focus::Focus;
    // A rail window is no picker: the gauges stay clickable over it, and over the apps they open.
    let focus = app.focus();
    (focus.is_rail_surface()
        || matches!(focus, Focus::Composer | Focus::ContextApp | Focus::UsageApp))
        && !gauge.is_empty()
        && gauge.contains(at.into())
}

/// The painted link at `at` (the sessions button or the cwd's copy button), unless an overlay drawn over the footer blocks it.
pub fn link_at(app: &App, at: (u16, u16)) -> Option<&BarLink> {
    use crate::focus::Focus;
    if matches!(app.focus(), Focus::Config | Focus::ReleaseNotes) {
        return None;
    }
    app.view
        .bottom_bar_links
        .iter()
        .find(|link| link.area.contains(at.into()))
}
