//! A details pane's scroll over the text it last showed: a loop's instructions, a setting's description, a hook's details.

#[derive(Debug, Default)]
pub struct PaneScroll {
    /// What it shows; another item starts at the top.
    pub shown: Option<String>,
    pub scroll: usize,
    /// The text's lines and how many fit, as last rendered.
    pub lines: usize,
    pub visible: usize,
}

impl PaneScroll {
    /// Scroll by `amount` lines, stopping at either end.
    pub fn scroll_by(&mut self, down: bool, amount: usize) {
        let target = match down {
            true => self.scroll.saturating_add(amount),
            false => self.scroll.saturating_sub(amount),
        };
        self.scroll_to(target);
    }

    /// Scroll to `position`, stopping at the last line.
    pub fn scroll_to(&mut self, position: usize) {
        self.scroll = position.min(self.lines.saturating_sub(self.visible));
    }

    /// Show `item` in `lines` rows, `visible` at a time; returns the clamped offset and whether the item changed.
    pub fn show(&mut self, item: &str, lines: usize, visible: usize) -> (usize, bool) {
        let changed = self.shown.as_deref() != Some(item);
        if changed {
            self.shown = Some(item.to_owned());
            self.scroll = 0;
        }
        self.lines = lines;
        self.visible = visible;
        self.scroll_to(self.scroll);
        (self.scroll, changed)
    }
}
