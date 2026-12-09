//! The startup terminal probe: palette, pixel reports and XTVERSION in a single DA1-bounded query.

use vibe_rs::terminal_capabilities::{from_response, read, xtversion, Capabilities};
use vibe_rs::terminal_probe::{is_answered, request, Palette, DA1};

#[test]
fn the_palette_queries_precede_the_final_device_attributes_barrier() {
    let request = request();
    let queries: Vec<_> = request
        .strip_suffix(DA1)
        .expect("DA1 must be last")
        .split(|&byte| byte == 0x1b)
        .filter_map(|part| part.strip_prefix(b"]4;"))
        .collect();
    assert_eq!(queries, [&b"0;?"[..], b"4;?", b"6;?", b"12;?"]);
}

#[test]
fn incomplete_palette_frames_cannot_borrow_another_reports_terminator() {
    for suffix in [&b""[..], b"\x1b", b"\x1b[?62c", b"\x1b]11;rgb:f/f/f\x07"] {
        let bytes = [&b"\x1b]4;4;rgb:f/e/d"[..], suffix].concat();
        assert_eq!(Palette::from_response(&bytes), Palette::default());
    }
    let palette = Palette::from_response(b"\x1b]4;4;rgb:f/e/d\x1b]4;6;rgb:0/ff/800\x1b\\");
    assert_eq!(palette.color(4), None);
    assert_eq!(palette.color(6), Some([0, 255, 128]));
    assert!(!palette.is_complete());
}

#[test]
fn malformed_or_unrequested_reports_do_not_replace_good_colors() {
    let mut palette = Palette::default();
    assert!(palette.record_report(b"4;12;rgb:f/8/0"));
    let good = palette;
    for payload in [
        &b"4;15;rgb:f/8/0"[..],
        b"4;+0;rgb:f/8/0",
        b"4;12;?",
        b"11;rgb:f/f/f",
        b"4;12;rgb:0/0",
        b"4;12;rgb:0/0/0/0",
        b"4;12;rgb:+1/0/0",
        b"4;12;rgb:fffff/0/0",
        b"4;12;rgb:ff/zz/00",
        b"4;12;rgb:\xff/0/f",
    ] {
        assert!(!palette.record_report(payload), "{payload:?}");
        assert_eq!(palette, good);
    }
    assert_eq!(palette.color(12), Some([255, 136, 0]));
    assert_eq!(palette.color(usize::MAX), None);
}

#[test]
fn the_probe_waits_for_the_device_attributes_reply() {
    assert!(!is_answered(b""));
    assert!(!is_answered(b"\x1b[?1016;1$y"));
    assert!(is_answered(b"\x1b[?1016;1$y\x1b[?62;22c"));
    assert!(is_answered(b"\x1b[?1;2c"));
}

#[test]
fn xtversion_replies_are_read() {
    assert_eq!(
        xtversion(b"\x1bP>|ghostty 1.1.3\x1b\\\x1b[?62c"),
        Some("ghostty 1.1.3".into())
    );
    assert_eq!(xtversion(b"\x1b[?62c"), None);
}

#[test]
fn the_probe_status_tells_a_silent_terminal_from_an_unqueried_one() {
    assert_eq!(read(b"\x1b[?62;22c").status, "answered");
    assert_eq!(read(b"\x1b[?1016;2$y").status, "unanswered");
    assert_eq!(from_response(None).status, "not_queried");
    assert_eq!(Capabilities::default().status, "skipped");
}

#[cfg(unix)]
mod unix {
    use std::fs::File;
    use std::io::{Read, Write};
    use std::os::fd::FromRawFd;
    use std::thread;
    use std::time::{Duration, Instant};

    use vibe_rs::mouse::pixels::reported_cell;
    use vibe_rs::terminal_capabilities::read;
    use vibe_rs::terminal_probe::{query, request, Palette};

    fn pty() -> (File, File) {
        let mut master = 0;
        let mut slave = 0;
        assert_eq!(
            unsafe {
                libc::openpty(
                    &mut master,
                    &mut slave,
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                    std::ptr::null_mut(),
                )
            },
            0
        );
        unsafe { (File::from_raw_fd(master), File::from_raw_fd(slave)) }
    }

    fn probe_with_reply(reply: &'static [u8]) -> Vec<u8> {
        let (master, mut slave) = pty();
        let mut responder = master.try_clone().unwrap();
        let thread = thread::spawn(move || {
            let mut sent = vec![0; request().len()];
            responder.read_exact(&mut sent).unwrap();
            assert_eq!(sent, request());
            responder.write_all(reply).unwrap();
        });
        let response = query(&mut slave).unwrap();
        thread.join().unwrap();
        response
    }

    #[test]
    fn a_terminal_recognizing_mode_1016_reports_its_cell_size() {
        let response = probe_with_reply(b"\x1b[?1016;2$y\x1b[6;36;17t\x1b[?62;22c");
        assert_eq!(reported_cell(&response), Some((17, 36)));
    }

    #[test]
    fn a_terminal_without_a_cell_size_reply_keeps_cell_reports() {
        let response = probe_with_reply(b"\x1b[?1016;2$y\x1b[?62;22c");
        assert_eq!(reported_cell(&response), None);
    }

    #[test]
    fn da1_finishes_the_probe_without_waiting_for_optional_palette_reports() {
        let start = vibe_rs::clock::real_now();
        let response = probe_with_reply(b"\x1b[?62;22c");
        assert!(vibe_rs::clock::real_now() - start < Duration::from_millis(400));
        assert_eq!(reported_cell(&response), None);
        assert_eq!(Palette::from_response(&response), Palette::default());
    }

    #[test]
    fn input_queued_before_startup_is_left_for_the_tui() {
        let (mut master, mut slave) = pty();
        master.write_all(b"paste\n").unwrap();
        let mut echo = [0; 7];
        master.read_exact(&mut echo).unwrap();
        assert_eq!(&echo, b"paste\r\n");
        assert!(query(&mut slave).is_none());
        let mut input = [0; 6];
        slave.read_exact(&mut input).unwrap();
        assert_eq!(&input, b"paste\n");
    }

    #[test]
    fn a_terminal_that_never_sends_device_attributes_ends_the_probe_at_the_timeout() {
        let (master, mut slave) = pty();
        let mut responder = master.try_clone().unwrap();
        let thread = thread::spawn(move || {
            let mut sent = vec![0; request().len()];
            responder.read_exact(&mut sent).unwrap();
            responder.write_all(b"\x1b[?1016;2$y").unwrap();
        });
        let started = Instant::now();
        let response = query(&mut slave).unwrap();
        let waited = started.elapsed();
        thread.join().unwrap();
        assert_eq!(response, b"\x1b[?1016;2$y");
        assert_eq!(read(&response).status, "unanswered");
        assert!(
            waited >= Duration::from_millis(400),
            "returned after {waited:?}"
        );
        assert!(waited < Duration::from_secs(5), "returned after {waited:?}");
    }

    #[test]
    fn palette_xtversion_and_pixel_replies_come_back_together() {
        let response = probe_with_reply(
            concat!(
                "\x1b]4;12;rgb:5c/9f/FF\x07\x1b[?1016;2$y\x1b[6;36;17t",
                "\x1b]4;6;rgb:2a2a/a1a1/b3b3\x1b\\\x1bP>|kitty(0.35.2)\x1b\\",
                "\x1b]4;0;rgb:0/1/2\x07\x1b]4;4;rgb:000/800/fff\x1b\\\x1b[?62;22c",
            )
            .as_bytes(),
        );
        let palette = Palette::from_response(&response);
        assert!(palette.is_complete());
        assert_eq!(palette.color(12), Some([0x5c, 0x9f, 0xff]));
        assert_eq!(palette.color(6), Some([0x2a, 0xa1, 0xb3]));
        assert_eq!(palette.color(0), Some([0, 17, 34]));
        assert_eq!(palette.color(4), Some([0, 128, 255]));
        assert_eq!(reported_cell(&response), Some((17, 36)));
        let capabilities = read(&response);
        assert_eq!(capabilities.status, "answered");
        assert_eq!(capabilities.version.as_deref(), Some("kitty(0.35.2)"));
        assert_eq!(capabilities.mouse_pixel_reports, Some(true));
    }
}
