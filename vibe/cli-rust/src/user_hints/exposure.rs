//! Per-profile CLI tip budget and lifetime counts stored in cache.toml.

use toml_edit::{value, Array, DocumentMut, Item, Table};

use super::catalog::{self, TipContext};
use crate::clock;
use crate::ui::rng::Rng;
use crate::utils::cache_store;

const SECTION: &str = "user_hints";
const RECENT: &str = "recent_ms";
const COUNTS: &str = "counts";
const HOUR_MS: i64 = 60 * 60 * 1000;
const DAY_MS: i64 = 24 * HOUR_MS;
const MAX_PER_DAY: usize = 3;
const MAX_PER_TIP: i64 = 3;

pub(super) fn pick(rng: &mut Rng, ctx: TipContext) -> Option<(&'static str, &'static str)> {
    let section = cache_store::read_section(SECTION).unwrap_or_default();
    let now = now_ms();
    let recent = recent_exposures(&section, now);
    if !allows_exposure(&recent, now) {
        return None;
    }
    let mut candidates = Vec::new();
    let mut fewest = MAX_PER_TIP - 1;
    for (id, text) in catalog::eligible_entries(ctx) {
        let views = views(&section, id);
        if views < fewest {
            fewest = views;
            candidates.clear();
        }
        if views == fewest {
            candidates.push((id, text));
        }
    }
    if candidates.is_empty() {
        return None;
    }
    Some(candidates[(rng.next_u64() % candidates.len() as u64) as usize])
}

/// Recheck under the file lock: another terminal may have shown a tip since selection.
pub(super) fn claim(id: &str) -> bool {
    cache_store::try_modify(|doc| record(doc, id, now_ms())).unwrap_or(false)
}

fn now_ms() -> i64 {
    (clock::unix_now_seconds() * 1000.0) as i64
}

fn recent_exposures(section: &Table, now: i64) -> Vec<i64> {
    section
        .get(RECENT)
        .and_then(Item::as_array)
        .into_iter()
        .flatten()
        .filter_map(|entry| entry.as_integer())
        .filter(|&at| now.saturating_sub(at) < DAY_MS)
        .collect()
}

fn allows_exposure(recent: &[i64], now: i64) -> bool {
    recent.len() < MAX_PER_DAY && recent.iter().all(|&at| now.saturating_sub(at) >= HOUR_MS)
}

fn views(section: &Table, id: &str) -> i64 {
    section
        .get(COUNTS)
        .and_then(|counts| counts.get(id))
        .and_then(Item::as_integer)
        .unwrap_or_default()
        .max(0)
}

fn record(doc: &mut DocumentMut, id: &str, now: i64) -> bool {
    let Some(section) = doc
        .entry(SECTION)
        .or_insert(Item::Table(Table::new()))
        .as_table_mut()
    else {
        return false;
    };
    let recent = recent_exposures(section, now);
    let views = views(section, id);
    if !allows_exposure(&recent, now) || views >= MAX_PER_TIP {
        return false;
    }
    let Some(counts) = section
        .entry(COUNTS)
        .or_insert(Item::Table(Table::new()))
        .as_table_mut()
    else {
        return false;
    };
    counts.insert(id, value(views + 1));
    let recent: Array = recent.into_iter().chain([now]).collect();
    section.insert(RECENT, value(recent));
    true
}

#[cfg(test)]
mod tests;
