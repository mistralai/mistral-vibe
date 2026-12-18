//! Rendered lines carrying the link runs painted on each, and their on-screen hit areas.

use ratatui::text::{Line, Span};
use ratatui::widgets::{Paragraph, Wrap};
use ratatui::{buffer::Buffer, layout::Rect};
use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

use super::Sc;
use crate::selection::Fold;
use crate::ui::theme;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LinkKind {
    External,
    Attachment,
    /// An inline image, named by `inline_images::target`, written to a file when clicked.
    InlineImage,
    /// One collapsed paste of a sent prompt, named by its `transcript::paste_key`: a click shows or collapses that paste.
    Paste,
    /// The `/btw` side chat's row in the main chat: a click reopens the side chat.
    SideChat,
    /// A `/btw` thread's input box: a click gives it the keyboard.
    SideInput,
}

#[derive(Clone)]
struct Target {
    url: String,
    kind: LinkKind,
}

/// `width` cells from column `x` of one line, painted for link `link`.
#[derive(Clone, Copy)]
struct Run {
    link: usize,
    x: usize,
    width: usize,
}

/// The runs `row`'s linked characters paint from column `x`; a row without links skips grapheme segmentation.
fn link_runs(row: &[Sc], mut x: usize) -> Vec<Run> {
    let mut runs: Vec<Run> = Vec::new();
    if row.iter().all(|sc| sc.2.is_none()) {
        return runs;
    }
    let text: String = row.iter().map(|sc| sc.0).collect();
    let mut at = 0;
    for grapheme in text.graphemes(true) {
        let width = grapheme.width();
        if let Some(link) = row[at].2.filter(|_| width > 0) {
            match runs.last_mut() {
                Some(run) if run.link == link && run.x + run.width == x => run.width += width,
                _ => runs.push(Run { link, x, width }),
            }
        }
        at += grapheme.chars().count();
        x += width;
    }
    runs
}

/// Lines and the link runs painted on each: a run moves with its line, so they never drift apart.
#[derive(Clone, Default)]
pub struct LinkedLines {
    lines: Vec<Line<'static>>,
    runs: Vec<Vec<Run>>,
    targets: Vec<Target>,
    /// Per line: whether it continues the wrapped line above it.
    folds: Vec<Option<Fold>>,
    /// Sorted indexes of the blank lines pushed as spacing, which a copy skips.
    gaps: Vec<usize>,
}

impl LinkedLines {
    pub fn lines(&self) -> &[Line<'static>] {
        &self.lines
    }

    pub fn folds(&self) -> &[Option<Fold>] {
        &self.folds
    }

    pub fn gaps(&self) -> &[usize] {
        &self.gaps
    }

    pub fn into_lines(self) -> Vec<Line<'static>> {
        self.lines
    }

    pub fn len(&self) -> usize {
        self.lines.len()
    }

    pub fn is_empty(&self) -> bool {
        self.lines.is_empty()
    }

    /// Register a link target; its id tags the `Sc`s a later `push_row` paints for it.
    pub fn link(&mut self, url: String, kind: LinkKind) -> usize {
        self.targets.push(Target { url, kind });
        self.targets.len() - 1
    }

    pub fn push(&mut self, line: Line<'static>) {
        self.push_folded(line, None);
    }

    /// Push a blank spacing row (a margin): layout, never copied.
    pub fn push_gap(&mut self) {
        self.gaps.push(self.lines.len());
        self.push(Line::from(""));
    }

    /// Push `line`, continuing the wrapped line above when `fold` is set.
    pub fn push_folded(&mut self, line: Line<'static>, fold: Option<Fold>) {
        self.lines.push(line);
        self.runs.push(Vec::new());
        self.folds.push(fold);
    }

    /// Mark the last line as continuing the wrapped line above it.
    pub fn fold_last(&mut self, fold: Option<Fold>) {
        if let Some(last) = self.folds.last_mut() {
            *last = fold;
        }
    }

    /// Push `row` after its `lead` spans, recording the cells its linked characters land on.
    pub fn push_row(&mut self, mut lead: Vec<Span<'static>>, row: &[Sc]) {
        let runs = link_runs(row, lead.iter().map(Span::width).sum());
        lead.extend(super::text::merge(row));
        self.lines.push(Line::from(lead));
        self.runs.push(runs);
        self.folds.push(None);
    }

    pub fn append(&mut self, other: LinkedLines) {
        let base = self.targets.len();
        let offset = self.lines.len();
        self.gaps.extend(other.gaps.iter().map(|gap| gap + offset));
        self.lines.extend(other.lines);
        self.runs.extend(other.runs.into_iter().map(|mut runs| {
            runs.iter_mut().for_each(|run| run.link += base);
            runs
        }));
        self.targets.extend(other.targets);
        self.folds.extend(other.folds);
    }

    /// Restyle every span in place; the text, and so the link runs, stay put.
    pub fn restyle(&mut self, restyle: impl FnMut(&mut Span<'static>)) {
        self.lines
            .iter_mut()
            .flat_map(|line| &mut line.spans)
            .for_each(restyle);
    }

    /// Insert `span(index)` at the start of each line, shifting its runs by the span's width.
    pub fn prefix(&mut self, span: impl Fn(usize) -> Span<'static>) {
        self.prefix_from(0, span);
    }

    /// [`Self::prefix`] for the lines from `start` on; `index` counts from `start`.
    pub fn prefix_from(&mut self, start: usize, span: impl Fn(usize) -> Span<'static>) {
        let rows = self
            .lines
            .iter_mut()
            .zip(&mut self.runs)
            .zip(&mut self.folds)
            .skip(start);
        for (index, ((line, runs), fold)) in rows.enumerate() {
            let span = span(index);
            let width = span.width();
            line.spans.insert(0, span);
            runs.iter_mut().for_each(|run| run.x += width);
            if let Some(fold) = fold {
                fold.hang = fold.hang.saturating_add(width as u16);
            }
        }
    }

    /// The lines, to restyle or extend at their right edge; link runs keep their columns.
    pub fn lines_mut(&mut self) -> &mut [Line<'static>] {
        &mut self.lines
    }

    /// Insert an unlinked `line` at `at`, shifting the runs, folds and gaps below it.
    pub fn insert(&mut self, at: usize, line: Line<'static>) {
        self.lines.insert(at, line);
        self.runs.insert(at, Vec::new());
        self.folds.insert(at, None);
        self.gaps
            .iter_mut()
            .filter(|gap| **gap >= at)
            .for_each(|gap| *gap += 1);
    }

    /// Keep only the lines `keep(index, line)` accepts, with their runs.
    pub fn retain(&mut self, mut keep: impl FnMut(usize, &Line<'static>) -> bool) {
        let lines = std::mem::take(&mut self.lines);
        let runs = std::mem::take(&mut self.runs);
        let folds = std::mem::take(&mut self.folds);
        let gaps = std::mem::take(&mut self.gaps);
        let mut kept = 0;
        ((self.lines, self.runs), self.folds) = lines
            .into_iter()
            .zip(runs)
            .zip(folds)
            .enumerate()
            .filter(|(index, ((line, _), _))| {
                let keep = keep(*index, line);
                self.gaps
                    .extend((keep && gaps.binary_search(index).is_ok()).then_some(kept));
                kept += usize::from(keep);
                keep
            })
            .map(|(_, row)| row)
            .unzip();
    }

    pub(super) fn retained_bytes(&self) -> usize {
        self.lines.capacity() * std::mem::size_of::<Line<'static>>()
            + self.runs.capacity() * std::mem::size_of::<Vec<Run>>()
            + self
                .runs
                .iter()
                .map(|runs| runs.capacity() * std::mem::size_of::<Run>())
                .sum::<usize>()
            + self.targets.capacity() * std::mem::size_of::<Target>()
            + self.folds.capacity() * std::mem::size_of::<Option<Fold>>()
            + self.gaps.capacity() * std::mem::size_of::<usize>()
            + self
                .targets
                .iter()
                .map(|target| target.url.capacity())
                .sum::<usize>()
    }
}

impl Extend<Line<'static>> for LinkedLines {
    fn extend<I: IntoIterator<Item = Line<'static>>>(&mut self, lines: I) {
        lines.into_iter().for_each(|line| self.push(line));
    }
}

impl From<Vec<Line<'static>>> for LinkedLines {
    fn from(lines: Vec<Line<'static>>) -> Self {
        let runs = std::iter::repeat_with(Vec::new).take(lines.len()).collect();
        Self {
            folds: vec![None; lines.len()],
            lines,
            runs,
            targets: Vec::new(),
            gaps: Vec::new(),
        }
    }
}

#[derive(Clone)]
pub struct Link {
    target: String,
    kind: LinkKind,
    /// Painted spans as `(y, x, width)`, one per screen row the label covers.
    rows: Vec<(u16, u16, u16)>,
}

impl Link {
    pub fn contains(&self, at: (u16, u16)) -> bool {
        self.rows
            .iter()
            .any(|&(y, x, w)| at.1 == y && at.0 >= x && at.0 < x + w)
    }

    pub fn target(&self) -> &str {
        &self.target
    }

    pub fn kind(&self) -> LinkKind {
        self.kind
    }

    pub fn rows(&self) -> &[(u16, u16, u16)] {
        &self.rows
    }

    /// Hovering any row of a wrapped label highlights every row of it; a paste takes the faint hover tint.
    pub fn paint_hover(&self, buffer: &mut Buffer) {
        for &(y, x, w) in &self.rows {
            // A /btw input box is a field to type in: the hand alone, no tint.
            if self.kind == LinkKind::SideInput {
                continue;
            }
            if self.kind == LinkKind::Paste {
                crate::ui::list_hover::tint(buffer, Rect::new(x, y, w, 1));
                continue;
            }
            // A side chat's row is a button.
            if self.kind == LinkKind::SideChat {
                crate::ui::list_hover::paint_button(buffer, Rect::new(x, y, w, 1));
                continue;
            }
            for x in x..x + w {
                buffer[(x, y)].set_style(theme::link_hover_style());
            }
        }
    }
}

/// Place `linked`'s runs on screen in `rect`, scrolled `offset` rows; lines `Paragraph` wraps get none.
pub fn screen_links(linked: &LinkedLines, prewrapped: bool, rect: Rect, offset: u16) -> Vec<Link> {
    if linked.targets.is_empty() {
        return Vec::new();
    }
    let mut rows: Vec<Vec<(u16, u16, u16)>> = vec![Vec::new(); linked.targets.len()];
    let mut start = 0usize;
    for (line, runs) in linked.lines.iter().zip(&linked.runs) {
        let height = match prewrapped {
            true => 1,
            false => Paragraph::new(line.clone())
                .wrap(Wrap { trim: false })
                .line_count(rect.width),
        };
        let row = start.checked_sub(offset as usize);
        start += height;
        let Some(row) = row else {
            continue;
        };
        if row >= rect.height as usize {
            break;
        }
        if height > 1 {
            continue;
        }
        for run in runs {
            let Ok(x) = u16::try_from(run.x) else {
                continue;
            };
            let width = u16::try_from(run.width)
                .unwrap_or(u16::MAX)
                .min(rect.width.saturating_sub(x));
            if width > 0 {
                rows[run.link].push((rect.y + row as u16, rect.x + x, width));
            }
        }
    }
    rows.into_iter()
        .zip(&linked.targets)
        .filter(|(rows, _)| !rows.is_empty())
        .map(|(rows, target)| Link {
            target: target.url.clone(),
            kind: target.kind,
            rows,
        })
        .collect()
}
