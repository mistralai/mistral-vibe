//! Group shell approval paths once, without changing the requested permissions.

use std::collections::{BTreeMap, BTreeSet};
use std::path::{is_separator, Path};

use crate::server::ApprovalDetail;

const INLINE_LIMIT: usize = 3;

#[derive(Default)]
pub struct ShellPermissions {
    pub labels: Vec<String>,
    pub paths: Vec<(String, bool)>,
    pub groups: Vec<PathGroup>,
    pub expanded: bool,
    pub has_sensitive: bool,
    pub(crate) path_rows: Vec<usize>,
    pub(crate) group_rows: Vec<usize>,
    pub(crate) collapsed_scroll: usize,
    pub(crate) collapsed_scrollbar: bool,
}

pub struct PathGroup {
    pub directory: String,
    pub files: Vec<String>,
    pub images: bool,
    pub(crate) file_rows: Vec<usize>,
}

impl ShellPermissions {
    pub fn new(detail: &ApprovalDetail) -> Self {
        let mut result = Self::default();
        if detail.effect.kind != "shell" {
            return result;
        }
        let mut outside = BTreeSet::new();
        let mut sensitive = BTreeSet::new();
        let mut standalone = BTreeSet::new();
        for permission in &detail.required_permissions {
            let path = permission.invocation_pattern.as_str();
            result.has_sensitive |= permission.secret || permission.scope == "file_pattern";
            if path.is_empty() {
                continue;
            }
            match permission.scope.as_str() {
                "outside_directory" => {
                    outside.insert(path);
                    if permission.path_scope_root.as_deref() == Some(path) {
                        standalone.insert(path);
                    }
                    if permission.secret {
                        sensitive.insert(path);
                    }
                }
                "file_pattern" => {
                    sensitive.insert(path);
                }
                _ => {}
            }
        }
        for permission in &detail.required_permissions {
            let path = permission.invocation_pattern.as_str();
            if matches!(
                permission.scope.as_str(),
                "outside_directory" | "file_pattern"
            ) && outside.contains(path)
            {
                continue;
            }
            if !permission.label.is_empty() {
                result.labels.push(permission.label.clone());
            }
        }
        let mut siblings = BTreeMap::<_, Vec<String>>::new();
        for path in outside {
            let file = Path::new(path);
            let protected = sensitive.contains(path);
            let foldable = !protected
                && !standalone.contains(path)
                && file.is_absolute()
                && !path.contains(['*', '?', '['])
                && !path.ends_with(is_separator)
                && !path
                    .split(is_separator)
                    .any(|part| matches!(part, "." | ".."));
            if let Some(parent) = file.parent().and_then(Path::to_str).filter(|_| foldable) {
                siblings.entry(parent).or_default().push(path.to_owned());
            } else {
                result.paths.push((path.to_owned(), protected));
            }
        }
        result.paths.sort_by_key(|(_, sensitive)| !sensitive);
        let home = crate::utils::paths::user_home();
        for (directory, files) in siblings {
            let parent = Path::new(directory);
            if files.len() <= INLINE_LIMIT
                || parent.parent().is_none()
                || Some(parent) == home.as_deref()
            {
                result
                    .paths
                    .extend(files.into_iter().map(|file| (file, false)));
                continue;
            }
            result.groups.push(PathGroup {
                directory: directory.to_owned(),
                images: files
                    .iter()
                    .all(|path| crate::paste_path::is_image_path(path)),
                files,
                file_rows: Vec::new(),
            });
        }
        result
    }
}
