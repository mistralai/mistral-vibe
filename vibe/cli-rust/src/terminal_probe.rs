//! The startup terminal query: mouse pixel-report support and XTVERSION, in one round trip that DA1 bounds.

/// Device Attributes (DA1), which every terminal answers, so its reply ends the read.
pub const DA1: &[u8] = b"\x1b[c";

/// Ask the terminal once, then hand its reply to mouse pixel reports; it always runs since DA1 bounds it.
pub fn run() {
    #[cfg(unix)]
    {
        if crate::tty_query::in_multiplexer() {
            return;
        }
        let response = crate::tty_query::open().and_then(|mut tty| query(&mut tty));
        crate::terminal_capabilities::record(response.as_deref());
        let Some(response) = response else {
            return;
        };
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

/// The terminal's reply to the pixel-report and XTVERSION queries, read until DA1.
#[cfg(unix)]
pub fn query(tty: &mut std::fs::File) -> Option<Vec<u8>> {
    crate::tty_query::query(tty, &request(), is_answered)
}

/// The bytes the probe sends.
pub fn request() -> Vec<u8> {
    [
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
