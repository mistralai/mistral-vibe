//! TeX math to Unicode text, found outside code, links and HTML; modified port of openai/codex@d62166e0c, see NOTICE.

use pulldown_cmark::{Event, Options, Parser, Tag};
use render::MathMode;
use std::borrow::Cow;
use std::ops::Range;

mod delimiters;
mod render;

use delimiters::{
    blank_line_starts, escaped, is_block_prefix, is_money_or_variable, is_trailing_price,
};

const MAX_MATH_BYTES: usize = 4096;

/// A piece of a masked text run: ordinary source text, or a formula's rendering.
pub(super) enum Piece<'a> {
    Text(&'a str),
    Math { text: &'a str, display: bool },
}

struct Replacement {
    span: Range<usize>,
    text: String,
    display: bool,
}

/// The source with each formula masked as a `$` run, so Markdown leaves it as one text run.
pub(super) struct MathMarkdown<'a> {
    pub(super) markdown: Cow<'a, str>,
    replacements: Vec<Replacement>,
}

impl<'a> MathMarkdown<'a> {
    pub(super) fn new(input: &'a str, options: Options, width: Option<usize>) -> Self {
        let mut result = Self {
            markdown: Cow::Borrowed(input),
            replacements: Vec::new(),
        };
        let Some(width) = width else {
            return result;
        };
        if !input.contains('$') && !input.contains("\\(") && !input.contains("\\[") {
            return result;
        }
        let parser = Parser::new_ext(input, options);
        let mut protected: Vec<_> = parser
            .reference_definitions()
            .iter()
            .map(|(_, def)| def.span.clone())
            .collect();
        let mut containers = Vec::new();
        let mut quotes = Vec::new();
        protected.extend(parser.into_offset_iter().filter_map(|(event, range)| {
            if matches!(event, Event::Start(Tag::List(_) | Tag::BlockQuote)) {
                containers.push(range.clone());
            }
            if matches!(event, Event::Start(Tag::BlockQuote)) {
                quotes.push(range.clone());
            }
            matches!(
                event,
                Event::Code(_)
                    | Event::Html(_)
                    | Event::InlineHtml(_)
                    | Event::Start(Tag::CodeBlock(_) | Tag::Link { .. } | Tag::Image { .. })
            )
            .then_some(range)
        }));
        protected.sort_unstable_by_key(|range| range.start);
        let mut protected = protected.iter().peekable();
        containers.sort_unstable_by_key(|range| range.start);
        let mut containers = containers.into_iter().peekable();
        quotes.sort_unstable_by_key(|range| range.start);
        let mut quotes = quotes.into_iter().peekable();
        // A blank line ends the Markdown block, so no formula spans one.
        let blank_lines = blank_line_starts(input);
        // Per closer, a stretch known to hold none, so later openers search only past it.
        let mut closerless: Vec<(&str, Range<usize>)> = Vec::new();
        let mut offset = 0;
        let mut line_start = 0;
        let mut scanned = 0;
        while offset < input.len() {
            while protected.next_if(|range| range.end <= offset).is_some() {}
            while containers.next_if(|range| range.end <= offset).is_some() {}
            if let Some(end) = protected
                .peek()
                .filter(|range| range.contains(&offset))
                .map(|range| range.end)
            {
                offset = end;
                continue;
            }
            let rest = &input[offset..];
            let (open, close, display) = if rest.starts_with("$$") {
                ("$$", "$$", true)
            } else if rest.starts_with("\\[") {
                ("\\[", "\\]", true)
            } else if rest.starts_with("\\(") {
                ("\\(", "\\)", false)
            } else if rest.starts_with('$') {
                ("$", "$", false)
            } else {
                let Some(ch) = rest.chars().next() else {
                    break;
                };
                offset += ch.len_utf8();
                continue;
            };
            let start = offset;
            if let Some(index) = input[scanned..start].rfind('\n') {
                line_start = scanned + index + 1;
            }
            scanned = start;
            offset += open.len();
            if escaped(input, start) {
                continue;
            }
            let body = &input[offset..];
            if open == "$"
                && (body.starts_with(char::is_whitespace)
                    || body.starts_with(['(', '{'])
                    || is_trailing_price(&input[..start], body))
            {
                continue;
            }
            let mut limit = body.len().min(MAX_MATH_BYTES);
            while !body.is_char_boundary(limit) {
                limit += 1;
            }
            let block = blank_lines[blank_lines.partition_point(|line| *line <= start)..]
                .first()
                .map_or(body.len(), |line| line - offset);
            let rejected_display = display && !is_block_prefix(&input[line_start..start]);
            // Only standalone displays can keep a closer further than the lookahead window.
            let search = if display && !rejected_display {
                &body[..block]
            } else {
                &body[..limit.min(block)]
            };
            let mut closing_protected = protected.clone();
            let mut rejected_close = false;
            let mut end = None;
            let search_end = offset + search.len();
            let known = closerless
                .iter()
                .find(|(known, stretch)| *known == close && stretch.contains(&offset))
                .map(|(_, stretch)| stretch.clone());
            let skip = known
                .as_ref()
                .map_or(0, |stretch| (stretch.end - offset).min(search.len()));
            // Escaped or protected closers fail for every opener; only a stop is opener-specific.
            let mut stopped = false;
            for (index, _) in search[skip..].match_indices(&close[..1]) {
                let index = skip + index;
                let candidate = offset + index;
                if !search[index..].starts_with(close) {
                    continue;
                }
                if escaped(input, candidate) {
                    continue;
                }
                if display {
                    while closing_protected
                        .next_if(|range| range.end <= candidate)
                        .is_some()
                    {}
                    if closing_protected
                        .peek()
                        .is_some_and(|range| range.start < candidate + close.len())
                    {
                        continue;
                    }
                    if !rejected_display
                        && input[candidate + close.len()..]
                            .chars()
                            .take_while(|ch| *ch != '\n')
                            .any(|ch| !ch.is_whitespace())
                    {
                        // Text after a multi-line formula's closer makes it the next display's opener.
                        if input[offset..candidate].contains('\n') {
                            stopped = true;
                            break;
                        }
                        rejected_close = true;
                    }
                }
                end = Some(candidate);
                stopped = true;
                break;
            }
            if !stopped {
                let (from, known_end) =
                    known.map_or((offset, 0), |stretch| (stretch.start, stretch.end));
                closerless.retain(|(known, _)| *known != close);
                // A closer cut by the window's end must stay findable by later openers.
                let mut until = (search_end + 1).saturating_sub(close.len());
                while !input.is_char_boundary(until) {
                    until -= 1;
                }
                // A shorter window than the last search must not shrink what is already known.
                closerless.push((close, from..until.max(known_end).max(from)));
            }
            let inline = (rejected_display || rejected_close)
                && end.is_some_and(|end| delimiters::is_inline_tex(open, &input[offset..end]));
            let display = display && !inline;
            // Rejected pairs only skip within the lookahead window, so shell `$$` cannot hide a whole answer.
            if (rejected_display || rejected_close) && !inline {
                if let Some(end) = end.filter(|end| !input[offset..*end].trim().is_empty()) {
                    // A later line's opening `$$` stays available to its own equation.
                    if rejected_display
                        && open == "$$"
                        && input[offset..end]
                            .rsplit_once('\n')
                            .is_some_and(|(_, prefix)| prefix.trim().is_empty())
                        && input[end + close.len()..]
                            .chars()
                            .take_while(|ch| *ch != '\n')
                            .any(|ch| !ch.is_whitespace())
                    {
                        continue;
                    }
                    offset = end + close.len();
                }
                continue;
            }
            let Some(end) = end else {
                continue;
            };
            let span = start..end + close.len();
            let formula = &input[offset..end];
            if display {
                offset = span.end;
            }
            if protected.peek().is_some_and(|range| range.start < span.end) {
                continue;
            }
            if !display && formula.contains('\n') {
                continue;
            }
            if open == "$" {
                let next = input[span.end..].chars().next();
                // A word right after the closer means prices (`$5 and $10`), unless the formula holds TeX.
                let glued = next.is_some_and(char::is_alphanumeric) && !formula.contains('\\');
                if formula.ends_with(char::is_whitespace) || glued {
                    continue;
                }
                if is_money_or_variable(formula) {
                    offset = span.end;
                    continue;
                }
            }
            let mode = if !display {
                MathMode::Inline
            } else if containers
                .peek()
                .is_some_and(|range| range.contains(&start))
            {
                MathMode::NestedDisplay
            } else {
                MathMode::Display
            };
            // A multi-line display in a quote carries the quote bars of its inner lines.
            while quotes.next_if(|quote| quote.end <= start).is_some() {}
            let quoted_lines =
                formula.contains('\n') && quotes.peek().is_some_and(|quote| quote.contains(&start));
            let rendered = (formula.len() < MAX_MATH_BYTES && !quoted_lines)
                .then(|| render::render(formula, mode))
                .flatten()
                // Never wrap a spatial layout: too wide, or nested under a list or quote prefix, it stays TeX.
                .filter(|math| {
                    math.required_width.is_none_or(|required| {
                        mode == MathMode::Display && required <= width.saturating_sub(4)
                    })
                })
                .map(|math| math.text);
            offset = span.end;
            // Unrendered math goes back to Markdown, as before math rendering existed.
            let Some(rendered) = rendered else {
                continue;
            };
            result.replace(span, rendered, display);
        }
        result
    }

    fn replace(&mut self, span: Range<usize>, text: String, display: bool) {
        // Dollars are ordinary Markdown text and cannot form an HTML tag.
        self.markdown
            .to_mut()
            .replace_range(span.clone(), &"$".repeat(span.len()));
        self.replacements.push(Replacement {
            span,
            text,
            display,
        });
    }

    fn first_after(&self, start: usize) -> usize {
        self.replacements.partition_point(|r| r.span.end <= start)
    }

    /// Whether a text run of the masked source holds a formula.
    pub(super) fn holds_math(&self, range: &Range<usize>) -> bool {
        self.replacements
            .get(self.first_after(range.start))
            .is_some_and(|r| r.span.start < range.end)
    }

    /// Split a masked text run into its source text and its formulas' renderings.
    pub(super) fn pieces(&self, range: Range<usize>, mut sink: impl FnMut(Piece)) {
        let mut offset = range.start;
        for r in self.replacements[self.first_after(range.start)..]
            .iter()
            .take_while(|r| r.span.end <= range.end)
        {
            if offset < r.span.start {
                sink(Piece::Text(&self.markdown[offset..r.span.start]));
            }
            sink(Piece::Math {
                text: &r.text,
                display: r.display,
            });
            offset = r.span.end;
        }
        if offset < range.end {
            sink(Piece::Text(&self.markdown[offset..range.end]));
        }
    }
}
