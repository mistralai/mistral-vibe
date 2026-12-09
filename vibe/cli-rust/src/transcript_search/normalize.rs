//! Exact substring matching over Unicode-normalized text with grapheme-aligned span mapping back to the original string.

use unicode_normalization::char::is_combining_mark;
use unicode_normalization::UnicodeNormalization;
use unicode_segmentation::UnicodeSegmentation;

/// A normalized string paired with the original byte span of the grapheme cluster that produced each normalized byte.
pub struct Normalized {
    pub text: String,
    pub spans: Vec<(usize, usize)>,
}

/// Normalize a search query the same way haystack text is normalized; returns empty when no searchable content remains.
pub fn normalize_query(query: &str) -> String {
    let normalized = normalize(query).text;
    match normalized.trim().is_empty() {
        true => String::new(),
        false => normalized,
    }
}

/// Find every non-overlapping exact match of a pre-normalized `needle` inside `haystack`, returning grapheme-aligned byte spans.
pub fn find_matches(haystack: &str, needle: &str) -> Vec<(usize, usize)> {
    if needle.is_empty() || haystack.is_empty() {
        return Vec::new();
    }
    // Fast path for pure ASCII (the vast majority of terminal rows): no NFKD or span buffer needed.
    if haystack.is_ascii() && needle.is_ascii() {
        let folded = normalize_ascii_text(haystack);
        return folded
            .match_indices(needle)
            .map(|(start, _)| (start, start + needle.len()))
            .collect();
    }
    let norm = normalize(haystack);
    find_matches_in_normalized(&norm, needle)
}

/// Find every non-overlapping exact match of a pre-normalized `needle` inside a pre-normalized haystack.
pub fn find_matches_in_normalized(norm: &Normalized, needle: &str) -> Vec<(usize, usize)> {
    if needle.is_empty() || norm.text.is_empty() {
        return Vec::new();
    }
    let mut matches = Vec::new();
    let mut pos = 0usize;
    let mut prev_orig_end = 0usize;
    while let Some(rel) = norm.text[pos..].find(needle) {
        let start = pos + rel;
        let end = start + needle.len();
        let orig_start = norm.spans[start].0;
        let orig_end = norm.spans[end - 1].1;
        // Avoid duplicate hits when one multi-letter grapheme (e.g. `ß` -> `ss`) matches a shorter needle twice.
        if orig_start >= prev_orig_end {
            matches.push((orig_start, orig_end));
            prev_orig_end = orig_end;
        }
        pos = end;
    }
    matches
}

/// Normalize `text` grapheme by grapheme so every emitted byte maps back to its source grapheme span (combining marks included).
pub fn normalize(text: &str) -> Normalized {
    if text.is_ascii() {
        let out = normalize_ascii_text(text);
        let spans = (0..text.len()).map(|i| (i, i + 1)).collect();
        return Normalized { text: out, spans };
    }
    let mut out = String::with_capacity(text.len());
    let mut spans = Vec::with_capacity(text.len());
    for (g_start, grapheme) in text.grapheme_indices(true) {
        let g_span = (g_start, g_start + grapheme.len());
        let mut decomposed = String::with_capacity(grapheme.len());
        for ch in grapheme.nfkd() {
            if !is_combining_mark(ch) {
                decomposed.push(ch);
            }
        }
        let folded = caseless::default_case_fold_str(&decomposed);
        for ch in folded.chars() {
            if is_combining_mark(ch) || is_ignorable(ch) {
                continue;
            }
            if let Some(mapped) = map_special(ch) {
                push_mapped(&mut out, &mut spans, mapped, g_span);
            } else if ch.is_whitespace() && ch != '\n' && ch != '\r' {
                push_char(&mut out, &mut spans, ' ', g_span);
            } else {
                push_char(&mut out, &mut spans, ch, g_span);
            }
        }
    }
    Normalized { text: out, spans }
}

fn normalize_ascii_text(text: &str) -> String {
    let bytes: Vec<u8> = text
        .bytes()
        .map(|b| match b {
            b'\t' | b'\x0b' | b'\x0c' => b' ',
            _ => b.to_ascii_lowercase(),
        })
        .collect();
    // Safe because every mapped byte is valid 7-bit ASCII.
    String::from_utf8(bytes).unwrap_or_default()
}

fn push_char(out: &mut String, spans: &mut Vec<(usize, usize)>, ch: char, span: (usize, usize)) {
    out.push(ch);
    spans.resize(out.len(), span);
}

fn push_mapped(out: &mut String, spans: &mut Vec<(usize, usize)>, s: &str, span: (usize, usize)) {
    out.push_str(s);
    spans.resize(out.len(), span);
}

/// Zero-width format characters and soft hyphens that should never break a match.
fn is_ignorable(ch: char) -> bool {
    matches!(
        ch,
        '\u{00AD}' | '\u{200B}' | '\u{200C}' | '\u{200D}' | '\u{2060}' | '\u{FEFF}'
    )
}

/// Non-decomposing Latin letters (French ligatures, Nordic/Polish/Turkish) and typographic punctuation folded to ASCII.
fn map_special(ch: char) -> Option<&'static str> {
    match ch {
        'œ' => Some("oe"),
        'æ' => Some("ae"),
        'ø' => Some("o"),
        'ł' => Some("l"),
        'đ' | 'ð' => Some("d"),
        'þ' => Some("th"),
        'ı' => Some("i"),
        // Curly single quotes, primes and modifier apostrophe.
        '\u{2018}' | '\u{2019}' | '\u{201A}' | '\u{201B}' | '\u{02BC}' | '\u{2032}' => Some("'"),
        // Curly double quotes and double prime.
        '\u{201C}' | '\u{201D}' | '\u{201E}' | '\u{201F}' | '\u{2033}' => Some("\""),
        // Hyphens, en/em dashes and minus sign.
        '\u{2010}' | '\u{2011}' | '\u{2012}' | '\u{2013}' | '\u{2014}' | '\u{2212}' => Some("-"),
        _ => None,
    }
}
