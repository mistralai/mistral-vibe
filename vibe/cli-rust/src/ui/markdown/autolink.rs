//! Bare URL and email autolinking, matching markdown-it's linkify pass.

use std::borrow::Cow;
use std::ops::Range;

/// Characters linkify never keeps at either end of a link.
/// Emphasis delimiters count too, so `**url**` stays bold around its link.
const LEADING: &[char] = &['(', '[', '{', '"', '\'', '<', '>', '*', '_', '~'];
const TRAILING: &[char] = &[
    '.', ',', ';', ':', '!', '?', ')', ']', '}', '"', '\'', '>', '*', '_', '~',
];
/// linkify-it's default gTLD list; every two-letter TLD is accepted on top.
const TLDS: &[&str] = &[
    "biz", "com", "edu", "gov", "net", "org", "pro", "web", "xxx", "aero", "asia", "coop", "info",
    "museum", "name", "shop",
];

/// Emphasis delimiters, each with the control character standing in for it inside a bare link.
/// One byte for one, so the masked source keeps every offset.
const HIDDEN: [(char, char); 3] = [('_', '\u{1}'), ('*', '\u{2}'), ('~', '\u{3}')];
/// Stands in for the backslash of an escaped delimiter; `restore` drops it.
const ESCAPE: char = '\u{4}';
const STAND_INS: [char; 4] = ['\u{1}', '\u{2}', '\u{3}', ESCAPE];

/// Split `text` into runs, each with the href it autolinks to (`None` = plain).
pub fn split(text: &str) -> Vec<(&str, Option<String>)> {
    let mut out: Vec<(&str, Option<String>)> = Vec::new();
    let mut plain_from = 0;
    for (span, href) in links(text, char::is_whitespace) {
        if plain_from < span.start {
            out.push((&text[plain_from..span.start], None));
        }
        out.push((&text[span.clone()], Some(href)));
        plain_from = span.end;
    }
    if plain_from < text.len() {
        out.push((&text[plain_from..], None));
    }
    out
}

/// The source with the emphasis delimiters inside each bare link outside `verbatim` hidden,
/// so Markdown keeps the link one text run; `None` when nothing changes. `restore` brings
/// them back. markdown-it links only scheme URLs before emphasis; `www.` links and emails
/// are kept whole too, on purpose.
pub(super) fn protect<'v>(
    text: &str,
    verbatim: impl FnOnce() -> &'v Vec<Range<usize>>,
) -> Option<String> {
    // A table cell or a quote marker can touch the link in the source.
    let mut spans: Vec<_> = links(text, |c| c.is_whitespace() || c == '|')
        .map(|(span, _)| span)
        .filter(|span| text[span.clone()].contains(['_', '*', '~']))
        .collect();
    // A stand-in already in the source would come back as a delimiter.
    if spans.is_empty() || text.contains(STAND_INS) {
        return None;
    }
    let verbatim = verbatim();
    spans.retain(|span| {
        !verbatim
            .iter()
            .any(|v| v.start < span.end && span.start < v.end)
    });
    let mut out = String::with_capacity(text.len());
    let mut from = 0;
    for span in spans {
        out.push_str(&text[from..span.start]);
        let mut chars = text[span.clone()].chars().peekable();
        while let Some(c) = chars.next() {
            // An escaped delimiter shows as the delimiter: its backslash goes.
            let escape = c == '\\' && chars.peek().is_some_and(|&next| swap(next, true) != next);
            out.push(if escape { ESCAPE } else { swap(c, true) });
        }
        from = span.end;
    }
    out.push_str(&text[from..]);
    Some(out)
}

/// `text` with the delimiters `protect` hid back.
pub(super) fn restore(text: &str) -> Cow<'_, str> {
    if !text.contains(STAND_INS) {
        return Cow::Borrowed(text);
    }
    Cow::Owned(
        text.chars()
            .filter(|&c| c != ESCAPE)
            .map(|c| swap(c, false))
            .collect(),
    )
}

/// `c` swapped for its stand-in (`hide`) or back.
fn swap(c: char, hide: bool) -> char {
    HIDDEN
        .iter()
        .find_map(|&(delimiter, stand_in)| match hide {
            true => (c == delimiter).then_some(stand_in),
            false => (c == stand_in).then_some(delimiter),
        })
        .unwrap_or(c)
}

/// Each bare link in `text`, between `cut` chars: its span and the href it autolinks to.
fn links(text: &str, cut: fn(char) -> bool) -> impl Iterator<Item = (Range<usize>, String)> + '_ {
    let mut cursor = 0;
    std::iter::from_fn(move || loop {
        let token_start = cursor + skip(&text[cursor..], cut);
        let token_end = token_start + skip(&text[token_start..], |c| !cut(c));
        if token_start == token_end {
            return None;
        }
        cursor = token_end;
        let token = &text[token_start..token_end];
        let start = token_end - token.trim_start_matches(LEADING).len();
        let candidate = text[start..token_end].trim_end_matches(TRAILING);
        if let Some(href) = href_of(candidate) {
            return Some((start..start + candidate.len(), href));
        }
    })
}

/// Byte length of the leading run of `text` whose chars satisfy `keep`.
fn skip(text: &str, keep: impl Fn(char) -> bool) -> usize {
    text.find(|c| !keep(c)).unwrap_or(text.len())
}

/// The href a bare token autolinks to, or `None` when it is plain text.
fn href_of(candidate: &str) -> Option<String> {
    if candidate.starts_with("http://") || candidate.starts_with("https://") {
        return (candidate.len() > "https://".len()).then(|| candidate.to_owned());
    }
    if let Some((local, domain)) = candidate.split_once('@') {
        let mailbox = !local.is_empty()
            && local
                .chars()
                .all(|c| c.is_alphanumeric() || "._%+-".contains(c))
            && !domain.contains(['@', '/']);
        return (mailbox && is_host(domain)).then(|| format!("mailto:{candidate}"));
    }
    is_host(host_of(candidate)).then(|| format!("http://{candidate}"))
}

/// The authority part of a bare link, before any path, query, or fragment.
fn host_of(candidate: &str) -> &str {
    candidate
        .split_once(['/', '?', '#'])
        .map_or(candidate, |(host, _)| host)
}

/// A dotted host whose last label is a TLD linkify would recognize.
fn is_host(host: &str) -> bool {
    let Some((labels, tld)) = host.rsplit_once('.') else {
        return false;
    };
    let tld = tld.to_ascii_lowercase();
    !labels.is_empty()
        && labels
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '.' || c == '-')
        && tld.chars().all(|c| c.is_ascii_alphabetic())
        && (tld.len() == 2 || TLDS.contains(&tld.as_str()))
}
