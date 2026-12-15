//! Onboarding mouse handling: text selection, theme clicks, links, and input cards.

use crossterm::event::{Event, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;

use crate::app::App;
use crate::mouse::MouseTarget;
use crate::selection::{self, RegionId, Release};

use super::screens;
use super::{Action, InputCard, OnboardingState};
use crate::setup::auth::tenant_picker::PickerOutcome;

/// End a gesture whose release was dropped: motion without a button, a key or a focus loss.
pub fn end_dropped_gesture(app: &mut App, event: &Event) -> bool {
    let dropped = match event {
        Event::Mouse(mouse) => mouse.kind == MouseEventKind::Moved,
        Event::Key(_) | Event::FocusLost => true,
        _ => false,
    };
    if dropped && app.view.mouse.holds_target() {
        crate::mouse::cancel_capture(app, true);
        return true;
    }
    false
}

/// Dispatch one routed mouse event for a wizard region.
pub fn handle_mouse(
    app: &mut App,
    wizard: &mut OnboardingState,
    event: MouseEvent,
    target: MouseTarget,
) -> Option<Action> {
    let at = (event.column, event.row);
    if target == MouseTarget::OnboardingTenantList {
        if matches!(
            event.kind,
            MouseEventKind::ScrollUp | MouseEventKind::ScrollDown
        ) {
            selection::clear_region(app, RegionId::BottomApp);
            wizard
                .tenant_picker
                .handle_wheel(event.kind == MouseEventKind::ScrollDown, Some(at));
            return None;
        }
        let outcome = wizard.tenant_picker.handle_mouse(event);
        if matches!(event.kind, MouseEventKind::Up(MouseButton::Left)) {
            selection::clear_region(app, RegionId::BottomApp);
        }
        if let PickerOutcome::Selected {
            organization_id,
            workspace_id,
        } = outcome
        {
            return Some(Action::SelectTenant {
                organization_id,
                workspace_id,
            });
        }
        return None;
    }
    match event.kind {
        MouseEventKind::Down(MouseButton::Left) => {
            if target == MouseTarget::OnboardingInputs {
                if let Some((rect, card)) = input_card_at(wizard, at) {
                    focus_input(wizard, card, at.0, rect);
                }
            }
            selection::press_owned_including_padding(app, at, RegionId::BottomApp);
        }
        MouseEventKind::Drag(MouseButton::Left) => selection::drag(app, at),
        MouseEventKind::Up(MouseButton::Left) => {
            let same_cell = app.selection.press.is_none_or(|press| press == at);
            let selected = matches!(selection::release(app), Release::Selected);
            if !same_cell || selected {
                return None;
            }
            match target {
                MouseTarget::OnboardingThemeList => {
                    if let Some(index) = row_index(wizard, at) {
                        screens::select_theme(wizard, index);
                        selection::clear_region(app, RegionId::BottomApp);
                    }
                }
                MouseTarget::OnboardingLinks => {
                    if let Some(link) = app.view.link_hitmap.iter().find(|link| link.contains(at)) {
                        crate::external_url::open(link.target());
                    }
                }
                _ => {}
            }
        }
        _ => {}
    }
    None
}

/// The input card under `at`, by paint-time hit target.
fn input_card_at(wizard: &OnboardingState, at: (u16, u16)) -> Option<(Rect, InputCard)> {
    wizard
        .input_rows
        .iter()
        .find(|(rect, _)| rect.contains(at.into()))
        .copied()
}

/// Focus the clicked input and move its caret to the clicked column.
fn focus_input(wizard: &mut OnboardingState, card: InputCard, column: u16, rect: Rect) {
    let input = match card {
        InputCard::Domain => {
            wizard.custom_domain_focus = 0;
            &mut wizard.custom_domain
        }
        InputCard::DomainApi => {
            wizard.custom_domain_focus = 1;
            &mut wizard.custom_domain_api
        }
        InputCard::ApiKey => &mut wizard.api_key_input,
    };
    let interior = column.saturating_sub(rect.x + 3);
    let len = input.value.chars().count() as u16;
    let index = interior.min(len) as usize;
    input.cursor = crate::utils::input_edit::char_index_to_byte_offset(&input.value, index);
}

/// The theme row under the cell, by paint-time hit target.
fn row_index(wizard: &OnboardingState, at: (u16, u16)) -> Option<usize> {
    wizard
        .theme_rows
        .iter()
        .find(|(rect, _)| rect.contains(at.into()))
        .map(|(_, index)| *index)
}

/// Whether pointer movement entered, left, or switched between hover-styled wizard targets.
pub fn hover_changed(app: &App, prev: Option<(u16, u16)>, next: Option<(u16, u16)>) -> bool {
    let hit = |at: Option<(u16, u16)>| {
        let at = at?;
        let click = (app.view.wizard_clicks.iter()).position(|rect| rect.contains(at.into()));
        let link = (app.view.link_hitmap.iter()).position(|link| link.contains(at));
        (click.is_some() || link.is_some()).then_some((click, link))
    };
    hit(prev) != hit(next)
}

/// A wizard cell a click acts on: it takes the hover tint here, and the hand through `hover::at`.
pub fn click_target(app: &mut App, f: &mut ratatui::Frame, rect: Rect) {
    app.view.wizard_clicks.push(rect);
    if app
        .view
        .mouse_position
        .is_some_and(|at| rect.contains(at.into()))
    {
        crate::ui::list_hover::tint(f.buffer_mut(), rect);
    }
}

/// Clear transient onboarding selection, chrome, and notice state before leaving the wizard.
pub fn cleanup_overlay(app: &mut App) {
    selection::clear_region(app, RegionId::BottomApp);
    app.view.bottom_app_selection_chrome.clear();
    app.view.bottom_app_selection_folds = selection::Folds::default();
    app.view.copy_light.stop();
    crate::ui::notice::clear(app);
}
