//! The outlines folded-open groups paint down their left edge, for clicks and the pointer.

use std::ops::Range;

/// One painted outline: a click on its rows and columns folds `key`.
#[derive(Clone, Debug)]
pub struct Outline {
    pub rows: Range<u16>,
    pub columns: Range<u16>,
    pub key: String,
}

impl Outline {
    pub fn contains(&self, (x, y): (u16, u16)) -> bool {
        self.rows.contains(&y) && self.columns.contains(&x)
    }
}

/// What a click folds: `key`, the header row it counts as, and whether it hit an open group's outline.
pub struct FoldTarget<'a> {
    pub key: &'a str,
    pub header: Option<u16>,
    pub outline: bool,
}

/// What a click at `at` folds: the group whose outline is there, else the entry or group painted on its row.
pub fn fold_target_at<'a>(
    outlines: &'a [Outline],
    entries: &'a [(u16, u16, Option<u16>, String)],
    at: (u16, u16),
) -> Option<FoldTarget<'a>> {
    if let Some(outline) = outlines.iter().find(|outline| outline.contains(at)) {
        let key = &outline.key;
        return Some(FoldTarget {
            key,
            header: None,
            outline: true,
        });
    }
    entries
        .iter()
        .find(|(top, bottom, _, _)| (*top..*bottom).contains(&at.1))
        .map(|(_, _, header, id)| FoldTarget {
            key: id,
            header: *header,
            outline: false,
        })
}
