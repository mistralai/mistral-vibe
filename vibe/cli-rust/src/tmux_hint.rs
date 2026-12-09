//! Startup warnings inside tmux, `mouse off`, the config Shift+Enter needs and the one links need; Ctrl+X then `h` stops showing them.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};

use crate::app::App;
use crate::cli::StartupResume;
use crate::hints::key;
use crate::utils::cache_store;

const CACHE_SECTION: &str = "tmux_mouse_hint";
const KEYS_CACHE_SECTION: &str = "tmux_keys_hint";
const LINKS_CACHE_SECTION: &str = "tmux_links_hint";
const CACHE_KEY: &str = "dismissed";

/// The `mouse off` warning as markdown: what happens, the config line, then the way around it, one per line.
pub fn text() -> String {
    hint(
        "The mouse wheel scrolls the terminal, not this conversation.",
        "tmux has `mouse off`; add to `~/.tmux.conf`:",
        &["set -g mouse on"],
        &format!("Until then, scroll with `{}`.", key::SHIFT_ARROWS),
    )
}

/// The Shift+Enter warning for the missing `~/.tmux.conf` lines, one per line; `None` when none are missing.
pub fn keys_text(lines: &[&str]) -> Option<String> {
    if lines.is_empty() {
        return None;
    }
    Some(hint(
        "Shift+Enter sends the prompt in tmux.",
        "For a new line, add to `~/.tmux.conf`, then restart tmux and Vibe:",
        lines,
        &format!("Until then, `{}` starts a new line.", key::CTRL_J),
    ))
}

/// The warning for links tmux drops before the terminal can open them.
pub fn links_text() -> String {
    hint(
        "tmux hides link URLs from your terminal.",
        "To Cmd or Ctrl+click links, add to `~/.tmux.conf`, then restart tmux:",
        &["set -as terminal-features '*:hyperlinks'"],
        "Until then, `/raw` shows the URLs.",
    )
}

/// A tmux warning: a bold summary, the fix, its config lines as code, the workaround and how to hide the tmux warnings, joined by hard breaks.
fn hint(summary: &str, fix: &str, config: &[&str], workaround: &str) -> String {
    let mut rows = vec![format!("**{summary}**"), fix.to_owned()];
    rows.extend(config.iter().map(|line| format!("`{line}`")));
    rows.push(format!(
        "{workaround} `{}` then `h` hides tmux warnings.",
        key::CTRL_X
    ));
    rows.join("  \n")
}

/// File the tmux warnings that apply in the open startup box, unless dismissed before.
pub fn show(app: &mut App) {
    show_mouse(app);
    show_keys(app);
    show_links(app);
}

/// The links warning, at one startup only, when the terminal opens links: Vibe opens them itself on click while it captures the mouse, except over SSH.
fn show_links(app: &mut App) {
    let vibe_opens =
        crate::terminal::captures_mouse(app.session.startup_config.enable_mouse_capture)
            && !crate::terminal_detect::is_ssh(&crate::terminal_detect::Env);
    // The resume picker or a startup prompt closes the box before it is read: keep the one showing for a later startup.
    let unread = app.session.startup_resume == StartupResume::Picker
        || crate::startup::banners::submission_waiting(app);
    if vibe_opens
        || unread
        || !crate::tmux::keys().drops_links()
        || !crate::notices::startup_open(app)
        || dismissed(LINKS_CACHE_SECTION)
    {
        return;
    }
    crate::notices::warn_markdown(app, &links_text());
    cache_store::write_int(LINKS_CACHE_SECTION, CACHE_KEY, 1);
}

/// The `mouse off` warning, when tmux took the mouse capture the setting asked for.
fn show_mouse(app: &mut App) {
    let text = text();
    if !app.session.startup_config.enable_mouse_capture
        || !crate::tmux::mouse_off()
        || !crate::notices::startup_open(app)
        || crate::notices::startup_lists(app, &text)
        || dismissed(CACHE_SECTION)
    {
        return;
    }
    crate::notices::warn_markdown(app, &text);
    crate::telemetry::tmux_mouse_hint_rendered(app);
}

fn show_keys(app: &mut App) {
    let Some(text) = keys_text(&crate::tmux::keys().missing_config()) else {
        return;
    };
    if app.tmux_keys_hint.is_some()
        || !crate::notices::startup_open(app)
        || dismissed(KEYS_CACHE_SECTION)
    {
        return;
    }
    crate::notices::warn_markdown(app, &text);
    app.tmux_keys_hint = Some(text);
}

/// Follow tmux's settings: drop the mouse warning once tmux's mouse is on or capture off, and update the Shift+Enter one to the lines still missing.
pub fn refresh(app: &mut App) {
    if !crate::tmux::mouse_off() || !app.session.startup_config.enable_mouse_capture {
        crate::notices::withdraw(app, &text());
    }
    let keys = crate::tmux::keys();
    // An unreadable probe leaves the warning as it is.
    if app.tmux_keys_hint.is_none() || keys.extended.is_empty() {
        return;
    }
    let current = keys_text(&keys.missing_config());
    if current == app.tmux_keys_hint {
        return;
    }
    withdraw_keys(app);
    if let Some(text) = current.filter(|_| crate::notices::startup_open(app)) {
        crate::notices::warn_markdown(app, &text);
        app.tmux_keys_hint = Some(text);
    }
}

fn withdraw_keys(app: &mut App) -> bool {
    app.tmux_keys_hint
        .take()
        .is_some_and(|text| crate::notices::withdraw(app, &text))
}

/// Ctrl+X then `h` while a warning is on screen: remove every tmux warning shown and never show them again; Ctrl+X still reaches the rail.
pub fn handle_key(app: &mut App, key: &KeyEvent) -> bool {
    let armed = std::mem::take(&mut app.tmux_hint_armed);
    if crate::rail::is_toggle_key(key) {
        let listed = crate::notices::startup_lists(app, &text())
            || crate::notices::startup_lists(app, &links_text())
            || app
                .tmux_keys_hint
                .as_ref()
                .is_some_and(|text| crate::notices::startup_lists(app, text));
        app.tmux_hint_armed = crate::input::composer_reachable(app) && listed;
        return false;
    }
    if !armed || key.modifiers != KeyModifiers::NONE || key.code != KeyCode::Char('h') {
        return false;
    }
    let keys = withdraw_keys(app);
    if keys {
        cache_store::write_int(KEYS_CACHE_SECTION, CACHE_KEY, 1);
    }
    let mouse = crate::notices::withdraw(app, &text());
    if mouse {
        cache_store::write_int(CACHE_SECTION, CACHE_KEY, 1);
        crate::telemetry::tmux_mouse_hint_disabled(app, "rail_h");
    }
    let links = crate::notices::withdraw(app, &links_text());
    keys || mouse || links
}

fn dismissed(section: &str) -> bool {
    cache_store::read_int(section, CACHE_KEY).is_some_and(|value| value != 0)
}
