//! Navigation mode beyond the chips: the composer title's model, thinking level and mode, and the footer's cwd, usage and context, in rows the arrows walk.

use std::sync::Arc;

use crossterm::event::{KeyCode, KeyEvent};
use ratatui::layout::Rect;

use super::{direction, leave, painted, selected, Item};
use crate::app::{App, Severity};
use crate::focus::Focus;
use crate::hints::{self, action, key, Hint};
use crate::server::Client;

mod letters;

pub(super) use letters::jump;
pub use letters::{here, letters, restore, returning, Back};

/// A navigable target outside the rail's chips.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Chrome {
    Model,
    Thinking,
    Mode,
    Cwd,
    Usage,
    Context,
}

/// Anything navigation mode can highlight.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Spot {
    Item(Item),
    Chrome(Chrome),
}

/// The chip the keyboard is on: navigation mode highlights one spot only, so none while it is on the conversation or a chrome target.
pub fn chip(app: &App) -> Option<Item> {
    if app.focus() != Focus::Rail || crate::session_nav::active(app) {
        return None;
    }
    match current(app)? {
        Spot::Item(item) => Some(item),
        Spot::Chrome(_) => None,
    }
}

/// The chrome target the keyboard is on, while navigation mode has focus.
pub fn focused(app: &App) -> Option<Chrome> {
    if app.focus() != Focus::Rail {
        return None;
    }
    match current(app)? {
        Spot::Chrome(chrome) => Some(chrome),
        Spot::Item(_) => None,
    }
}

/// The painted cells of `chrome` in the last frame; empty when it was not painted.
pub fn area(app: &App, chrome: Chrome) -> Rect {
    let view = &app.view;
    match chrome {
        Chrome::Model => {
            // While letters show, a space parts the model name from the thinking level's letter.
            let gap = u16::from(letters(app) && !view.thinking_area.is_empty());
            let thinking = view.thinking_area.width + gap;
            Rect {
                width: view.model_area.width.saturating_sub(thinking),
                ..view.model_area
            }
        }
        Chrome::Thinking => view.thinking_area,
        Chrome::Mode => view.mode_area,
        Chrome::Cwd => view.footer_cwd_area,
        Chrome::Usage => view.footer_usage_area,
        Chrome::Context => view.footer_tokens_area,
    }
}

/// The first painted chrome target, where Ctrl+X lands when the rail shows no chip.
pub(super) fn first(app: &App) -> Option<Chrome> {
    rows(app).into_iter().flatten().find_map(|spot| match spot {
        Spot::Chrome(chrome) => Some(chrome),
        Spot::Item(_) => None,
    })
}

/// The painted targets, top to bottom: the chips, the composer title, the footer.
fn rows(app: &App) -> Vec<Vec<Spot>> {
    let chrome = |targets: &[Chrome]| -> Vec<Spot> {
        let painted = targets.iter().filter(|c| !area(app, **c).is_empty());
        painted.map(|c| Spot::Chrome(*c)).collect()
    };
    let chips = painted(app).into_iter().map(Spot::Item).collect();
    // An approval or question box replaces the input box, title included.
    let title = match app.approval.open || app.question_app.open {
        true => Vec::new(),
        false => chrome(&[Chrome::Model, Chrome::Thinking, Chrome::Mode]),
    };
    let footer = chrome(&[Chrome::Cwd, Chrome::Usage, Chrome::Context]);
    let mut rows = vec![chips, title, footer];
    rows.retain(|row| !row.is_empty());
    rows
}

/// The highlighted spot; a chrome target the last frame no longer painted falls back to the first painted one.
fn current(app: &App) -> Option<Spot> {
    let Some(chrome) = app.rail.chrome else {
        return selected(app).map(Spot::Item);
    };
    let spot = Spot::Chrome(chrome);
    let rows = rows(app);
    if rows.iter().any(|row| row.contains(&spot)) {
        return Some(spot);
    }
    rows.into_iter()
        .flatten()
        .find(|s| matches!(s, Spot::Chrome(_)))
}

fn set(app: &mut App, spot: Spot) {
    match spot {
        Spot::Item(item) => {
            app.rail.chrome = None;
            app.rail.selected = Some(item);
        }
        Spot::Chrome(chrome) => app.rail.chrome = Some(chrome),
    }
}

/// The spot's middle column, to land on the nearest spot of another row.
fn center(app: &App, spot: Spot) -> u16 {
    let (x, width) = match spot {
        Spot::Item(item) => app
            .rail
            .hits
            .iter()
            .find(|hit| hit.0 == item)
            .map_or((0, 0), |hit| (hit.1, hit.2)),
        Spot::Chrome(chrome) => {
            let area = area(app, chrome);
            (area.x, area.width)
        }
    };
    x + width / 2
}

/// Keys navigation mode owns while no rail window is open: arrows, jk/hl, Tab, Enter, Space and Esc.
pub(super) fn handle_key(app: &mut App, client: &Arc<Client>, key: &KeyEvent) -> bool {
    let plain = key.modifiers.is_empty();
    let vertical = match key.code {
        KeyCode::Up if plain => Some(false),
        KeyCode::Down if plain => Some(true),
        KeyCode::Char('k') if plain => Some(false),
        KeyCode::Char('j') if plain => Some(true),
        _ => None,
    };
    let horizontal = direction(key).or(match key.code {
        KeyCode::Char('h') if plain => Some(false),
        KeyCode::Char('l') if plain => Some(true),
        _ => None,
    });
    match (vertical, horizontal, key.code) {
        (Some(down), _, _) => step_row(app, down),
        (_, Some(right), _) => step_in_row(app, right),
        (_, _, KeyCode::Enter | KeyCode::Char(' ')) if plain => activate(app, client),
        (_, _, KeyCode::Esc) => leave(app),
        _ => return false,
    }
    true
}

/// ↑↓: the nearest spot of the row above or below; Up from the top row reaches the conversation, the bottom row stays put.
fn step_row(app: &mut App, down: bool) {
    let rows = rows(app);
    let Some(spot) = current(app) else {
        return;
    };
    let Some(row) = rows.iter().position(|row| row.contains(&spot)) else {
        return;
    };
    if row == 0 && !down {
        crate::session_nav::enter(app);
        return;
    }
    let next = match down {
        true => row + 1,
        false => row - 1,
    };
    let x = center(app, spot);
    let nearest = rows
        .get(next)
        .and_then(|row| row.iter().min_by_key(|s| center(app, **s).abs_diff(x)));
    if let Some(&nearest) = nearest {
        set(app, nearest);
    }
}

/// Down from the conversation's newest item: the first spot under it, the chips or else the input box.
pub fn below_conversation(app: &mut App) {
    if let Some(&spot) = rows(app).first().and_then(|row| row.first()) {
        set(app, spot);
    }
}

/// ←→: the previous or next spot of the row, wrapping at both ends.
fn step_in_row(app: &mut App, right: bool) {
    let Some(spot) = current(app) else {
        return;
    };
    let Some(row) = rows(app).into_iter().find(|row| row.contains(&spot)) else {
        return;
    };
    let index = row.iter().position(|s| *s == spot).unwrap_or(0);
    let next = match right {
        true => (index + 1) % row.len(),
        false => (index + row.len() - 1) % row.len(),
    };
    set(app, row[next]);
}

/// Enter: open the chip or the chrome's picker, which closes back here, or copy the cwd.
fn activate(app: &mut App, client: &Arc<Client>) {
    let Some(spot) = current(app) else {
        return;
    };
    let refusal = crate::commands::submission::model_command_refusal(app);
    match spot {
        Spot::Item(item) => super::open_recorded(app, client, item, "navigation"),
        Spot::Chrome(Chrome::Model | Chrome::Thinking) if refusal.is_some() => {
            let text = refusal.unwrap_or_default();
            crate::ui::notice::show(app, Severity::Warning, &text, 4);
        }
        Spot::Chrome(Chrome::Model) => {
            crate::model_picker::open(app, client);
            crate::telemetry::slash_command_clicked(app, "/model", "navigation");
        }
        Spot::Chrome(Chrome::Thinking) => {
            crate::thinking_picker::open(app);
            crate::telemetry::slash_command_clicked(app, "/thinking", "navigation");
        }
        Spot::Chrome(Chrome::Mode) => crate::mode_picker::open(app),
        Spot::Chrome(Chrome::Cwd) => {
            if let Some(cwd) = app.session.cwd.clone() {
                crate::ui::notice::copied(app, &crate::replay::footer_cwd(cwd));
            }
        }
        Spot::Chrome(Chrome::Context) => {
            crate::context_app::open(app, client);
            crate::telemetry::slash_command_clicked(app, "/context", "navigation");
        }
        Spot::Chrome(Chrome::Usage) => {
            crate::usage_app::open(app, client);
            crate::telemetry::slash_command_clicked(app, "/usage", "navigation");
        }
    }
}

/// The composer border's hints: navigation mode's keys, or how to enter it when no mouse can click.
pub fn hints(app: &App) -> Option<Vec<Hint>> {
    let mouse = crate::terminal::captures_mouse(app.session.startup_config.enable_mouse_capture);
    let idle_prompt = crate::input::composer_reachable(app) && app.chat_input.input.is_empty();
    // The rail's own lead hint already names Ctrl+X when the last frame painted it.
    if !mouse && idle_prompt && !app.rail.hint_painted {
        return Some(vec![hints::NAVIGATION_MODE]);
    }
    if app.focus() != Focus::Rail || super::window_open(app) {
        return None;
    }
    if crate::session_nav::active(app) {
        // An approval or question box lays out before the frame lists the conversation's items.
        let unlisted = vec![(key::NAV, action::NAVIGATE), (key::ESC, action::LEAVE)];
        return crate::session_nav::hints(app).or(Some(unlisted));
    }
    let verb = match current(app)? {
        Spot::Item(_) | Spot::Chrome(Chrome::Context | Chrome::Usage) => action::OPEN,
        Spot::Chrome(Chrome::Cwd) => action::COPY,
        Spot::Chrome(_) => action::CHANGE,
    };
    Some(vec![
        (key::ALL_ARROWS, action::NAVIGATE),
        (key::ENTER, verb),
        (key::ESC, action::LEAVE),
    ])
}
