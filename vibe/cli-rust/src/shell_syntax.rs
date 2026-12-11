//! How the shell running `!` commands reads quotes, as `initialize` names it, and paths quoted for it.

use std::path::Path;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum ShellSyntax {
    /// Any `$SHELL` off Windows (even fish, nu or pwsh), and Git Bash on Windows.
    Posix = 1,
    /// cmd.exe, when Windows has no Git Bash.
    Cmd = 2,
}

impl ShellSyntax {
    pub fn from_wire(value: &str) -> Option<Self> {
        match value {
            "posix" => Some(Self::Posix),
            "cmd" => Some(Self::Cmd),
            _ => None,
        }
    }

    pub fn from_u8(raw: u8) -> Option<Self> {
        [Self::Posix, Self::Cmd]
            .into_iter()
            .find(|syntax| *syntax as u8 == raw)
    }
}

pub fn quote_path(path: &str, syntax: Option<ShellSyntax>) -> String {
    let home = crate::utils::paths::user_home();
    quote_path_on(path, syntax, cfg!(windows), home.as_deref())
}

/// `path` as one `!` argument that never reads as a flag; an unnamed syntax quotes as before.
pub fn quote_path_on(
    path: &str,
    syntax: Option<ShellSyntax>,
    windows: bool,
    home: Option<&Path>,
) -> String {
    let dashed = path.starts_with('-').then(|| format!("./{path}"));
    let path = dashed.as_deref().unwrap_or(path);
    match syntax {
        Some(ShellSyntax::Cmd) => cmd(path, home),
        None if windows => quoted(path, |rest| format!("\"{rest}\"")),
        _ => quoted(path, |rest| format!("'{}'", rest.replace('\'', r"'\''"))),
    }
}

/// `path` with `quote` around all but a leading `~/`, which the shell must see bare to expand.
fn quoted(path: &str, quote: impl Fn(&str) -> String) -> String {
    let (home, rest) = path
        .strip_prefix("~/")
        .map_or(("", path), |rest| ("~/", rest));
    match is_safe(rest) {
        true => path.to_owned(),
        false => format!("{home}{}", quote(rest)),
    }
}

/// cmd.exe expands no `~` and reads `/` as a switch, so the path gets the home and backslashes.
fn cmd(path: &str, home: Option<&Path>) -> String {
    let path = match (path.strip_prefix("~/"), home) {
        (Some(rest), Some(home)) => format!("{}/{rest}", home.display()),
        _ => path.to_owned(),
    };
    // `copy` reads `+` as concatenation.
    let safe = is_safe(&path.replace('\\', "/")) && !path.contains('+');
    let path = path.replace('/', "\\");
    if safe {
        return path;
    }
    // Inside double quotes cmd.exe reads `^&|<>()` literally; a doubled final `\` keeps the quote closing.
    let tail = if path.ends_with('\\') { "\\" } else { "" };
    format!("\"{path}{tail}\"")
}

/// No `=`: zsh expands a word starting with `=cmd`, and cmd.exe built-ins split on it.
fn is_safe(text: &str) -> bool {
    text.chars()
        .all(|c| c.is_alphanumeric() || "_./-+:%".contains(c))
}
