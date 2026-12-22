//! Markdown tags opening and closing: styles, quotes, lists, links, code blocks and tables.

use pulldown_cmark::{Tag, TagEnd};
use ratatui::style::Modifier;

use super::super::parse_table::TableB;
use super::super::{fence, heading, Block, Profile, IMAGE_PREFIX};
use super::{link_style, Builder};
use crate::ui::theme;

impl Builder {
    fn emphasis(&mut self, modifier: Modifier) {
        let style = self.style().add_modifier(modifier);
        self.styles.push(if self.colors_emphasis() {
            theme::md_emphasis(style)
        } else {
            style
        });
    }

    pub(super) fn start(&mut self, tag: Tag) {
        if matches!(
            tag,
            Tag::Heading { .. }
                | Tag::BlockQuote
                | Tag::CodeBlock(_)
                | Tag::List(_)
                | Tag::Table(_)
        ) {
            self.underline_depth = 0;
            self.lists.flush_text(&mut self.inline);
            // A block ends the item's lead, even as its first content: its text is its own.
            self.lists.end_lead();
        }
        match tag {
            Tag::Heading { level, .. } => {
                self.heading = true;
                self.styles.push(theme::md_heading(heading::level(level)))
            }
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
            Tag::Emphasis => self.emphasis(Modifier::ITALIC),
            Tag::Strong => self.emphasis(Modifier::BOLD),
            Tag::Strikethrough => self.emphasis(Modifier::CROSSED_OUT),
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
                self.push_chars(IMAGE_PREFIX, style, Some(link));
                self.link = Some(link);
                self.styles.push(style);
            }
            Tag::HtmlBlock => self.html.open(),
            Tag::Table(alignments) => self.table = Some(TableB::new(alignments)),
            Tag::TableHead => {
                if let Some(t) = &mut self.table {
                    t.start_head();
                }
                self.heading = true;
                self.styles
                    .push(self.style().patch(theme::md_table_header()));
            }
            _ => {}
        }
    }

    pub(super) fn end(&mut self, tag: TagEnd) {
        if matches!(
            tag,
            TagEnd::Paragraph | TagEnd::Item | TagEnd::Heading(_) | TagEnd::TableCell
        ) {
            self.underline_depth = 0;
        }
        match tag {
            TagEnd::Heading(level) => {
                let inline = std::mem::take(&mut self.inline);
                self.push_block(Block::Heading(heading::level(level), inline));
                self.styles.pop();
                self.heading = false;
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
                self.heading = false;
                self.styles.pop();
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
}
