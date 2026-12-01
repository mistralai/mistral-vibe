//! Picks the clipboard reader for the platform the CLI runs on.

use std::sync::OnceLock;

use crate::terminal_detect::EnvSource;

use super::parse::Clip;

/// The copied files, else an image, else the text when `text` asks for it.
#[cfg(target_os = "macos")]
pub fn read_clipboard(_text: bool) -> Clip {
    super::macos::read()
}

/// The copied files, else an image, else the text when `text` asks for it.
#[cfg(windows)]
pub fn read_clipboard(text: bool) -> Clip {
    super::windows::read(text, false).unwrap_or(Clip::Empty)
}

/// The copied files, else an image, else the text; WSL reads the Windows clipboard first.
#[cfg(all(unix, not(target_os = "macos")))]
pub fn read_clipboard(text: bool) -> Clip {
    let linux = || super::linux::read(text, &crate::terminal_detect::Env);
    match is_wsl().then(|| super::windows::read(text, true)).flatten() {
        None => linux(),
        Some(Clip::Failed) => match linux() {
            Clip::Empty | Clip::NoTool => Clip::Failed,
            clip => clip,
        },
        Some(clip) => clip,
    }
}

/// A WSL shell, also when its environment lost the WSL variables (an SSH login into WSL).
pub fn is_wsl() -> bool {
    static WSL: OnceLock<bool> = OnceLock::new();
    *WSL.get_or_init(|| {
        cfg!(target_os = "linux")
            && (crate::terminal_detect::is_wsl(&crate::terminal_detect::Env)
                || std::fs::read_to_string("/proc/sys/kernel/osrelease")
                    .is_ok_and(|release| release.to_ascii_lowercase().contains("microsoft")))
    })
}

/// The Linux clipboard tools, one per display server.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LinuxTool {
    WlPaste,
    Xclip,
}

impl LinuxTool {
    pub fn program(self) -> &'static str {
        match self {
            Self::WlPaste => "wl-paste",
            Self::Xclip => "xclip",
        }
    }
}

/// The tool for the display server in use, among those `installed`: Wayland first, then X11.
pub fn linux_tool(env: &dyn EnvSource, installed: impl Fn(&str) -> bool) -> Option<LinuxTool> {
    let wayland = env.present("WAYLAND_DISPLAY").then_some(LinuxTool::WlPaste);
    let x11 = env.present("DISPLAY").then_some(LinuxTool::Xclip);
    [wayland, x11]
        .into_iter()
        .flatten()
        .find(|tool| installed(tool.program()))
}

/// What a paste reads from a Linux clipboard: a uri-list, a PNG, or text through this tool's target.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum LinuxContent {
    Files,
    Image,
    Text(&'static str),
}

/// UTF-8 X11 targets, matched exactly as X11 atoms are; Latin-1 `STRING` and `TEXT` are left out.
const X11_TEXT_TARGETS: [&str; 2] = ["UTF8_STRING", "text/plain;charset=utf-8"];

/// The contents to read, in order, from the types the clipboard lists; on the text-paste key, plain text wins over the image office apps attach to it.
pub fn linux_contents(listed: &str, text: bool, tool: LinuxTool) -> Vec<LinuxContent> {
    let types: Vec<&str> = listed.lines().map(str::trim).collect();
    let offered = |kind: &str| types.iter().any(|listed| listed.eq_ignore_ascii_case(kind));
    let text_target = match tool {
        LinuxTool::WlPaste => types
            .iter()
            .any(|kind| {
                kind.to_ascii_lowercase().starts_with("text/plain") || *kind == "UTF8_STRING"
            })
            .then_some("text"),
        LinuxTool::Xclip => X11_TEXT_TARGETS
            .into_iter()
            .find(|target| types.contains(target)),
    };
    let text = text_target.filter(|_| text).map(LinuxContent::Text);
    [
        offered("text/uri-list").then_some(LinuxContent::Files),
        text,
        (offered("image/png") && text.is_none()).then_some(LinuxContent::Image),
    ]
    .into_iter()
    .flatten()
    .collect()
}
