//! Terminal-emulator detection mapping.

use vibe_rs::terminal_detect::{
    detect_from, detect_with, from_env_markers, from_term_program, from_xtversion, in_tmux,
    is_vscode_family, EnvSource,
};

#[test]
fn xtversion_replies_inside_tmux_name_the_outer_terminal() {
    let none = FakeEnv(vec![]);
    let cases = [
        ("iTerm2 3.7.7", Some("iterm2")),
        ("ghostty 1.2.3", Some("ghostty")),
        ("kitty(0.42.1)", Some("kitty")),
        ("WezTerm 20240203-110809-5046fc22", Some("wezterm")),
        ("xterm.js(5.5.0)", None),
        ("rex 0.0.1", None),
        ("tmux 3.6a", None),
        ("", None),
    ];
    for (reply, expected) in cases {
        assert_eq!(from_xtversion(reply, &none), expected, "{reply}");
    }
    for (path, expected) in [
        ("/Applications/Visual Studio Code.app/node", "vscode"),
        (
            "/Applications/Visual Studio Code - Insiders.app/node",
            "vscode_insiders",
        ),
        ("/Applications/Cursor.app/node", "cursor"),
    ] {
        let env = FakeEnv(vec![("VSCODE_GIT_ASKPASS_NODE", path)]);
        assert_eq!(
            from_xtversion("xterm.js(5.5.0)", &env),
            Some(expected),
            "{path}"
        );
    }
}

struct FakeEnv(Vec<(&'static str, &'static str)>);

impl EnvSource for FakeEnv {
    fn get(&self, name: &str) -> Option<String> {
        self.0
            .iter()
            .find(|(key, _)| *key == name)
            .map(|(_, value)| (*value).to_owned())
    }
}

#[test]
fn term_program_values_map_to_terminals() {
    let cases = [
        ("apple_terminal", Some("apple_terminal")),
        ("iterm.app", Some("iterm2")),
        ("wezterm", Some("wezterm")),
        ("ghostty", Some("ghostty")),
        ("alacritty", Some("alacritty")),
        ("kitty", Some("kitty")),
        ("hyper", Some("hyper")),
        ("vscode", None),
        ("", None),
        ("screen", None),
    ];
    for (input, expected) in cases {
        assert_eq!(from_term_program(input), expected, "TERM_PROGRAM={input}");
    }
}

#[test]
fn env_markers_map_to_terminals() {
    let markers = [
        ("WEZTERM_PANE", "wezterm"),
        ("GHOSTTY_RESOURCES_DIR", "ghostty"),
        ("KITTY_WINDOW_ID", "kitty"),
        ("ALACRITTY_SOCKET", "alacritty"),
        ("ALACRITTY_LOG", "alacritty"),
        ("WT_SESSION", "windows_terminal"),
        ("WT_PROFILE_ID", "windows_terminal"),
    ];
    for (name, terminal) in markers {
        let env = FakeEnv(vec![(name, "1")]);
        assert_eq!(from_env_markers(&env), Some(terminal), "{name}");
    }
    assert_eq!(from_env_markers(&FakeEnv(vec![])), None);
    assert_eq!(
        from_env_markers(&FakeEnv(vec![("TERMINAL_EMULATOR", "JetBrains-Monospace")])),
        Some("jetbrains")
    );
}

#[test]
fn empty_marker_value_is_not_a_match() {
    let env = FakeEnv(vec![("WEZTERM_PANE", "")]);
    assert_eq!(from_env_markers(&env), None);
}

#[test]
fn vscode_hosts_resolve_cursor_insiders_and_stable() {
    let cursor = FakeEnv(vec![
        ("TERM_PROGRAM", "vscode"),
        (
            "VSCODE_GIT_ASKPASS_NODE",
            "/Applications/Cursor.app/Contents/Frameworks/node",
        ),
    ]);
    assert_eq!(detect_from(&cursor), "cursor");
    let insiders = FakeEnv(vec![
        ("TERM_PROGRAM", "vscode"),
        ("TERM_PROGRAM_VERSION", "1.90.0-insider"),
    ]);
    assert_eq!(detect_from(&insiders), "vscode_insiders");
    assert_eq!(
        detect_from(&FakeEnv(vec![("TERM_PROGRAM", "vscode")])),
        "vscode"
    );
}

#[test]
fn vscode_family_covers_vscode_hosts_only() {
    for terminal in ["vscode", "vscode_insiders", "cursor"] {
        assert!(is_vscode_family(terminal), "{terminal}");
    }
    for terminal in ["jetbrains", "ghostty", "windows_terminal", "unknown"] {
        assert!(!is_vscode_family(terminal), "{terminal}");
    }
}

#[test]
fn unknown_term_program_falls_back_to_env_markers() {
    let env = FakeEnv(vec![("TERM_PROGRAM", "tmux"), ("KITTY_WINDOW_ID", "1")]);
    assert_eq!(detect_from(&env), "kitty");
    assert_eq!(detect_from(&FakeEnv(vec![])), "unknown");
}

#[test]
fn only_tmux_itself_asks_the_tmux_client_for_the_terminal() {
    let iterm = || Some("iTerm2 3.7.7".to_owned());
    let tmux = FakeEnv(vec![
        ("TERM_PROGRAM", "tmux"),
        ("TMUX", "/tmp/tmux-1/default,1,0"),
    ]);
    assert_eq!(detect_with(&tmux, iterm), "iterm2");
    assert_eq!(detect_with(&tmux, || None), "unknown");
    let vscode_in_tmux = FakeEnv(vec![
        ("TERM_PROGRAM", "vscode"),
        ("TMUX", "/tmp/tmux-1/default,1,0"),
    ]);
    assert_eq!(
        detect_with(&vscode_in_tmux, || panic!("tmux asked outside tmux")),
        "vscode"
    );
}

#[test]
fn a_tmux_pane_needs_tmux_term_program_too() {
    let tmux = FakeEnv(vec![("TERM_PROGRAM", "tmux"), ("TMUX_PANE", "%1")]);
    assert!(in_tmux(&tmux));
    for env in [
        FakeEnv(vec![
            ("TERM_PROGRAM", "vscode"),
            ("TMUX", "/tmp/tmux-1/default,1,0"),
        ]),
        FakeEnv(vec![("TMUX", "/tmp/tmux-1/default,1,0")]),
        FakeEnv(vec![("TERM_PROGRAM", "tmux")]),
    ] {
        assert!(!in_tmux(&env));
    }
}
