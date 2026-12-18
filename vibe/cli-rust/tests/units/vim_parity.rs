//! Vim parity: replays `vim_parity/cases.jsonl`, whose expected results `vim_parity/regenerate.py` records from Vim.

use crossterm::event::{KeyCode, KeyEvent};
use serde::Deserialize;
use vibe_rs::vim::{caret, Mode};

use crate::support::{ctrl, key, send_key};
use crate::vim::app;

/// Keys typed from `at` in `text`, and the text, caret, register and register kind Vim left.
#[derive(Deserialize)]
struct Case {
    text: String,
    at: usize,
    keys: String,
    want: String,
    caret: usize,
    reg: String,
    lines: bool,
}

fn event(c: char) -> KeyEvent {
    key(match c {
        '⎋' => KeyCode::Esc,
        '⌫' => KeyCode::Backspace,
        '␈' => return ctrl('h'),
        '←' => KeyCode::Left,
        '→' => KeyCode::Right,
        '↑' => KeyCode::Up,
        '↓' => KeyCode::Down,
        '⇥' => KeyCode::Tab,
        c => KeyCode::Char(c),
    })
}

/// Type the case's keys then Esc, as the generator does, and return what `Case` records.
fn replay(case: &Case) -> (String, usize, String, bool) {
    let mut app = app(Mode::Normal, &case.text, case.at);
    // `j` and `k` move by drawn rows: no case line may wrap.
    app.view.input_area.width = 400;
    for c in case.keys.chars().chain(['⎋']) {
        send_key(&mut app, event(c));
    }
    let chat = &app.chat_input;
    let newline = if chat.kill_linewise { "\n" } else { "" };
    let reg = format!("{}{newline}", chat.kill_buffer);
    (chat.input.clone(), caret(&app), reg, chat.kill_linewise)
}

#[test]
fn every_case_ends_where_vim_does() {
    let failures: Vec<String> = include_str!("vim_parity/cases.jsonl")
        .lines()
        .map(|line| serde_json::from_str::<Case>(line).expect("a case per line"))
        .filter_map(|case| {
            let got = replay(&case);
            let want = (case.want.clone(), case.caret, case.reg.clone(), case.lines);
            let (text, at, keys) = (&case.text, case.at, &case.keys);
            (got != want).then(|| format!("{text:?} at {at}, {keys:?}: got {got:?}, Vim {want:?}"))
        })
        .collect();
    assert!(
        failures.is_empty(),
        "{} cases differ from Vim:\n{}",
        failures.len(),
        failures.join("\n")
    );
}
