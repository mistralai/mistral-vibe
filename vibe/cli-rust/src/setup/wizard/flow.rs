//! The onboarding wizard as its own pre-engine loop:
//! the app-server has no session yet — the wizard's writes talk `setup/*`
//! on the booted connection, which `--setup` boots behind the welcome
//! screen's gate. The app only lends its view (banner animation, mouse
//! regions, link hitmap).

use anyhow::Result;
use crossterm::event::{Event, KeyEventKind};
use std::sync::Arc;
use tokio::sync::mpsc;

use crate::app::App;
use crate::server::signal::ShutdownSignal;
use crate::server::Client;

use super::actions::{handle_onboarding_action, Close};
use super::boot::{Boot, SetupBoot};
use super::mouse;
use super::screens;
use super::{Action, OnboardingState, Screen};
use crate::event_loop::keys::{InputOutcome, LoopState};
use crate::event_loop::REDRAW_INTERVAL;
use crate::setup::auth::browser_sign_in::SignInHandle;

/// No session, no notifications: keys, the welcome animation, the browser
/// sign-in flow, and redraws that ack the replay harness's fences. The wizard's
/// writes talk `setup/*` on the booted connection; `--setup` boots it
/// behind the welcome screen, seeding the wizard when it lands (the gate
/// holds the theme transition until it does). Returns how the wizard
/// closed (`Cancelled` also covers the shutdown signal).
pub async fn run_wizard(
    terminal: &mut crate::terminal::Tui,
    app: &mut App,
    wizard: &mut OnboardingState,
    input: &mut mpsc::Receiver<Event>,
    shutdown: &mut ShutdownSignal,
    boot: Boot,
) -> Result<Close> {
    let replaying = crate::utils::is_replaying();
    let mut state = LoopState::new();
    state.redraw_pending = true;
    let (mut client, mut boot_rx) = match boot {
        Boot::Ready { client, status } => {
            super::seed(wizard, &status);
            (Some(client), None)
        }
        Boot::Pending(boot) => (None, Some(boot)),
    };
    wizard.boot_pending = client.is_none();
    let mut welcome_tick = crate::clock::interval_real(std::time::Duration::from_millis(40));
    let mut redraw_tick = crate::clock::interval_real(REDRAW_INTERVAL);
    // The onboarding petit chat animates on every screen that shows it, on UI time like every animation.
    let mut chat_tick = crate::clock::interval(crate::ui::banner::petit_chat::FRAME_INTERVAL);
    let mut copy_light = crate::clock::interval(crate::ui::copy_light::FRAME);
    let mut sign_in_rx: Option<SignInHandle> = None;
    loop {
        tokio::select! {
            biased;
            _ = shutdown.wait() => {
                mouse::cleanup_overlay(app);
                return Ok(Close::Cancelled);
            }
            setup = async { boot_rx.as_mut().expect("armed").await }, if boot_rx.is_some() => {
                boot_rx = None;
                match setup {
                    Ok(SetupBoot::Ready { client: booted, status }) => {
                        super::seed(wizard, &status);
                        client = Some(booted);
                        wizard.boot_pending = false;
                        state.redraw_pending = true;
                    }
                    // The loud error path: main's `?` drops the TerminalGuard, restoring the terminal.
                    Ok(SetupBoot::Spawn(error)) => {
                        mouse::cleanup_overlay(app);
                        return Err(error);
                    }
                    Ok(failure) => {
                        mouse::cleanup_overlay(app);
                        super::close(wizard);
                        return Ok(Close::BootFailed(failure));
                    }
                    // Every boot path sends before completing; a dropped sender would gate Enter forever.
                    Err(_) => {}
                }
            }
            _ = welcome_tick.tick(), if wizard.open
                && wizard.screen == Screen::Welcome
                && !wizard.welcome_done =>
            {
                super::advance_welcome_typing(wizard, replaying);
                state.redraw_pending = true;
            }
            _ = chat_tick.tick() => {
                if app.view.banner.tick() {
                    state.redraw_pending = true;
                }
            }
            _ = copy_light.tick(), if app.view.copy_light.active() => {
                app.view.copy_light.step();
                state.redraw_pending = true;
                redraw_tick.reset_immediately();
            }
            _ = crate::clock::sleep_until(crate::ui::notice::expiry(app)) => {
                crate::ui::notice::clear(app);
                state.redraw_pending = true;
            }
            // The success dwell is UI time: it runs before the next key's fence, so a scenario advances past it.
            _ = crate::clock::sleep_until(wizard.browser_sign_in.finished_at()),
                if wizard.open && wizard.screen == Screen::BrowserSignIn =>
            {
                let (_, action) = wizard.browser_sign_in.finished.take().expect("armed");
                let client = client.as_ref().expect("the sign-in flow is past the gate");
                if let Some(close) =
                    handle_onboarding_action(wizard, &mut sign_in_rx, client, action).await
                {
                    mouse::cleanup_overlay(app);
                    return Ok(close);
                }
                state.redraw_pending = true;
            }
            // Fold sign-in transitions before reading keys so Esc cannot act on stale state.
            event = async { sign_in_rx.as_mut().expect("armed").recv().await },
                if wizard.open && wizard.screen == Screen::BrowserSignIn && sign_in_rx.is_some() =>
            {
                match event {
                    Some(event) => {
                        super::sign_in::apply_wizard_sign_in_event(wizard, event);
                        state.redraw_pending = true;
                    }
                    None => sign_in_rx = None,
                }
            }
            Some(event) = input.recv() => {
                if matches!(event, Event::Resize(..)) {
                    let _ = crate::terminal::sync_pixel_reports();
                    crate::selection::clear_region(app, crate::selection::RegionId::BottomApp);
                }
                if crate::replay_fence::observe(&event) {
                    state.redraw_pending = true;
                } else if let Event::Mouse(mouse) = event {
                    let ended = mouse::end_dropped_gesture(app, &event);
                    let (mouse, row) = crate::mouse::pixels::to_cells(mouse);
                    if mouse.kind == crossterm::event::MouseEventKind::Moved {
                        let prev = app.view.mouse_position;
                        let next = (!crate::mouse::pixels::past_last_row(row))
                            .then_some((mouse.column, mouse.row));
                        app.view.mouse_position = next;
                        crate::pointer::sync(app);
                        if ended || mouse::hover_changed(app, prev, next) {
                            state.redraw_pending = true;
                        }
                    } else {
                        if let Some(action) = crate::mouse::route_at(app, mouse, row)
                            .and_then(|target| mouse::handle_mouse(app, wizard, mouse, target))
                        {
                            if let Some(client) = client.as_ref() {
                                if let Some(close) =
                                    handle_onboarding_action(wizard, &mut sign_in_rx, client, action)
                                        .await
                                {
                                    mouse::cleanup_overlay(app);
                                    return Ok(close);
                                }
                            }
                        }
                        if let Some(position) = crate::mouse::drag_scroll(
                            app,
                            crate::mouse::MouseTarget::OnboardingPreview,
                        ) {
                            if position != wizard.preview_scroll {
                                wizard.preview_scroll = position;
                                crate::selection::clear_region(
                                    app,
                                    crate::selection::RegionId::BottomApp,
                                );
                            }
                        }
                        let down = matches!(
                            mouse.kind,
                            crossterm::event::MouseEventKind::Down(
                                crossterm::event::MouseButton::Left
                            )
                        );
                        state.apply_input(InputOutcome::Redraw { reset_blink: down });
                    }
                } else if let Event::Paste(text) = event {
                    crate::selection::clear_region(app, crate::selection::RegionId::BottomApp);
                    screens::paste(wizard, &text);
                    state.apply_input(InputOutcome::Redraw { reset_blink: false });
                } else if matches!(event, Event::FocusLost) {
                    mouse::end_dropped_gesture(app, &event);
                    app.view.mouse_position = None;
                    crate::pointer::sync(app);
                    state.apply_input(InputOutcome::Redraw { reset_blink: false });
                } else {
                    mouse::end_dropped_gesture(app, &event);
                    if let Some(close) =
                        wizard_key(app, wizard, &mut sign_in_rx, client.as_ref(), event).await
                    {
                        mouse::cleanup_overlay(app);
                        return Ok(close);
                    }
                    state.apply_input(InputOutcome::Redraw { reset_blink: false });
                }
                crate::terminal::hold_cell_reports(app.view.mouse.holds_target());
            }
            // The last tracked task may end without sending anything: re-check the ack.
            _ = crate::work::finished(), if replaying => state.redraw_pending = true,
            _ = redraw_tick.tick(), if state.redraw_pending => {
                draw(terminal, app, wizard)?;
                // Results ride tracked work or the sign-in channel (read idle first); `--setup`'s pending boot holds the ack.
                crate::replay_fence::ack_if(|| {
                    crate::work::idle()
                        && sign_in_rx.as_ref().is_none_or(SignInHandle::is_empty)
                        && client.is_some()
                });
                state.redraw_pending = false;
                continue;
            }
        }
    }
}

/// One wizard key: the wizard action's close, or nothing when it does not act.
async fn wizard_key(
    app: &mut App,
    wizard: &mut OnboardingState,
    sign_in_rx: &mut Option<SignInHandle>,
    client: Option<&Arc<Client>>,
    event: Event,
) -> Option<Close> {
    let Event::Key(key) = event else {
        return None;
    };
    if key.kind != KeyEventKind::Press {
        return None;
    }
    if crate::input::is_copy_key(&key) {
        if let Some(sel) = app.selection.region.as_mut() {
            let text = sel.text.clone();
            if !text.is_empty() {
                sel.pending_copy = false;
                crate::ui::notice::copied(app, &text);
                crate::ui::selection::flash(app);
            }
        }
        return None;
    }
    if super::holds_welcome_enter(client.is_none(), wizard, &key) {
        return None;
    }
    crate::selection::clear_region(app, crate::selection::RegionId::BottomApp);
    let action = screens::handle_key(wizard, key)?;
    if matches!(action, Action::CopySignInUrl) {
        if let Some(url) = wizard.browser_sign_in.sign_in_url.clone() {
            crate::ui::notice::copied(app, &url);
            wizard.browser_sign_in.show_url_help = true;
            wizard.browser_sign_in.reveal_sign_in_url = true;
        }
        return None;
    }
    match client {
        Some(client) => handle_onboarding_action(wizard, sign_in_rx, client, action).await,
        // Pre-boot only Cancel can act: the welcome gate holds Enter.
        None if matches!(action, Action::Cancel) => {
            super::close(wizard);
            Some(Close::Cancelled)
        }
        None => None,
    }
}

/// Paint the wizard's frame; the backend synchronizes it like the loop's draws.
/// The wizard owns the whole screen, so the shared mouse regions rebuild around it.
fn draw(
    terminal: &mut crate::terminal::Tui,
    app: &mut App,
    wizard: &mut OnboardingState,
) -> Result<()> {
    terminal.draw(|f| {
        app.chat_input.normalize_positions();
        app.view.mouse_regions.clear();
        app.view.selection_spans.clear();
        crate::mouse::register_region(app, f.area(), crate::mouse::MouseTarget::Onboarding);
        app.view.link_hitmap.clear();
        app.view.wizard_clicks.clear();
        super::paint::draw(app, wizard, f, f.area());
        crate::terminal_hyperlinks::mark(
            app,
            f.buffer_mut(),
            crate::mouse::MouseTarget::OnboardingLinks,
        );
        app.view.wide_cells.refresh(f.buffer_mut());
    })?;
    crate::pointer::sync(app);
    crate::terminal_notifier::flush(app);
    Ok(())
}
