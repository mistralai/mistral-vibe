//! The Linux and BSD clipboard through `wl-paste` (Wayland) or `xclip` (X11).

use std::path::Path;
use std::process::Command;

use crate::terminal_detect::EnvSource;

use super::clipboard::{linux_contents, linux_tool, LinuxContent, LinuxTool as Tool};
use super::parse::{uri_list, Clip};
use super::process::{capture, Ran};
use super::{PNG_MAGIC, READ_TIMEOUT};

/// Lists the offered types once, then reads only what a paste uses.
pub fn read(text: bool, env: &dyn EnvSource) -> Clip {
    let installed = |name: &str| on_path(name, env);
    let Some(tool) = linux_tool(env, installed) else {
        return match env.present("WAYLAND_DISPLAY") || env.present("DISPLAY") {
            true => Clip::NoTool,
            false => Clip::Empty,
        };
    };
    let Ran::Output(listed) = run(tool, None) else {
        return Clip::Empty;
    };
    for content in linux_contents(&String::from_utf8_lossy(&listed), text, tool) {
        let kind = match content {
            LinuxContent::Files => "text/uri-list",
            LinuxContent::Image => "image/png",
            LinuxContent::Text(target) => target,
        };
        let Ran::Output(output) = run(tool, Some(kind)) else {
            return Clip::Failed;
        };
        match content {
            LinuxContent::Files => {
                let files = uri_list(&String::from_utf8_lossy(&output));
                if !files.is_empty() {
                    return Clip::Files(files);
                }
            }
            LinuxContent::Image if output.starts_with(PNG_MAGIC) => return Clip::Image(output),
            LinuxContent::Image => {}
            LinuxContent::Text(_) => {
                return Clip::Text(String::from_utf8_lossy(&output).into_owned())
            }
        }
    }
    Clip::Empty
}

/// Read `kind`, or list the offered types without one.
fn run(tool: Tool, kind: Option<&str>) -> Ran {
    let mut command = Command::new(tool.program());
    match (tool, kind) {
        (Tool::WlPaste, Some(kind)) => command.args(["--no-newline", "--type", kind]),
        (Tool::WlPaste, None) => command.arg("--list-types"),
        (Tool::Xclip, kind) => command.args([
            "-selection",
            "clipboard",
            "-o",
            "-t",
            kind.unwrap_or("TARGETS"),
        ]),
    };
    capture(&mut command, READ_TIMEOUT)
}

fn on_path(name: &str, env: &dyn EnvSource) -> bool {
    env.get("PATH").is_some_and(|path| {
        std::env::split_paths(&path).any(|dir| Path::new(&dir).join(name).is_file())
    })
}
