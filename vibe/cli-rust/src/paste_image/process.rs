//! Bounded runs of the clipboard helper tools.

use std::io::{Read, Seek};
use std::process::{Child, Command, Stdio};
use std::time::Duration;

/// How a clipboard tool run ended.
pub enum Ran {
    /// The tool cannot be started: not installed, or not runnable (WSL without interop).
    Missing,
    /// It failed, timed out, or its output could not be read.
    Failed,
    Output(Vec<u8>),
}

/// Run `command` with `stdout`, true when it exits successfully within `timeout`.
#[cfg(target_os = "macos")]
pub fn run_with_timeout(command: &mut Command, stdout: Stdio, timeout: Duration) -> bool {
    crate::child_env::strip_std_command(command);
    match command
        .stdin(Stdio::null())
        .stdout(stdout)
        .stderr(Stdio::null())
        .spawn()
    {
        Ok(child) => wait(child, timeout),
        Err(_) => false,
    }
}

/// Run `command` and return its stdout, read through a file so a large image cannot fill a pipe.
pub fn capture(command: &mut Command, timeout: Duration) -> Ran {
    crate::child_env::strip_std_command(command);
    let Some((mut output, stdout)) = tempfile::tempfile()
        .ok()
        .and_then(|file| Some((file.try_clone().ok()?, file)))
    else {
        return Ran::Failed;
    };
    let spawned = command
        .stdin(Stdio::null())
        .stdout(Stdio::from(stdout))
        .stderr(Stdio::null())
        .spawn();
    let Ok(child) = spawned else {
        return Ran::Missing;
    };
    if !wait(child, timeout) {
        return Ran::Failed;
    }
    let mut bytes = Vec::new();
    match output
        .rewind()
        .and_then(|()| output.read_to_end(&mut bytes))
    {
        Ok(_) => Ran::Output(bytes),
        Err(_) => Ran::Failed,
    }
}

fn wait(mut child: Child, timeout: Duration) -> bool {
    let deadline = crate::clock::real_now() + timeout;
    loop {
        match child.try_wait() {
            Ok(Some(status)) => return status.success(),
            Ok(None) if crate::clock::real_now() < deadline => {
                std::thread::sleep(Duration::from_millis(10))
            }
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return false;
            }
        }
    }
}
