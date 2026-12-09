//! Single-line match preview excerpt formatting, aligned on Unicode grapheme boundaries.

use unicode_segmentation::UnicodeSegmentation;

/// Maximum characters kept before the match in a preview snippet.
const LEAD_CHARS: usize = 28;
/// Maximum total characters of a preview snippet.
const MAX_SNIPPET_CHARS: usize = 140;

/// Build a single-line snippet centered around `start..end`, returning `(snippet, match_start, match_end)`.
pub(super) fn excerpt(text: &str, start: usize, end: usize) -> (String, usize, usize) {
    if start > text.len()
        || end > text.len()
        || start > end
        || !text.is_char_boundary(start)
        || !text.is_char_boundary(end)
    {
        return (String::new(), 0, 0);
    }
    let line_start = text[..start].rfind('\n').map_or(0, |at| at + 1);
    let line_end = text[end..].find('\n').map_or(text.len(), |at| end + at);
    let line = &text[line_start..line_end];
    let rel_start = start - line_start;
    let rel_end = end - line_start;

    let (clean, c_start, c_end) = collapse_whitespace(line, rel_start, rel_end);
    let total_graphemes = clean.graphemes(true).count();
    let prefix_graphemes = clean[..c_start].graphemes(true).count();
    let (slice_start, leading) =
        match total_graphemes > MAX_SNIPPET_CHARS && prefix_graphemes > LEAD_CHARS {
            true => (
                nth_grapheme_byte(&clean, prefix_graphemes - LEAD_CHARS),
                true,
            ),
            false => (0, false),
        };
    let rest = &clean[slice_start..];
    let rest_graphemes = rest.graphemes(true).count();
    let max_body = MAX_SNIPPET_CHARS.saturating_sub(usize::from(leading));
    let (slice_end, trailing) = match rest_graphemes > max_body {
        true => (
            slice_start + nth_grapheme_byte(rest, max_body.saturating_sub(1)),
            true,
        ),
        false => (clean.len(), false),
    };

    let mut out = String::new();
    if leading {
        out.push('…');
    }
    let offset = out.len();
    out.push_str(&clean[slice_start..slice_end]);
    let body_end = out.len();
    if trailing {
        out.push('…');
    }
    let m_start = (offset + c_start.saturating_sub(slice_start)).min(body_end);
    let m_end = (offset + c_end.saturating_sub(slice_start))
        .min(body_end)
        .max(m_start);
    (out, m_start, m_end)
}

/// Collapse runs of whitespace in `line` to single spaces while tracking `start..end`.
fn collapse_whitespace(line: &str, start: usize, end: usize) -> (String, usize, usize) {
    let mut out = String::with_capacity(line.len());
    let mut new_start = None;
    let mut new_end = None;
    let mut in_space = true;
    for (idx, ch) in line.char_indices() {
        if idx >= start && new_start.is_none() {
            new_start = Some(out.len());
        }
        if idx >= end && new_end.is_none() {
            new_end = Some(out.len());
        }
        if ch.is_whitespace() {
            if !in_space {
                out.push(' ');
                in_space = true;
            }
        } else {
            out.push(ch);
            in_space = false;
        }
    }
    let trimmed_len = out.trim_end().len();
    out.truncate(trimmed_len);
    let s = new_start.unwrap_or(out.len()).min(out.len());
    let e = new_end.unwrap_or(out.len()).min(out.len()).max(s);
    (out, s, e)
}

fn nth_grapheme_byte(text: &str, n: usize) -> usize {
    text.grapheme_indices(true)
        .nth(n)
        .map_or(text.len(), |(byte, _)| byte)
}
