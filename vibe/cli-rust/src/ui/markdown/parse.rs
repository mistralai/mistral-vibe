//! Markdown source to styled blocks, driven by the pulldown-cmark event stream.

use pulldown_cmark::{Event, Options, Parser, Tag, TagEnd};
use ratatui::style::{Modifier, Style};

use super::parse_html::{self, HtmlBlock};
use super::parse_list::Lists;
use super::parse_table::TableB;
use super::text::collapse_ws;
use super::{fence, Block, Profile, Sc};
use crate::ui::theme;

pub(super) struct Parsed {
    pub blocks: Vec<Block>,
    /// Link targets; an `Sc`'s link id indexes them.
    pub links: Vec<String>,
    /// Each block's enclosing quotes, outermost first, by id: two blocks share a quote when they share its id.
    pub quotes: Vec<Vec<usize>>,
}

/// Drive the `pulldown-cmark` event stream into styled blocks, lists nesting by depth.
pub fn parse(text: &str) -> Vec<Block> {
    parse_with_links(text, Profile::Assistant).blocks
}

/// Drive the `pulldown-cmark` event stream into styled blocks and links.
pub(super) fn parse_with_links(text: &str, profile: Profile) -> Parsed {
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
        profile,
    };
    for event in Parser::new_ext(text, Options::ENABLE_STRIKETHROUGH | Options::ENABLE_TABLES) {
        b.event(event);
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
    profile: Profile,
}

impl Builder {
    fn style(&self) -> Style {
        *self.styles.last().unwrap()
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
        self.inline_mut()
            .extend(s.chars().map(|c| (c, style, link)));
    }

    fn push_str(&mut self, s: &str) {
        self.push_chars(s, self.style(), self.link);
    }

    /// Append body text, styling bare URLs and emails as links (markdown-it linkify).
    fn push_body(&mut self, s: &str) {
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

    fn event(&mut self, event: Event) {
        match event {
            Event::Start(tag) => self.start(tag),
            Event::End(tag) => self.end(tag),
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
                if !self.html.push(&t) && parse_html::is_line_break(&t) {
                    // A table cell keeps one line: a `<br>` there reads as a space.
                    self.push_str(if self.table.is_some() { " " } else { "\n" });
                }
            }
            Event::SoftBreak => self.push_str(" "),
            Event::HardBreak => self.push_str("\n"),
            Event::Rule => {
                // Like fences, rules lift out of quotes and items.
                self.push_block(Block::Rule);
            }
            _ => {}
        }
    }

    fn start(&mut self, tag: Tag) {
        if matches!(
            tag,
            Tag::Heading { .. }
                | Tag::BlockQuote
                | Tag::CodeBlock(_)
                | Tag::List(_)
                | Tag::Table(_)
        ) {
            self.lists.flush_text(&mut self.inline);
            // A block ends the item's lead, even as its first content: its text is its own.
            self.lists.end_lead();
        }
        match tag {
            Tag::Heading { level, .. } => self
                .styles
                .push(theme::md_heading(super::heading::level(level))),
            Tag::BlockQuote => {
                self.quotes.push(self.quote_ids);
                self.quote_ids += 1;
                self.styles.push(match self.profile {
                    Profile::Assistant => self.style().patch(theme::muted_style()),
                    Profile::Widget => self.style(),
                });
            }
            Tag::CodeBlock(kind) => {
                self.code = Some(String::new());
                self.lang = fence::lang(&kind);
            }
            Tag::List(start) => self.lists.open_list(start),
            Tag::Item => self.lists.open_item(self.quotes.len()),
            Tag::Emphasis => self
                .styles
                .push(self.style().add_modifier(Modifier::ITALIC)),
            Tag::Strong => self.styles.push(self.style().add_modifier(Modifier::BOLD)),
            Tag::Strikethrough => self
                .styles
                .push(self.style().add_modifier(Modifier::CROSSED_OUT)),
            Tag::Link { dest_url, .. } => {
                self.link_saves.push(self.link);
                self.link = Some(self.open_link(dest_url.into_string()));
                self.styles.push(link_style(self.style()));
            }
            Tag::Image { dest_url, .. } => {
                self.link_saves.push(self.link);
                let link = self
                    .link
                    .unwrap_or_else(|| self.open_link(dest_url.into_string()));
                let style = link_style(self.style());
                self.push_chars(super::IMAGE_PREFIX, style, Some(link));
                self.link = Some(link);
                self.styles.push(style);
            }
            Tag::HtmlBlock => self.html.open(),
            Tag::Table(_) => self.table = Some(TableB::default()),
            Tag::TableHead => {
                if let Some(t) = &mut self.table {
                    t.start_head();
                }
            }
            _ => {}
        }
    }

    fn end(&mut self, tag: TagEnd) {
        match tag {
            TagEnd::Heading(level) => {
                let inline = std::mem::take(&mut self.inline);
                self.push_block(Block::Heading(super::heading::level(level), inline));
                self.styles.pop();
            }
            TagEnd::Paragraph => self.flush_paragraph(),
            TagEnd::HtmlBlock => {
                if let Some(html) = self.html.close() {
                    self.push_str(&html);
                    self.flush_paragraph();
                }
            }
            TagEnd::Item => self.lists.close_item(&mut self.inline),
            TagEnd::List(_) => {
                if let Some(list) = self.lists.close_list() {
                    self.push_block(list);
                }
            }
            TagEnd::BlockQuote => {
                if !self.inline.is_empty() {
                    let inline = std::mem::take(&mut self.inline);
                    self.push_block(Block::Quote(inline));
                }
                self.quotes.pop();
                self.styles.pop();
            }
            TagEnd::CodeBlock => {
                if let Some(code) = self.code.take() {
                    let code = code.trim_end_matches('\n');
                    let lang = std::mem::take(&mut self.lang);
                    let lines = fence::lines(code, &lang);
                    self.push_block(Block::Code(lang, lines));
                }
            }
            TagEnd::Emphasis | TagEnd::Strong | TagEnd::Strikethrough => {
                self.styles.pop();
            }
            TagEnd::Link | TagEnd::Image => {
                self.link = self.link_saves.pop().flatten();
                self.styles.pop();
            }
            TagEnd::TableCell => {
                let cell = std::mem::take(&mut self.inline);
                if let Some(t) = &mut self.table {
                    t.end_cell(cell);
                }
            }
            TagEnd::TableHead => {
                if let Some(t) = &mut self.table {
                    t.end_head();
                }
            }
            TagEnd::TableRow => {
                if let Some(t) = &mut self.table {
                    t.end_row();
                }
            }
            TagEnd::Table => {
                if let Some(t) = self.table.take() {
                    self.push_block(t.finish());
                }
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
