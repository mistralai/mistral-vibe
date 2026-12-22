//! List, item and quote nesting from the pulldown-cmark event stream: an item's first paragraph is its lead, later content its children in source order.

use super::{Block, Item, Sc};

/// An open list or item on the nesting stack.
enum Frame {
    List {
        start: Option<u64>,
        items: Vec<Item>,
    },
    Item {
        checked: Option<bool>,
        inline: Vec<Sc>,
        children: Vec<Block>,
        /// The lead paragraph ended or a child block opened: later text becomes child paragraphs.
        led: bool,
        /// The blockquote depth the item opened at; deeper text is a quote inside it.
        quote_depth: usize,
    },
}

/// The open lists and items, innermost last.
#[derive(Default)]
pub(super) struct Lists(Vec<Frame>);

impl Lists {
    pub fn open_list(&mut self, start: Option<u64>) {
        self.0.push(Frame::List {
            start,
            items: Vec::new(),
        });
    }

    pub fn open_item(&mut self, quote_depth: usize) {
        self.0.push(Frame::Item {
            checked: None,
            inline: Vec::new(),
            children: Vec::new(),
            led: false,
            quote_depth,
        });
    }

    pub fn task(&mut self, done: bool) {
        if let Some(Frame::Item { checked, .. }) = self.0.last_mut() {
            *checked = Some(done);
        }
    }

    /// The blockquote depth the innermost open item opened at, when an item is innermost.
    pub fn item_quote_depth(&self) -> Option<usize> {
        match self.0.last() {
            Some(Frame::Item { quote_depth, .. }) => Some(*quote_depth),
            _ => None,
        }
    }

    /// The innermost open item's lead, while its first paragraph is still open.
    pub fn lead(&mut self) -> Option<&mut Vec<Sc>> {
        match self.0.last_mut() {
            Some(Frame::Item {
                inline, led: false, ..
            }) => Some(inline),
            _ => None,
        }
    }

    /// End the innermost item's lead paragraph; false when there is none to end.
    pub fn end_lead(&mut self) -> bool {
        match self.0.last_mut() {
            Some(Frame::Item { led, .. }) if !*led => {
                *led = true;
                true
            }
            _ => false,
        }
    }

    /// Add `block` to the innermost open item after the `text` waiting before it; outside an item, hand it back.
    pub fn child(&mut self, block: Block, text: &mut Vec<Sc>) -> Option<Block> {
        self.flush_text(text);
        match self.0.last_mut() {
            Some(Frame::Item { children, led, .. }) => {
                *led = true;
                children.push(block);
                None
            }
            _ => Some(block),
        }
    }

    /// Text an item holds after its lead, not yet closed by a paragraph end (tight items), as a child paragraph.
    pub fn flush_text(&mut self, text: &mut Vec<Sc>) {
        if let Some(Frame::Item {
            children,
            led: true,
            ..
        }) = self.0.last_mut()
        {
            if !text.is_empty() {
                children.push(Block::Paragraph(std::mem::take(text)));
            }
        }
    }

    pub fn close_item(&mut self, text: &mut Vec<Sc>) {
        self.flush_text(text);
        if let Some(Frame::Item {
            checked,
            inline,
            children,
            ..
        }) = self.0.pop()
        {
            if let Some(Frame::List { items, .. }) = self.0.last_mut() {
                items.push(Item {
                    checked,
                    inline,
                    children,
                });
            }
        }
    }

    pub fn close_list(&mut self) -> Option<Block> {
        match self.0.pop() {
            Some(Frame::List { start, items }) => Some(Block::List { start, items }),
            _ => None,
        }
    }
}

/// `block` behind `depth` quote levels (counted from its container): a quote paragraph draws one bar itself; a rule lifts out and a table keeps its cell geometry unshifted.
pub(super) fn quoted(block: Block, depth: usize) -> Block {
    match block {
        Block::Rule | Block::Table { .. } => block,
        Block::Quote(_) if depth > 1 => Block::Quoted(depth - 1, Box::new(block)),
        Block::Quote(_) => block,
        _ if depth > 0 => Block::Quoted(depth, Box::new(block)),
        _ => block,
    }
}
