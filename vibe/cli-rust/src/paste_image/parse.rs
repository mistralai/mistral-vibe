//! Parsing what the clipboard tools print.

use std::path::PathBuf;

use base64::Engine;

use super::PNG_MAGIC;

/// What the clipboard holds, in the order a paste looks for it.
#[derive(Debug, PartialEq, Eq)]
pub enum Clip {
    /// Files copied in a file manager.
    Files(Vec<PathBuf>),
    /// A PNG image.
    Image(Vec<u8>),
    Text(String),
    Empty,
    /// No tool can read the clipboard.
    NoTool,
    /// The tool failed to read it.
    Failed,
}

/// The local files of a `text/uri-list`, skipping comments and non-file URIs.
pub fn uri_list(text: &str) -> Vec<PathBuf> {
    text.lines()
        .map(str::trim)
        .filter(|line| !line.is_empty() && !line.starts_with('#'))
        .filter_map(file_url_path)
        .collect()
}

/// The local path of a `file://` URL.
pub fn file_url_path(text: &str) -> Option<PathBuf> {
    let url = url::Url::parse(text.trim()).ok()?;
    if url.scheme() != "file" {
        return None;
    }
    url.to_file_path().ok()
}

/// The output of the PowerShell clipboard script: a `files`, `image`, `text` or `empty` line, then its payload.
pub fn powershell_clip(output: &[u8], wsl: bool) -> Clip {
    let output = String::from_utf8_lossy(output);
    let output = output.trim_start_matches('\u{feff}');
    let (kind, payload) = output.split_once('\n').unwrap_or((output, ""));
    match kind.trim() {
        "files" => Clip::Files(
            payload
                .lines()
                .map(str::trim)
                .filter(|line| !line.is_empty())
                .map(|path| match wsl {
                    true => wsl_path(path).map_or_else(|| PathBuf::from(path), PathBuf::from),
                    false => PathBuf::from(path),
                })
                .collect(),
        ),
        "image" => base64::engine::general_purpose::STANDARD
            .decode(payload.trim())
            .ok()
            .filter(|data| data.starts_with(PNG_MAGIC))
            .map_or(Clip::Empty, Clip::Image),
        "text" => {
            let text = payload.strip_suffix('\n').unwrap_or(payload);
            Clip::Text(text.strip_suffix('\r').unwrap_or(text).to_owned())
        }
        _ => Clip::Empty,
    }
}

/// The WSL path of a Windows drive path (`C:\a` → `/mnt/c/a`) or of a path inside the distro (`\\wsl$\Ubuntu\a` → `/a`).
pub fn wsl_path(path: &str) -> Option<String> {
    let path = path.trim();
    if crate::paste_path::is_windows_drive_path(path) {
        let rest = path[2..].trim_start_matches(['\\', '/']).replace('\\', "/");
        let drive = path[..1].to_ascii_lowercase();
        return Some(
            format!("/mnt/{drive}/{rest}")
                .trim_end_matches('/')
                .to_owned(),
        );
    }
    let unc = path.replace('/', "\\");
    let inside = ["\\\\wsl$\\", "\\\\wsl.localhost\\"]
        .iter()
        .find_map(|prefix| {
            unc.get(prefix.len()..)
                .filter(|_| unc.to_ascii_lowercase().starts_with(prefix))
        })?;
    let (_distro, rest) = inside.split_once('\\').unwrap_or((inside, ""));
    Some(format!("/{}", rest.replace('\\', "/")))
}
