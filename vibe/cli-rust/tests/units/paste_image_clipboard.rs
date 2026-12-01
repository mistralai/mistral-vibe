//! Clipboard paste on Linux, Windows and WSL: keys, tool choice and tool output parsing.

use std::collections::HashMap;
use std::path::PathBuf;

use base64::Engine;
use crossterm::event::{KeyCode, KeyEvent, KeyModifiers};
use vibe_rs::app::App;
use vibe_rs::input::handle_paste;
use vibe_rs::paste_image::{
    apply_event, clip_event, encoded_script, is_paste_image_key, linux_contents, linux_tool,
    pastes_text_on, powershell_clip, uri_list, wsl_path, Clip, Event, LinuxContent, LinuxTool,
    PNG_MAGIC,
};
use vibe_rs::paste_path::local_image_paths;
use vibe_rs::terminal_detect::EnvSource;

use crate::feedback_support::notice_text;

struct FakeEnv(HashMap<&'static str, &'static str>);

impl EnvSource for FakeEnv {
    fn get(&self, name: &str) -> Option<String> {
        self.0.get(name).map(|value| (*value).to_owned())
    }
}

fn env(vars: &[(&'static str, &'static str)]) -> FakeEnv {
    FakeEnv(vars.iter().copied().collect())
}

fn key(code: KeyCode, modifiers: KeyModifiers) -> KeyEvent {
    KeyEvent::new(code, modifiers)
}

#[test]
fn alt_v_and_ctrl_alt_v_also_paste_an_image() {
    for modifiers in [
        KeyModifiers::CONTROL,
        KeyModifiers::ALT,
        KeyModifiers::CONTROL | KeyModifiers::ALT,
    ] {
        assert!(is_paste_image_key(
            &key(KeyCode::Char('v'), modifiers),
            true
        ));
    }
    assert!(!is_paste_image_key(
        &key(KeyCode::Char('v'), KeyModifiers::NONE),
        true
    ));
    assert!(!is_paste_image_key(
        &key(KeyCode::Char('x'), KeyModifiers::ALT),
        true
    ));
}

#[test]
fn only_plain_ctrl_v_on_windows_or_a_local_linux_desktop_falls_back_to_text() {
    let ctrl_v = key(KeyCode::Char('v'), KeyModifiers::CONTROL);
    let alt_v = key(KeyCode::Char('v'), KeyModifiers::ALT);
    let shift_insert = key(KeyCode::Insert, KeyModifiers::SHIFT);

    assert!(pastes_text_on(&ctrl_v, true, false));
    assert!(pastes_text_on(&ctrl_v, false, true));
    assert!(!pastes_text_on(&ctrl_v, false, false));
    assert!(!pastes_text_on(&alt_v, true, true));
    assert!(pastes_text_on(&shift_insert, true, false));
    assert!(!pastes_text_on(&shift_insert, false, true));
}

#[test]
fn linux_picks_the_tool_of_the_running_display_server() {
    let all = |_: &str| true;
    let only_xclip = |name: &str| name == "xclip";

    let wayland = env(&[("WAYLAND_DISPLAY", "wayland-0"), ("DISPLAY", ":0")]);
    assert_eq!(linux_tool(&wayland, all), Some(LinuxTool::WlPaste));
    assert_eq!(linux_tool(&wayland, only_xclip), Some(LinuxTool::Xclip));
    assert_eq!(
        linux_tool(&env(&[("DISPLAY", ":0")]), all),
        Some(LinuxTool::Xclip)
    );
    assert_eq!(
        linux_tool(&env(&[("WAYLAND_DISPLAY", "wayland-0")]), only_xclip),
        None
    );
    assert_eq!(linux_tool(&env(&[]), all), None);
}

#[test]
fn linux_reads_files_then_a_png_then_utf8_text() {
    let file_manager = "x-special/gnome-copied-files\ntext/uri-list\nimage/png\n";
    let screenshot = "image/png\n";
    let wayland_text = "text/plain;charset=UTF-8\nTEXT\n";
    let x11_text = "TARGETS\nTIMESTAMP\nUTF8_STRING\nSTRING\nTEXT\n";

    assert_eq!(
        linux_contents(file_manager, true, LinuxTool::WlPaste),
        [LinuxContent::Files, LinuxContent::Image]
    );
    let office = "image/png\ntext/plain;charset=utf-8\n";
    assert_eq!(
        linux_contents(office, true, LinuxTool::WlPaste),
        [LinuxContent::Text("text")]
    );
    assert_eq!(
        linux_contents(office, false, LinuxTool::WlPaste),
        [LinuxContent::Image]
    );
    assert_eq!(
        linux_contents("image/png\ntext/html\n", true, LinuxTool::WlPaste),
        [LinuxContent::Image]
    );
    assert_eq!(
        linux_contents(screenshot, true, LinuxTool::Xclip),
        [LinuxContent::Image]
    );
    assert_eq!(
        linux_contents(wayland_text, true, LinuxTool::WlPaste),
        [LinuxContent::Text("text")]
    );
    assert!(linux_contents(wayland_text, false, LinuxTool::WlPaste).is_empty());
    assert_eq!(
        linux_contents(x11_text, true, LinuxTool::Xclip),
        [LinuxContent::Text("UTF8_STRING")]
    );
    assert!(linux_contents("STRING\nTEXT\n", true, LinuxTool::Xclip).is_empty());
    assert!(linux_contents("", true, LinuxTool::WlPaste).is_empty());
}

#[cfg(unix)]
#[test]
fn a_uri_list_keeps_local_files_only() {
    let list = "# copied\r\nfile:///home/me/My%20Shot.png\r\nhttps://example.com/a.png\nfile:///tmp/b.jpg\n";

    assert_eq!(
        uri_list(list),
        [
            PathBuf::from("/home/me/My Shot.png"),
            PathBuf::from("/tmp/b.jpg")
        ]
    );
    assert!(uri_list("not a uri").is_empty());
}

#[test]
fn powershell_output_reads_files_images_and_text() {
    let png = [PNG_MAGIC, b"pixels"].concat();
    let encoded = base64::engine::general_purpose::STANDARD.encode(&png);

    assert_eq!(
        powershell_clip(format!("\u{feff}image\r\n{encoded}\r\n").as_bytes(), false),
        Clip::Image(png)
    );
    assert_eq!(
        powershell_clip(b"image\r\nbm90IGEgcG5n\r\n", false),
        Clip::Empty
    );
    assert_eq!(
        powershell_clip(b"files\r\nC:\\Pics\\a.png\r\nD:\\b.jpg\r\n", true),
        Clip::Files(vec!["/mnt/c/Pics/a.png".into(), "/mnt/d/b.jpg".into()])
    );
    assert_eq!(
        powershell_clip(b"files\r\nC:\\Pics\\a.png\r\n", false),
        Clip::Files(vec!["C:\\Pics\\a.png".into()])
    );
    assert_eq!(
        powershell_clip(b"text\r\nline one\r\nline two\r\n", false),
        Clip::Text("line one\r\nline two".to_owned())
    );
    assert_eq!(powershell_clip(b"empty\r\n", false), Clip::Empty);
    assert_eq!(powershell_clip(b"", false), Clip::Empty);
}

#[test]
fn windows_paths_map_to_their_wsl_paths() {
    assert_eq!(
        wsl_path("C:\\Users\\me\\My Pictures\\a.png").as_deref(),
        Some("/mnt/c/Users/me/My Pictures/a.png")
    );
    assert_eq!(
        wsl_path("d:/shots/b.png").as_deref(),
        Some("/mnt/d/shots/b.png")
    );
    assert_eq!(
        wsl_path("\\\\wsl$\\Ubuntu\\home\\me\\a.png").as_deref(),
        Some("/home/me/a.png")
    );
    assert_eq!(
        wsl_path("\\\\wsl.localhost\\Ubuntu\\tmp\\b.png").as_deref(),
        Some("/tmp/b.png")
    );
    assert_eq!(wsl_path("\\\\server\\share\\a.png"), None);
    assert_eq!(wsl_path("A: see.png"), None);
    assert_eq!(wsl_path("/tmp/a.png"), None);
}

#[cfg(unix)]
#[test]
fn pasted_file_urls_and_wsl_windows_paths_read_as_local_image_paths() {
    assert_eq!(
        local_image_paths("file:///tmp/My%20Shot.png\nfile:///tmp/b.jpg", false).as_deref(),
        Some("/tmp/My Shot.png\n/tmp/b.jpg")
    );
    assert_eq!(local_image_paths("file:///tmp/notes.txt", false), None);
    assert_eq!(local_image_paths("see file:///tmp/a.png", false), None);
    assert_eq!(
        local_image_paths("\"C:\\Pics\\a b.png\"", true).as_deref(),
        Some("/mnt/c/Pics/a b.png")
    );
    assert_eq!(local_image_paths("C:\\Pics\\a.png", false), None);
    assert_eq!(
        local_image_paths("file:///C:/Pics/My%20Shot.png", true).as_deref(),
        Some("/mnt/c/Pics/My Shot.png")
    );
    assert_eq!(local_image_paths("hello", true), None);
}

#[cfg(unix)]
#[test]
fn a_pasted_image_file_url_becomes_a_placeholder() {
    let mut app = App::default();

    handle_paste(&mut app, "file:///tmp/My%20Shot.png".to_owned());

    assert_eq!(app.chat_input.input, "[Image #1] ");

    handle_paste(&mut app, "file:///tmp/My%20Shot.png".to_owned());
    assert_eq!(app.chat_input.input, "file:///tmp/My%20Shot.png");
}

#[test]
fn clipboard_text_without_an_image_is_pasted() {
    let mut app = App::default();
    app.paste_image.in_flight = 1;

    apply_event(&mut app, Event::Text("hello\nworld".to_owned()));

    assert_eq!(app.chat_input.input, "hello\nworld");
    assert_eq!(app.paste_image.in_flight, 0);
}

#[test]
fn a_missing_clipboard_tool_is_named_only_when_asked_explicitly() {
    let mut app = App::default();

    apply_event(&mut app, Event::NoTool { notify: false });
    assert!(notice_text(&app).is_none());

    apply_event(&mut app, Event::NoTool { notify: true });
    assert_eq!(
        notice_text(&app),
        Some("Install wl-clipboard (Wayland) or xclip (X11) to paste clipboard images.")
    );
}

#[test]
fn the_powershell_script_sets_the_text_switch_and_prints_each_kind() {
    let decode = |text: bool| {
        let bytes = base64::engine::general_purpose::STANDARD
            .decode(encoded_script(text))
            .expect("base64");
        let utf16: Vec<u16> = bytes
            .chunks_exact(2)
            .map(|pair| u16::from_le_bytes([pair[0], pair[1]]))
            .collect();
        String::from_utf16(&utf16).expect("utf-16")
    };

    assert!(decode(true).starts_with("$text = $true\n"));
    let script = decode(false);
    assert!(script.starts_with("$text = $false\n"));
    for kind in ["'files'", "'image'", "'text'", "'empty'"] {
        assert!(script.contains(kind), "{kind}");
    }
    let at = |kind: &str| script.find(kind).unwrap_or(usize::MAX);
    assert!(at("'text'") < at("GetImage()"));
}

#[test]
fn a_failed_clipboard_read_asks_to_retry_only_when_asked_explicitly() {
    let mut app = App::default();

    apply_event(&mut app, Event::ReadFailed { notify: false });
    assert!(notice_text(&app).is_none());

    apply_event(&mut app, Event::ReadFailed { notify: true });
    assert_eq!(
        notice_text(&app),
        Some("Could not read the clipboard. Try again.")
    );
}

#[test]
fn copied_files_without_an_image_paste_as_paths_only_when_the_key_pastes_text() {
    let files = || Clip::Files(vec!["/tmp/report.pdf".into(), "/tmp/notes.md".into()]);

    assert!(matches!(
        clip_event(files(), true, true),
        Event::Text(text) if text == "/tmp/report.pdf\n/tmp/notes.md"
    ));
    assert!(matches!(
        clip_event(files(), true, false),
        Event::Empty { notify: true }
    ));
    assert!(matches!(
        clip_event(Clip::Files(vec!["/tmp/a.png".into()]), true, true),
        Event::ImageFiles(paths) if paths == [PathBuf::from("/tmp/a.png")]
    ));
}
