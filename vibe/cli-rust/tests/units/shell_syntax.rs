//! Paths quoted for the shell running `!` commands, as `initialize` names its syntax.

use std::path::Path;

use vibe_rs::shell_syntax::{quote_path_on, ShellSyntax};

const POSIX: Option<ShellSyntax> = Some(ShellSyntax::Posix);
const CMD: Option<ShellSyntax> = Some(ShellSyntax::Cmd);

fn quote(path: &str, syntax: Option<ShellSyntax>, windows: bool) -> String {
    quote_path_on(path, syntax, windows, Some(Path::new("/home/me")))
}

#[test]
fn the_wire_names_each_syntax_and_nothing_else() {
    assert_eq!(ShellSyntax::from_wire("posix"), POSIX);
    assert_eq!(ShellSyntax::from_wire("cmd"), CMD);
    assert_eq!(ShellSyntax::from_wire("powershell"), None);
    for syntax in [ShellSyntax::Posix, ShellSyntax::Cmd] {
        assert_eq!(ShellSyntax::from_u8(syntax as u8), Some(syntax));
    }
    assert_eq!(ShellSyntax::from_u8(0), None);
}

#[test]
fn a_posix_shell_gets_single_quotes_even_on_windows() {
    for windows in [false, true] {
        assert_eq!(quote("src/main.rs", POSIX, windows), "src/main.rs");
        assert_eq!(quote("100%.txt", POSIX, windows), "100%.txt");
        assert_eq!(quote("~/My Docs/a.md", POSIX, windows), "~/'My Docs/a.md'");
        assert_eq!(quote("report(1).pdf", POSIX, windows), "'report(1).pdf'");
        assert_eq!(quote("=draft.md", POSIX, windows), "'=draft.md'");
        assert_eq!(quote("c++.md", POSIX, windows), "c++.md");
        assert_eq!(quote(r"a\b.md", POSIX, windows), r"'a\b.md'");
        assert_eq!(
            quote("it's $(id).md", POSIX, windows),
            r"'it'\''s $(id).md'"
        );
    }
}

#[test]
fn cmd_gets_backslashes_its_home_and_double_quotes_around_special_characters() {
    assert_eq!(quote("src/main.rs", CMD, true), r"src\main.rs");
    assert_eq!(quote("~/notes.md", CMD, true), r"\home\me\notes.md");
    assert_eq!(quote("My Docs/a.md", CMD, true), r#""My Docs\a.md""#);
    assert_eq!(quote("a^b&c.txt", CMD, true), r#""a^b&c.txt""#);
    assert_eq!(quote("a=b.txt", CMD, true), r#""a=b.txt""#);
    assert_eq!(quote("c++.md", CMD, true), r#""c++.md""#);
    assert_eq!(quote("it's (1).md", CMD, true), r#""it's (1).md""#);
    assert_eq!(quote("My Docs/", CMD, true), r#""My Docs\\""#);
    assert_eq!(
        quote_path_on("~/a.md", CMD, true, Some(Path::new(r"C:\Users\Me Too"))),
        r#""C:\Users\Me Too\a.md""#
    );
    assert_eq!(quote_path_on("~/a.md", CMD, true, None), r#""~\a.md""#);
}

#[test]
fn a_leading_dash_never_reads_as_a_flag() {
    assert_eq!(quote("-rf", POSIX, false), "./-rf");
    assert_eq!(quote("-rf", None, true), "./-rf");
    assert_eq!(quote("-rf", CMD, true), r".\-rf");
    assert_eq!(quote("-my file", POSIX, false), "'./-my file'");
}

#[test]
fn an_older_server_quotes_as_before() {
    assert_eq!(quote("My Docs/a.md", None, false), "'My Docs/a.md'");
    assert_eq!(quote("~/My Docs/a.md", None, true), r#"~/"My Docs/a.md""#);
    assert_eq!(quote("src/main.rs", None, true), "src/main.rs");
}
