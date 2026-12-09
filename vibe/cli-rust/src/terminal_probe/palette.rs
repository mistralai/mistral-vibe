//! The four ANSI colors used by the copy animation, published one probe at a time.

use std::sync::{Mutex, PoisonError};

pub const PALETTE_QUERY: &[u8] =
    b"\x1b]4;0;?\x1b\\\x1b]4;4;?\x1b\\\x1b]4;6;?\x1b\\\x1b]4;12;?\x1b\\";
const SLOTS: [usize; 4] = [0, 4, 6, 12];

#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub struct Palette([Option<[u8; 3]>; SLOTS.len()]);

impl Palette {
    pub fn color(&self, index: usize) -> Option<[u8; 3]> {
        self.0[slot(index)?]
    }

    pub fn is_complete(&self) -> bool {
        self.0.iter().all(Option::is_some)
    }

    /// Record one already-terminated OSC payload (e.g. `4;6;rgb:0/c/c`, without framing).
    pub fn record_report(&mut self, payload: &[u8]) -> bool {
        let Some((index, rgb)) = std::str::from_utf8(payload)
            .ok()
            .and_then(|s| s.strip_prefix("4;")?.split_once(';'))
        else {
            return false;
        };
        if !index.bytes().all(|b| b.is_ascii_digit()) {
            return false;
        }
        let Some(pos) = index.parse().ok().and_then(slot) else {
            return false;
        };
        let Some(color) = crate::theme_detection::parse_rgb(rgb.as_bytes()) else {
            return false;
        };
        self.0[pos] = Some(color);
        true
    }

    /// Parse a startup reply without installing it in the process cache.
    pub fn from_response(response: &[u8]) -> Self {
        let mut palette = Self::default();
        for payload in crate::theme_detection::osc_payloads(response) {
            palette.record_report(payload);
        }
        palette
    }
}

fn slot(index: usize) -> Option<usize> {
    SLOTS.iter().position(|&slot| slot == index)
}

static PALETTE: Mutex<Palette> = Mutex::new(Palette([None; SLOTS.len()]));

/// Take one snapshot when resolving several colors for the same frame.
pub fn palette() -> Palette {
    *PALETTE.lock().unwrap_or_else(PoisonError::into_inner)
}

pub fn palette_color(index: usize) -> Option<[u8; 3]> {
    palette().color(index)
}

/// Publish a single probe; missing slots never inherit colors from an earlier probe.
pub fn replace_palette(snapshot: Palette) {
    *PALETTE.lock().unwrap_or_else(PoisonError::into_inner) = snapshot;
}
