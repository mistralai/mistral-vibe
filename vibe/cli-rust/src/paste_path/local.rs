//! Pasted `file://` URLs, and Windows paths under WSL, read as local image paths.

use crate::paste_image::{file_url_path, wsl_path};

use super::{is_image_path, strip_matched_quotes, MAX_PASTED_PATHS};

/// The local paths of a paste of image `file://` URLs or, under WSL, Windows image paths, one per line.
pub fn local_image_paths(pasted: &str, wsl: bool) -> Option<String> {
    if !wsl && !pasted.trim_start().starts_with("file://") {
        return None;
    }
    let lines: Vec<&str> = pasted
        .lines()
        .map(str::trim)
        .filter(|line| !line.is_empty())
        .collect();
    if lines.is_empty() || lines.len() > MAX_PASTED_PATHS {
        return None;
    }
    let paths = lines
        .into_iter()
        .map(|line| local_path(strip_matched_quotes(line), wsl))
        .collect::<Option<Vec<String>>>()?;
    paths
        .iter()
        .all(|path| is_image_path(path))
        .then(|| paths.join("\n"))
}

fn local_path(line: &str, wsl: bool) -> Option<String> {
    if line.starts_with("file://") {
        let path = file_url_path(line)?.to_string_lossy().into_owned();
        // `file:///C:/a.png` reads as `/C:/a.png` here: WSL maps the drive.
        let drive = wsl.then(|| wsl_path(&path[1..])).flatten();
        return Some(drive.unwrap_or(path));
    }
    wsl.then(|| wsl_path(line)).flatten()
}
