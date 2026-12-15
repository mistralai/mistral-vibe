//! Structure cells (borders, rules, scrollbars, braille art) and the blank padding around them, which a selection over painted text skips.

use ratatui::buffer::Buffer;
use ratatui::layout::Rect;

use crate::selection::cells::is_blank;
use crate::selection::region::RowSpan;

/// Structural cells painted as chrome: box borders, rules, bars, scrollbar eighths, and braille art.
fn is_structural_cell(symbol: &str) -> bool {
    let mut chars = symbol.chars();
    let Some(ch) = chars.next() else {
        return false;
    };
    if chars.next().is_some() {
        return false;
    }
    matches!(
        ch,
        '\u{2500}'..='\u{257F}'
            | '\u{2580}'..='\u{259F}'
            | '\u{2800}'..='\u{28FF}'
            | '\u{1FB82}'..='\u{1FB86}'
    )
}

/// Mark structural cells, explicit chrome, and adjacent padding as selection chrome gaps.
/// `indent_limit(border_x, y)` stops the padding a border at `border_x` claims on row `y` before indented content.
pub fn collect_chrome(
    buf: &Buffer,
    area: Rect,
    gaps: &mut Vec<RowSpan>,
    indent_limit: impl Fn(u16, u16) -> Option<u16>,
) {
    for y in area.y..area.bottom() {
        let mut is_chrome = vec![false; usize::from(area.width)];
        for (i, x) in (area.x..area.right()).enumerate() {
            let sym = buf.cell((x, y)).map_or("", |c| c.symbol());
            if is_structural_cell(sym) {
                is_chrome[i] = true;
            }
        }
        for &(gy, gx0, gx1) in gaps.iter() {
            if gy != y {
                continue;
            }
            for x in gx0.max(area.x)..=gx1.min(area.right().saturating_sub(1)) {
                is_chrome[usize::from(x - area.x)] = true;
            }
        }
        let has_text = (area.x..area.right()).enumerate().any(|(i, x)| {
            !is_chrome[i]
                && !buf
                    .cell((x, y))
                    .map_or("", |c| c.symbol())
                    .trim()
                    .is_empty()
        });
        gaps.retain(|&(gy, _, _)| gy != y);
        if !has_text {
            if area.width > 0 {
                gaps.push((y, area.x, area.right() - 1));
            }
            continue;
        }
        // Expand structural/explicit chrome into adjacent blanks while preserving preview code indentation.
        let structural = is_chrome.clone();
        for (i, &is_struct) in structural.iter().enumerate() {
            if !is_struct {
                continue;
            }
            let mut left = i;
            while left > 0 && !is_chrome[left - 1] && is_blank(buf, area.x + left as u16 - 1, y) {
                left -= 1;
                is_chrome[left] = true;
            }
            let limit = indent_limit(area.x + i as u16, y)
                .map(|col| usize::from(col.saturating_sub(area.x)).min(is_chrome.len()))
                .unwrap_or(is_chrome.len());
            let mut right = i + 1;
            while right < limit && !is_chrome[right] && is_blank(buf, area.x + right as u16, y) {
                is_chrome[right] = true;
                right += 1;
            }
        }
        // Mark leading and trailing blank margins on text rows so drags highlight only text.
        for (i, chrome) in is_chrome.iter_mut().enumerate() {
            if is_blank(buf, area.x + i as u16, y) {
                *chrome = true;
            } else {
                break;
            }
        }
        for (i, chrome) in is_chrome.iter_mut().enumerate().rev() {
            if is_blank(buf, area.x + i as u16, y) {
                *chrome = true;
            } else {
                break;
            }
        }
        let mut run: Option<(u16, u16)> = None;
        for (i, &chrome) in is_chrome.iter().enumerate() {
            let x = area.x + i as u16;
            if chrome {
                run = Some(match run {
                    Some((start, _)) => (start, x),
                    None => (x, x),
                });
            } else if let Some((x0, x1)) = run.take() {
                gaps.push((y, x0, x1));
            }
        }
        if let Some((x0, x1)) = run {
            gaps.push((y, x0, x1));
        }
    }
}
