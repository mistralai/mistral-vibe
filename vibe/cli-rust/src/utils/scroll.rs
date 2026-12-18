//! Pure scroll arithmetic: clamp the scroll-up offset, resolve the viewport top, and scroll a pane.

/// Resolved view: clamped `scroll`, the top line to render from, and whether content overflows.
pub struct ScrollView {
    pub scroll: u16,
    pub position: u16,
    pub overflow: bool,
}

/// Fraction of the remaining distance covered per animation frame (ease-out).
const SCROLL_EASE: f32 = 0.3;

/// Advance `current` one animation step toward `target`, easing out with a
/// one-line floor so the glide always finishes. Returns the next scroll offset.
pub fn ease_scroll(current: u16, target: u16) -> u16 {
    if current == target {
        return target;
    }
    let dist = current.abs_diff(target);
    let step = ((dist as f32 * SCROLL_EASE).round() as u16).clamp(1, dist);
    if current < target {
        current + step
    } else {
        current - step
    }
}

/// While scrolled up or `dragging`, absorb the rows `growth` added below the viewport into the
/// scroll-up offsets, a held top's `pin` included, so the viewport keeps showing the same lines.
pub fn absorb_growth(
    scroll: &mut u16,
    target: &mut u16,
    pin: &mut Option<u16>,
    growth: i64,
    dragging: bool,
) {
    if *target == 0 && !dragging {
        return;
    }
    let delta = growth.clamp(i16::MIN.into(), i16::MAX.into()) as i16;
    *target = target.saturating_add_signed(delta);
    *scroll = scroll.saturating_add_signed(delta);
    *pin = pin.map(|held| held.saturating_add_signed(delta));
}

/// While older history is `paging` in, keep `target` on the top (`max_scroll`). `pin` holds the
/// last frame's top; a target below it means something scrolled down, which releases the pin.
/// A fitting transcript's top is 0, which no target goes below: `View::to_bottom` and a downward
/// `scroll_chat` release it explicitly.
pub fn hold_top(pin: &mut Option<u16>, target: &mut u16, max_scroll: u16, paging: bool) {
    let Some(held) = *pin else {
        return;
    };
    if *target < held {
        *pin = None;
        return;
    }
    *target = max_scroll;
    *pin = paging.then_some(max_scroll);
}

/// A toggled entry held steady through the relayout its toggle causes.
#[derive(Clone, Debug, PartialEq)]
pub struct ScrollAnchor {
    /// Transcript index of the entry whose top stays put.
    pub index: usize,
    /// Its top row relative to the viewport top in the last frame; negative when cut off.
    pub row: i32,
    /// Its height in the last frame.
    pub height: u16,
    /// Viewport row its header lands on when the header had scrolled out above.
    pub landing: u16,
    /// Rows the pinned prompt covered at the top: a header under them counts as scrolled out.
    pub inset: u16,
    /// The clicked toggle key; `None` for the Ctrl+O bulk toggle.
    pub key: Option<String>,
    /// Whether the toggle expanded `key`, so its block scrolls into view.
    pub reveal: bool,
}

/// Ctrl+O anchor: the first entry below the pinned prompt's `inset` rows; none while following the newest content.
pub fn bulk_toggle_anchor(
    target: u16,
    rows: &[(usize, i32, u16)],
    inset: u16,
) -> Option<ScrollAnchor> {
    let inset = i32::from(inset);
    let &(index, row, height) = rows
        .iter()
        .find(|(_, top, height)| top + i32::from(*height) > inset)
        .filter(|_| target != 0)?;
    Some(ScrollAnchor {
        index,
        row,
        height,
        landing: inset as u16,
        inset: inset as u16,
        key: None,
        reveal: false,
    })
}

/// Viewport row for the anchored entry's top once `height` tall; its header sits `header` rows below.
pub fn anchored_row(anchor: &ScrollAnchor, header: u16, height: u16) -> i32 {
    let header_hidden = anchor.row + i32::from(header) < i32::from(anchor.inset);
    if header_hidden && height != anchor.height {
        return i32::from(anchor.landing) - i32::from(header);
    }
    anchor.row
}

/// Advance viewport top line `position` just enough to show rows `[top, bottom)`, keeping `top` in view.
pub fn reveal(position: i32, viewport: u16, top: u16, bottom: u16) -> i32 {
    let overflow = i32::from(bottom) - (position + i32::from(viewport));
    position + overflow.min(i32::from(top) - position).max(0)
}

/// Scroll-up offset that puts document line `position` at the viewport top, clamped.
pub fn offset_at(total: u16, viewport: u16, position: i32) -> u16 {
    let max_scroll = total.saturating_sub(viewport);
    max_scroll - position.clamp(0, i32::from(max_scroll)) as u16
}

/// Given total content height, viewport height, and the requested scroll-up
/// offset (lines lifted off the bottom), clamp it and resolve the top line.
pub fn scroll_view(total: u16, viewport: u16, scroll: u16) -> ScrollView {
    if total <= viewport {
        return ScrollView {
            scroll: 0,
            position: 0,
            overflow: false,
        };
    }
    let max_scroll = total - viewport;
    let scroll = scroll.min(max_scroll);
    ScrollView {
        scroll,
        position: max_scroll - scroll,
        overflow: true,
    }
}

/// A pane's scroll over the lines it last rendered, from its top line.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq)]
pub struct ScrollPane {
    pub scroll: usize,
    /// The content's lines and how many of them fit, as last rendered.
    pub lines: usize,
    pub visible: usize,
}

impl ScrollPane {
    /// Record what the pane rendered, keeping the scroll within it.
    pub fn fit(&mut self, lines: usize, visible: usize) {
        self.lines = lines;
        self.visible = visible;
        self.scroll_to(self.scroll);
    }

    /// Scroll by `amount` lines, stopping at either end.
    pub fn scroll_by(&mut self, down: bool, amount: usize) {
        let target = match down {
            true => self.scroll.saturating_add(amount),
            false => self.scroll.saturating_sub(amount),
        };
        self.scroll_to(target);
    }

    /// Put line `line` at the top, as far as the content reaches.
    pub fn scroll_to(&mut self, line: usize) {
        self.scroll = line.min(self.lines.saturating_sub(self.visible));
    }

    /// Scroll by the lines the pane shows, stopping at either end.
    pub fn page(&mut self, down: bool) {
        self.scroll_by(down, self.visible.max(1));
    }
}
