use tokio::io::AsyncWriteExt;

use super::{Line, LineReader, TAIL_SHRINK_THRESHOLD};

#[tokio::test]
async fn shrinks_tail_capacity_after_draining_large_frame() {
    let payload = vec![b'x'; 256 * 1024];
    let mut stream = payload.clone();
    stream.push(b'\n');
    stream.extend_from_slice(b"small\n");

    let mut reader = LineReader::new(stream.as_slice(), 1024 * 1024);

    match reader.next().await {
        Some(Line::Frame(frame)) => assert_eq!(frame.len(), payload.len()),
        _ => panic!("expected large frame"),
    }
    match reader.next().await {
        Some(Line::Frame(frame)) => assert_eq!(frame, b"small"),
        _ => panic!("expected small frame"),
    }
    assert!(
        reader.tail.capacity() <= TAIL_SHRINK_THRESHOLD,
        "tail capacity {} should shrink below {}",
        reader.tail.capacity(),
        TAIL_SHRINK_THRESHOLD
    );
    assert!(reader.next().await.is_none());
}

#[tokio::test]
async fn shrinks_tail_capacity_after_single_large_frame() {
    let payload = vec![b'a'; 256 * 1024];
    let mut stream = payload.clone();
    stream.push(b'\n');

    let mut reader = LineReader::new(stream.as_slice(), 1024 * 1024);

    match reader.next().await {
        Some(Line::Frame(frame)) => assert_eq!(frame.len(), payload.len()),
        _ => panic!("expected large frame"),
    }
    assert!(
        reader.tail.capacity() <= TAIL_SHRINK_THRESHOLD,
        "tail capacity {} should shrink below {}",
        reader.tail.capacity(),
        TAIL_SHRINK_THRESHOLD
    );
}

#[tokio::test]
async fn shrinks_tail_capacity_after_oversized_frame() {
    let mut stream = vec![b'z'; 256 * 1024];
    stream.push(b'\n');

    let mut reader = LineReader::new(stream.as_slice(), 128 * 1024);

    match reader.next().await {
        Some(Line::Oversized(prefix)) => assert_eq!(prefix.len(), 256),
        _ => panic!("expected oversized frame"),
    }
    assert!(
        reader.tail.capacity() <= TAIL_SHRINK_THRESHOLD,
        "tail capacity {} should shrink below {}",
        reader.tail.capacity(),
        TAIL_SHRINK_THRESHOLD
    );
}

#[tokio::test]
async fn preserves_partial_frame_after_large_frame_and_shrinks_after_drain() {
    let (mut writer, stream) = tokio::io::duplex(512 * 1024);
    let payload = vec![b'q'; 256 * 1024];
    let mut first_chunk = payload.clone();
    first_chunk.push(b'\n');
    first_chunk.extend_from_slice(b"part1");

    writer.write_all(&first_chunk).await.unwrap();

    let mut reader = LineReader::new(stream, 1024 * 1024);
    match reader.next().await {
        Some(Line::Frame(frame)) => assert_eq!(frame.len(), payload.len()),
        _ => panic!("expected large frame"),
    }
    assert_eq!(reader.tail.as_slice(), b"part1");

    writer.write_all(b"part2\n").await.unwrap();
    drop(writer);

    match reader.next().await {
        Some(Line::Frame(frame)) => assert_eq!(frame, b"part1part2"),
        _ => panic!("expected second frame"),
    }
    assert!(
        reader.tail.capacity() <= TAIL_SHRINK_THRESHOLD,
        "tail capacity {} should shrink below {}",
        reader.tail.capacity(),
        TAIL_SHRINK_THRESHOLD
    );
    assert!(reader.next().await.is_none());
}
