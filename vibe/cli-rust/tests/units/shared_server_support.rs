//! A registry and fake shared app servers in a temporary directory, for `vibe status` and `vibe stop`.

use std::fs::File;
use std::os::fd::AsRawFd;
use std::path::{Path, PathBuf};

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::net::UnixListener;
use vibe_rs::shared_server::registry::Host;
use vibe_rs::shared_server::status::Scope;

pub struct Fixture {
    pub dir: tempfile::TempDir,
    pub scope: Scope,
}

impl Fixture {
    pub fn new() -> Self {
        let dir = tempfile::tempdir().unwrap();
        let registry = dir.path().join("app-servers");
        std::fs::create_dir(&registry).unwrap();
        let scope = Scope {
            registry,
            host: host(),
            build: String::new(),
        };
        Self { dir, scope }
    }

    pub fn endpoint(&self, name: &str) -> PathBuf {
        self.dir.path().join(format!("{name}.sock"))
    }

    /// A shared server's registration, its lock held until the returned file is dropped.
    pub fn register(&self, name: &str, pid: u32, started_at: i64) -> File {
        let registration = json!({
            "process_id": pid, "port": 1, "token": "t", "role": "cli-shared", "build": "3.2.0+r.abc",
            "endpoint": self.endpoint(name), "startedAt": started_at, "host": "h",
            "machineId": "M", "bootId": "B",
        });
        self.write(name, &registration)
    }

    pub fn write(&self, name: &str, registration: &Value) -> File {
        std::fs::write(
            self.scope.registry.join(format!("{name}.json")),
            registration.to_string(),
        )
        .unwrap();
        hold_lock(&self.scope.registry.join(format!("{name}.lock")))
    }

    pub fn listen(&self, name: &str) -> UnixListener {
        UnixListener::bind(self.endpoint(name)).unwrap()
    }
}

pub fn host() -> Host {
    Host {
        machine_id: "M".into(),
        boot_id: "B".into(),
    }
}

/// The file at `path`, under an exclusive OS lock until it is dropped.
pub fn hold_lock(path: &Path) -> File {
    let file = File::create(path).unwrap();
    // SAFETY: `file` is open.
    assert_eq!(
        unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) },
        0
    );
    file
}

/// Answer each connection's hello with the next of `answers`, then drop `lock` as an exiting
/// server releases it; the hellos heard.
pub async fn answer_each(listener: UnixListener, answers: Vec<Value>, lock: File) -> Vec<Value> {
    let mut heard = Vec::new();
    for answer in answers {
        let (stream, _) = listener.accept().await.unwrap();
        let mut stream = BufReader::new(stream);
        let mut line = String::new();
        stream.read_line(&mut line).await.unwrap();
        heard.push(serde_json::from_str(&line).unwrap());
        let reply = format!("{answer}\n");
        stream.get_mut().write_all(reply.as_bytes()).await.unwrap();
    }
    drop(lock);
    heard
}

pub fn session(id: &str, state: &str) -> Value {
    json!({"id": id, "title": format!("Title {id}"), "cwd": "/work", "state": state, "held": true})
}
