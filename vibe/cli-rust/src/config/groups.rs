//! `/config` groups: the sidebar entries and the settings each one lists.

use crate::app::App;
use crate::config_fields::ConfigField;

/// The popular settings, listed first.
pub const COMMON: &str = "Common";
const COMMON_DESCRIPTION: &str = "The settings people change most";
/// Where a field from a server that sends no group lands.
const OTHER: &str = "Other";

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Group {
    pub name: String,
    pub description: String,
}

/// The pane the arrows move in.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Pane {
    Groups,
    #[default]
    Settings,
}

/// Common when a setting is popular, then the server's groups that hold a setting, then any other in field order.
pub fn build(fields: &[ConfigField], server: &[(String, String)]) -> Vec<Group> {
    let mut groups = Vec::new();
    if fields.iter().any(|field| field.popular) {
        groups.push(Group {
            name: COMMON.to_owned(),
            description: COMMON_DESCRIPTION.to_owned(),
        });
    }
    for (name, description) in server {
        if fields.iter().any(|field| group_of(field) == name) {
            groups.push(Group {
                name: name.clone(),
                description: description.clone(),
            });
        }
    }
    for field in fields {
        let name = group_of(field);
        if !groups.iter().any(|group| group.name == name) {
            groups.push(Group {
                name: name.to_owned(),
                description: String::new(),
            });
        }
    }
    groups
}

pub fn group_of(field: &ConfigField) -> &str {
    match field.group.as_str() {
        "" => OTHER,
        group => group,
    }
}

/// The settings `group` lists, in server order.
pub fn members<'a>(
    fields: &'a [ConfigField],
    group: &'a str,
) -> impl Iterator<Item = &'a ConfigField> + 'a {
    fields.iter().filter(move |field| match group {
        COMMON => field.popular,
        group => group_of(field) == group,
    })
}

/// The group the sidebar highlights.
pub fn selected(app: &App) -> Option<&Group> {
    let screen = &app.config_screen;
    screen.groups.get(screen.group_list.selected())
}

/// The pane the keys act on: a focused or filtering search always lists settings.
pub fn pane(app: &App) -> Pane {
    let search = &app.config_screen.search;
    match search.focused || !search.query.trim().is_empty() {
        true => Pane::Settings,
        false => app.config_screen.pane,
    }
}
