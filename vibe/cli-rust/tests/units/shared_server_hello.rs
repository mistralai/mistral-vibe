//! Hello v1 lines, as a client of any build writes and reads them.

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use vibe_rs::shared_server::hello::{
    parse_answer, say_hello, HelloFailure, HelloRequest, Intent, SharedSession,
};

fn sent(request: &HelloRequest) -> Value {
    let line = request.line();
    assert!(line.ends_with('\n') && !line[..line.len() - 1].contains('\n'));
    serde_json::from_str(&line).unwrap()
}

#[test]
fn a_request_is_one_line_and_says_force_only_when_set() {
    let mut stop = HelloRequest::new(Intent::Stop, "");
    assert_eq!(
        sent(&stop),
        json!({"vibeHello": 1, "build": "", "intent": "stop", "clientPid": std::process::id()})
    );
    stop.force = true;
    assert_eq!(sent(&stop)["force"], json!(true));
    assert_eq!(
        sent(&HelloRequest::new(Intent::Status, "3.2.0+r.abc"))["intent"],
        "status"
    );
    assert_eq!(
        sent(&HelloRequest::new(Intent::Connect, "b"))["intent"],
        "connect"
    );
}

#[test]
fn a_status_answer_keeps_unknown_states_and_ignores_unknown_fields() {
    let line = json!({
        "vibeHello": 1, "ok": true, "build": "b", "pid": 5151, "startedAt": 1_700_000_000_000_i64,
        "clients": 2, "later": {"x": 1},
        "sessions": [
            {"id": "s1", "title": null, "cwd": "/w", "state": "working", "held": true},
            {"id": "s2", "title": "T", "cwd": null, "state": "napping", "held": false, "new": 1},
        ],
    });
    let answer = parse_answer(format!("{line}\n").as_bytes()).unwrap();

    assert!(answer.ok);
    assert_eq!(answer.pid, Some(5151));
    assert_eq!(answer.clients, Some(2));
    assert_eq!(answer.started_at, Some(1_700_000_000_000));
    assert_eq!(
        answer.sessions[1],
        SharedSession {
            id: "s2".into(),
            title: Some("T".into()),
            cwd: None,
            state: "napping".into(),
            held: false,
        }
    );
}

#[test]
fn refusals_and_a_stop_read_as_such() {
    let busy = json!({"vibeHello": 1, "ok": false, "error": "busy",
        "sessions": [{"id": "s1", "title": "T", "cwd": "/w", "state": "waiting_for_user", "held": true}]});
    let busy = parse_answer(format!("{busy}\n").as_bytes()).unwrap();
    assert_eq!((busy.ok, busy.error.as_deref()), (false, Some("busy")));
    assert_eq!(busy.sessions[0].id, "s1");

    let refused = parse_answer(
        b"{\"vibeHello\":1,\"ok\":false,\"error\":\"not_allowed\",\"reason\":\"not_vibe_cli\"}\n",
    )
    .unwrap();
    assert_eq!(refused.reason.as_deref(), Some("not_vibe_cli"));

    let stopping =
        parse_answer(b"{\"vibeHello\":1,\"ok\":true,\"stopping\":true,\"sessions\":[]}\n").unwrap();
    assert!(stopping.ok && stopping.stopping);
}

#[test]
fn anything_else_is_no_answer() {
    assert!(matches!(parse_answer(b""), Err(HelloFailure::Closed)));
    assert!(matches!(
        parse_answer(b"{\"vibeHello\":1,\"ok\":true}"),
        Err(HelloFailure::Invalid(_))
    ));
    assert!(matches!(
        parse_answer(b"{\"ok\":true}\n"),
        Err(HelloFailure::Invalid(_))
    ));
    assert!(matches!(
        parse_answer(b"not json\n"),
        Err(HelloFailure::Invalid(_))
    ));
}

#[tokio::test]
async fn saying_hello_sends_one_line_and_keeps_what_follows_the_answer() {
    let (client, server) = tokio::io::duplex(4096);
    let serve = async move {
        let mut server = BufReader::new(server);
        let mut hello = String::new();
        server.read_line(&mut hello).await.unwrap();
        let reply =
            "{\"vibeHello\":1,\"ok\":true,\"build\":\"b\",\"pid\":7}\n{\"jsonrpc\":\"2.0\"}\n";
        server.get_mut().write_all(reply.as_bytes()).await.unwrap();
        hello
    };
    let (said, (answer, mut rest)) = tokio::join!(serve, async {
        say_hello(client, &HelloRequest::new(Intent::Connect, "b"))
            .await
            .unwrap()
    });

    assert_eq!(
        serde_json::from_str::<Value>(&said).unwrap()["intent"],
        "connect"
    );
    assert_eq!((answer.ok, answer.pid), (true, Some(7)));
    let mut following = String::new();
    rest.read_line(&mut following).await.unwrap();
    assert_eq!(following, "{\"jsonrpc\":\"2.0\"}\n");
}

#[tokio::test(start_paused = true)]
async fn a_silent_server_times_out() {
    let (client, _server) = tokio::io::duplex(4096);
    let failure = say_hello(client, &HelloRequest::new(Intent::Status, "")).await;
    assert!(matches!(failure, Err(HelloFailure::TimedOut)));
}
