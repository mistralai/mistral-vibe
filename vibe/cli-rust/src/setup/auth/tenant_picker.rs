//! Shared side-by-side Organization | Workspace picker used by onboarding and OIDC migration.

mod input;

use ratatui::layout::Rect;

use super::oidc_tenants::{
    fuzzy_sort, group_organizations, OidcTenantOption, OidcTenantRef, OrgGroup,
};
use crate::hints::{self, action, key, Hint};
use crate::option_list::{MultiAction, OptionList};

pub const MAX_VISIBLE_ROWS: usize = 8;
pub const SPLIT_MIN_WIDTH: u16 = 56;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum PickerPane {
    #[default]
    Organizations,
    Workspaces,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PickerRow {
    pub label: String,
    pub detail: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PickerOutcome {
    None,
    Selected {
        organization_id: String,
        workspace_id: String,
    },
    Skipped,
}

#[derive(Debug, Default)]
pub struct TenantPicker {
    pub tenants: Vec<OidcTenantOption>,
    pub focus: PickerPane,
    pub org_filter: String,
    pub ws_filter: String,
    pub org_list: OptionList<MultiAction>,
    pub ws_list: OptionList<MultiAction>,
    pub org_pane_area: Rect,
    pub ws_pane_area: Rect,
    pub preferred_org_id: Option<String>,
    pub preferred_ws_id: Option<String>,
    pub error: Option<String>,
}

impl TenantPicker {
    pub fn new(
        tenants: Vec<OidcTenantOption>,
        suggested: Option<&OidcTenantRef>,
        current: Option<&OidcTenantRef>,
    ) -> Self {
        let preferred_org_id = suggested
            .and_then(|r| r.organization_id.clone())
            .or_else(|| current.and_then(|r| r.organization_id.clone()));
        let preferred_ws_id = suggested
            .and_then(|r| r.workspace_id.clone())
            .or_else(|| current.and_then(|r| r.workspace_id.clone()));
        let mut picker = Self {
            tenants,
            preferred_org_id,
            preferred_ws_id,
            ..Default::default()
        };
        let orgs = picker.org_groups();
        let initial_org = picker
            .preferred_org_id
            .as_deref()
            .and_then(|id| orgs.iter().position(|o| o.id == id))
            .unwrap_or(0);
        picker.org_list.select(initial_org);
        picker.focus = if orgs.len() <= 1 {
            PickerPane::Workspaces
        } else {
            PickerPane::Organizations
        };
        picker.sync_workspace_selection();
        picker
    }

    pub fn can_focus_orgs(&self) -> bool {
        self.org_groups().len() > 1
    }

    pub fn title(&self) -> &'static str {
        if self.can_focus_orgs() {
            "Choose organization & workspace"
        } else {
            "Choose your workspace"
        }
    }

    pub fn subtitle(&self) -> String {
        if self.can_focus_orgs() {
            "Select the organization and workspace to use with Vibe".to_owned()
        } else {
            self.focused_org_name()
                .unwrap_or_else(|| "Select the workspace to use with Vibe".to_owned())
        }
    }

    pub fn hints(&self) -> [Hint; 3] {
        match self.focus {
            PickerPane::Organizations => {
                let middle = if self
                    .focused_org()
                    .is_some_and(|o| o.workspace_indices.len() > 1)
                {
                    (key::RIGHT_ENTER, action::WORKSPACES)
                } else {
                    hints::SELECT
                };
                [
                    (key::ARROWS, action::NAVIGATE),
                    middle,
                    (key::ESC, action::SKIP),
                ]
            }
            PickerPane::Workspaces => {
                let esc = if self.can_focus_orgs() {
                    (key::LEFT_ESC, action::BACK)
                } else {
                    (key::ESC, action::SKIP)
                };
                [(key::ARROWS, action::NAVIGATE), hints::SELECT, esc]
            }
        }
    }

    pub fn active_filter(&self) -> &str {
        match self.focus {
            PickerPane::Organizations => &self.org_filter,
            PickerPane::Workspaces => &self.ws_filter,
        }
    }

    pub fn filter_prompt(&self) -> (String, bool) {
        let f = self.active_filter();
        match (self.focus, f.is_empty()) {
            (PickerPane::Organizations, true) => ("Type to filter organizations...".into(), true),
            (PickerPane::Workspaces, true) => ("Type to filter workspaces...".into(), true),
            (PickerPane::Organizations, false) => (format!("Filter organizations: {f}"), false),
            (PickerPane::Workspaces, false) => (format!("Filter workspaces: {f}"), false),
        }
    }

    /// Fixed visible row height across all orgs so switching orgs never jumps vertically.
    pub fn visible_rows(&self) -> usize {
        let groups = self.org_groups();
        let max_ws = groups
            .iter()
            .map(|g| g.workspace_indices.len())
            .max()
            .unwrap_or(0);
        groups.len().max(max_ws).clamp(1, MAX_VISIBLE_ROWS)
    }

    pub fn org_rows(&self) -> Vec<PickerRow> {
        self.filtered_orgs()
            .into_iter()
            .map(|org| PickerRow {
                label: org.display_name,
                detail: (org.workspace_indices.len() > 1)
                    .then(|| format!("({})", org.workspace_indices.len())),
            })
            .collect()
    }

    pub fn workspace_rows(&self) -> Vec<PickerRow> {
        self.filtered_workspaces()
            .into_iter()
            .map(|idx| PickerRow {
                label: self.tenants[idx].workspace_name.clone(),
                detail: None,
            })
            .collect()
    }

    pub fn focused_org_name(&self) -> Option<String> {
        self.focused_org().map(|o| o.display_name)
    }

    pub fn active_list(&self) -> &OptionList<MultiAction> {
        match self.focus {
            PickerPane::Organizations => &self.org_list,
            PickerPane::Workspaces => &self.ws_list,
        }
    }

    pub fn list_at(&self, at: (u16, u16)) -> &OptionList<MultiAction> {
        if self.ws_list.index_at(at).is_some() {
            &self.ws_list
        } else if self.org_list.index_at(at).is_some() {
            &self.org_list
        } else {
            self.active_list()
        }
    }

    pub(super) fn sync_workspace_selection(&mut self) {
        self.ws_filter.clear();
        let workspaces = self.filtered_workspaces();
        let initial = self
            .preferred_ws_id
            .as_deref()
            .and_then(|ws| {
                workspaces
                    .iter()
                    .position(|&i| self.tenants[i].workspace_id == ws)
            })
            .unwrap_or(0);
        self.ws_list.select(initial);
    }

    pub(super) fn org_groups(&self) -> Vec<OrgGroup> {
        group_organizations(&self.tenants)
    }

    pub(super) fn filtered_orgs(&self) -> Vec<OrgGroup> {
        let query = self.org_filter.trim();
        let groups = self.org_groups();
        if query.is_empty() {
            return groups;
        }
        fuzzy_sort(groups, |o| {
            crate::utils::fuzzy::score(query, &o.display_name)
        })
    }

    pub(super) fn focused_org(&self) -> Option<OrgGroup> {
        let orgs = self.filtered_orgs();
        orgs.get(self.org_list.selected()).cloned()
    }

    pub(super) fn filtered_workspaces(&self) -> Vec<usize> {
        let Some(org) = self.focused_org() else {
            return Vec::new();
        };
        let query = self.ws_filter.trim();
        if query.is_empty() {
            return org.workspace_indices;
        }
        fuzzy_sort(org.workspace_indices, |&idx| {
            crate::utils::fuzzy::score(query, &self.tenants[idx].workspace_name)
        })
    }
}
