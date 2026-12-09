//! Write-only palette refresh; the existing input reader publishes colors from this query only.

use std::io::Write;
use std::sync::{LazyLock, Mutex, PoisonError};
use std::time::{Duration, Instant};

use crate::terminal_probe::{direct_terminal, replace_palette, Palette, PALETTE_QUERY};
use crate::ui::theme::color_system::truecolor;

const TIMEOUT: Duration = Duration::from_millis(500);

#[derive(Default)]
struct Refresh {
    deadline: Option<Instant>,
    colors: Palette,
}

impl Refresh {
    fn begin(&mut self, now: Instant, direct: bool, truecolor: bool) -> bool {
        let waiting_for_slots =
            !self.colors.is_complete() && self.deadline.is_some_and(|end| now < end);
        if !direct || !truecolor || waiting_for_slots {
            return false;
        }
        self.deadline = Some(now + TIMEOUT);
        self.colors = Palette::default();
        true
    }

    fn record(&mut self, now: Instant, report: &[u8]) -> Option<Palette> {
        if now >= self.deadline? {
            self.deadline = None;
            return None;
        }
        // OSC 4 has no request IDs: a fresh reply can supersede a delayed copy of the same slot.
        self.colors.record_report(report).then_some(self.colors)
    }
}

static PENDING: LazyLock<Mutex<Refresh>> = LazyLock::new(Mutex::default);

pub(crate) fn refresh_palette() {
    let mut pending = PENDING.lock().unwrap_or_else(PoisonError::into_inner);
    if !pending.begin(crate::clock::real_now(), direct_terminal(), truecolor()) {
        return;
    }
    replace_palette(Palette::default());
    let mut out = std::io::stdout().lock();
    if out
        .write_all(PALETTE_QUERY)
        .and_then(|()| out.flush())
        .is_err()
    {
        pending.deadline = None;
    }
}

pub(super) fn record(report: &[u8]) {
    let mut pending = PENDING.lock().unwrap_or_else(PoisonError::into_inner);
    if let Some(colors) = pending.record(crate::clock::real_now(), report) {
        replace_palette(colors);
    }
}

#[cfg(test)]
mod tests;
