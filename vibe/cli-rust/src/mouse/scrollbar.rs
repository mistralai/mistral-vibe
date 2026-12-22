//! Capture, drag, and track-page any registered vertical scrollbar.

use ratatui::layout::Rect;

use super::{contains, MouseRegion, MouseTarget};
use crate::app::App;
use crate::selection;
use crate::ui::scrollbar::{Side, State};

mod position;

use position::transcript_scroll;

/// Auto-scroll ticks a held track click waits before repeating.
const TRACK_REPEAT_DELAY: u8 = 6;

#[derive(Clone, Copy)]
struct Drag {
    target: MouseTarget,
    state: State,
    max: usize,
    /// The latest drag position; `None` until the first drag event, so a
    /// drag begin does not jump its owner to the top.
    position: Option<usize>,
}

#[derive(Clone, Copy)]
struct Track {
    target: MouseTarget,
    state: State,
    at: (u16, u16),
    side: Side,
    delay: u8,
    /// The latest page's position, for owners that read it (`drag_scroll`).
    position: Option<usize>,
}

#[derive(Default)]
pub(super) struct Scrollbars {
    drag: Option<Drag>,
    track: Option<Track>,
}

/// Register a painted scrollbar as its own region on top, so a press on any of its cells grabs it whatever its owner registered; its target thus owns one more region, the bar's.
pub fn register_scrollbar(
    app: &mut App,
    target: MouseTarget,
    area: Rect,
    virtual_size: usize,
    window_size: usize,
    position: usize,
) {
    let mut state = State::default();
    state.update_large(area, virtual_size, window_size, position);
    app.view.mouse_regions.push(MouseRegion {
        area,
        target,
        scrollbar: Some(state),
    });
}

/// The tracks of the scrollbars painted so far this frame that overlap `within`.
pub fn scrollbar_tracks(app: &App, within: Rect) -> Vec<Rect> {
    app.view
        .mouse_regions
        .iter()
        .filter_map(|region| region.scrollbar.and_then(|state| state.area()))
        .filter(|track| track.intersects(within))
        .collect()
}

pub(super) fn contains_track(app: &App, at: (u16, u16)) -> bool {
    app.view
        .mouse_regions
        .iter()
        .rev()
        .find(|region| contains(region.area, at))
        .and_then(|region| region.scrollbar)
        .is_some_and(|state| state.contains(at))
}

pub(super) fn begin(app: &mut App, at: (u16, u16), row: f64) -> bool {
    let Some((target, mut state)) = scrollbar_at(app, at) else {
        cancel(app);
        return false;
    };
    if !state.begin_drag(at, row) {
        cancel(app);
        return false;
    }
    let Some(max) = state.max_scroll_large() else {
        return false;
    };
    app.view.mouse.scrollbars.drag = Some(Drag {
        target,
        state,
        max,
        position: None,
    });
    press(app);
    true
}

/// Page toward a track click outside the thumb and hold it.
pub(super) fn begin_track(app: &mut App, at: (u16, u16)) -> bool {
    let Some((target, state)) = scrollbar_at(app, at) else {
        return false;
    };
    let Some(side) = state.track_side(at) else {
        return false;
    };
    press(app);
    let mut track = Track {
        target,
        state,
        at,
        side,
        delay: TRACK_REPEAT_DELAY,
        position: None,
    };
    page(app, &mut track);
    app.view.mouse.scrollbars.track = Some(track);
    true
}

pub(super) fn move_track(app: &mut App, at: (u16, u16)) {
    if let Some(track) = app.view.mouse.scrollbars.track.as_mut() {
        track.at = at;
    }
}

/// A held track click still has pages to scroll before the thumb reaches the pointer.
pub(super) fn is_track_paging(app: &App) -> bool {
    live_track(app).is_some_and(|track| track.state.track_side(track.at) == Some(track.side))
}

pub(super) fn repeat_track(app: &mut App) {
    let Some(mut track) = live_track(app) else {
        app.view.mouse.scrollbars.track = None;
        return;
    };
    if track.state.track_side(track.at) != Some(track.side) {
        return;
    }
    if track.delay == 0 {
        page(app, &mut track);
    } else {
        track.delay -= 1;
    }
    app.view.mouse.scrollbars.track = Some(track);
}

/// The held track against the latest painted geometry, keeping its own position across content growth.
fn live_track(app: &App) -> Option<Track> {
    let mut track = app.view.mouse.scrollbars.track?;
    let live = app
        .view
        .mouse_regions
        .iter()
        .rev()
        .filter(|region| region.target == track.target)
        .find_map(|region| region.scrollbar)?;
    track.state.follow(live);
    Some(track)
}

/// Rows pinned over `target`'s top (the transcript's prompt, a session group's header) cover, which a page leaves out.
pub fn covered_rows(app: &App, target: MouseTarget) -> usize {
    match target {
        MouseTarget::Transcript => app.view.sticky_prompt.map_or(0, |(_, rows)| rows.into()),
        MouseTarget::SessionsPage => usize::from(app.sessions_page.browse.pinned),
        _ => 0,
    }
}

fn page(app: &mut App, track: &mut Track) {
    let (Some(position), Some(max)) = (
        track
            .state
            .page(track.side, covered_rows(app, track.target)),
        track.state.max_scroll_large(),
    ) else {
        return;
    };
    track.position = Some(position);
    if track.target == MouseTarget::Transcript {
        app.view.scroll_target = transcript_scroll(position, max);
        return;
    }
    position::apply(app, track.target, position, max);
}

pub(super) fn drag(app: &mut App, row: f64) -> bool {
    let Some(mut drag) = app.view.mouse.scrollbars.drag else {
        return false;
    };
    let Some(position) = drag.state.drag_to(row) else {
        return false;
    };
    drag.position = Some(position);
    app.view.mouse.scrollbars.drag = Some(drag);
    position::apply(app, drag.target, position, drag.max);
    true
}

/// The live position of a scrollbar drag or held track click for `target`, if one is in flight.
/// Owners whose scroll state is not app-owned (the setup wizard's theme
/// preview) read it while the gesture runs and copy it into their own state.
pub fn drag_scroll(app: &App, target: MouseTarget) -> Option<usize> {
    let bars = &app.view.mouse.scrollbars;
    let drag = bars.drag.filter(|drag| drag.target == target);
    let track = bars.track.filter(|track| track.target == target);
    drag.and_then(|drag| drag.position)
        .or_else(|| track.and_then(|track| track.position))
}

pub(super) fn cancel(app: &mut App) {
    app.view.mouse.scrollbars.drag = None;
    app.view.mouse.scrollbars.track = None;
}

fn scrollbar_at(app: &App, at: (u16, u16)) -> Option<(MouseTarget, State)> {
    app.view
        .mouse_regions
        .iter()
        .rev()
        .find(|region| contains(region.area, at))
        .and_then(|region| region.scrollbar.map(|state| (region.target, state)))
}

fn press(app: &mut App) {
    app.overlays.notice = None;
    selection::cancel_drag(app);
    app.selection.region = None;
    app.chat_input.anchor = None;
}
