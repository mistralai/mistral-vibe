//! Runs that keep a private app server, on the real binary in a terminal, with every shared gate
//! holding and a shared server already listening: a script or a setup run never attaches to the
//! user's server nor starts one (VIBE-6431; "Who uses it" in ADR 0023's protocol reference).

#![cfg(unix)]

use std::fs::File;
use std::io::{Read, Write};
use std::os::fd::{AsRawFd, FromRawFd};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::UnixListener;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::{Duration, Instant};

use vibe_rs::shared_server::{rendezvous_for, resolved_vibe_home, run_dir};

mod input;

const BUILD: &str = "3.2.0+r.feedfacecafe";
/// The reason the refusing backend gives; one word, so it reads whole on the screen.
const REFUSAL: &str = "refused-by-the-test-backend";
const WAIT: Duration = Duration::from_secs(15);

/// A Vibe home whose shared endpoint is ready, with a fake app server for every start.
struct Machine {
    home: tempfile::TempDir,
    /// Connections the listening shared server accepted.
    attached: Arc<AtomicUsize>,
}

impl Machine {
    /// `listening`: a shared server already runs, as when another terminal opened `vibe`.
    fn new(listening: bool) -> Self {
        // Short, under `/tmp`: the socket path stays under the limit, in `$VIBE_HOME/run`.
        let home = tempfile::Builder::new()
            .prefix("vp")
            .tempdir_in("/tmp")
            .unwrap();
        // This process computes the rendezvous the CLI will: same home, build and user.
        std::env::set_var("VIBE_HOME", home.path());
        let vibe_home = resolved_vibe_home().unwrap();
        // SAFETY: no preconditions.
        let euid = unsafe { libc::geteuid() };
        let rendezvous = rendezvous_for(BUILD, &vibe_home, &euid.to_string());
        run_dir::prepare(&rendezvous.run_dir, &vibe_home, euid).unwrap();
        let attached = Arc::new(AtomicUsize::new(0));
        if listening {
            let listener = UnixListener::bind(rendezvous.socket()).unwrap();
            let attached = attached.clone();
            thread::spawn(move || {
                for stream in listener.incoming() {
                    attached.fetch_add(1, Ordering::SeqCst);
                    drop(stream);
                }
            });
        }
        // Every app server start lands here: its arguments, one line per start. Under
        // `--shared` it refuses with exit 78 and a reason in its stderr log, as P2's server does.
        let backend = home.path().join("backend");
        std::fs::write(
            &backend,
            format!(
                "#!/bin/sh\n\
                 printf '%s\\n' \"$*\" >> \"$VIBE_HOME/starts\"\n\
                 case \" $* \" in *\" --shared \"*)\n\
                   mkdir -p \"$VIBE_HOME/logs/app-server\"\n\
                   echo {REFUSAL} > \"$VIBE_HOME/logs/app-server/{BUILD}-$$.stderr.log\"\n\
                   exit 78;;\n\
                 esac\n\
                 exec cat >/dev/null\n"
            ),
        )
        .unwrap();
        std::fs::set_permissions(&backend, std::fs::Permissions::from_mode(0o700)).unwrap();
        Self { home, attached }
    }

    fn path(&self) -> &Path {
        self.home.path()
    }

    fn starts(&self) -> Vec<String> {
        std::fs::read_to_string(self.path().join("starts"))
            .unwrap_or_default()
            .lines()
            .map(str::to_owned)
            .collect()
    }

    fn attached(&self) -> usize {
        self.attached.load(Ordering::SeqCst)
    }

    /// `vibe-rs args` in a terminal, with every shared gate holding: the flag on, the
    /// launcher's build, a terminal on stdin and stdout, no `CI` and no override.
    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_vibe-rs"));
        command
            .args(args)
            .current_dir(self.path())
            .env("VIBE_HOME", self.path())
            .env("VIBE_EXPERIMENTAL_SHARED_APP_SERVER", "1")
            .env("VIBE_APP_SERVER_BUILD", BUILD)
            .env("VIBE_APP_SERVER_BIN", self.path().join("backend"))
            .env("MISTRAL_API_KEY", "private-paths-fake-key")
            .env("VIBE_TEST_DISABLE_KEYRING", "1")
            .env("TERM", "xterm-256color")
            .env_remove("CI")
            .env_remove("VIBE_APP_SERVER_CMD")
            .env_remove("VIBE_APP_SERVER_CWD")
            .env_remove("VIBE_REPLAY_BIN")
            .env_remove("VIBE_REPLAY_FIXTURE")
            .env_remove("VIBE_EXTERNAL_HARNESS")
            .env_remove("VIBE_ACTIVE_MODEL")
            .env_remove("SENTRY_DSN");
        command
    }
}

/// A CLI on a terminal: its output drains on a thread so it never blocks on a full terminal.
struct Run {
    child: Child,
    input: File,
    screen: Arc<Mutex<Vec<u8>>>,
}

impl Run {
    /// Start `command` with the terminal on stdout and stderr, and on stdin unless `stdin` is set.
    fn start(mut command: Command, stdin: Option<Stdio>) -> Self {
        let (mut master, mut slave) = (-1, -1);
        let mut size = libc::winsize {
            ws_row: 30,
            ws_col: 120,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        // SAFETY: out-pointers to locals.
        let opened = unsafe {
            libc::openpty(
                &mut master,
                &mut slave,
                std::ptr::null_mut(),
                std::ptr::null_mut(),
                &raw mut size,
            )
        };
        assert_eq!(opened, 0);
        // SAFETY: descriptors openpty just returned, owned from here on.
        let (master, slave) = unsafe { (File::from_raw_fd(master), File::from_raw_fd(slave)) };
        // SAFETY: a descriptor this process owns.
        unsafe { libc::fcntl(master.as_raw_fd(), libc::F_SETFD, libc::FD_CLOEXEC) };
        command
            .stdin(stdin.unwrap_or_else(|| Stdio::from(slave.try_clone().unwrap())))
            .stdout(Stdio::from(slave.try_clone().unwrap()))
            .stderr(Stdio::from(slave));
        // SAFETY: setsid and ioctl are async-signal-safe. The terminal on stdout becomes the
        // controlling one, so a piped stdin still leaves `/dev/tty` to the CLI.
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() == -1 || libc::ioctl(1, libc::TIOCSCTTY as _, 0) == -1 {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let child = command.spawn().unwrap();
        let screen = Arc::new(Mutex::new(Vec::new()));
        let sink = screen.clone();
        let input = master.try_clone().unwrap();
        thread::spawn(move || {
            let mut master = master;
            let mut buffer = [0; 8192];
            while let Ok(size) = master.read(&mut buffer) {
                if size == 0 {
                    break;
                }
                sink.lock().unwrap().extend_from_slice(&buffer[..size]);
            }
        });
        Self {
            child,
            input,
            screen,
        }
    }

    fn screen(&self) -> String {
        String::from_utf8_lossy(&self.screen.lock().unwrap()).into_owned()
    }

    /// Wait until `done`, failing with `what` and the screen after `WAIT`.
    fn wait_until(&self, what: &str, mut done: impl FnMut() -> bool) {
        let deadline = Instant::now() + WAIT;
        while !done() {
            assert!(
                Instant::now() < deadline,
                "timed out waiting for {what}; screen:\n{}",
                self.screen()
            );
            thread::sleep(Duration::from_millis(20));
        }
    }
}

impl Drop for Run {
    fn drop(&mut self) {
        // The CLI leads its own session: its private app server goes with its stdin.
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

/// Run `args` until its app server starts, then check it stayed private.
fn assert_private(args: &[&str], setup: impl FnOnce(&Machine, &mut Command)) {
    let machine = Machine::new(true);
    let mut command = machine.command(args);
    setup(&machine, &mut command);
    let run = Run::start(command, None);
    assert_stayed_private(&machine, &run, &format!("{args:?}"));
}

/// Once its app server started, the run neither started a shared one nor connected to the
/// listening one.
fn assert_stayed_private(machine: &Machine, run: &Run, what: &str) {
    run.wait_until("an app server to start", || !machine.starts().is_empty());
    // A run that reached for the shared server would have connected before starting its own.
    thread::sleep(Duration::from_millis(300));
    let starts = machine.starts();
    assert!(
        starts.iter().all(|args| !is_shared(args)),
        "{what} started a shared app server: {starts:?}"
    );
    assert_eq!(
        machine.attached(),
        0,
        "{what} connected to the shared app server"
    );
}

fn is_shared(start: &str) -> bool {
    start.split(' ').any(|arg| arg == "--shared")
}

/// The control: with the same machine, the interactive TUI does reach the shared server, so the
/// private runs below are private for their own reason, not because the setup is wrong.
#[test]
fn the_interactive_tui_reaches_the_listening_shared_server() {
    let machine = Machine::new(true);
    let run = Run::start(machine.command(&[]), None);
    run.wait_until("a connection to the shared server", || {
        machine.attached() > 0
    });
}

#[test]
fn a_prompt_run_keeps_a_private_server() {
    assert_private(&["-p", "hi"], |_, _| {});
}

#[test]
fn a_prompt_file_run_keeps_a_private_server() {
    assert_private(&["--prompt-file", "prompt.txt"], |machine, _| {
        std::fs::write(machine.path().join("prompt.txt"), "hi").unwrap();
    });
}

#[test]
fn an_agent_socket_run_keeps_a_private_server() {
    assert_private(&["-p", "hi", "--agent-socket", "agent.sock"], |_, _| {});
}

#[test]
fn vibe_mcp_keeps_a_private_server() {
    assert_private(&["mcp", "remove", "nothing"], |_, _| {});
}

#[test]
fn vibe_config_keeps_a_private_server() {
    assert_private(&["config", "schema"], |_, _| {});
}

#[test]
fn setup_keeps_a_private_server() {
    assert_private(&["--setup"], |_, _| {});
}

#[test]
fn a_launch_with_no_api_key_keeps_a_private_server() {
    assert_private(&[], |_, command| {
        command.env_remove("MISTRAL_API_KEY");
    });
}

/// Milestone 1 keeps `--worktree` private; VIBE-6503 lists what sharing it needs.
#[test]
fn a_worktree_launch_keeps_a_private_server() {
    assert_private(&["--worktree", "private-paths"], |machine, command| {
        let repo = machine.path().join("repo");
        std::fs::create_dir(&repo).unwrap();
        for args in [
            &["init", "-q"][..],
            &[
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "init",
            ],
        ] {
            let status = Command::new("git")
                .args(["-c", "commit.gpgsign=false"])
                .args(args)
                .env("GIT_CONFIG_GLOBAL", "/dev/null")
                .env("GIT_CONFIG_NOSYSTEM", "1")
                .current_dir(&repo)
                .status()
                .unwrap();
            assert!(status.success());
        }
        command.current_dir(&repo);
    });
}

#[test]
fn a_ci_run_keeps_a_private_server() {
    assert_private(&[], |_, command| {
        command.env("CI", "true");
    });
}

#[test]
fn an_app_server_command_override_keeps_a_private_server() {
    assert_private(&[], |machine, command| {
        command.env("VIBE_APP_SERVER_CMD", machine.path().join("backend"));
    });
}

/// The TUI with stdin that is not a terminal: a prompt read from it, or nothing, then keys from
/// the terminal. The gate reads stdin as the launch got it, not as the prompt read left it.
fn assert_private_with_stdin(stdin: Stdio, what: &str, feed: Option<&[u8]>) {
    let machine = Machine::new(true);
    let mut run = Run::start(machine.command(&[]), Some(stdin));
    if let Some(feed) = feed {
        let mut pipe = run.child.stdin.take().unwrap();
        pipe.write_all(feed).unwrap();
    }
    assert_stayed_private(&machine, &run, what);
}

#[test]
fn a_piped_prompt_keeps_a_private_server() {
    assert_private_with_stdin(Stdio::piped(), "echo hi | vibe", Some(b"hi\n"));
}

#[test]
fn stdin_from_dev_null_keeps_a_private_server() {
    assert_private_with_stdin(Stdio::null(), "vibe </dev/null", None);
}

#[test]
fn a_prompt_file_on_stdin_keeps_a_private_server() {
    let prompt = tempfile::NamedTempFile::new().unwrap();
    std::fs::write(prompt.path(), "hi\n").unwrap();
    let file = File::open(prompt.path()).unwrap();
    assert_private_with_stdin(Stdio::from(file), "vibe <prompt.txt", None);
}

/// A refused shared start (exit 78) leaves this launch on a private server, with the reason.
#[test]
fn a_refused_shared_start_falls_back_to_a_private_server() {
    let machine = Machine::new(false);
    let mut run = Run::start(machine.command(&[]), None);
    run.wait_until("a private start after the refusal", || {
        machine.starts().len() >= 2
    });
    let starts = machine.starts();
    let shared: Vec<bool> = starts.iter().map(|args| is_shared(args)).collect();
    assert_eq!(shared, [true, false], "starts: {starts:?}");
    run.wait_until("the fallback line with the server's reason", || {
        run.screen().contains(REFUSAL)
    });
    assert!(
        run.child.try_wait().unwrap().is_none(),
        "the CLI keeps running"
    );
}
