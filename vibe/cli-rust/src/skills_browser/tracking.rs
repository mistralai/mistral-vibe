//! The analytics events `/skills` sends: each change once answered, the Shared tab and the skill pages as they are seen, a skill opened in the editor or started with the skill creator, and the new versions announced at session start; never a skill's name, path or body.

use std::collections::BTreeMap;

use serde_json::{json, Value};

use super::list::{Row, Tab};
use super::model::{self, Choice};
use super::page::Opened;
use super::pins::{importable, listed, of_skill, scope_pin};
use super::request::Outcome;
use super::State;
use crate::app::App;
use crate::server::{InstalledSkill, SkillChange, SkillScope, LOCAL_SOURCE, REGISTRY_SOURCE};
use crate::telemetry::{self, event};

/// Where a change was asked for: on the list, or on a skill's page, its picker included.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Origin {
    List,
    Page,
}

impl Origin {
    /// The screen `state` shows: a skill's page while one is open, else the list.
    pub fn of(state: &State) -> Self {
        if state.page.is_some() {
            Self::Page
        } else {
            Self::List
        }
    }

    fn as_str(self) -> &'static str {
        match self {
            Self::List => "list",
            Self::Page => "page",
        }
    }
}

/// One change as its event tells it, before its outcome is known.
#[derive(Debug, Clone, PartialEq)]
pub struct Tracked {
    event: &'static str,
    /// The scopes the change's requests write, in the order they are sent.
    scopes: Vec<SkillScope>,
    properties: BTreeMap<String, Value>,
}

impl Tracked {
    /// The shared skill `skill_id` pinned in scopes that had no pin of it; `sharing_scope` is whom its owner shares it with.
    pub fn imported(skill_id: &str, sharing_scope: Option<&str>) -> Self {
        let mut properties = json!({"skill_source": REGISTRY_SOURCE, "skill_id": skill_id});
        if let Some(scope) = sharing_scope {
            properties["sharing_scope"] = json!(scope);
        }
        Self::new(event::SKILL_IMPORTED, properties)
    }

    /// The shared skill `skill_id`'s pin moved from `previous`; `newest` when the new pin resolves to its newest version.
    pub fn updated(skill_id: &str, previous: &Choice, newest: bool) -> Self {
        let properties = json!({
            "skill_source": REGISTRY_SOURCE,
            "skill_id": skill_id,
            "previous_pin": pin_kind(previous),
            "is_newest_version": newest,
        });
        Self::new(event::SKILL_UPDATED, properties)
    }

    /// The shared skill `skill_id` unpinned.
    pub fn removed(skill_id: &str) -> Self {
        let properties = json!({"skill_source": REGISTRY_SOURCE, "skill_id": skill_id});
        Self::new(event::SKILL_REMOVED, properties)
    }

    /// `pin`'s skill turned on or off in every scope it is installed in.
    pub fn toggled(pin: &InstalledSkill, enabled: bool) -> Self {
        let mut properties = json!({"is_enabled": enabled});
        if !pin.source.is_empty() {
            properties["skill_source"] = json!(pin.source);
        }
        if let Some(skill_id) = pin.registry_id() {
            properties["skill_id"] = json!(skill_id);
        }
        Self::new(event::SKILL_TOGGLED, properties)
    }

    /// A local skill deleted from disk; `linked` when its folder was a link, so only the link went.
    pub fn deleted(linked: bool) -> Self {
        let properties = json!({"skill_source": LOCAL_SOURCE, "is_linked": linked});
        Self::new(event::SKILL_DELETED, properties)
    }

    /// The change as sent: the scopes its `changes` write, in order, the kind of pin each import sets, and the screen it was asked for on.
    pub fn sent(mut self, changes: &[SkillChange], origin: Origin) -> Self {
        self.scopes = changes.iter().filter_map(SkillChange::scope).collect();
        let pins: serde_json::Map<String, Value> = changes
            .iter()
            .filter_map(|change| match change {
                SkillChange::Import { version, scope, .. } => {
                    let kind = if version.is_some() {
                        "version"
                    } else {
                        "alias"
                    };
                    Some((scope.as_str().to_owned(), json!(kind)))
                }
                _ => None,
            })
            .collect();
        if !pins.is_empty() {
            self.properties
                .insert("pins".to_owned(), Value::Object(pins));
        }
        self.properties
            .insert("from".to_owned(), json!(origin.as_str()));
        self
    }

    fn new(name: &'static str, properties: Value) -> Self {
        Self {
            event: name,
            scopes: Vec::new(),
            properties: telemetry::bmap(properties),
        }
    }
}

/// The open page's shared skill `skill_id` pinned in `scope` to `choice`: imported there when the scope held no pin of it, updated when it held another; nothing when it held this one.
pub(super) fn pinned(
    state: &State,
    skill_id: &str,
    scope: SkillScope,
    choice: &Choice,
) -> Option<Tracked> {
    let page = state.page.as_ref();
    let previous = page
        .and_then(|page| scope_pin(state, page, scope))
        .and_then(Choice::of);
    let Some(previous) = previous else {
        return Some(Tracked::imported(skill_id, sharing_scope(state, skill_id)));
    };
    if previous == *choice {
        return None;
    }
    let versions = page.map_or(&[][..], |page| page.versions.as_slice());
    let newest = versions.iter().map(|version| version.version).max();
    let is_newest = newest.is_some() && model::version_of(versions, choice) == newest;
    Some(Tracked::updated(skill_id, &previous, is_newest))
}

/// Whom the owner of the shared skill `skill_id` shares it with, as the catalog says.
pub(super) fn sharing_scope<'a>(state: &'a State, skill_id: &str) -> Option<&'a str> {
    let entry = state.catalog.entry(skill_id)?;
    Some(entry.sharing_scope.as_str()).filter(|scope| !scope.is_empty())
}

/// Send `tracked` with how its change went: `status`, whether a running turn holds it until it ends, and when a request failed, its `error_type` and the scopes the requests before it wrote.
pub(super) fn record(app: &App, tracked: Tracked, outcome: &Outcome) {
    let Tracked {
        event,
        scopes,
        mut properties,
    } = tracked;
    if !scopes.is_empty() {
        if let Some(failure) = &outcome.error {
            let landed: Vec<_> = scopes.iter().take(failure.landed).copied().collect();
            properties.insert("landed_scopes".to_owned(), json!(names(&landed)));
        }
        properties.insert("scopes".to_owned(), json!(names(&scopes)));
    }
    properties.insert("is_pending".to_owned(), json!(outcome.parked()));
    let failure = outcome.error.as_ref().map(|failure| failure.code.as_str());
    status(&mut properties, failure);
    telemetry::record(app, event, properties);
}

/// A skill's page shown: what the skill is, the tab it was opened from, whether a search narrowed that tab when it was opened, and for a shared skill whether it is in My Skills.
pub(super) fn viewed(app: &App, opened: &Opened, searched: bool) {
    let state = &app.skills_browser;
    let tab = match opened.from {
        Row::Catalog(_) => "shared",
        _ => "my_skills",
    };
    let mut properties = json!({"tab": tab, "has_search_query": searched});
    match opened.subject.skill_id() {
        Some(skill_id) => {
            properties["skill_source"] = json!(REGISTRY_SOURCE);
            properties["skill_id"] = json!(skill_id);
            properties["is_imported"] = json!(opened.subject.installed());
            if let Some(scope) = sharing_scope(state, skill_id) {
                properties["sharing_scope"] = json!(scope);
            }
        }
        None => {
            let source = listed(state, opened.subject.name()).map(|pin| pin.source.as_str());
            if let Some(source) = source.filter(|source| !source.is_empty()) {
                properties["skill_source"] = json!(source);
            }
        }
    }
    telemetry::record(app, event::SKILL_VIEWED, telemetry::bmap(properties));
}

/// The first time an opening shows the Shared tab with its catalog answered: how many shared skills the tab lists, how many of those are in My Skills already, or why it lists none.
pub(super) fn catalog_viewed(app: &mut App) {
    let state = &app.skills_browser;
    let on_screen = state.open && state.tab == Tab::Shared && state.page.is_none();
    if !on_screen || state.catalog_pending || state.catalog_viewed {
        return;
    }
    let catalog = &state.catalog;
    let failure = match (catalog.authenticated(), catalog.loaded()) {
        (false, _) => Some("unauthenticated"),
        (true, false) => Some("unavailable"),
        (true, true) => None,
    };
    let listed: Vec<_> = importable(state).collect();
    let imported = listed
        .iter()
        .filter(|entry| of_skill(state, &entry.skill_id).is_some())
        .count();
    let counts = json!({"nb_skills": listed.len(), "nb_imported": imported});
    let mut properties = telemetry::bmap(counts);
    status(&mut properties, failure);
    app.skills_browser.catalog_viewed = true;
    telemetry::record(app, event::SKILL_CATALOG_VIEWED, properties);
}

/// A local skill's `SKILL.md` handed to the editor: the user meant to edit it.
pub(super) fn editor_opened(app: &App) {
    let properties = telemetry::bmap(json!({"skill_source": LOCAL_SOURCE}));
    telemetry::record(app, event::SKILL_OPENED, properties);
}

/// The skill creator left in the composer for a new skill.
pub(super) fn creation_started(app: &App) {
    telemetry::record(app, event::SKILL_CREATION_STARTED, BTreeMap::new());
}

/// The new versions announced at session start: how many pinned skills have one.
pub(super) fn update_notice_rendered(app: &App, nb_skills: usize) {
    let properties = telemetry::bmap(json!({"nb_skills": nb_skills}));
    telemetry::record(app, event::SKILL_UPDATE_NOTICE_RENDERED, properties);
}

fn status(properties: &mut BTreeMap<String, Value>, failure: Option<&str>) {
    let status = if failure.is_some() {
        "error"
    } else {
        "success"
    };
    properties.insert("status".to_owned(), json!(status));
    if let Some(error_type) = failure {
        properties.insert("error_type".to_owned(), json!(error_type));
    }
}

fn names(scopes: &[SkillScope]) -> Vec<&'static str> {
    scopes.iter().map(|scope| scope.as_str()).collect()
}

fn pin_kind(choice: &Choice) -> &'static str {
    match choice {
        Choice::Version(_) => "version",
        Choice::Alias(_) => "alias",
    }
}
