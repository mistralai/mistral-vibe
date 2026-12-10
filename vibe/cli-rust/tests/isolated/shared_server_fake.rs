//! A fake shared app server: P2's election (lock, exit 75), refusals (exit 78) and hello v1, run as a helper test.

use std::io::{BufRead, BufReader, Write};
use std::os::unix::io::AsRawFd;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde_json::{json, Value};
use vibe_rs::server::Launch;
use vibe_rs::shared_server::{rendezvous_for, resolved_vibe_home};

/// What the fake does: `serve`, `slow_start`, `refuse`, `refuse_silent`, `hang`, `mismatch`,
/// `drain_once`, `drain_always`, `init_error`.
pub const MODE_ENV: &str = "FAKE_SHARED_MODE";
const LIFETIME: Duration = Duration::from_secs(40);
/// Longer than the hello timeout, between accepting and answering.
pub const SLOW_START: Duration = Duration::from_secs(6);

/// The fake behind `sh`, which turns the server's `--shared --build B --run-dir D` into variables.
pub fn launch(helper: &str) -> Launch {
    let exe = std::env::current_exe()
        .unwrap()
        .to_string_lossy()
        .into_owned();
    let script = format!(
        "FAKE_BUILD=\"$3\" FAKE_RUN_DIR=\"$5\" exec \"$0\" --ignored --exact {helper} --nocapture"
    );
    Launch {
        program: "/bin/sh".into(),
        args: vec!["-c".into(), script, exe],
        cwd: None,
    }
}

/// The pids of every fake started under `vibe_home`, in start order.
pub fn started(vibe_home: &Path) -> Vec<i32> {
    std::fs::read_to_string(vibe_home.join("fake-starts"))
        .unwrap_or_default()
        .lines()
        .filter_map(|line| line.parse().ok())
        .collect()
}

/// Kill every fake still alive: they outlive the CLI that started them by design.
pub fn kill_all(vibe_home: &Path) {
    for pid in started(vibe_home) {
        // SAFETY: pids this test's fakes recorded themselves.
        unsafe { libc::kill(pid, libc::SIGKILL) };
    }
}

pub fn alive(pid: i32) -> bool {
    // SAFETY: signal 0 only checks the pid.
    unsafe { libc::kill(pid, 0) == 0 }
}

fn mode() -> String {
    std::env::var(MODE_ENV).unwrap_or_else(|_| "serve".into())
}

/// The helper's body: what a `vibe-app-server --shared` does, minus everything else.
pub fn serve() {
    let build = std::env::var("FAKE_BUILD").unwrap();
    let run_dir = PathBuf::from(std::env::var("FAKE_RUN_DIR").unwrap());
    let vibe_home = resolved_vibe_home().unwrap();
    // SAFETY: no preconditions.
    let euid = unsafe { libc::geteuid() };
    let rendezvous = rendezvous_for(&build, &vibe_home, &euid.to_string());
    assert_eq!(
        rendezvous.run_dir, run_dir,
        "client and server agree on the run dir"
    );
    let pid = std::process::id();
    append(&vibe_home.join("fake-starts"), &format!("{pid}\n"));
    match mode().as_str() {
        "refuse" => {
            let logs = vibe_home.join("logs/app-server");
            std::fs::create_dir_all(&logs).unwrap();
            let log = logs.join(format!(
                "{}-{pid}.stderr.log",
                vibe_rs::shared_server::spawn::safe_build(&build)
            ));
            std::fs::write(log, "starting\nError: Run directory refused by the fake\n").unwrap();
            std::process::exit(78);
        }
        "refuse_silent" => std::process::exit(78),
        _ => {}
    }
    let lock = std::fs::File::create(run_dir.join(format!("{}.lock", rendezvous.key))).unwrap();
    // SAFETY: a descriptor this process owns.
    if unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        std::process::exit(75);
    }
    let socket = run_dir.join(format!("{}.sock", rendezvous.key));
    let _ = std::fs::remove_file(&socket);
    let listener = UnixListener::bind(&socket).unwrap();
    // P2's server accepts as soon as it listens, but answers only once its services are up.
    let serving_at = std::time::Instant::now()
        + if mode() == "slow_start" {
            SLOW_START
        } else {
            Duration::ZERO
        };
    std::thread::spawn(|| {
        std::thread::sleep(LIFETIME);
        std::process::exit(0);
    });
    for stream in listener.incoming().flatten() {
        let vibe_home = vibe_home.clone();
        let socket = socket.clone();
        std::thread::spawn(move || {
            std::thread::sleep(serving_at.saturating_duration_since(std::time::Instant::now()));
            answer(stream, &vibe_home, &socket)
        });
    }
    drop(lock);
}

fn answer(stream: UnixStream, vibe_home: &Path, socket: &Path) {
    let mut writer = stream.try_clone().unwrap();
    let mut lines = BufReader::new(stream).lines();
    let Some(Ok(hello)) = lines.next() else {
        return;
    };
    let hello: Value = serde_json::from_str(&hello).unwrap();
    let mode = mode();
    match (mode.as_str(), hello["intent"].as_str()) {
        ("hang", _) => {
            std::thread::sleep(LIFETIME);
            return;
        }
        ("mismatch", _) => {
            return line(
                &mut writer,
                json!({"vibeHello": 1, "ok": false, "error": "build_mismatch", "build": "other"}),
            );
        }
        (_, Some("status")) => {
            let sessions = json!([{"id": "s", "state": "working"}, {"id": "t", "state": "idle"}]);
            return line(
                &mut writer,
                json!({"vibeHello": 1, "ok": true, "sessions": sessions}),
            );
        }
        ("drain_always", _) => {
            line(
                &mut writer,
                json!({"vibeHello": 1, "ok": true, "pid": std::process::id()}),
            );
            let _ = std::fs::remove_file(socket);
            std::process::exit(0);
        }
        ("drain_once", _) if !vibe_home.join("drained").exists() => {
            std::fs::write(vibe_home.join("drained"), "").unwrap();
            line(
                &mut writer,
                json!({"vibeHello": 1, "ok": true, "pid": std::process::id()}),
            );
            let _ = std::fs::remove_file(socket);
            std::process::exit(0);
        }
        _ => line(
            &mut writer,
            json!({"vibeHello": 1, "ok": true, "pid": std::process::id()}),
        ),
    }
    for request in lines.map_while(Result::ok) {
        let request: Value = serde_json::from_str(&request).unwrap();
        let Some(id) = request.get("id").cloned() else {
            continue;
        };
        if request["method"] == "initialize" {
            std::fs::write(
                vibe_home.join("initialize.json"),
                request["params"].to_string(),
            )
            .unwrap();
            if mode == "init_error" {
                let error =
                    json!({"code": -32602, "message": "environment: extra fields not permitted"});
                line(
                    &mut writer,
                    json!({"jsonrpc": "2.0", "id": id, "error": error}),
                );
                continue;
            }
            let result = json!({"serverInfo": {"name": "fake", "version": "0"}, "processId": std::process::id()});
            line(
                &mut writer,
                json!({"jsonrpc": "2.0", "id": id, "result": result}),
            );
            continue;
        }
        line(
            &mut writer,
            json!({"jsonrpc": "2.0", "id": id, "result": {}}),
        );
    }
    // The client hung up.
    append(&vibe_home.join("fake-closed"), "closed\n");
}

fn line(writer: &mut UnixStream, value: Value) {
    let _ = writeln!(writer, "{value}");
}

fn append(path: &Path, text: &str) {
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .unwrap();
    file.write_all(text.as_bytes()).unwrap();
}
