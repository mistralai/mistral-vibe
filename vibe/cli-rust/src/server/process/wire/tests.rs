//! A hung-up shared-server stream: reads end and writes fail.

use tokio::io::{AsyncReadExt, AsyncWriteExt};

use super::CloseOnShutdown;

#[tokio::test]
async fn after_its_shutdown_a_stream_reads_eof_and_refuses_writes() {
    let (client_side, mut server_side) = tokio::io::duplex(1024);
    let mut stream = CloseOnShutdown::new(client_side);
    stream.shutdown().await.unwrap();

    let mut buf = [0u8; 8];
    assert_eq!(stream.read(&mut buf).await.unwrap(), 0);
    let error = stream.write(b"late").await.unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::BrokenPipe);
    assert_eq!(
        server_side.read(&mut buf).await.unwrap(),
        0,
        "the peer sees the hang-up"
    );
}
