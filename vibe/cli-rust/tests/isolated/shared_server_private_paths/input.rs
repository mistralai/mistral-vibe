//! Drive the real TUI while the shared server withholds hello and initialize.

use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::{UnixListener, UnixStream};

use serde_json::{json, Value};
use vibe_rs::shared_server::{rendezvous_for, resolved_vibe_home};

use super::{Machine, Run, BUILD, WAIT};

fn connect(machine: &Machine) -> (Run, BufReader<UnixStream>) {
    let home = resolved_vibe_home().unwrap();
    let address = rendezvous_for(BUILD, &home, &unsafe { libc::geteuid() }.to_string());
    let listener = UnixListener::bind(address.socket()).unwrap();
    let mut command = machine.command(&[]);
    command.env(
        "VISUAL",
        "sh -c 'echo EDITOROPEN; read -r answer; echo EDITORCLOSED'",
    );
    let run = Run::start(command, None);
    listener.set_nonblocking(true).unwrap();
    let mut accepted = None;
    run.wait_until("a shared connection", || match listener.accept() {
        Ok((socket, _)) => {
            accepted = Some(socket);
            true
        }
        Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => false,
        Err(error) => panic!("accept: {error}"),
    });
    let socket = accepted.unwrap();
    socket.set_nonblocking(false).unwrap();
    socket.set_read_timeout(Some(WAIT)).unwrap();
    let mut server = BufReader::new(socket);
    assert_eq!(read(&mut server)["intent"], "connect");
    (run, server)
}

fn read(server: &mut BufReader<UnixStream>) -> Value {
    let mut line = String::new();
    server.read_line(&mut line).unwrap();
    serde_json::from_str(&line).unwrap()
}

fn paste(run: &mut Run, text: &str) {
    write!(run.input, "\x1b[200~{text}\x1b[201~").unwrap();
    run.wait_until(text, || run.screen().contains(text));
}

#[test]
fn edits_before_hello_and_initialize_reach_the_session_once_in_order() {
    let machine = Machine::new(false);
    let (mut run, mut server) = connect(&machine);
    paste(&mut run, "firstx");
    run.input.write_all(b"\x7f\r").unwrap();
    paste(&mut run, "DROP");
    run.input.write_all(b"\x03").unwrap();
    writeln!(server.get_mut(), "{}", json!({"vibeHello": 1, "ok": true})).unwrap();
    let mut request = read(&mut server);
    assert_eq!(request["method"], "initialize");
    paste(&mut run, "second");
    run.input.write_all(b"\r").unwrap();
    paste(&mut run, "NEXT");

    let fixture: Value = serde_json::from_str(include_str!(
        "../../../../../client-e2e/fixtures/fixture.json"
    ))
    .unwrap();
    let mut submitted = Vec::new();
    let mut prepared = Vec::new();
    for _ in 0..100 {
        let method = request["method"].as_str().unwrap();
        if method == "workspace/prompt/prepare" {
            prepared.push(request["params"]["message"].clone());
        }
        if method == "session/turn/enqueue" {
            submitted.push(request["params"]["entries"][0]["content"][0]["text"].clone());
            if submitted.len() == 2 {
                run.input.write_all(b"\x03\x04\x04").unwrap();
            }
        }
        if let Some(id) = request.get("id") {
            let mut result = fixture["handshake"][method].clone();
            if method == "workspace/prompt/prepare" {
                result["prompt"]["promptText"] = request["params"]["message"].clone();
            }
            let reply = json!({"jsonrpc": "2.0", "id": id, "result": result});
            writeln!(server.get_mut(), "{reply}").unwrap();
        }
        if method == "session/stop" {
            assert_eq!(prepared, ["first", "second"]);
            assert_eq!(submitted, prepared);
            assert!(machine.starts().is_empty());
            return;
        }
        request = read(&mut server);
    }
    panic!("session did not stop");
}

#[test]
fn quitting_during_hello_closes_the_connection_without_falling_back() {
    let machine = Machine::new(false);
    let (mut run, mut server) = connect(&machine);
    paste(&mut run, "DROP");
    run.input.write_all(b"\x03\x03\x03").unwrap();
    assert!(server.fill_buf().unwrap().is_empty());
    let deadline = std::time::Instant::now() + WAIT;
    while run.child.try_wait().unwrap().is_none() {
        assert!(
            std::time::Instant::now() < deadline,
            "CLI did not quit: {}",
            run.screen()
        );
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    assert!(run.child.try_wait().unwrap().unwrap().success());
    assert!(machine.starts().is_empty());
}

#[test]
fn hello_progresses_while_the_external_editor_owns_the_terminal() {
    let machine = Machine::new(false);
    let (mut run, mut server) = connect(&machine);
    run.input.write_all(b"\x07").unwrap();
    run.wait_until("editor", || run.screen().contains("EDITOROPEN"));
    writeln!(server.get_mut(), "{}", json!({"vibeHello": 1, "ok": true})).unwrap();
    assert_eq!(read(&mut server)["method"], "initialize");
    run.input.write_all(b"\r").unwrap();
    run.wait_until("TUI resume", || {
        run.screen()
            .split_once("EDITORCLOSED")
            .is_some_and(|(_, after)| after.contains("\x1b[?2004h"))
    });
    paste(&mut run, "AFTER");
}
