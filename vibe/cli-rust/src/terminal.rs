//! Terminal mode lifecycle.

use std::sync::atomic::{AtomicBool, Ordering};

use crossterm::cursor::{Hide, SetCursorStyle, Show};
use crossterm::event::{
    DisableBracketedPaste, DisableFocusChange, DisableMouseCapture, EnableBracketedPaste,
    EnableFocusChange, EnableMouseCapture, KeyboardEnhancementFlags, PopKeyboardEnhancementFlags,
    PushKeyboardEnhancementFlags,
};
use crossterm::execute;
use crossterm::style::Print;
use crossterm::terminal::{enable_raw_mode, EnterAlternateScreen};

use crate::resync_backend::ResyncBackend;

pub type Tui = ratatui::Terminal<ResyncBackend<std::io::Stdout>>;

pub struct TerminalGuard {
    active: bool,
    keyboard_pushed: bool,
    /// Whether tmux was asked for modifyOtherKeys.
    other_keys: bool,
    /// Mouse capture, following `captures_mouse`; resume re-reads tmux and restores it.
    mouse: bool,
    /// The `enable_mouse_capture` setting last applied.
    configured: bool,
    /// Whether `ENABLE_WINDOW_INPUT` was added to the Windows console, to clear on suspend.
    window_input: bool,
    /// Whether VT input was turned off on the Windows console, to turn back on at suspend.
    vt_input: bool,
}

/// How far `restore` hands the terminal back.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Restore {
    Suspend,
    /// Discard pending input.
    Exit,
    /// Discard input up to the terminal's DA1 reply, which no other reader can take.
    ExitAfterReplies,
}

/// Set once the panic hook calls `ratatui::restore()`, avoiding a second `?1049l` on unwind.
static PANIC_RESTORED: AtomicBool = AtomicBool::new(false);

/// Ratatui's `try_init`, with the resyncing backend.
pub fn try_init() -> std::io::Result<Tui> {
    PANIC_RESTORED.store(false, Ordering::Release);
    let hook = std::panic::take_hook();
    std::panic::set_hook(Box::new(move |info| {
        set_bar_cursor(false);
        if !PANIC_RESTORED.swap(true, Ordering::AcqRel) {
            ratatui::restore();
        }
        hook(info);
    }));
    enable_raw_mode()?;
    execute!(std::io::stdout(), EnterAlternateScreen)?;
    Tui::new(ResyncBackend::new(std::io::stdout()))
}

/// Exit unless stdout, where the TUI draws, is a terminal (e.g. not `nohup vibe > /dev/null`).
pub fn require_interactive_terminal() {
    use std::io::IsTerminal;
    // No stdin check: crossterm reads keys from /dev/tty (CONIN$ on Windows) when stdin is not one.
    if std::io::stdout().is_terminal() {
        return;
    }
    eprintln!("Error: Interactive mode needs a terminal. Use -p/--prompt to run without one.");
    std::process::exit(1);
}

/// Whether to capture the mouse: the `enable_mouse_capture` setting, off inside a tmux session with `mouse off`.
pub fn captures_mouse(configured: bool) -> bool {
    configured && !crate::tmux::mouse_off()
}

/// Own the terminal, capturing the mouse only when `captures_mouse(configured)`.
pub fn init(configured: bool) -> std::io::Result<(Tui, TerminalGuard)> {
    // Own the terminal before arming the guard: a failed `try_init` must not
    // write teardown sequences to a terminal we never took over.
    let terminal = try_init()?;
    crate::tmux::refresh();
    let mouse = captures_mouse(configured);
    crate::mouse::pixels::set_capture(mouse);
    let mut guard = TerminalGuard {
        active: true,
        keyboard_pushed: false,
        other_keys: false,
        mouse,
        configured,
        window_input: false,
        vt_input: false,
    };
    if let Err(error) = guard.enter() {
        drop(guard);
        release(terminal);
        return Err(error);
    }
    Ok((terminal, guard))
}

/// Capture the mouse. Crossterm's Windows capture only sets the console mode, so also request SGR
/// reports there: ConPTY decodes them, while legacy reports some terminals send arrive as typed keys.
pub fn capture_mouse(out: &mut impl std::io::Write) -> std::io::Result<()> {
    execute!(out, EnableMouseCapture)?;
    if cfg!(windows) {
        execute!(out, Print("\x1b[?1006h"))?;
    }
    Ok(())
}

/// Release the mouse, resetting Windows SGR reports even when restoring the console mode fails.
pub fn release_mouse(out: &mut impl std::io::Write) -> std::io::Result<()> {
    let released = execute!(out, DisableMouseCapture);
    if !cfg!(windows) {
        return released;
    }
    let sgr_reset = execute!(out, Print("\x1b[?1006l"));
    released.and(sgr_reset)
}

/// Turn SGR-pixels mouse reports on or off to match the window's cells.
pub fn sync_pixel_reports() -> std::io::Result<()> {
    match crate::mouse::pixels::sync() {
        Some(sequence) => execute!(std::io::stdout(), Print(sequence)),
        None => Ok(()),
    }
}

/// Hold cell mouse reports for a gesture, or go back to pixel reports after it.
pub fn hold_cell_reports(held: bool) {
    // Crate tests hold over a fake pixel grid: the terminal running them must not switch.
    if let Some(sequence) = crate::mouse::pixels::hold_cells(held).filter(|_| !cfg!(test)) {
        let _ = execute!(std::io::stdout(), Print(sequence));
    }
}

/// Whether the terminal cursor is bar-shaped, as vim Insert mode shows it.
static BAR_CURSOR: AtomicBool = AtomicBool::new(false);

/// The cursor style that makes the cursor bar-shaped or not, if it changes.
fn bar_cursor_change(bar: bool) -> Option<SetCursorStyle> {
    if BAR_CURSOR.swap(bar, Ordering::Relaxed) == bar {
        return None;
    }
    Some(match bar {
        true => SetCursorStyle::SteadyBar,
        false => SetCursorStyle::DefaultUserShape,
    })
}

fn set_bar_cursor(bar: bool) {
    if let Some(style) = bar_cursor_change(bar) {
        let _ = execute!(std::io::stdout(), style);
    }
}

/// Draw `app`, then park the hidden cursor on its caret, else the static bottom-left cell.
pub fn draw(terminal: &mut Tui, app: &mut crate::app::App) -> std::io::Result<()> {
    if let Some(style) = bar_cursor_change(crate::vim::inserting(app)) {
        terminal.backend_mut().queue_cursor_style(style)?;
    }
    crate::resync_backend::draw_frame(terminal, |frame| {
        app.draw(frame);
        app.view.cursor_position.take()
    })
}

/// Clear the screen and force a full redraw. Unlike `Terminal::clear`, this sends no cursor-position query.
pub fn repaint<B: ratatui::backend::Backend>(
    terminal: &mut ratatui::Terminal<B>,
) -> Result<(), B::Error> {
    let area = terminal.size()?.into();
    terminal.resize(area)
}

/// Give the Ratatui terminal back, skipping its Drop when the terminal is gone:
/// Ratatui panics there if showing the cursor and stderr both fail.
pub fn release(mut terminal: Tui) {
    let shown = terminal
        .show_cursor()
        .and_then(|()| ratatui::backend::Backend::flush(terminal.backend_mut()));
    if shown.is_err() {
        std::mem::forget(terminal);
    }
}

impl TerminalGuard {
    fn enter(&mut self) -> std::io::Result<()> {
        self.enable_raw_modes()?;
        execute!(std::io::stdout(), crossterm::terminal::SetTitle("Vibe"))
    }

    fn enable_raw_modes(&mut self) -> std::io::Result<()> {
        // Before mouse capture, which overwrites the whole console mode.
        self.vt_input = crate::platform::disable_vt_input();
        if self.mouse {
            capture_mouse(&mut std::io::stdout())?;
        } else {
            self.window_input = crate::platform::enable_window_input();
        }
        execute!(std::io::stdout(), EnableBracketedPaste, EnableFocusChange)?;
        sync_pixel_reports()?;
        // Unsupported Unix terminals ignore the push; Windows rejects the command.
        if cfg!(unix) && std::env::var_os("VIBE_REPLAY_FIXTURE").is_none() {
            execute!(
                std::io::stdout(),
                PushKeyboardEnhancementFlags(KeyboardEnhancementFlags::DISAMBIGUATE_ESCAPE_CODES)
            )?;
            self.keyboard_pushed = true;
        }
        // tmux drops the push above; modifyOtherKeys mode 1 still tells Shift+Enter from Enter.
        if crate::tmux::keys().extended() {
            execute!(std::io::stdout(), Print("\x1b[>4;1m"))?;
            self.other_keys = true;
        }
        Ok(())
    }

    /// Follow `enable_mouse_capture` live; while suspended, only `resume` applies it.
    pub fn set_mouse_capture(&mut self, configured: bool) -> std::io::Result<()> {
        self.configured = configured;
        let enabled = captures_mouse(configured);
        if enabled == self.mouse {
            return Ok(());
        }
        self.mouse = enabled;
        crate::mouse::pixels::set_capture(enabled);
        if !self.active {
            return Ok(());
        }
        if enabled {
            if std::mem::take(&mut self.window_input) {
                crate::platform::disable_window_input();
            }
            capture_mouse(&mut std::io::stdout())?;
            return sync_pixel_reports();
        }
        crate::pointer::emit(crate::pointer::Shape::Default);
        if crate::mouse::pixels::disable() {
            execute!(std::io::stdout(), Print(crate::mouse::pixels::DISABLE))?;
        }
        release_mouse(&mut std::io::stdout())?;
        self.window_input = crate::platform::enable_window_input();
        Ok(())
    }

    pub fn suspend(&mut self) {
        self.restore(Restore::Suspend);
    }

    fn restore(&mut self, how: Restore) {
        if !std::mem::take(&mut self.active) {
            return;
        }
        if std::mem::take(&mut self.keyboard_pushed) {
            let _ = execute!(std::io::stdout(), PopKeyboardEnhancementFlags);
        }
        if std::mem::take(&mut self.other_keys) {
            let _ = execute!(std::io::stdout(), Print("\x1b[>4m"));
        }
        crate::pointer::emit(crate::pointer::Shape::Default);
        set_bar_cursor(false);
        if crate::mouse::pixels::disable() {
            let _ = execute!(std::io::stdout(), Print(crate::mouse::pixels::DISABLE));
        }
        let _ = execute!(std::io::stdout(), DisableFocusChange, DisableBracketedPaste);
        if self.mouse {
            let _ = release_mouse(&mut std::io::stdout());
        }
        if std::mem::take(&mut self.window_input) {
            crate::platform::disable_window_input();
        }
        crate::platform::restore_vt_input(std::mem::take(&mut self.vt_input));
        // Still raw, so reports sent before capture ended are discarded instead of echoed to the shell.
        if how != Restore::Suspend {
            crate::terminal_probe::drain(how == Restore::ExitAfterReplies);
        }
        let _ = (!PANIC_RESTORED.load(Ordering::Acquire)).then(ratatui::try_restore);
        let _ = execute!(std::io::stdout(), Show, crossterm::terminal::SetTitle(""));
    }

    /// Restore the terminal for good; the paused reader lets the exit read the terminal's DA1 reply.
    pub fn finish(mut self, _paused: &crate::terminal_events::Paused) {
        self.restore(Restore::ExitAfterReplies);
    }

    pub fn resume(&mut self) -> std::io::Result<()> {
        enable_raw_mode()?;
        // Raw mode is on, so teardown is owed even if the rest fails below.
        self.active = true;
        PANIC_RESTORED.store(false, Ordering::Release);
        execute!(std::io::stdout(), EnterAlternateScreen, Hide)?;
        // tmux's `mouse` option may have changed while suspended.
        crate::tmux::refresh();
        self.mouse = captures_mouse(self.configured);
        crate::mouse::pixels::set_capture(self.mouse);
        self.enable_raw_modes()
    }
}

impl Drop for TerminalGuard {
    fn drop(&mut self) {
        self.restore(Restore::Exit);
    }
}
