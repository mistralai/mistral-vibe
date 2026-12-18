use tokio::sync::mpsc;

use super::{Frames, TAIL_KEEP};
use crate::server::Pending;

fn large_frame(len: usize) -> Vec<u8> {
    let mut frame = format!(r#"{{"text":"{}"}}"#, "x".repeat(len)).into_bytes();
    frame.push(b'\n');
    frame
}

#[test]
fn a_drained_large_frame_gives_its_capacity_back() {
    let (writer, _written) = mpsc::unbounded_channel();
    let pending = Pending::default();
    let mut frames = Frames::default();
    let mut bytes = large_frame(4 * 1024 * 1024);
    bytes.extend_from_slice(br#"{"next":"#);

    let mut out = Vec::new();
    for chunk in bytes.chunks(16384) {
        out.extend(frames.push(chunk, &pending, &writer));
    }

    assert_eq!(out.len(), 1);
    assert!(frames.tail.capacity() <= TAIL_KEEP);
    assert_eq!(frames.tail, br#"{"next":"#);
    assert_eq!(frames.push(b"1}\n", &pending, &writer), [r#"{"next":1}"#]);
}

#[test]
fn a_large_frame_still_filling_keeps_its_buffer() {
    let (writer, _written) = mpsc::unbounded_channel();
    let pending = Pending::default();
    let mut frames = Frames::default();
    let bytes = large_frame(1024 * 1024);
    let (head, rest) = bytes.split_at(bytes.len() / 2);

    assert!(frames.push(head, &pending, &writer).is_empty());
    assert_eq!(frames.tail.len(), head.len());
    assert_eq!(frames.push(rest, &pending, &writer).len(), 1);
    assert!(frames.tail.capacity() <= TAIL_KEEP);
}
