//! Assistant markdown rendering: block layout, wrapping, and styles.

mod autolink;
mod banner;
mod cache;
mod fence;
mod heading;
mod links;
mod list_markers;
mod math;
mod parse;
mod parse_html;
mod parse_list;
mod parse_table;
mod plain;
mod render;
mod spans;
mod table;
mod table_layout;
#[cfg(test)]
mod tests;
mod text;

use std::borrow::Cow;
use std::sync::Arc;

use ratatui::layout::Rect;
use ratatui::style::Style;
use ratatui::text::{Line, Span};

pub use autolink::split;
pub use banner::{framed, guttered};
pub use cache::{MarkdownCache, MAX_MARKDOWN_CACHE_BYTES, MAX_MARKDOWN_CACHE_ENTRIES};
pub use fence::{lang as fence_lang, lines as fence_lines};
pub use links::{screen_links, Link, LinkKind, LinkedLines};
pub use parse::parse;
pub use plain::plain;
pub(crate) use text::{cell_width, is_blank_line, wrap_chars, wrap_chars_folded};

/// Columns a padded Markdown body keeps blank on its left, and a standalone one on its right.
pub(crate) const PAD: usize = 2;

/// What the parser paints before an image's alt text.
const IMAGE_PREFIX: &str = "🖼  ";

/// How a markdown body is framed. The assistant body pads its Markdown two
/// columns on the left and centers top-level headings, its host keeping the
/// right margin; the guttered startup banners (what's-new and friends) pad
/// none and left-align them.
#[derive(Clone, Copy)]
pub(crate) struct Frame {
    pad: usize,
    right_pad: usize,
    center_h1: bool,
    profile: Profile,
    /// Answer-only Markdown features exclude startup banners, widgets and command results.
    answer: bool,
}
pub(crate) const ASSISTANT: Frame = Frame {
    pad: PAD,
    right_pad: 0,
    center_h1: true,
    profile: Profile::Assistant,
    answer: true,
};
pub(crate) const BANNER: Frame = Frame {
    pad: 0,
    right_pad: 0,
    center_h1: false,
    profile: Profile::Assistant,
    answer: false,
};
/// A standalone markdown body (onboarding preview): the default styles,
/// without the chat overrides.
pub(crate) const WIDGET: Frame = Frame {
    pad: PAD,
    right_pad: PAD,
    center_h1: true,
    profile: Profile::Widget,
    answer: false,
};

impl Frame {
    /// The columns left for content in a `width`-wide body.
    fn body(self, width: u16) -> usize {
        usize::from(width).saturating_sub(self.pad + self.right_pad)
    }
}

/// The style set a body renders with.
#[derive(Clone, Copy, PartialEq, Eq)]
pub(crate) enum Profile {
    /// Chat assistant messages, with the chat style overrides.
    Assistant,
    /// A plain markdown body with the default styles.
    Widget,
}

/// A styled character and the link it belongs to: the atom the layout wraps and colors.
pub type Sc = (char, Style, Option<usize>);

/// One logical markdown table cell and its wrapped rendered geometry.
#[derive(Clone)]
pub(crate) struct TableCell {
    pub table: usize,
    pub row: usize,
    pub column: usize,
    pub area: Rect,
    pub spans: Vec<TableCellSpan>,
    pub text: Arc<str>,
}

#[derive(Clone)]
pub(crate) struct TableCellSpan {
    pub y: u16,
    pub x0: u16,
    pub x1: u16,
    pub text_start: usize,
    pub text_end: usize,
}

pub struct PreparedMarkdown {
    lines: LinkedLines,
    cells: Vec<TableCell>,
    prewrapped: bool,
}

impl PreparedMarkdown {
    fn from_lines(lines: LinkedLines) -> Self {
        Self {
            lines,
            cells: Vec::new(),
            prewrapped: false,
        }
    }

    /// Rows already wrapped to `width`, painted and measured one row each.
    pub(crate) fn from_wrapped(lines: LinkedLines, width: u16) -> Self {
        let prewrapped = width > 0
            && lines
                .lines()
                .iter()
                .all(|line| line.width() <= width as usize);
        Self {
            prewrapped,
            ..Self::from_lines(lines)
        }
    }

    pub fn lines(&self) -> &[Line<'static>] {
        self.lines.lines()
    }

    pub fn linked(&self) -> &LinkedLines {
        &self.lines
    }

    pub(crate) fn cells(&self) -> &[TableCell] {
        &self.cells
    }

    pub(crate) fn prewrapped(&self) -> bool {
        self.prewrapped
    }

    fn retained_bytes(&self) -> usize {
        let lines = self
            .lines
            .lines()
            .iter()
            .map(|line| {
                line.spans.capacity() * std::mem::size_of::<Span<'static>>()
                    + line
                        .spans
                        .iter()
                        .map(|span| match &span.content {
                            Cow::Borrowed(_) => 0,
                            Cow::Owned(content) => content.capacity(),
                        })
                        .sum::<usize>()
            })
            .sum::<usize>();
        let cells = self.cells.capacity() * std::mem::size_of::<TableCell>()
            + self
                .cells
                .iter()
                .map(|cell| {
                    cell.text.len() + cell.spans.capacity() * std::mem::size_of::<TableCellSpan>()
                })
                .sum::<usize>();
        std::mem::size_of::<Self>() + lines + cells + self.lines.retained_bytes()
    }
}

pub enum Block {
    Heading(u8, Vec<Sc>),
    Paragraph(Vec<Sc>),
    /// Fence language (may be empty) and body, already syntax-highlighted: one span run per source line.
    Code(String, Vec<Vec<Span<'static>>>),
    List {
        start: Option<u64>,
        items: Vec<Item>,
    },
    Quote(Vec<Sc>),
    /// A block inside `depth` more blockquote levels than its container, drawn behind that many bars.
    Quoted(usize, Box<Block>),
    /// Thematic break `---` — a full-width horizontal rule.
    Rule,
    Table {
        alignments: Vec<pulldown_cmark::Alignment>,
        headers: Vec<Vec<Sc>>,
        rows: Vec<Vec<Vec<Sc>>>,
    },
}

/// One list entry: its marker row text plus any blocks nested under it.
pub struct Item {
    pub checked: Option<bool>,
    pub inline: Vec<Sc>,
    pub children: Vec<Block>,
}

/// Render an assistant message body, including the block margins.
pub fn render(text: &str, width: u16) -> Vec<Line<'static>> {
    prepare_uncached(text, width).lines.into_lines()
}

/// Render a standalone markdown body with the default styles.
pub fn render_widget(text: &str, width: u16) -> Vec<Line<'static>> {
    prepare(text, width, WIDGET, false).lines.into_lines()
}

/// Render a command-result body: the first block's margins and every
/// heading's are stripped, so the first block
/// and every heading follow their content directly and a gap is only the
/// previous block's bottom margin.
pub fn command_result(text: &str, width: u16) -> Vec<Line<'static>> {
    command_result_linked(text, width).into_lines()
}

/// [`command_result`] keeping the lines' links and wrap folds.
pub fn command_result_linked(text: &str, width: u16) -> LinkedLines {
    prepare(text, width, ASSISTANT, true).lines
}

/// A status row's body: the command layout, unpadded so the row's marker supplies the indent.
pub fn status_linked(text: &str, width: u16) -> LinkedLines {
    prepare(text, width, BANNER, true).lines
}

/// Render untrusted code as literal highlighted lines without Markdown parsing.
pub(crate) fn code_lines(code: &str, lang: &str) -> Vec<Vec<Span<'static>>> {
    fence::lines(code, lang)
}

pub(crate) fn prepare_uncached(text: &str, width: u16) -> PreparedMarkdown {
    prepare(text, width, ASSISTANT, false)
}

/// Render output sinks: the lines and their links, the table-cell metadata, and the table counter.
pub(crate) struct Out {
    pub(super) lines: LinkedLines,
    pub(super) cells: Vec<TableCell>,
    pub(super) table: usize,
}

pub(super) fn prepare(text: &str, width: u16, frame: Frame, command: bool) -> PreparedMarkdown {
    // Only answers render math: UI text escapes `(` as `\(`, which reads as TeX; `!command` excludes command results.
    let answer_width = (frame.answer && !command).then_some(width.into());
    let parsed = parse::parse_with_links(text, frame.profile, answer_width);
    let mut out = Out {
        lines: LinkedLines::default(),
        cells: Vec::new(),
        table: 0,
    };
    for target in parsed.links {
        out.lines.link(target, LinkKind::External);
    }
    let mut prev_bottom: Option<usize> = None;
    let mut prev_depth = 0;
    let mut prev_quotes: &[usize] = &[];
    debug_assert_eq!(parsed.blocks.len(), parsed.quotes.len());
    for (block, quotes) in parsed.blocks.iter().zip(&parsed.quotes) {
        // Command results strip the first block's margins entirely and
        // every heading's.
        let (top, bottom) = match (command, prev_bottom.is_none()) {
            (true, true) => (0, 0),
            _ => margins(block, frame, command),
        };
        // A marginless ANSI chat fence still stands one row apart from a neighbouring block.
        let apart = usize::from(
            matches!(innermost(block), Block::Code(..))
                && frame.profile == Profile::Assistant
                && super::theme::is_ansi(),
        );
        let gap = match prev_bottom {
            // A chat message opens with one blank row of its own; a bare widget
            // starts directly at the first block's top margin.
            None => match frame.profile {
                Profile::Widget => top,
                Profile::Assistant => 1 + top,
            },
            Some(previous) => previous.max(top).max(apart),
        };
        // Rows between two blocks of one quote keep its bars, so the quote reads as one; two quotes side by side stay apart.
        let shared = quotes
            .iter()
            .zip(prev_quotes)
            .take_while(|(a, b)| a == b)
            .count();
        let depth = quote_depth(block).min(prev_depth).min(shared);
        for _ in 0..gap {
            match prev_bottom {
                None => out.lines.push_gap(),
                Some(_) if depth > 0 => out.lines.push(render::quote_gap(depth, frame)),
                Some(_) => out.lines.push(Line::from("")),
            }
        }
        prev_depth = quote_depth(block);
        prev_quotes = quotes;
        render::render_block(block, width, frame, &mut out);
        prev_bottom = Some(bottom.max(apart));
    }
    if frame.profile == Profile::Widget {
        // The last block's bottom margin is part of the widget's scroll height.
        for _ in 0..prev_bottom.unwrap_or(0) {
            out.lines.push(Line::from(""));
        }
    }
    let prewrapped = width > 0
        && out
            .lines
            .lines()
            .iter()
            .all(|line| line.width() <= width as usize);
    PreparedMarkdown {
        lines: out.lines,
        cells: out.cells,
        prewrapped,
    }
}

/// The block a quote wraps, through every level.
fn innermost(block: &Block) -> &Block {
    match block {
        Block::Quoted(_, inner) => innermost(inner),
        _ => block,
    }
}

/// How many blockquote levels `block` sits in.
fn quote_depth(block: &Block) -> usize {
    match block {
        Block::Quote(_) => 1,
        Block::Quoted(depth, inner) => depth + quote_depth(inner),
        _ => 0,
    }
}

/// (top, bottom) margin in blank rows for each block. ``command`` strips
/// heading margins entirely, so every command-message heading sits directly
/// against its content.
fn margins(b: &Block, frame: Frame, command: bool) -> (usize, usize) {
    match b {
        Block::Quoted(..) => margins(innermost(b), frame, command),
        Block::Heading(..) if command => (0, 0),
        Block::Heading(1 | 2, _) => (2, 1),
        Block::Heading(_, _) => (1, 1),
        // `MarkdownFence:ansi` sets `margin: 0`; truecolor themes keep `margin: 1 0`.
        Block::Code(..) if super::theme::is_ansi() => (0, 0),
        Block::Code(..) | Block::Quote(_) => (1, 1),
        // `MarkdownHorizontalRule`: `padding-top: 1; margin-bottom: 1`. The
        // assistant frame leaves the padding to this margin row; a bare
        // widget renders it inside the block, so its top margin is 0.
        Block::Rule => match frame.profile {
            Profile::Widget => (0, 1),
            Profile::Assistant => (1, 1),
        },
        _ => (0, 1),
    }
}
