//! Shortcut-hint vocabulary: every footer names its keys and actions from here.

use unicode_width::UnicodeWidthStr;

/// A `(key, action)` pair; renderers own the spacing (see [`runs`]).
pub type Hint = (&'static str, &'static str);

/// Key names, written the same way on every screen.
pub mod key {
    pub const NAV: &str = "↑↓/jk";
    pub const ARROWS: &str = "↑↓";
    /// Any printable key, typed into a field.
    pub const TYPE: &str = "type";
    /// Moves in both directions, as navigation mode does.
    pub const ALL_ARROWS: &str = "↑↓←→/hjkl";
    pub const UP: &str = "↑";
    pub const LEFT_RIGHT: &str = "←→";
    pub const LEFT: &str = "←";
    pub const LEFT_ESC: &str = "←/Esc";
    pub const RIGHT: &str = "→";
    pub const RIGHT_ENTER: &str = "→/Enter";
    pub const ENTER: &str = "Enter";
    pub const ENTER_S: &str = "Enter/s";
    pub const ENTER_E: &str = "Enter/e";
    pub const ENTER_O: &str = "Enter/o";
    pub const SPACE: &str = "Space";
    pub const SPACE_ENTER: &str = "Space/Enter";
    pub const YES_ENTER: &str = "y/Enter";
    pub const NO_ESC: &str = "n/Esc";
    pub const ESC: &str = "Esc";
    pub const ESC_CTRL_C: &str = "Esc/Ctrl+C";
    pub const TAB: &str = "Tab";
    /// Moves between a form's fields; Shift+Tab, implicit, moves back.
    pub const ARROWS_TAB: &str = "↑↓/Tab";
    pub const SEARCH: &str = "/";
    pub const BACKSPACE: &str = "Backspace";
    pub const BACKSPACE_CTRL_C: &str = "Backspace/Ctrl+C";
    pub const CTRL_C: &str = "Ctrl+C";
    pub const CTRL_J: &str = "Ctrl+J";
    pub const CTRL_X: &str = "Ctrl+X";
    pub const CTRL_F: &str = "Ctrl+F";
    pub const N_SHIFT_N: &str = "n/N";
    pub const SHIFT_ARROWS: &str = "Shift+↑↓";
    pub const CTRL_R: &str = "Ctrl+R";
    pub const CTRL_S: &str = "Ctrl+S";
    pub const CTRL_BACKSLASH: &str = "Ctrl+\\";
    pub const PAGE_UP_DOWN: &str = "PgUp/PgDn";
    pub const END: &str = "End";
    pub const CTRL_END: &str = "Ctrl+End";
    /// Switches tabs; Shift+Tab, implicit, switches back.
    pub const TAB_LEFT_RIGHT: &str = "Tab/←→";
}

/// Action names: lowercase verbs, shared across screens.
pub mod action {
    pub const NAVIGATE: &str = "navigate";
    pub const SELECT: &str = "select";
    pub const ACCEPT: &str = "accept";
    pub const OPEN: &str = "open";
    pub const FULL_CHANGELOG: &str = "full changelog";
    pub const SAVE: &str = "save";
    pub const SESSION_ONLY: &str = "session only";
    pub const UPGRADE: &str = "upgrade";
    pub const COPY_UPGRADE_LINK: &str = "copy upgrade link";
    pub const CANCEL: &str = "cancel";
    pub const CLOSE: &str = "close";
    pub const DISMISS: &str = "dismiss";
    pub const LATER: &str = "later";
    pub const SKIP: &str = "skip";
    pub const WORKSPACES: &str = "workspaces";
    pub const CLOSE_KEEP_RUNNING: &str = "close, keep running";
    pub const BACK: &str = "back";
    pub const EXIT: &str = "exit";
    pub const QUIT: &str = "quit";
    pub const EDIT: &str = "edit";
    pub const RESET: &str = "reset";
    pub const SEARCH: &str = "search";
    pub const LEAVE_SEARCH: &str = "leave search";
    pub const CLEAR_SEARCH: &str = "clear search";
    pub const TOGGLE: &str = "toggle";
    pub const VIEW: &str = "view";
    pub const RELOAD: &str = "reload";
    pub const REFRESH: &str = "refresh";
    pub const OPEN_IN_EDITOR: &str = "open in editor";
    pub const PAGE: &str = "page";
    pub const RETRY: &str = "retry";
    pub const DELETE: &str = "delete";
    pub const RUN_NOW: &str = "run now";
    pub const DISABLE: &str = "disable";
    pub const ENABLE: &str = "enable";
    pub const SHOW_TOOLS: &str = "show tools";
    pub const SCROLL_PREVIEW: &str = "scroll preview";
    pub const CONNECT: &str = "connect";
    pub const WHY_BLOCKED: &str = "why blocked";
    pub const PREVIEW: &str = "preview";
    pub const SWITCH_BADGE: &str = "switch badge";
    pub const SAVE_EXIT: &str = "save & exit";
    pub const NEWLINE: &str = "newline";
    pub const REJECT: &str = "reject";
    pub const PICK_OPTION: &str = "pick option";
    pub const ADD_CONTEXT: &str = "add context";
    pub const CONFIRM: &str = "confirm";
    pub const SIGN_IN: &str = "sign in";
    pub const PREVIOUS: &str = "previous";
    pub const NEXT: &str = "next";
    pub const NEW: &str = "new";
    pub const CREATE: &str = "create";
    pub const SCROLL: &str = "scroll";
    pub const SUBMIT: &str = "submit";
    pub const CONTINUE: &str = "continue";
    pub const API_KEY: &str = "enter API key manually";
    pub const USE_DEVICE_CODE: &str = "use device code";
    pub const INTERRUPT: &str = "interrupt";
    pub const STEER: &str = "steer";
    pub const SEND: &str = "send";
    pub const STOP: &str = "stop";
    pub const STOP_ALL: &str = "stop all";
    pub const EXPAND: &str = "expand";
    pub const SHOW_PATHS: &str = "show paths";
    pub const HIDE_PATHS: &str = "hide paths";
    pub const NEXT_PREVIOUS: &str = "next/previous";
    pub const KEEP: &str = "keep";
    pub const COLLAPSE: &str = "collapse";
    pub const CANCEL_LAST_QUEUED: &str = "cancel last queued message";
    /// Follows the queue header's note naming the slash command deferred while starting.
    pub const CANCEL_WAITING_COMMAND: &str = "cancel it";
    pub const RUN_WAITING_COMMAND: &str = "run it now";
    pub const COMPACT_NOW: &str = "compact now";
    pub const REMOVE: &str = "remove";
    pub const DISCARD: &str = "discard";
    pub const SUBMIT_AS_NEW: &str = "submit as new";
    pub const ADD: &str = "add";
    pub const COMPLETE: &str = "complete";
    pub const TRUST: &str = "trust";
    pub const UNTRUST: &str = "untrust";
    pub const FORGET: &str = "forget";
    pub const CHANGE: &str = "change";
    pub const OPEN_FILE: &str = "open file";
    pub const PIN: &str = "pin";
    pub const UNPIN: &str = "unpin";
    pub const MORE_KEYS: &str = "all keys & marks";
    pub const RENAME: &str = "rename";
    pub const READ_UNREAD: &str = "read/unread";
    pub const FOLD: &str = "fold";
    pub const THIS_FOLDER: &str = "this folder";
    pub const SORT: &str = "sort";
    pub const ARCHIVED: &str = "archived";
    pub const GONE_FOLDERS: &str = "gone folders";
    pub const BY_ACTIVITY: &str = "sorted by activity";
    pub const BY_CREATION_DATE: &str = "sorted by creation date";
    pub const FOLDERS: &str = "folders";
    pub const SESSIONS: &str = "sessions";
    pub const PAUSE: &str = "pause";
    pub const RESUME: &str = "resume";
    pub const CLEAR: &str = "clear";
    pub const RESTORE_STASH: &str = "restore stash";
    pub const SWITCH_FIELD: &str = "switch field";
    pub const SWITCH_TAB: &str = "switch tab";
    pub const SWITCH_PANE: &str = "switch pane";
    pub const CHOOSE: &str = "choose";
    pub const OPEN_CHECK: &str = "open check";
    pub const FIX: &str = "ask agent to fix";
    pub const DETAILS: &str = "details";
    pub const REVIEW: &str = "review";
    pub const ARCHIVE: &str = "archive";
    pub const UNARCHIVE: &str = "unarchive";
    pub const CLEAN_UP: &str = "clean up";
    pub const ALL: &str = "all";
    pub const SORT_SIZE: &str = "sort: size";
    pub const SORT_DATE: &str = "sort: date";
    pub const COPY: &str = "copy";
    pub const JUMP: &str = "jump";
    pub const LEAVE: &str = "leave";
    pub const COPY_MARKDOWN: &str = "copy markdown";
    pub const REWIND: &str = "rewind";
}

pub const NAVIGATE: Hint = (key::NAV, action::NAVIGATE);
pub const SELECT: Hint = (key::ENTER, action::SELECT);
pub const SEARCH: Hint = (key::SEARCH, action::SEARCH);
pub const CANCEL: Hint = (key::ESC, action::CANCEL);
pub const CLOSE: Hint = (key::ESC, action::CLOSE);
pub const BACK: Hint = (key::ESC, action::BACK);
/// Enters navigation mode, named wherever no mouse can click.
pub const NAVIGATION_MODE: Hint = (key::CTRL_X, action::NAVIGATE);

/// Ctrl+F grows a rail window to the terminal's height, or shrinks it back.
pub fn expand(expanded: bool) -> Hint {
    match expanded {
        true => (key::CTRL_F, action::COLLAPSE),
        false => (key::CTRL_F, action::EXPAND),
    }
}

/// `hints` with the expand toggle before its trailing Esc hint.
pub fn with_expand(mut hints: Vec<Hint>, expanded: bool) -> Vec<Hint> {
    let at = hints.len().saturating_sub(1);
    hints.insert(at, expand(expanded));
    hints
}

/// A hint row as `(text, is_key)` runs: `key action` pairs, two spaces apart.
pub fn runs(hints: &[Hint]) -> Vec<(&'static str, bool)> {
    let mut runs = Vec::with_capacity(hints.len() * 4);
    for (index, &(key, action)) in hints.iter().enumerate() {
        if index > 0 {
            runs.push(("  ", false));
        }
        runs.extend([(key, true), (" ", false), (action, false)]);
    }
    runs
}

/// The rendered width of a hint row.
pub fn width(hints: &[Hint]) -> u16 {
    runs(hints)
        .iter()
        .map(|(text, _)| text.width() as u16)
        .sum()
}

/// Hints packed into rows of at most `width` columns, breaking only between hints; a hint wider than a row gets a row of its own.
pub fn rows(hints: &[Hint], width: u16) -> Vec<Vec<Hint>> {
    let mut rows: Vec<Vec<Hint>> = Vec::new();
    for &hint in hints {
        match rows.last_mut() {
            Some(row) if self::width(row) + 2 + self::width(&[hint]) <= width => row.push(hint),
            _ => rows.push(vec![hint]),
        }
    }
    rows
}

/// The `hints` that fit one row of `width` beside `more` at its right edge: the last always, then the others in order until one does not fit. `None` when not even the first does.
pub fn fit(hints: &[Hint], width: u16, more: Hint) -> Option<Vec<Hint>> {
    let room = width.checked_sub(self::width(&[more]) + 2)?;
    let (&last, rest) = hints.split_last()?;
    let mut used = self::width(&[last]);
    let kept: Vec<Hint> = rest
        .iter()
        .take_while(|&&hint| {
            used += self::width(&[hint]) + 2;
            used <= room
        })
        .copied()
        .collect();
    (rest.is_empty() || !kept.is_empty()).then(|| kept.into_iter().chain([last]).collect())
}
