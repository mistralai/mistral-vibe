//! The macOS clipboard through `osascript`, converting TIFF images with `sips`.

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};

use tempfile::Builder;

use super::parse::Clip;
use super::process::{capture, run_with_timeout, Ran};
use super::{PNG_MAGIC, READ_TIMEOUT};

const FILE_URLS_SCRIPT: &str = r#"ObjC.import("AppKit");
const options = $.NSDictionary.dictionaryWithObjectForKey(true, $.NSPasteboardURLReadingFileURLsOnlyKey);
const urls = $.NSPasteboard.generalPasteboard.readObjectsForClassesOptions($([$.NSURL]), options);
urls.js.map((url) => url.path.js).join("\n")"#;

// Finder copies also carry the file icon as an image, so file URLs win.
pub fn read() -> Clip {
    let files = read_files();
    if !files.is_empty() {
        return Clip::Files(files);
    }
    read_image()
        .filter(|data| data.starts_with(PNG_MAGIC))
        .map_or(Clip::Empty, Clip::Image)
}

fn read_files() -> Vec<PathBuf> {
    let mut command = Command::new("osascript");
    command.args(["-l", "JavaScript", "-e", FILE_URLS_SCRIPT]);
    match capture(&mut command, READ_TIMEOUT) {
        Ran::Output(output) => {
            crate::paste_files::parse_clipboard_files(&String::from_utf8_lossy(&output))
        }
        Ran::Missing | Ran::Failed => Vec::new(),
    }
}

fn read_image() -> Option<Vec<u8>> {
    if let Some(data) = read_class("PNGf") {
        return Some(data);
    }
    let tiff = read_class("TIFF")?;
    convert_to_png_via_sips(&tiff)
}

fn read_class(four_cc: &str) -> Option<Vec<u8>> {
    let mut file = Builder::new().suffix(".bin").tempfile().ok()?;
    file.flush().ok()?;
    let path = applescript_string(file.path());
    let script = format!(
        "set targetFile to POSIX file \"{path}\"\ntry\n    set imgData to the clipboard as «class {four_cc}»\non error\n    return\nend try\nset fh to open for access targetFile with write permission\nset eof of fh to 0\nwrite imgData to fh\nclose access fh\n"
    );
    let mut command = Command::new("osascript");
    command.args(["-e", &script]);
    if !run_with_timeout(&mut command, Stdio::null(), READ_TIMEOUT) {
        return None;
    }
    fs::read(file.path()).ok().filter(|data| !data.is_empty())
}

fn convert_to_png_via_sips(data: &[u8]) -> Option<Vec<u8>> {
    let mut source = Builder::new().suffix(".tiff").tempfile().ok()?;
    source.write_all(data).ok()?;
    source.flush().ok()?;
    let output = Builder::new().suffix(".png").tempfile().ok()?;
    let output_path = output.into_temp_path();
    fs::remove_file(&output_path).ok()?;
    let mut command = Command::new("sips");
    command.args([
        "-s",
        "format",
        "png",
        source.path().to_str()?,
        "--out",
        output_path.to_str()?,
    ]);
    if !run_with_timeout(&mut command, Stdio::null(), READ_TIMEOUT) {
        return None;
    }
    fs::read(&output_path)
        .ok()
        .filter(|bytes| bytes.starts_with(PNG_MAGIC))
}

fn applescript_string(path: &Path) -> String {
    path.to_string_lossy()
        .replace('\\', "\\\\")
        .replace('"', "\\\"")
}
