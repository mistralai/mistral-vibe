//! Markdown source to styled blocks, driven by the pulldown-cmark event stream.

use pulldown_cmark::{Event, Options, Parser};
use ratatui::style::{Modifier, Style};
use std::cell::OnceCell;

use super::math::{MathMarkdown, Piece};
use super::parse_html::{self, HtmlBlock};
use super::parse_list::Lists;
use super::parse_table::TableB;
use super::spans::Spans;
use super::text::collapse_ws;
use super::{Block, Profile, Sc};
use crate::ui::theme;

#[path = "parse_tags.rs"]
mod tags;

pub(super) struct Parsed {
    pub blocks: Vec<Block>,
    /// Link targets; an `Sc`'s link id indexes them.
    pub links: Vec<String>,
    /// Each block's enclosing quotes, outermost first, by id: two blocks share a quote when they share its id.
    pub quotes: Vec<Vec<usize>>,
}

/// Drive the `pulldown-cmark` event stream into styled blocks, lists nesting by depth.
pub fn parse(text: &str) -> Vec<Block> {
    parse_with_links(text, Profile::Assistant, Some(usize::MAX)).blocks
}

/// Drive the `pulldown-cmark` event stream into styled blocks and links.
/// `answer_width` enables answer styling and sets the room for formulas.
pub(super) fn parse_with_links(
    text: &str,
    profile: Profile,
    answer_width: Option<usize>,
) -> Parsed {
    let base = Style::default().fg(theme::foreground());
    let mut b = Builder {
        blocks: Vec::new(),
        inline: Vec::new(),
        styles: vec![base],
        lists: Lists::default(),
        quotes: Vec::new(),
        quote_ids: 0,
        block_quotes: Vec::new(),
        link: None,
        link_saves: Vec::new(),
        links: Vec::new(),
        code: None,
        lang: String::new(),
        table: None,
        html: HtmlBlock::default(),
        answer: answer_width.is_some(),
        underline_depth: 0,
        heading: false,
        profile,
        display_break: false,
    };
    let mut options = Options::ENABLE_STRIKETHROUGH | Options::ENABLE_TABLES;
    if b.answer {
        options |= Options::ENABLE_TASKLISTS;
    }
    let spans = OnceCell::new();
    let spans = || spans.get_or_init(|| Spans::scan(text, options));
    let mut math = MathMarkdown::new(text, answer_width, spans);
    // After math, so a formula's text, masked as a `$` run by then, is never touched.
    if let Some(protected) = super::autolink::protect(&math.markdown, || &spans().verbatim) {
        math.markdown = protected.into();
    }
    for (event, range) in Parser::new_ext(&math.markdown, options).into_offset_iter() {
        match event {
            Event::Text(_) if math.holds_math(&range) => math.pieces(range, |piece| b.piece(piece)),
            event => b.event(event),
        }
    }
    Parsed {
        blocks: b.blocks,
        links: b.links,
        quotes: b.block_quotes,
    }
}

struct Builder {
    blocks: Vec<Block>,
    inline: Vec<Sc>,
    styles: Vec<Style>,
    lists: Lists,
    /// The open quotes' ids, outermost first.
    quotes: Vec<usize>,
    /// Quotes opened so far: the next quote's id.
    quote_ids: usize,
    /// The open quotes of each block in `blocks`.
    block_quotes: Vec<Vec<usize>>,
    /// The open explicit link's index in `links`; autolinking must not run inside it.
    link: Option<usize>,
    /// Saved `link` values for an open link or image, restored at its end; later spans win.
    link_saves: Vec<Option<usize>>,
    links: Vec<String>,
    code: Option<String>,
    /// The fence's language, empty for indented blocks and bare fences.
    lang: String,
    table: Option<TableB>,
    html: HtmlBlock,
    answer: bool,
    underline_depth: usize,
    /// Inside a heading or table header: emphasis keeps the header's color.
    heading: bool,
    profile: Profile,
    /// A display formula just ended: the next soft break starts a new line.
    display_break: bool,
}

impl Builder {
    fn style(&self) -> Style {
        *self.styles.last().unwrap()
    }

    /// Whether emphasis takes its answer color: not in a link, which keeps the link color, nor in a heading.
    fn colors_emphasis(&self) -> bool {
        self.answer && self.link.is_none() && !self.heading
    }

    /// The inline buffer to append text to: the innermost open item's lead, else the scratch (tables, later item paragraphs).
    fn inline_mut(&mut self) -> &mut Vec<Sc> {
        if self.table.is_some() {
            return &mut self.inline;
        }
        match self.lists.lead() {
            Some(lead) => lead,
            None => &mut self.inline,
        }
    }

    /// Route a finished block to the innermost open item, else the top level; inside a quote, behind its bars.
    fn push_block(&mut self, block: Block) {
        let depth = self
            .quotes
            .len()
            .saturating_sub(self.lists.item_quote_depth().unwrap_or(0));
        let block = super::parse_list::quoted(block, depth);
        if let Some(block) = self.lists.child(block, &mut self.inline) {
            self.blocks.push(block);
            self.block_quotes.push(self.quotes.clone());
        }
    }

    fn open_link(&mut self, target: String) -> usize {
        self.links.push(target);
        self.links.len() - 1
    }

    fn push_chars(&mut self, s: &str, style: Style, link: Option<usize>) {
        let style = if self.underline_depth > 0 {
            style.add_modifier(Modifier::UNDERLINED)
        } else {
            style
        };
        self.inline_mut()
            .extend(s.chars().map(|c| (c, style, link)));
    }

    fn push_str(&mut self, s: &str) {
        let mut style = self.style();
        if self.underline_depth > 0 && self.colors_emphasis() {
            style = theme::md_emphasis(style);
        }
        self.push_chars(s, style, self.link);
    }

    /// Append body text, styling bare URLs and emails as links (markdown-it linkify).
    fn push_body(&mut self, s: &str) {
        let s = &super::autolink::restore(s);
        if self.link.is_some() {
            self.push_str(s);
            return;
        }
        for (run, href) in super::autolink::split(s) {
            match href {
                None => self.push_str(run),
                Some(href) => {
                    let link = Some(self.open_link(href));
                    self.push_chars(run, link_style(self.style()), link);
                }
            }
        }
    }

    fn piece(&mut self, piece: Piece) {
        match piece {
            Piece::Text(text) => self.event(Event::Text(text.into())),
            Piece::Math {
                text,
                display: false,
            } => self.push_str(text),
            Piece::Math {
                text,
                display: true,
            } => {
                let inline = self.inline_mut();
                while inline.last().is_some_and(|(c, ..)| *c == ' ') {
                    inline.pop();
                }
                if !inline.is_empty() {
                    self.push_str("\n");
                }
                self.push_str(text);
                self.display_break = true;
            }
        }
    }

    fn event(&mut self, event: Event) {
        let display_break = std::mem::take(&mut self.display_break);
        match event {
            Event::Start(tag) => self.start(tag),
            Event::End(tag) => self.end(tag),
            Event::TaskListMarker(checked) => self.lists.task(checked),
            Event::Text(t) => {
                if let Some(code) = &mut self.code {
                    code.push_str(&t);
                } else if !self.html.push(&t) {
                    self.push_body(&collapse_ws(&t));
                }
            }
            Event::Code(t) => {
                let style = match self.profile {
                    // Chat overrides `.code_inline` to $success + bold.
                    Profile::Assistant => self
                        .style()
                        .fg(theme::md_code_inline())
                        .add_modifier(Modifier::BOLD),
                    // The widget default: no bold, warning-washed fg over a bg.
                    Profile::Widget => {
                        let (fg, bg) = theme::md_widget_code_inline();
                        self.style().fg(fg).bg(bg)
                    }
                };
                self.push_chars(&t, style, self.link);
            }
            // Outside an HTML block, `Html` is an inline tag split across lines.
            Event::Html(t) | Event::InlineHtml(t) => {
                if self.html.push(&t) {
                    return;
                }
                if self.answer && parse_html::is_underline_open(&t) {
                    self.underline_depth += 1;
                } else if self.answer && parse_html::is_underline_close(&t) {
                    self.underline_depth = self.underline_depth.saturating_sub(1);
                } else if parse_html::is_line_break(&t) {
                    // A table cell keeps one line: a `<br>` there reads as a space.
                    self.push_str(if self.table.is_some() { " " } else { "\n" });
                }
            }
            Event::SoftBreak => self.push_str(if display_break { "\n" } else { " " }),
            Event::HardBreak => self.push_str("\n"),
            Event::Rule => {
                // Like fences, rules lift out of quotes and items.
                self.push_block(Block::Rule);
            }
            _ => {}
        }
    }

    /// End of a paragraph: an item's first one stays its lead; the rest become blocks.
    fn flush_paragraph(&mut self) {
        if self.code.is_some() {
            return;
        }
        if self.lists.end_lead() {
            return;
        }
        let inline = std::mem::take(&mut self.inline);
        if inline.is_empty() {
            return;
        }
        if self.quotes.len() > self.lists.item_quote_depth().unwrap_or(0) {
            self.push_block(Block::Quote(inline));
        } else {
            self.push_block(Block::Paragraph(inline));
        }
    }
}

fn link_style(style: Style) -> Style {
    style
        .fg(theme::md_link())
        .add_modifier(Modifier::UNDERLINED)
}
