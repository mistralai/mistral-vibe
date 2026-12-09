//! The backend sends each flush as one synchronized update, and a frame that changes nothing writes no bytes.

use std::cell::RefCell;
use std::io::{self, Write};
use std::rc::Rc;

use ratatui::backend::Backend;
use ratatui::layout::{Position, Rect};
use ratatui::{Terminal, TerminalOptions, Viewport};
use vibe_rs::resync_backend::{draw_frame, ResyncBackend};

const SYNC_BEGIN: &str = "\x1b[?2026h";
const SYNC_END: &str = "\x1b[?2026l";

/// Records each write the terminal receives; `fail_next` fails the next one.
#[derive(Clone, Default)]
struct Writes {
    chunks: Rc<RefCell<Vec<Vec<u8>>>>,
    fail_next: Rc<RefCell<bool>>,
}

impl Writes {
    fn take(&self) -> String {
        let chunks = std::mem::take(&mut *self.chunks.borrow_mut());
        String::from_utf8(chunks.concat()).unwrap()
    }
}

impl Write for Writes {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        if self.fail_next.replace(false) {
            return Err(io::Error::other("terminal gone"));
        }
        self.chunks.borrow_mut().push(buf.to_vec());
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        Ok(())
    }
}

struct Screen {
    terminal: Terminal<ResyncBackend<Writes>>,
    writes: Writes,
}

impl Screen {
    fn new() -> Self {
        let writes = Writes::default();
        let backend = ResyncBackend::with_truecolor(writes.clone(), true);
        let options = TerminalOptions {
            viewport: Viewport::Fixed(Rect::new(0, 0, 20, 3)),
        };
        let terminal = Terminal::with_options(backend, options).unwrap();
        Self { terminal, writes }
    }

    /// Draw `text` and park the hidden cursor at `caret`, as `terminal::draw` does.
    fn frame(&mut self, text: &str, caret: (u16, u16)) -> String {
        self.writes.take();
        self.draw(text, caret).unwrap();
        self.writes.take()
    }

    fn draw(&mut self, text: &str, (x, y): (u16, u16)) -> std::io::Result<()> {
        draw_frame(&mut self.terminal, |frame| {
            frame.render_widget(text, frame.area());
            Some(Position::new(x, y))
        })
    }

    /// Draw `text` with the terminal cursor shown at `caret`, as vim Insert mode does.
    fn frame_with_shown_caret(&mut self, text: &str, caret: (u16, u16)) -> String {
        self.writes.take();
        self.terminal
            .draw(|frame| {
                frame.render_widget(text, frame.area());
                frame.set_cursor_position(caret);
            })
            .unwrap();
        self.writes.take()
    }
}

#[test]
fn unchanged_frame_writes_nothing() {
    let mut screen = Screen::new();
    screen.frame("> hi", (4, 0));
    assert_eq!(screen.frame("> hi", (4, 0)), "");
}

#[test]
fn unchanged_frame_with_a_shown_caret_writes_nothing() {
    let mut screen = Screen::new();
    screen.frame_with_shown_caret("> hi", (4, 0));
    assert_eq!(screen.frame_with_shown_caret("> hi", (4, 0)), "");
}

#[test]
fn frame_and_caret_go_out_in_one_synchronized_write() {
    let mut screen = Screen::new();
    screen.frame("> hi", (4, 0));
    screen.writes.take();
    screen.draw("> hit", (5, 0)).unwrap();
    let chunks = screen.writes.chunks.borrow().clone();
    assert_eq!(chunks.len(), 1, "{chunks:?}");
    let chunk = String::from_utf8(chunks[0].clone()).unwrap();
    assert!(chunk.starts_with(SYNC_BEGIN), "{chunk:?}");
    assert!(chunk.contains('t'), "{chunk:?}");
    assert!(
        chunk.ends_with(&format!("\x1b[1;6H{SYNC_END}")),
        "{chunk:?}"
    );
}

#[test]
fn caret_defaults_to_the_bottom_left_cell() {
    let mut screen = Screen::new();
    screen.writes.take();
    draw_frame(&mut screen.terminal, |frame| {
        frame.render_widget("> hi", frame.area());
        None
    })
    .unwrap();
    let out = screen.writes.take();
    assert!(out.ends_with(&format!("\x1b[3;1H{SYNC_END}")), "{out:?}");
}

#[test]
fn caret_move_alone_writes_only_the_move() {
    let mut screen = Screen::new();
    screen.frame("> hi", (4, 0));
    assert_eq!(
        screen.frame("> hi", (2, 0)),
        format!("{SYNC_BEGIN}\x1b[1;3H{SYNC_END}")
    );
}

#[test]
fn clear_writes_the_hidden_cursor_and_caret_again() {
    let mut screen = Screen::new();
    screen.frame("> hi", (4, 0));
    screen.terminal.backend_mut().clear().unwrap();
    let out = screen.frame("> hi", (4, 0));
    assert!(out.contains("\x1b[?25l"), "{out:?}");
    assert!(out.ends_with("\x1b[1;5H\x1b[?2026l"), "{out:?}");
}

#[test]
fn shown_cursor_is_hidden_again_on_the_next_frame() {
    let mut screen = Screen::new();
    screen.frame("> hi", (4, 0));
    screen.terminal.backend_mut().show_cursor().unwrap();
    Backend::flush(screen.terminal.backend_mut()).unwrap();
    let out = screen.frame("> hi", (4, 0));
    assert_eq!(out, format!("{SYNC_BEGIN}\x1b[?25l{SYNC_END}"));
}

#[test]
fn caret_at_the_same_spot_after_cells_is_moved_back() {
    let mut screen = Screen::new();
    screen.frame("> hi", (4, 0));
    let out = screen.frame("> ho", (4, 0));
    assert!(out.ends_with("\x1b[1;5H\x1b[?2026l"), "{out:?}");
}

#[test]
fn failed_write_sends_the_frame_with_the_next_one() {
    let mut screen = Screen::new();
    screen.frame("> hi", (4, 0));
    *screen.writes.fail_next.borrow_mut() = true;
    assert!(screen.draw("> hit", (5, 0)).is_err());
    let out = screen.frame("> hit!", (6, 0));
    assert!(out.contains('t') && out.contains('!'), "{out:?}");
    assert!(out.starts_with(SYNC_BEGIN), "{out:?}");
    assert!(out.ends_with(SYNC_END), "{out:?}");
    assert_eq!(out.matches(SYNC_BEGIN).count(), 1, "{out:?}");
    assert_eq!(out.matches(SYNC_END).count(), 1, "{out:?}");
}

#[test]
fn a_panicking_draw_does_not_leave_flushes_held() {
    let mut screen = Screen::new();
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        draw_frame(&mut screen.terminal, |_| panic!("render failed"))
    }));
    assert!(panicked.is_err());
    screen.writes.take();
    screen.terminal.backend_mut().clear().unwrap();
    assert!(screen.writes.take().contains("\x1b[2J"));
}

#[test]
fn a_backend_dropped_by_a_panic_sends_nothing() {
    let writes = Writes::default();
    let backend_writes = writes.clone();
    let panicked = std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
        let mut backend = ResyncBackend::with_truecolor(backend_writes, true);
        backend
            .queue_cursor_style(crossterm::cursor::SetCursorStyle::SteadyBar)
            .unwrap();
        panic!("render failed");
    }));
    assert!(panicked.is_err());
    assert_eq!(writes.take(), "");
}
