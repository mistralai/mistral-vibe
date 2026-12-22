//! Paint-ordered mouse routing with gesture capture.

mod capture;
mod dispatch;
mod footer;
mod gauge;
mod option_gesture;
pub mod pixels;
mod screen;
mod scrollbar;

pub use option_gesture::option_gesture;
pub use scrollbar::{covered_rows, drag_scroll, register_scrollbar, scrollbar_tracks};

pub(crate) use capture::cancel_capture;
pub use dispatch::{open_link, toggle_effect_at};

use std::sync::Arc;

use crossterm::event::{MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;
use tokio::sync::mpsc;

use crate::app::App;
use crate::selection;
use crate::server::Client;
use crate::{
    approval, completion_manager, config, log_level_picker, model_picker, theme_picker,
    thinking_picker,
};
use dispatch::dispatch;
pub(crate) use dispatch::{option_list, owned_region_event};

/// Lines a shift+arrow keypress scrolls the transcript.
pub const KEY_SCROLL_STEP: u16 = 5;
/// Lines one wheel notch scrolls.
pub(crate) const MOUSE_SCROLL_STEP: u16 = 2;

/// A behavior attached to a painted rectangle during the latest render.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MouseTarget {
    Blocked,
    Transcript,
    JumpToBottom,
    StickyPrompt,
    Composer,
    Completion,
    Approval,
    Question,
    Loading,
    GoalRow,
    ThemePicker,
    ModelPicker,
    OrgPicker,
    ThinkingPicker,
    ModePicker,
    TasksPanel,
    TranscriptSearch,
    RailWindow,
    LogLevelPicker,
    ArtifactsModal,
    Loops,
    /// The highlighted loop's instructions under or beside the `/loop` rows, scrolled on their own.
    LoopsDetails,
    /// The highlighted setting's details beside or under the `/config` rows, scrolled on their own.
    ConfigDetails,
    /// The `/loop` add or edit form: a click focuses a field and moves its caret.
    LoopsForm,
    /// The `/scratchpad` notes list.
    Scratchpad,
    /// The note `/scratchpad` shows, scrolled on its own.
    ScratchpadNote,
    GoalConfirm,
    SessionsPage,
    /// The Sessions page preview's scrollbar: a drag scrolls its conversation.
    SessionsPreview,
    ProxySetup,
    BottomApp,
    Mcp,
    Plugins,
    TrustedFolders,
    Hooks,
    /// The highlighted hook's details above the `/hooks` rows, scrolled on their own.
    HooksDetails,
    /// The `/hooks` add or edit form: a click focuses a field and moves its caret.
    HooksForm,
    Skills,
    /// The body under the `/skills` rows, scrolled on its own.
    SkillsBody,
    McpOAuth,
    ConnectorAuth,
    OidcRecovery,
    OidcMigration,
    DebugConsole,
    Config,
    ConfigGroups,
    ConfigEditor,
    ConfigTargets,
    ConfigInput,
    ReleaseNotes,
    Trust,
    BottomBar,
    Rail,
    TodoSidebar,
    Onboarding,
    OnboardingThemeList,
    OnboardingTenantList,
    OnboardingPreview,
    OnboardingLinks,
    OnboardingInputs,
    SubagentList,
    CodePreview,
}

/// Render-time hit-test metadata for one screen region.
pub struct MouseRegion {
    pub(super) area: Rect,
    pub(super) target: MouseTarget,
    pub(super) scrollbar: Option<crate::ui::scrollbar::State>,
}

#[derive(Clone, Copy)]
enum Capture {
    Scrollbar,
    ScrollbarTrack,
    Target(MouseTarget),
    /// A press on a click target under a selection: it selects as usual, but its release clicks nothing.
    SelectOnly(MouseTarget),
}

/// Mouse gesture state owned by the central router.
#[derive(Default)]
pub struct MouseState {
    capture: Option<Capture>,
    /// Screen cell of the left press in flight, whether or not it started a selection.
    pressed: Option<(u16, u16)>,
    /// The pointer left the pressed cell during the gesture: its release selects, never clicks.
    left_press: bool,
    scrollbars: scrollbar::Scrollbars,
}

impl MouseState {
    pub fn is_dragging_scrollbar(&self) -> bool {
        matches!(self.capture, Some(Capture::Scrollbar))
    }

    /// A press on a target owns the pointer until its release: the gesture that holds cell reports.
    pub fn holds_target(&self) -> bool {
        matches!(
            self.capture,
            Some(Capture::Target(_) | Capture::SelectOnly(_))
        )
    }
}

/// Register a mouse target in paint order; later overlaps win.
/// The list is rebuilt every frame, so its size follows the painted UI.
pub fn register_region(app: &mut App, area: Rect, target: MouseTarget) {
    if area.is_empty() {
        return;
    }
    app.view.mouse_regions.push(MouseRegion {
        area,
        target,
        scrollbar: None,
    });
}

/// Whether a left release at `at` ends a click: the pointer never left the pressed cell, and no word or row click.
/// Moving to another cell selects, down to a single character. A button acts on release only when this holds, even when the press started no selection (on a border or a blank).
pub fn clicked(app: &App, at: (u16, u16)) -> bool {
    let chained = app.selection.press == app.view.mouse.pressed
        && app.selection.granularity != crate::selection::Granularity::Char;
    app.view.mouse.pressed == Some(at) && !app.view.mouse.left_press && !chained
}

/// End the gesture in flight without a click: its release only ends the selection.
pub(crate) fn release_clicks_nothing(app: &mut App) {
    if let Some(Capture::Target(target)) = app.view.mouse.capture {
        app.view.mouse.capture = Some(Capture::SelectOnly(target));
    }
}

/// Whether `target` registered exactly `area` this frame.
pub fn registered(app: &App, target: MouseTarget, area: Rect) -> bool {
    app.view
        .mouse_regions
        .iter()
        .any(|region| region.target == target && region.area == area)
}

/// Return the topmost painted target under a screen cell.
pub fn target_at(app: &App, at: (u16, u16)) -> Option<MouseTarget> {
    region_at(app, at).map(|(target, _)| target)
}

/// The topmost painted target under a screen cell, with its area.
pub fn region_at(app: &App, at: (u16, u16)) -> Option<(MouseTarget, Rect)> {
    app.view
        .mouse_regions
        .iter()
        .rev()
        .find(|region| contains(region.area, at))
        .map(|region| (region.target, region.area))
}

pub(crate) fn scrollbar_at(app: &App, at: (u16, u16)) -> bool {
    scrollbar::contains_track(app, at)
}

pub fn is_track_paging(app: &App) -> bool {
    scrollbar::is_track_paging(app)
}

/// Advance a held scrollbar track click by one auto-scroll tick.
pub fn repeat_track_page(app: &mut App) {
    scrollbar::repeat_track(app);
}

/// Route every terminal mouse event through the latest painted region map.
pub fn handle(
    app: &mut App,
    client: &Arc<Client>,
    config_tx: &mpsc::Sender<config::Loaded>,
    event: MouseEvent,
) {
    let (event, row) = pixels::to_cells(event);
    let target = route_at(app, event, row);
    // Below the last row the pointer rests on nothing, though its cell clamps onto the footer.
    let off_grid = event.kind == MouseEventKind::Moved && pixels::past_last_row(row);
    if off_grid {
        app.view.mouse_position = None;
    }
    if let Some(target) = target.filter(|_| !off_grid) {
        dispatch(app, client, config_tx, target, event);
        if event.kind == MouseEventKind::Down(MouseButton::Left) {
            screen::press(app, (event.column, event.row));
        }
    }
}

/// Route a cell-precise event.
pub fn route(app: &mut App, event: MouseEvent) -> Option<MouseTarget> {
    route_at(app, event, f64::from(event.row))
}

/// Resolve ownership and apply router-only gestures; `row` is the pointer row in fractional cells.
pub fn route_at(app: &mut App, event: MouseEvent, row: f64) -> Option<MouseTarget> {
    let at = (event.column, event.row);
    if event.kind == MouseEventKind::Moved {
        app.view.mouse_position = Some(at);
        // No button is held, so the release was lost (pixel reports drop one past the top or left edge).
        if app.view.mouse.capture.is_some() {
            cancel_capture(app, true);
        }
        crate::code_preview::hover(app);
    }
    if handle_wheel(app, event) {
        return None;
    }
    match event.kind {
        MouseEventKind::Down(MouseButton::Left) => {
            cancel_capture(app, true);
            selection::honor_pending_copy(app);
            app.view.copy_light.stop();
            crate::code_preview::press(app, at);
            if scrollbar::contains_track(app, at) {
                if scrollbar::begin(app, at, row) {
                    app.view.mouse.capture = Some(Capture::Scrollbar);
                } else if scrollbar::begin_track(app, at) {
                    app.view.mouse.capture = Some(Capture::ScrollbarTrack);
                }
                return None;
            }
            let inert = crate::hover::inert_at(app, at);
            let target = target_at(app, at)?;
            app.view.mouse.pressed = Some(at);
            app.view.mouse.left_press = false;
            // The target's press tells whether it selects; a press cell left from an earlier gesture would say it does.
            app.selection.press = None;
            app.selection.press_owner = None;
            app.view.mouse.capture = Some(match inert {
                true => Capture::SelectOnly(target),
                false => Capture::Target(target),
            });
            Some(target)
        }
        MouseEventKind::Drag(MouseButton::Left) => {
            if app.view.mouse.pressed != Some(at) {
                app.view.mouse.left_press = true;
            }
            match app.view.mouse.capture {
                Some(Capture::Scrollbar) => {
                    scrollbar::drag(app, row);
                    None
                }
                Some(Capture::ScrollbarTrack) => {
                    scrollbar::move_track(app, at);
                    None
                }
                // A screen selection is the router's own: the target sees no drag.
                Some(Capture::Target(_) | Capture::SelectOnly(_))
                    if selection::screen::dragging(app) =>
                {
                    selection::drag(app, at);
                    None
                }
                Some(Capture::Target(target) | Capture::SelectOnly(target)) => Some(target),
                None => None,
            }
        }
        MouseEventKind::Up(MouseButton::Left) => match app.view.mouse.capture.take() {
            Some(Capture::Scrollbar | Capture::ScrollbarTrack) => {
                scrollbar::cancel(app);
                None
            }
            // A click drops the screen selection and reaches the target; anything longer selects.
            Some(Capture::Target(target)) if selection::screen::dragging(app) => {
                if clicked(app, at) {
                    selection::screen::drop_click(app);
                    // A click on a click target ends the chain, so the next click acts again instead of selecting a word.
                    if crate::hover::clickable(app, at) {
                        app.selection.chain = Default::default();
                    }
                    return Some(target);
                }
                selection::release(app);
                None
            }
            Some(Capture::Target(target)) => Some(target),
            // The router ends the selection itself, so the target never sees a click; a click only clears it.
            Some(Capture::SelectOnly(_)) => {
                let click = clicked(app, at);
                selection::release(app);
                if click {
                    app.selection.region = None;
                    app.selection.bottom_bar = None;
                }
                None
            }
            None => None,
        },
        // The hover marker follows the mouse
        // and clears once it leaves the list.
        _ => {
            let target = target_at(app, at);
            if event.kind == MouseEventKind::Moved && target != Some(MouseTarget::SubagentList) {
                crate::subagents::list::set_hover(app, None);
            }
            target
        }
    }
}

/// Route a wheel event to the topmost region under the pointer.
fn handle_wheel(app: &mut App, event: MouseEvent) -> bool {
    let up = match event.kind {
        MouseEventKind::ScrollUp => true,
        MouseEventKind::ScrollDown => false,
        _ => return false,
    };
    cancel_scrollbar_capture(app);
    let Some(target) = target_at(app, (event.column, event.row)) else {
        return true;
    };
    // Scrolling a bottom-app box moves its text under a screen-anchored selection; onboarding does not scroll on wheel.
    let onboarding = matches!(
        target,
        MouseTarget::Onboarding
            | MouseTarget::OnboardingThemeList
            | MouseTarget::OnboardingTenantList
            | MouseTarget::OnboardingPreview
            | MouseTarget::OnboardingLinks
            | MouseTarget::OnboardingInputs
    );
    let pos = (event.column, event.row);
    if !onboarding && app.view.bottom_app_selection_region.contains(pos) {
        selection::clear_region(app, selection::RegionId::BottomApp);
    }
    match target {
        // Debug console needs the client; onboarding tenant picker lives outside App.
        MouseTarget::DebugConsole | MouseTarget::OnboardingTenantList => return false,
        MouseTarget::Transcript | MouseTarget::JumpToBottom | MouseTarget::StickyPrompt => {
            scroll_chat(app, up, MOUSE_SCROLL_STEP)
        }
        MouseTarget::Composer => scroll_input(app, up),
        MouseTarget::Completion => completion_manager::wheel(app, !up, MOUSE_SCROLL_STEP as usize),
        MouseTarget::ThemePicker => theme_picker::navigate(app, !up),
        MouseTarget::ModelPicker => model_picker::navigate(app, !up),
        MouseTarget::OrgPicker => crate::org_picker::wheel(app, !up),
        MouseTarget::ThinkingPicker => thinking_picker::navigate(app, !up),
        MouseTarget::ModePicker => crate::mode_picker::navigate(app, !up),
        MouseTarget::LogLevelPicker => log_level_picker::navigate(app, !up),
        MouseTarget::ArtifactsModal => crate::artifacts_modal::navigate(app, !up),
        MouseTarget::Loops => crate::loops::navigate(app, !up),
        MouseTarget::LoopsDetails => app.loops.details.scroll_by(!up, MOUSE_SCROLL_STEP as usize),
        MouseTarget::HooksDetails => app.hooks.details.scroll_by(!up, MOUSE_SCROLL_STEP as usize),
        MouseTarget::Scratchpad => crate::scratchpad::navigate(app, !up),
        MouseTarget::ScratchpadNote => {
            if let Some(reader) = app.scratchpad.reader.as_mut() {
                reader.pane.scroll_by(!up, MOUSE_SCROLL_STEP as usize);
            }
        }
        MouseTarget::ConfigDetails => app
            .config_screen
            .details
            .scroll_by(!up, MOUSE_SCROLL_STEP as usize),
        MouseTarget::GoalConfirm => crate::goal::step(app, !up),
        MouseTarget::SessionsPage | MouseTarget::SessionsPreview => {
            crate::sessions_page::mouse::wheel(app, event, !up)
        }
        MouseTarget::Mcp
        | MouseTarget::Skills
        | MouseTarget::Config
        | MouseTarget::ConfigGroups
        | MouseTarget::ConfigTargets
        | MouseTarget::SubagentList
        | MouseTarget::TasksPanel
        | MouseTarget::TranscriptSearch
        | MouseTarget::Question
        | MouseTarget::McpOAuth
        | MouseTarget::ConnectorAuth => {
            if let Some(list) = option_list(app, target) {
                list.wheel(!up, MOUSE_SCROLL_STEP as usize);
            }
        }
        MouseTarget::Plugins => crate::plugins::wheel(app, !up),
        MouseTarget::TrustedFolders => crate::trusted_folders::wheel(app, !up),
        MouseTarget::Hooks => crate::hooks::wheel(app, !up),
        MouseTarget::SkillsBody => {
            crate::skills_browser::wheel_body(app, !up, MOUSE_SCROLL_STEP as usize)
        }
        MouseTarget::ReleaseNotes => crate::release_notes::wheel(app, !up),
        MouseTarget::ProxySetup => app.proxy_setup.wheel(up, MOUSE_SCROLL_STEP as usize),
        MouseTarget::ConfigEditor | MouseTarget::ConfigInput => {
            crate::config_edit::wheel(app, if up { -1 } else { 1 })
        }
        MouseTarget::Trust => crate::trust_folders::wheel(app, up),
        MouseTarget::TodoSidebar => {
            let scroll = &mut app.todo_sidebar.scroll;
            *scroll = if up {
                scroll.saturating_sub(MOUSE_SCROLL_STEP as usize)
            } else {
                scroll.saturating_add(MOUSE_SCROLL_STEP as usize)
            };
        }
        MouseTarget::Approval => approval::wheel(app, !up),
        MouseTarget::OidcMigration => crate::oidc_migration::wheel(app, !up),
        MouseTarget::RailWindow => crate::rail::scroll(app, !up, MOUSE_SCROLL_STEP as usize),
        MouseTarget::CodePreview => crate::code_preview::wheel(app, up),
        // The wizard's own regions never reach the loop: the wizard is a
        // pre-session surface with its own mouse handling.
        MouseTarget::Blocked
        | MouseTarget::Loading
        | MouseTarget::GoalRow
        | MouseTarget::BottomApp
        | MouseTarget::LoopsForm
        | MouseTarget::HooksForm
        | MouseTarget::OidcRecovery
        | MouseTarget::BottomBar
        | MouseTarget::Onboarding
        | MouseTarget::OnboardingThemeList
        | MouseTarget::OnboardingPreview
        | MouseTarget::OnboardingLinks
        | MouseTarget::OnboardingInputs
        | MouseTarget::Rail => {}
    }
    true
}

fn cancel_scrollbar_capture(app: &mut App) {
    if matches!(
        app.view.mouse.capture,
        Some(Capture::Scrollbar | Capture::ScrollbarTrack)
    ) {
        app.view.mouse.capture = None;
        scrollbar::cancel(app);
    }
}

pub fn scroll_chat(app: &mut App, up: bool, step: u16) {
    selection::scrolled(app);
    if up {
        app.view.scroll_target = app.view.scroll_target.saturating_add(step);
    } else {
        app.view.scroll_target = app.view.scroll_target.saturating_sub(step);
        app.view.top_pin = None;
        crate::rewind::cancel_older(app);
    }
}

fn contains(area: Rect, at: (u16, u16)) -> bool {
    at.0 >= area.x && at.0 < area.right() && at.1 >= area.y && at.1 < area.bottom()
}

fn scroll_input(app: &mut App, up: bool) {
    let area = app.view.input_area;
    let viewport = area.height.saturating_sub(2) as usize;
    let scroll = crate::ui::chat_input::scroll(app, area.width, viewport);
    app.chat_input.scroll = Some(if up {
        scroll.saturating_sub(MOUSE_SCROLL_STEP)
    } else {
        scroll.saturating_add(MOUSE_SCROLL_STEP)
    });
}
