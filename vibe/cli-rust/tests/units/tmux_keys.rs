//! Which tmux settings let Shift+Enter through, and the config lines the startup warning asks for.

use vibe_rs::tmux::Keys;
use vibe_rs::tmux_hint::keys_text;

fn keys(extended: &str, features: &str) -> Keys {
    Keys {
        extended: extended.to_owned(),
        features: features.to_owned(),
    }
}

#[test]
fn extended_keys_on_or_always_reach_the_pane() {
    assert!(keys("on", "extkeys").extended());
    assert!(keys("always", "").extended());
    assert!(!keys("off", "extkeys").extended());
    assert!(!Keys::default().extended());
}

#[test]
fn the_missing_lines_follow_each_setting() {
    assert_eq!(
        keys("off", "title,focus").missing_config(),
        [
            "set -s extended-keys on",
            "set -as terminal-features '*:extkeys'"
        ]
    );
    assert_eq!(
        keys("on", "title,focus").missing_config(),
        ["set -as terminal-features '*:extkeys'"]
    );
    assert_eq!(
        keys("off", "").missing_config(),
        ["set -s extended-keys on"],
        "a detached session has no client"
    );
    assert!(keys("on", "extkeys,title").missing_config().is_empty());
    assert!(
        Keys::default().missing_config().is_empty(),
        "unknown or outside tmux"
    );
}

#[test]
fn the_warning_puts_each_missing_line_on_its_own_row_after_a_tmux_restart() {
    assert_eq!(keys_text(&[]), None);
    let all = keys_text(&keys("off", "title").missing_config()).unwrap();
    let rows: Vec<&str> = all.split("  \n").collect();
    assert_eq!(
        rows,
        [
            "**Shift+Enter sends the prompt in tmux.**",
            "For a new line, add to `~/.tmux.conf`, then restart tmux and Vibe:",
            "`set -s extended-keys on`",
            "`set -as terminal-features '*:extkeys'`",
            "Until then, `Ctrl+J` starts a new line. `Ctrl+X` then `h` hides tmux warnings.",
        ]
    );
    let one = keys_text(&["set -s extended-keys on"]).unwrap();
    assert_eq!(one.split("  \n").count(), 4, "{one}");
}
