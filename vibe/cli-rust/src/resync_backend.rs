//! Ratatui prints adjacent cells without cursor moves, trusting the terminal to advance by `unicode-width`.
//! Terminals may draw multi-codepoint clusters like `ណ្ដ` wider, or emoji-prone symbols like `⚠`
//! and `🇺` at a different width than `unicode-width` reports; we move the cursor after each
//! to stop the row drifting. Letters and borders skip the move to keep output small.

use std::borrow::Cow;
use std::cell::Cell as StdCell;
use std::io::{self, Write};
use std::rc::Rc;

use crossterm::cursor::{Hide, MoveTo, SetCursorStyle, Show};
use crossterm::queue;
use crossterm::terminal::{BeginSynchronizedUpdate, EndSynchronizedUpdate};
use ratatui::backend::{Backend, ClearType, CrosstermBackend, WindowSize};
use ratatui::buffer::Cell;
use ratatui::layout::{Position, Size};
use ratatui::{Frame, Terminal};

use crate::ui::theme::color_system;

type NextMove = Rc<StdCell<Option<(u16, u16)>>>;
type Hold = Rc<StdCell<bool>>;

/// Buffers output until a flush, then writes it as one synchronized update, so a multiplexer
/// never reads a frame half written; a flush with nothing buffered, or while held, writes nothing.
pub struct ResyncWriter<W: Write> {
    inner: W,
    next_move: NextMove,
    hold: Hold,
    frame: Vec<u8>,
}

impl<W: Write> Write for ResyncWriter<W> {
    fn write(&mut self, buf: &[u8]) -> io::Result<usize> {
        if buf.is_empty() {
            return Ok(0);
        }
        if self.frame.is_empty() {
            queue!(self.frame, BeginSynchronizedUpdate)?;
        }
        if let Some((x, y)) = self.next_move.take() {
            queue!(self.frame, MoveTo(x, y))?;
        }
        self.frame.extend_from_slice(buf);
        Ok(buf.len())
    }

    fn flush(&mut self) -> io::Result<()> {
        if self.hold.get() || self.frame.is_empty() {
            return Ok(());
        }
        let open = self.frame.len();
        queue!(self.frame, EndSynchronizedUpdate)?;
        if let Err(error) = self.inner.write_all(&self.frame) {
            // Keep the frame open, so a retried draw still sends it whole.
            self.frame.truncate(open);
            return Err(error);
        }
        self.frame.clear();
        self.inner.flush()
    }
}

impl<W: Write> Drop for ResyncWriter<W> {
    fn drop(&mut self) {
        // After a panic the terminal is already restored: a late frame would land in the shell.
        if std::thread::panicking() {
            return;
        }
        self.hold.set(false);
        let _ = self.flush();
    }
}

/// Holds the writer's flushes while alive, so an unwinding draw cannot leave them held.
struct Held(Hold);

impl Held {
    fn new(hold: &Hold) -> Self {
        hold.set(true);
        Self(hold.clone())
    }
}

impl Drop for Held {
    fn drop(&mut self) {
        self.0.set(false);
    }
}

/// Terminals may size multi-codepoint clusters like `ណ្ដ` or non-ASCII symbols like `🇺`
/// unlike `unicode-width`; an explicit move stops the drift.
pub struct ResyncBackend<W: Write> {
    inner: CrosstermBackend<ResyncWriter<W>>,
    next_move: NextMove,
    hold: Hold,
    truecolor: bool,
    /// Whether the terminal cursor is known shown, so a frame that changes nothing writes nothing.
    cursor_shown: Option<bool>,
    cursor_at: Option<Position>,
}

impl<W: Write> ResyncBackend<W> {
    pub fn new(writer: W) -> Self {
        Self::with_truecolor(writer, color_system::truecolor())
    }

    /// Without `truecolor`, RGB cells are drawn from the 256-color palette.
    pub fn with_truecolor(writer: W, truecolor: bool) -> Self {
        let next_move = NextMove::default();
        let hold = Hold::default();
        let inner = CrosstermBackend::new(ResyncWriter {
            inner: writer,
            next_move: next_move.clone(),
            hold: hold.clone(),
            frame: Vec::new(),
        });
        Self {
            inner,
            next_move,
            hold,
            truecolor,
            cursor_shown: None,
            cursor_at: None,
        }
    }

    /// Change the cursor shape with the next frame.
    pub fn queue_cursor_style(&mut self, style: SetCursorStyle) -> io::Result<()> {
        queue!(self.inner, style)
    }

    /// The terminal may have moved or shown the cursor: write the next cursor state again.
    fn forget_cursor(&mut self) {
        self.cursor_shown = None;
        self.cursor_at = None;
    }

    fn draw_resynced<'a, I>(&mut self, content: I) -> io::Result<()>
    where
        I: Iterator<Item = (u16, u16, &'a Cell)>,
    {
        let mut content = content.peekable();
        // An unchanged frame skips the trailing style resets too.
        if content.peek().is_none() {
            return Ok(());
        }
        self.cursor_at = None;
        let next_move = self.next_move.clone();
        // Column right after the last drawn cell, if the terminal may have drawn it at another width.
        let mut cursor_unsure_at = None;
        let force_moves = content.inspect(move |&(x, y, cell)| {
            // Ratatui prints this cell without a move, trusting a cursor that may have drifted.
            if cursor_unsure_at == Some((x, y)) {
                // Ratatui pulls a cell before writing its bytes, so the move lands right before it.
                next_move.set(Some((x, y)));
            }
            cursor_unsure_at = needs_resync(cell).then_some((x + 1, y));
        });
        self.inner.draw(force_moves)
    }
}

/// Draw a frame and park the hidden cursor on the caret `render` returns, else the bottom-left
/// cell; the frame, its caret and anything queued before go out in one write.
pub fn draw_frame<W: Write>(
    terminal: &mut Terminal<ResyncBackend<W>>,
    render: impl FnOnce(&mut Frame) -> Option<Position>,
) -> io::Result<()> {
    let held = Held::new(&terminal.backend().hold);
    let parked = draw_parked(terminal, render);
    drop(held);
    let flushed = Backend::flush(terminal.backend_mut());
    parked.and(flushed)
}

fn draw_parked<W: Write>(
    terminal: &mut Terminal<ResyncBackend<W>>,
    render: impl FnOnce(&mut Frame) -> Option<Position>,
) -> io::Result<()> {
    let mut caret = None;
    let area = terminal.draw(|frame| caret = render(frame))?.area;
    let caret = caret.unwrap_or(Position::new(area.x, area.bottom().saturating_sub(1)));
    terminal.set_cursor_position((
        caret.x.min(area.right().saturating_sub(1)),
        caret.y.min(area.bottom().saturating_sub(1)),
    ))
}

/// `cell` with its RGB colors mapped onto the 256-color palette.
fn downgraded(cell: &Cell) -> Cell {
    let mut cell = cell.clone();
    cell.fg = color_system::downgrade(cell.fg);
    cell.bg = color_system::downgrade(cell.bg);
    cell.underline_color = color_system::downgrade(cell.underline_color);
    cell
}

// Clusters like `e` + U+0301, emoji-prone symbol blocks and non-BMP codepoints may be drawn at another width.
fn needs_resync(cell: &Cell) -> bool {
    let symbol = cell.symbol();
    let mut chars = symbol.chars();
    match (chars.next(), chars.next()) {
        // Single codepoint: resync inside emoji-prone symbol blocks and above the BMP.
        (Some(c), None) => matches!(c,
            '\u{2100}'..='\u{24FF}' | '\u{25A0}'..='\u{27FF}' | '\u{2900}'..='\u{2BFF}' | '\u{10000}'..),
        // Multi-codepoint cluster, may be drawn wider than `unicode-width`.
        _ => !symbol.is_ascii(),
    }
}

impl<W: Write> Backend for ResyncBackend<W> {
    type Error = io::Error;

    fn draw<'a, I>(&mut self, content: I) -> io::Result<()>
    where
        I: Iterator<Item = (u16, u16, &'a Cell)>,
    {
        let truecolor = self.truecolor;
        // Terminals without truecolor read `38;2;r;g;b` components as attributes (5 blinks).
        let mut cells: Vec<(u16, u16, Cow<Cell>)> = content
            .map(|(x, y, cell)| {
                let cell = if truecolor {
                    Cow::Borrowed(cell)
                } else {
                    Cow::Owned(downgraded(cell))
                };
                (x, y, cell)
            })
            .collect();
        crate::terminal_hyperlinks::join_runs(&mut cells);
        self.draw_resynced(cells.iter().map(|(x, y, cell)| (*x, *y, cell.as_ref())))
    }

    fn append_lines(&mut self, n: u16) -> io::Result<()> {
        self.inner.append_lines(n)
    }

    fn hide_cursor(&mut self) -> io::Result<()> {
        if self.cursor_shown == Some(false) {
            return Ok(());
        }
        queue!(self.inner, Hide)?;
        self.cursor_shown = Some(false);
        Ok(())
    }

    fn show_cursor(&mut self) -> io::Result<()> {
        if self.cursor_shown == Some(true) {
            return Ok(());
        }
        queue!(self.inner, Show)?;
        self.cursor_shown = Some(true);
        Ok(())
    }

    fn get_cursor_position(&mut self) -> io::Result<Position> {
        // The query goes straight to the terminal: the buffered frame must reach it first, held or not.
        let held = self.hold.replace(false);
        let flushed = Backend::flush(&mut self.inner);
        self.hold.set(held);
        flushed?;
        self.inner.get_cursor_position()
    }

    fn set_cursor_position<P: Into<Position>>(&mut self, position: P) -> io::Result<()> {
        let position = position.into();
        if self.cursor_at == Some(position) {
            return Ok(());
        }
        queue!(self.inner, MoveTo(position.x, position.y))?;
        self.cursor_at = Some(position);
        Ok(())
    }

    fn clear(&mut self) -> io::Result<()> {
        self.forget_cursor();
        self.inner.clear()
    }

    fn clear_region(&mut self, clear_type: ClearType) -> io::Result<()> {
        self.forget_cursor();
        self.inner.clear_region(clear_type)
    }

    fn size(&self) -> io::Result<Size> {
        self.inner.size()
    }

    fn window_size(&mut self) -> io::Result<WindowSize> {
        self.inner.window_size()
    }

    fn flush(&mut self) -> io::Result<()> {
        Backend::flush(&mut self.inner)
    }
}
