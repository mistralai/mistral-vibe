//! OSC 7 cwd reports: the encoded URI, the tmux wrap and when a report goes out.

use vibe_rs::app::App;
use vibe_rs::terminal_cwd::{sequence, TerminalCwd};

#[test]
fn encodes_spaces_and_non_ascii_in_the_path() {
    assert_eq!(
        sequence("mac", "/Users/zoé/my project", false),
        "\x1b]7;file://mac/Users/zo%C3%A9/my%20project\x1b\\"
    );
}

#[test]
fn keeps_unreserved_bytes_and_encodes_uri_delimiters() {
    assert_eq!(
        sequence("", "/a-b_c.d~e/#?%", false),
        "\x1b]7;file:///a-b_c.d~e/%23%3F%25\x1b\\"
    );
}

#[test]
fn wraps_for_tmux_with_inner_escapes_doubled() {
    assert_eq!(
        sequence("mac", "/tmp", true),
        "\x1bPtmux;\x1b\x1b]7;file://mac/tmp\x1b\x1b\\\x1b\\"
    );
}

#[test]
fn reports_the_start_folder_then_each_change_once() {
    let mut cwd = TerminalCwd::default();
    cwd.start("/repo", Some("/repo".into()), true);
    assert_eq!(cwd.take().as_deref(), Some("/repo"));
    cwd.follow("/repo");
    assert_eq!(cwd.take(), None);
    cwd.follow("/other");
    assert_eq!(cwd.take().as_deref(), Some("/other"));
}

#[test]
fn returning_to_the_reported_folder_drops_the_queued_one() {
    let mut cwd = TerminalCwd::default();
    cwd.start("/wt/sub", None, true);
    cwd.take();
    cwd.follow("/wt");
    cwd.follow("/wt/sub");
    assert_eq!(cwd.take(), None);
}

#[test]
fn exit_reports_the_launch_folder_only_after_a_move() {
    let mut stayed = TerminalCwd::default();
    stayed.start("/repo", Some("/repo".into()), true);
    stayed.take();
    assert_eq!(stayed.take_shutdown(), None);

    let mut moved = TerminalCwd::default();
    moved.start("/repo", Some("/repo".into()), true);
    moved.follow("/other");
    moved.take();
    assert_eq!(moved.take_shutdown().as_deref(), Some("/repo"));
}

#[test]
fn nothing_is_reported_when_stdout_is_not_a_tty() {
    let mut cwd = TerminalCwd::default();
    cwd.start("/repo", Some("/launch".into()), false);
    cwd.follow("/other");
    assert_eq!(cwd.take(), None);
    assert_eq!(cwd.take_shutdown(), None);
}

#[test]
fn cwd_follow_queues_a_report() {
    let mut app = App::default();
    app.session.cwd = Some("/repo".into());
    app.terminal_cwd.start("/repo", None, true);
    app.terminal_cwd.take();
    vibe_rs::cwd::follow(&mut app, "/other".into());
    assert_eq!(app.terminal_cwd.take().as_deref(), Some("/other"));
}
