//! Graphemes as drawn: zero-width ones join a visible neighbour, like Rich's `split_graphemes`; glyphs map char offsets to display columns.

use std::ops::Range;

use unicode_segmentation::UnicodeSegmentation;
use unicode_width::UnicodeWidthStr;

use super::input_edit::is_word;

fn is_control(grapheme: &str) -> bool {
    grapheme.starts_with(char::is_control)
}

/// `(byte, grapheme)` pairs; a zero-width grapheme joins the previous one (a tab too), or the next at the start.
pub fn split_graphemes(text: &str) -> impl Iterator<Item = (usize, &str)> {
    let mut graphemes = text.grapheme_indices(true).peekable();
    std::iter::from_fn(move || {
        let (start, first) = graphemes.next()?;
        let mut end = start + first.len();
        let mut visible = first.width() > 0;
        if first == "\t" || !is_control(first) {
            while let Some((_, next)) =
                graphemes.next_if(|&(_, next)| !is_control(next) && (!visible || next.width() == 0))
            {
                end += next.len();
                visible |= next.width() > 0;
            }
        }
        Some((start, &text[start..end]))
    })
}

/// One grapheme: its char range in the text, its display width and whether it is a word glyph.
pub struct Glyph {
    pub chars: Range<usize>,
    pub width: u16,
    pub word: bool,
}

/// The graphemes of `text`, in order.
pub fn glyphs(text: &str) -> impl Iterator<Item = Glyph> + '_ {
    let mut start = 0;
    text.graphemes(true).map(move |grapheme| {
        let end = start + grapheme.chars().count();
        let glyph = Glyph {
            chars: start..end,
            width: u16::try_from(grapheme.width()).unwrap_or(u16::MAX),
            word: grapheme.starts_with(is_word),
        };
        start = end;
        glyph
    })
}

/// The char offset of the glyph painted at display `column` of `text`, the last glyph past its end.
pub fn offset_at_column(text: &str, column: u16) -> usize {
    let (mut right, mut last) = (0u16, 0);
    for glyph in glyphs(text) {
        right = right.saturating_add(glyph.width);
        if column < right {
            return glyph.chars.start;
        }
        if glyph.width > 0 {
            last = glyph.chars.start;
        }
    }
    last
}

/// The display columns covered by the glyphs that start before char `offset` of `text`.
pub fn column_at_offset(text: &str, offset: usize) -> u16 {
    glyphs(text)
        .take_while(|glyph| glyph.chars.start < offset)
        .fold(0, |column, glyph| column.saturating_add(glyph.width))
}

/// The chars `range` of `text`.
pub fn char_slice(text: &str, range: Range<usize>) -> &str {
    let byte = |at: usize| {
        text.char_indices()
            .nth(at)
            .map_or(text.len(), |(byte, _)| byte)
    };
    &text[byte(range.start)..byte(range.end)]
}
