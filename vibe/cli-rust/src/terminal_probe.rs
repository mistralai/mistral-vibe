//! The startup query for palette colors, mouse pixel reports and XTVERSION in one DA1-bounded round trip.

mod palette;

pub use palette::{palette, palette_color, replace_palette, Palette, PALETTE_QUERY};

/// Device Attributes (DA1), which every terminal answers, so its reply ends the read.
pub const DA1: &[u8] = b"\x1b[c";

/// Whether this process can receive OSC replies directly from a Unix terminal.
pub(crate) fn direct_terminal() -> bool {
    #[cfg(unix)]
    {
        !crate::tty_query::in_multiplexer()
    }
    #[cfg(not(unix))]
    {
        false
    }
}

/// Ask once before the input reader starts, even if the current theme does not need the palette.
pub fn run() {
    #[cfg(unix)]
    {
        if !direct_terminal() {
            return;
        }
        let response = crate::tty_query::open().and_then(|mut tty| query(&mut tty));
        crate::terminal_capabilities::record(response.as_deref());
        let Some(response) = response else {
            return;
        };
        replace_palette(Palette::from_response(&response));
        crate::mouse::pixels::record(&response);
    }
}

/// Discard input left at exit; the DA1 reply comes after every report the terminal sent before capture ended.
#[cfg_attr(not(unix), allow(unused_variables))]
pub fn drain(await_reply: bool) {
    #[cfg(unix)]
    {
        let Some(mut tty) = crate::tty_query::open() else {
            return;
        };
        // A panic already left raw mode, where the reply cannot be read.
        let answered = crate::terminal_capabilities::probed().answered();
        let barrier = (await_reply && answered && !std::thread::panicking()).then_some(DA1);
        crate::tty_query::drain(&mut tty, barrier, is_answered);
    }
}

/// The startup replies, read until DA1.
#[cfg(unix)]
pub fn query(tty: &mut std::fs::File) -> Option<Vec<u8>> {
    crate::tty_query::query(tty, &request(), is_answered)
}

/// The bytes the probe sends.
pub fn request() -> Vec<u8> {
    [
        PALETTE_QUERY,
        crate::mouse::pixels::QUERY,
        crate::terminal_capabilities::QUERY,
        DA1,
    ]
    .concat()
}

/// The DA1 reply (`CSI ? … c`) arrived: the replies before it came first.
pub fn is_answered(response: &[u8]) -> bool {
    response
        .rsplit(|byte| *byte == 0x1b)
        .next()
        .is_some_and(|last| last.starts_with(b"[?") && last.ends_with(b"c"))
}
