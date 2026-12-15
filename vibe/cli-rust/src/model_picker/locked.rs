//! Plan-locked models: listed under their own heading to upsell the account's plan offer, never picked.

use serde_json::json;

use super::{rows, Row};
use crate::app::{App, ModelOption};
use crate::config_write::Scope;
use crate::startup::banners::active_offer;
use crate::telemetry::{self, bmap, event};

/// Heading of the locked models, listed after the usable ones.
pub const UPGRADE_TO_USE_LABEL: &str = "Upgrade to use";
/// The line under the list when the user has the plan, but not on this API key.
pub const SWITCH_KEY_NOTE: &str =
    "You have Vibe Pro, but this API key does not use it. Run `vibe --setup` to use it.";
/// The line under the list once Enter opened the upgrade link.
pub const OPENING_NOTE: &str =
    "Opening the Vibe Pro plans in your browser. If your browser did not open, press c to copy the link.";
/// The `source` of the `vibe.upsell.*` events, the one the model upgrade banner sends on web and mobile.
const SOURCE: &str = "code_model_upgrade";

/// What the active account offers on the locked rows.
pub enum Offer {
    /// The user has Vibe Pro, but not on this API key: nothing to open.
    SwitchKey,
    /// Upgrade on the Vibe Pro plans page at this URL.
    Upgrade(String),
}

fn offer(app: &App) -> Option<Offer> {
    let offer = active_offer(app)?;
    Some(match offer.switch_key {
        true => Offer::SwitchKey,
        false => Offer::Upgrade(offer.url),
    })
}

/// Indexes into `locked` of the listed models: all of them with an offer, else only the pinned one.
pub fn listed(app: &App) -> Vec<usize> {
    let picker = &app.model_picker;
    let all = offer(app).is_some();
    let pinned = |model: &ModelOption| picker.is_pinned && model.alias == picker.current_model;
    (0..picker.locked.len())
        .filter(|&i| all || pinned(&picker.locked[i]))
        .collect()
}

/// The highlighted locked model's alias and the account's offer, when the cursor is on a locked row.
pub fn highlighted(app: &App) -> Option<(String, Option<Offer>)> {
    let Row::Locked(i) = rows(app).get(app.model_picker.list.selected()).copied()? else {
        return None;
    };
    Some((app.model_picker.locked.get(i)?.alias.clone(), offer(app)))
}

/// Enter on a locked row opens the upgrade link, `s` does nothing: the model never
/// changes. False off a locked row.
pub fn select(app: &mut App, scope: Scope) -> bool {
    let Some((alias, offer)) = highlighted(app) else {
        return false;
    };
    if let (Some(Offer::Upgrade(url)), Scope::Saved) = (offer, scope) {
        crate::external_url::open(&url);
        app.model_picker.search.focused = false;
        app.model_picker.opened_upgrade = Some(alias.clone());
        record(app, event::UPSELL_CTA_CLICKED, &alias);
    }
    true
}

/// `c` on a locked row copies the upgrade link.
pub fn copy_link(app: &mut App) {
    let Some((alias, Some(Offer::Upgrade(url)))) = highlighted(app) else {
        return;
    };
    let verified = crate::clipboard::copy_to_clipboard(&url);
    crate::ui::notice::copied_as(app, "Copied to clipboard", "Copied", verified);
    record(app, event::UPSELL_CTA_CLICKED, &alias);
}

/// The line under the list for the highlighted locked row, if any.
pub fn note(app: &App) -> Option<String> {
    match highlighted(app)? {
        (_, Some(Offer::SwitchKey)) => Some(SWITCH_KEY_NOTE.to_owned()),
        (alias, Some(Offer::Upgrade(_))) => (app.model_picker.opened_upgrade.as_deref()
            == Some(&alias))
        .then(|| OPENING_NOTE.to_owned()),
        (_, None) => None,
    }
}

/// `vibe.upsell.rendered` once per opening for each locked model listed with the upgrade link,
/// also when the link or the model appears while the picker is open.
pub fn rendered(app: &mut App) {
    let Some(Offer::Upgrade(_)) = offer(app) else {
        return;
    };
    for i in listed(app) {
        let alias = app.model_picker.locked[i].alias.clone();
        if app.model_picker.rendered_upsells.insert(alias.clone()) {
            record(app, event::UPSELL_RENDERED, &alias);
        }
    }
}

/// The properties the web and mobile apps send with the same events, for this surface.
fn record(app: &App, name: &'static str, alias: &str) {
    let properties = json!({"source": SOURCE, "model": alias, "surface": "cli"});
    telemetry::record(app, name, bmap(properties));
}
