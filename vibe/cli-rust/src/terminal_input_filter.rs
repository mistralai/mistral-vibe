//! Filters terminal reports that Crossterm otherwise exposes as key presses.

use std::time::{Duration, Instant};

use crossterm::event::{Event, KeyCode, KeyEvent, KeyEventKind, KeyModifiers};

const MAX_REPORT_EVENTS: usize = 64;
const PARTIAL_REPORT_TIMEOUT: Duration = Duration::from_millis(500);

#[derive(Default)]
pub struct TerminalInputFilter {
    pending_events: usize,
    discarding_palette: bool,
    payload: String,
    started: Option<Instant>,
    program_status_reply: bool,
}

impl TerminalInputFilter {
    pub fn push(&mut self, event: Event) -> Vec<Event> {
        self.push_with_palette(event, |_| {})
    }

    pub fn push_with_palette(&mut self, event: Event, report: impl FnOnce(&[u8])) -> Vec<Event> {
        if is_osc_start(&event) {
            self.clear();
            self.pending_events = 1;
            self.payload.push(']');
            self.started = Some(crate::clock::real_now());
            return Vec::new();
        }
        if self.pending_events == 0 {
            return vec![event];
        }

        if !is_matching_key(&event) {
            return match event {
                Event::Key(_) => Vec::new(),
                event => vec![event],
            };
        }

        if is_osc_terminator(&event) {
            // OSC 7501 revision 0.3: the reply starts with ?, future fields are ignored.
            self.program_status_reply |= self.payload.starts_with("]7501;?");
            if !self.discarding_palette
                && palette_rgb(&self.payload)
                    .and_then(crate::theme_detection::parse_rgb)
                    .is_some()
            {
                report(&self.payload.as_bytes()[1..]);
            }
            // Report or not, the buffered bytes are terminal noise, never input.
            self.clear();
            return Vec::new();
        }

        let Some(character) = plain_character(&event) else {
            // A real key (an arrow, Enter, …) interrupts the report: drop the
            // report bytes and deliver the user's key. Replaying the report
            // as input would type its payload into the composer and the
            // user's key would join the junk batch.
            self.clear();
            return vec![event];
        };
        let at_limit = self.pending_events + 1 >= MAX_REPORT_EVENTS;
        if self.discarding_palette || (at_limit && self.payload.starts_with("]7501;?")) {
            return Vec::new();
        }
        self.payload.push(character);
        if at_limit || !is_partial_report(&self.payload) {
            if palette_rgb(&self.payload).is_some() {
                // After the full palette header, even malformed text belongs to the terminal.
                self.discarding_palette = true;
                return Vec::new();
            }
            // Before a report is recognized, the diverging character may be the user's own.
            self.clear();
            return vec![event];
        }
        self.pending_events += 1;
        Vec::new()
    }

    pub fn flush_expired(&mut self, now: Instant) -> Vec<Event> {
        if self
            .started
            .is_some_and(|started| now.duration_since(started) >= PARTIAL_REPORT_TIMEOUT)
        {
            // An unfinished report is terminal noise; it never becomes input.
            self.clear();
        }
        Vec::new()
    }

    pub fn take_program_status_reply(&mut self) -> bool {
        std::mem::take(&mut self.program_status_reply)
    }

    fn clear(&mut self) {
        self.pending_events = 0;
        self.discarding_palette = false;
        self.payload.clear();
        self.started = None;
    }
}

fn is_matching_key(event: &Event) -> bool {
    matches!(
        event,
        Event::Key(KeyEvent {
            kind: KeyEventKind::Press | KeyEventKind::Repeat,
            ..
        })
    )
}

fn is_osc_start(event: &Event) -> bool {
    matches!(
        event,
        Event::Key(KeyEvent {
            code: KeyCode::Char(']'),
            modifiers,
            kind: KeyEventKind::Press | KeyEventKind::Repeat,
            ..
        }) if *modifiers == KeyModifiers::ALT
    )
}

fn is_osc_terminator(event: &Event) -> bool {
    matches!(
        event,
        Event::Key(KeyEvent {
            code: KeyCode::Char('g'),
            modifiers,
            kind: KeyEventKind::Press | KeyEventKind::Repeat,
            ..
        }) if *modifiers == KeyModifiers::CONTROL
    ) || matches!(
        event,
        Event::Key(KeyEvent {
            code: KeyCode::Char('\\'),
            modifiers,
            kind: KeyEventKind::Press | KeyEventKind::Repeat,
            ..
        }) if *modifiers == KeyModifiers::ALT
    )
}

fn plain_character(event: &Event) -> Option<char> {
    let Event::Key(key) = event else {
        return None;
    };
    if key.kind == KeyEventKind::Release || !(key.modifiers - KeyModifiers::SHIFT).is_empty() {
        return None;
    }
    match key.code {
        KeyCode::Char(character) => Some(character),
        _ => None,
    }
}

fn palette_rgb(payload: &str) -> Option<&[u8]> {
    let (_, rgb) = payload.strip_prefix("]4;")?.split_once(';')?;
    rgb.starts_with("rgb:").then_some(rgb.as_bytes())
}

fn is_partial_report(payload: &str) -> bool {
    let reply = "]7501;?";
    if reply.starts_with(payload) || payload.starts_with(reply) {
        return true;
    }
    // OSC 4 has an extra palette index before the same `;rgb:` payload as OSC 11.
    let Some(payload) = payload
        .strip_prefix("]4;")
        .or_else(|| payload.strip_prefix(']'))
    else {
        return false;
    };
    let digit_count = payload.chars().take_while(char::is_ascii_digit).count();
    if digit_count == 0 || digit_count > 3 {
        return payload.is_empty();
    }
    if digit_count == payload.len() {
        return true;
    }
    let expected = b";rgb:";
    let remainder = &payload.as_bytes()[digit_count..];
    let shared = remainder.len().min(expected.len());
    if remainder[..shared] != expected[..shared] {
        return false;
    }
    if remainder.len() <= expected.len() {
        return true;
    }
    let color = &remainder[expected.len()..];
    !color.is_empty()
        && color
            .iter()
            .all(|byte| byte.is_ascii_hexdigit() || *byte == b'/')
}
