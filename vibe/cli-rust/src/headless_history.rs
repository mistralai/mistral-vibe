//! Bounded paginated history reads, for headless output and `/export`.

use std::sync::Arc;

use anyhow::{bail, Context, Result};
use serde_json::{json, Value};

use crate::server::{method, Client, RequestFailure};

const HISTORY_PAGE_LIMIT: usize = 500;
/// The cap of a headless run's history read.
pub const HEADLESS_MAX_ENTRIES: usize = 10_000;

/// Read the full history, at most `max_entries`: page backward from the latest window, then reverse.
/// A page too large for one frame is retried, and later pages asked, at half the limit.
pub async fn read_history(
    client: &Arc<Client>,
    session_id: &str,
    max_entries: usize,
) -> Result<Value> {
    let mut pages: Vec<Vec<Value>> = Vec::new();
    let mut total = 0;
    let mut cursor: Option<String> = None;
    let mut limit = HISTORY_PAGE_LIMIT;
    loop {
        let resp = match client
            .request(
                method::SESSION_HISTORY_LIST,
                json!({
                    "sessionId": session_id,
                    "page": {
                        "cursor": cursor.as_deref(),
                        "limit": limit,
                        "direction": "backward",
                    },
                }),
            )
            .await
        {
            Err(error)
                if limit > 1
                    && matches!(
                        error.downcast_ref::<RequestFailure>(),
                        Some(RequestFailure::FrameTooLarge(_))
                    ) =>
            {
                limit /= 2;
                continue;
            }
            resp => resp?,
        };
        let page = resp
            .get("items")
            .and_then(Value::as_array)
            .context("session/history/list response missing items")?
            .clone();
        total += page.len();
        if total > max_entries {
            bail!("session history exceeds {max_entries} entries");
        }
        let next = resp
            .get("nextCursor")
            .and_then(Value::as_str)
            .map(str::to_owned);
        if page.is_empty() && next.is_some() {
            bail!("session/history/list returned an empty page with a cursor");
        }
        pages.push(page);
        if next.is_none() {
            break;
        }
        if next == cursor {
            bail!("session/history/list returned a repeated cursor");
        }
        cursor = next;
    }
    // Pages arrive newest-first; each page is internally ascending.
    let entries = pages.into_iter().rev().flatten().collect();
    Ok(Value::Array(entries))
}
