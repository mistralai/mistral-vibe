//! One first parse that finds what math and bare-link masking must leave alone.

use pulldown_cmark::{Event, Options, Parser, Tag};
use std::ops::Range;

/// Source spans from a first Markdown parse, each list sorted by start.
pub(super) struct Spans {
    /// Code, HTML, explicit links and images, and link reference definitions: kept as written.
    pub(super) verbatim: Vec<Range<usize>>,
    /// Lists and block quotes.
    pub(super) containers: Vec<Range<usize>>,
    pub(super) quotes: Vec<Range<usize>>,
}

impl Spans {
    pub(super) fn scan(text: &str, options: Options) -> Self {
        let parser = Parser::new_ext(text, options);
        let mut verbatim: Vec<_> = parser
            .reference_definitions()
            .iter()
            .map(|(_, def)| def.span.clone())
            .collect();
        let mut containers = Vec::new();
        let mut quotes = Vec::new();
        for (event, range) in parser.into_offset_iter() {
            if matches!(event, Event::Start(Tag::List(_) | Tag::BlockQuote)) {
                containers.push(range.clone());
            }
            if matches!(event, Event::Start(Tag::BlockQuote)) {
                quotes.push(range.clone());
            }
            if matches!(
                event,
                Event::Code(_)
                    | Event::Html(_)
                    | Event::InlineHtml(_)
                    | Event::Start(Tag::CodeBlock(_) | Tag::Link { .. } | Tag::Image { .. })
            ) {
                verbatim.push(range);
            }
        }
        for spans in [&mut verbatim, &mut containers, &mut quotes] {
            spans.sort_unstable_by_key(|range| range.start);
        }
        Self {
            verbatim,
            containers,
            quotes,
        }
    }
}
