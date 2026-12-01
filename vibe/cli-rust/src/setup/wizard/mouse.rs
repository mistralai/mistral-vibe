//! Onboarding mouse handling: text selection, theme clicks, links, and input cards.

use crossterm::event::{Event, MouseButton, MouseEvent, MouseEventKind};
use ratatui::layout::Rect;

use crate::app::App;
use crate::mouse::MouseTarget;
use crate::selection::{self, RegionId, Release};

use super::screens;
use super::{InputCard, OnboardingState};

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
) {
    let at = (event.column, event.row);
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
                return;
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
pub fn hover_changed(
    app: &App,
    wizard: &OnboardingState,
    prev: Option<(u16, u16)>,
    next: Option<(u16, u16)>,
) -> bool {
    let hit = |at: Option<(u16, u16)>| {
        let at = at?;
        let theme = (wizard.screen == super::Screen::ThemeSelection)
            .then(|| {
                wizard
                    .theme_rows
                    .iter()
                    .position(|(rect, _)| rect.contains(at.into()))
            })
            .flatten();
        let link = app
            .view
            .link_hitmap
            .iter()
            .position(|link| link.contains(at));
        (theme.is_some() || link.is_some()).then_some((theme, link))
    };
    hit(prev) != hit(next)
}

/// Clear transient onboarding selection, chrome, and notice state before leaving the wizard.
pub fn cleanup_overlay(app: &mut App) {
    selection::clear_region(app, RegionId::BottomApp);
    app.view.bottom_app_selection_chrome.clear();
    app.view.bottom_app_selection_folds = selection::Folds::default();
    app.view.copy_light.stop();
    crate::ui::notice::clear(app);
}
