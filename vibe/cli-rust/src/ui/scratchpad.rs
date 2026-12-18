//! The `/scratchpad` app: the notes (path, line count) in a list, or the shown
//! note's text, wrapped and scrolled on its own.

use ratatui::layout::Rect;
use ratatui::text::{Line, Span};
use ratatui::Frame;
use unicode_width::UnicodeWidthStr;

use super::browser_box;
use super::{hint_line, list_cursor, scrollbar, theme, visual_lines};
use crate::app::App;
use crate::hints::{self, action, key, Hint};
use crate::mouse::MouseTarget;
use crate::scratchpad::{files, Note, Wrapped, CUT_NOTICE};
use crate::utils::text::ellipsize;

/// Borders, the title and its blank row, the blank row above the hints, and the hints.
const CHROME: u16 = 6;
const GAP: &str = "  ";
const READING: &str = "Reading the scratchpad…";
const EMPTY: &str = "The agent has not saved any notes in this session.";
const TAB: &str = "    ";

pub fn draw(app: &mut App, f: &mut Frame, area: Rect) {
    let hints = footer(app);
    let chrome = CHROME + hint_line::extra(&hints, area.width);
    // Half the screen, within what the transcript's last rows, the loading row and the footer leave.
    let room = super::bottom_app::room(app, area);
    let budget = (area.height / 2).min(room.saturating_sub(chrome)).max(1);
    let layout = Layout::fit(app, area.width, budget);
    // Never past the room: a box too short for one body row is left blank by `draw_box`.
    let height = (layout.height() + chrome).min(room);
    let kind = super::bottom_app::Kind::Scratchpad;
    super::bottom_app::draw(app, f, area, height, kind, |app, f, area| {
        draw_box(app, f, area, layout, &hints)
    });
}

/// The body rows: the list or the note, then the omitted-notes line and the notice.
#[derive(Clone, Copy)]
struct Layout {
    rows: u16,
    omitted: bool,
    notice: bool,
}

impl Layout {
    fn fit(app: &mut App, width: u16, budget: u16) -> Self {
        let state = &app.scratchpad;
        let notice = state.notice.is_some();
        let omitted = state.reader.is_none()
            && state
                .notes
                .as_ref()
                .is_some_and(|notes| notes.omitted_files > 0);
        let room = budget
            .saturating_sub(u16::from(notice) + u16::from(omitted))
            .max(1);
        let wanted = match state.reader.is_some() {
            true => note_rows(app, text_width(width), room).map_or(0, <[_]>::len),
            false => files(app).len(),
        };
        Self {
            // Clamped in usize first: a note or list longer than u16::MAX rows must not wrap.
            rows: wanted.clamp(1, usize::from(room)) as u16,
            omitted,
            notice,
        }
    }

    fn height(self) -> u16 {
        self.rows + u16::from(self.omitted) + u16::from(self.notice)
    }
}

/// Columns inside the border and padding.
fn text_width(box_width: u16) -> u16 {
    box_width.saturating_sub(4)
}

fn draw_box(app: &mut App, f: &mut Frame, area: Rect, layout: Layout, hints: &[Hint]) {
    // A screen too short for the box's height shrinks it: the body keeps to the rows left.
    let lines = u16::from(layout.omitted) + u16::from(layout.notice);
    let fixed = CHROME + hint_line::extra(hints, area.width) + lines;
    let Some(rows) = area.height.checked_sub(fixed).filter(|rows| *rows > 0) else {
        return;
    };
    let layout = Layout {
        rows: layout.rows.min(rows),
        ..layout
    };
    let title = match (&app.scratchpad.reader, crate::scratchpad::current(app)) {
        (Some(_), Some(note)) => format!("Scratchpad · {}", note.path),
        _ => "Scratchpad".to_owned(),
    };
    browser_box::draw_frame(f, area, &title);
    let body = Rect::new(
        area.x + 2,
        area.y + 3,
        text_width(area.width),
        layout.height(),
    );
    let rows = Rect {
        height: layout.rows,
        ..body
    };
    match app.scratchpad.reader.is_some() {
        true => draw_note(app, f, rows),
        false => draw_list(app, f, rows),
    }
    let mut y = rows.bottom();
    if layout.omitted {
        let omitted = app
            .scratchpad
            .notes
            .as_ref()
            .map_or(0, |notes| notes.omitted_files);
        let text = match omitted {
            1 => "1 more note not shown: the view reached its size limit.".to_owned(),
            n => format!("{n} more notes not shown: the view reached its size limit."),
        };
        line(
            f,
            Rect {
                y,
                height: 1,
                ..body
            },
            &text,
            theme::on_bg::muted(),
        );
        y += 1;
    }
    if let Some(notice) = &app.scratchpad.notice {
        let style = theme::on_bg::plain().fg(theme::text_error());
        line(
            f,
            Rect {
                y,
                height: 1,
                ..body
            },
            notice,
            style,
        );
    }
    browser_box::draw_help(f, area, hints);
}

fn line(f: &mut Frame, row: Rect, text: &str, style: ratatui::style::Style) {
    let text = ellipsize(text, row.width.into());
    f.buffer_mut().set_string(row.x, row.y, text, style);
}

fn draw_list(app: &mut App, f: &mut Frame, area: Rect) {
    let state = &app.scratchpad;
    let message = match (&state.notes, &state.error) {
        (_, Some(error)) => Some((error.clone(), theme::on_bg::plain().fg(theme::text_error()))),
        (None, None) => Some((READING.to_owned(), theme::on_bg::muted())),
        (Some(notes), None) if notes.files.is_empty() && notes.omitted_files == 0 => {
            Some((EMPTY.to_owned(), theme::on_bg::muted()))
        }
        _ => None,
    };
    if let Some((text, style)) = message {
        return line(f, Rect { height: 1, ..area }, &text, style);
    }
    let cells: Vec<[String; 2]> = files(app)
        .iter()
        .map(|note| [note.path.clone(), detail(note)])
        .collect();
    let total = cells.len();
    let has_scrollbar = total > usize::from(area.height);
    let options = Rect {
        width: area.width.saturating_sub(u16::from(has_scrollbar) * 2),
        ..area
    };
    app.scratchpad.list_rows = usize::from(area.height);
    let offset = app.scratchpad.list.layout_rows(total, options);
    let hit = Rect {
        x: area.x.saturating_sub(1),
        width: area.width + 2,
        ..area
    };
    crate::mouse::register_region(app, hit, MouseTarget::Scratchpad);
    let detail_width = cells.iter().map(|row| row[1].width()).max().unwrap_or(0);
    let path_width = usize::from(options.width).saturating_sub(detail_width + GAP.width());
    let selected = app.scratchpad.list.selected();
    for (row, index) in (offset..total).take(usize::from(area.height)).enumerate() {
        let y = area.y + row as u16;
        let highlighted = index == selected;
        if highlighted {
            list_cursor::paint(
                f,
                Rect {
                    y,
                    height: 1,
                    ..options
                },
            );
        }
        let (text, dim) = list_cursor::styles(highlighted);
        let [path, detail] = &cells[index];
        let path = list_cursor::padded(&ellipsize(path, path_width), path_width);
        let detail = list_cursor::padded(detail, detail_width);
        let spans = vec![
            Span::styled(path, text),
            Span::styled(GAP, text),
            Span::styled(detail, dim),
        ];
        f.buffer_mut()
            .set_line(options.x, y, &Line::from(spans), options.width);
    }
    let x = area.right().saturating_sub(1);
    scrollbar::column(app, f, MouseTarget::Scratchpad, x, area, total, offset);
}

/// `12 lines`, counted on the text the note view shows, and `partial` when the server cut the note.
fn detail(note: &Note) -> String {
    let text = shown_text(note);
    let lines = match text.is_empty() {
        true => 0,
        false => text.split('\n').count(),
    };
    let count = match lines {
        1 => "1 line".to_owned(),
        n => format!("{n} lines"),
    };
    match note.truncated {
        true => format!("{count}, partial"),
        false => count,
    }
}

fn draw_note(app: &mut App, f: &mut Frame, area: Rect) {
    let Some(mut pane) = app.scratchpad.reader.as_ref().map(|reader| reader.pane) else {
        return;
    };
    let Some(rows) = note_rows(app, area.width, area.height) else {
        return;
    };
    let total = rows.len();
    pane.fit(total, usize::from(area.height));
    let shown: Vec<Line> = rows
        .iter()
        .skip(pane.scroll)
        .take(usize::from(area.height))
        .map(|chars| Line::from(visual_lines::merge(chars)))
        .collect();
    for (row, line) in shown.iter().enumerate() {
        let y = area.y + row as u16;
        f.buffer_mut().set_line(area.x, y, line, area.width);
    }
    if let Some(reader) = app.scratchpad.reader.as_mut() {
        reader.pane = pane;
    }
    crate::mouse::register_region(app, area, MouseTarget::ScratchpadNote);
    let x = area.right().saturating_sub(1);
    scrollbar::column(
        app,
        f,
        MouseTarget::ScratchpadNote,
        x,
        area,
        total,
        pane.scroll,
    );
}

/// The shown note's rows at `width`, narrowed for the scrollbar when they overflow `visible`.
/// Each note is wrapped once per width (and once more narrowed), not on every frame.
fn note_rows(app: &mut App, width: u16, visible: u16) -> Option<&[Vec<visual_lines::Sc>]> {
    let state = &mut app.scratchpad;
    let reader = state.reader.as_mut()?;
    let note = state.notes.as_ref()?.files.get(reader.index)?;
    let index = reader.index;
    let fresh = |wrapped: &Wrapped| wrapped.index == index && wrapped.width == width;
    if !reader.wrapped.as_ref().is_some_and(fresh) {
        let rows = wrap(note, width);
        reader.wrapped = Some(Wrapped {
            index,
            width,
            rows,
            narrow: None,
        });
    }
    let wrapped = reader.wrapped.as_mut()?;
    if wrapped.rows.len() <= usize::from(visible) {
        return Some(&wrapped.rows);
    }
    let narrow = wrapped
        .narrow
        .get_or_insert_with(|| wrap(note, width.saturating_sub(2)));
    Some(narrow)
}

/// The note's text as the view shows it: no trailing line breaks, tabs as spaces.
fn shown_text(note: &Note) -> String {
    note.content
        .trim_end_matches(['\n', '\r'])
        .replace('\t', TAB)
}

/// The note wrapped at `width`, folding runs longer than a line (a URL, minified JSON), and
/// the size-limit line under a cut note.
fn wrap(note: &Note, width: u16) -> Vec<Vec<visual_lines::Sc>> {
    let mut chars = visual_lines::text(&shown_text(note), theme::on_bg::text());
    if note.truncated {
        chars.extend(visual_lines::text("\n\n", theme::on_bg::muted()));
        chars.extend(visual_lines::text(CUT_NOTICE, theme::on_bg::muted()));
    }
    visual_lines::wrap_folded(&chars, usize::from(width))
}

fn footer(app: &App) -> Vec<Hint> {
    if app.scratchpad.reader.is_some() {
        return vec![
            (key::NAV, action::SCROLL),
            (key::PAGE_UP_DOWN, action::PAGE),
            ("o", action::OPEN_IN_EDITOR),
            ("r", action::REFRESH),
            hints::BACK,
        ];
    }
    let mut hints = Vec::new();
    if !files(app).is_empty() {
        hints.extend([
            hints::NAVIGATE,
            (key::ENTER, action::VIEW),
            ("o", action::OPEN_IN_EDITOR),
        ]);
    }
    hints.extend([("r", action::REFRESH), hints::CLOSE]);
    hints
}
