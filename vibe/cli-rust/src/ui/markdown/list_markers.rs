//! The marker column of a list: bullets by depth, numbers, and task checkboxes.

use super::Item;

/// Each item's marker. A task's checkbox replaces its bullet, or follows its number.
pub(super) fn markers(start: Option<u64>, items: &[Item], depth: usize) -> Vec<String> {
    let base = plain_markers(start, items.len(), depth);
    base.into_iter()
        .zip(items)
        .map(|(mut marker, item)| {
            let Some(checked) = item.checked else {
                return marker;
            };
            if start.is_none() {
                marker.clear();
            }
            marker.push_str(if checked { "\u{2611} " } else { "\u{2610} " });
            marker
        })
        .collect()
}

/// Bullets cycle by depth; ordered items are `n. `, right-aligned on the widest number.
fn plain_markers(start: Option<u64>, count: usize, depth: usize) -> Vec<String> {
    const BULLETS: [&str; 5] = ["• ", "▪ ", "‣ ", "⭑ ", "◦ "];
    let Some(start) = start else {
        return vec![BULLETS[depth % BULLETS.len()].to_string(); count];
    };
    let nums: Vec<u64> = (0..count as u64).map(|i| start + i).collect();
    let symbol_size = nums
        .iter()
        .map(|n| format!("{n}. ").len())
        .max()
        .unwrap_or(0);
    nums.iter()
        .map(|n| format!("{:>width$}", format!("{n}. "), width = symbol_size + 1))
        .collect()
}
