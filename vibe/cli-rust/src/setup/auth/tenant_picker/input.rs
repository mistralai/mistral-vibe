//! Keyboard, paste, wheel, and mouse handling for the side-by-side `TenantPicker`.

use crossterm::event::{KeyCode, KeyEvent, KeyModifiers, MouseButton, MouseEvent, MouseEventKind};

use super::{PickerOutcome, PickerPane, TenantPicker};
use crate::option_list::Click;

impl TenantPicker {
    pub fn step_pane(&mut self, pane: PickerPane, down: bool) {
        match pane {
            PickerPane::Organizations => {
                let count = self.filtered_orgs().len();
                if count > 0 {
                    let prev = self.org_list.selected();
                    let next = crate::list_nav::wrap(prev, count, down);
                    self.org_list.select(next);
                    if next != prev {
                        self.sync_workspace_selection();
                    }
                }
            }
            PickerPane::Workspaces => {
                let count = self.filtered_workspaces().len();
                if count > 0 {
                    let next = crate::list_nav::wrap(self.ws_list.selected(), count, down);
                    self.ws_list.select(next);
                }
            }
        }
    }

    pub fn handle_wheel(&mut self, down: bool, at: Option<(u16, u16)>) {
        let pane = match at {
            Some(pos) if self.ws_pane_area.contains(pos.into()) => PickerPane::Workspaces,
            Some(pos) if self.can_focus_orgs() && self.org_pane_area.contains(pos.into()) => {
                PickerPane::Organizations
            }
            _ => self.focus,
        };
        self.step_pane(pane, down);
    }

    pub fn handle_mouse(&mut self, event: MouseEvent) -> PickerOutcome {
        let at = (event.column, event.row);
        if matches!(event.kind, MouseEventKind::Drag(MouseButton::Left)) {
            self.org_list.drag(at);
            self.ws_list.drag(at);
            return PickerOutcome::None;
        }
        let prev_focus = self.focus;
        if self.can_focus_orgs() {
            if let Some(click) = self.org_list.mouse(event) {
                self.focus = PickerPane::Organizations;
                self.error = None;
                if matches!(click, Click::Confirm(_)) && prev_focus == PickerPane::Organizations {
                    return self.confirm_org();
                }
                self.sync_workspace_selection();
                return PickerOutcome::None;
            }
        }
        if let Some(click) = self.ws_list.mouse(event) {
            self.focus = PickerPane::Workspaces;
            self.error = None;
            if matches!(click, Click::Confirm(_)) && prev_focus == PickerPane::Workspaces {
                return self.confirm_workspace();
            }
            return PickerOutcome::None;
        }
        if matches!(event.kind, MouseEventKind::Down(MouseButton::Left))
            && self.org_list.index_at(at).is_none()
            && self.ws_list.index_at(at).is_none()
        {
            if self.org_pane_area.contains(at.into()) && self.can_focus_orgs() {
                self.focus = PickerPane::Organizations;
            } else if self.ws_pane_area.contains(at.into())
                && !self.filtered_workspaces().is_empty()
            {
                self.focus = PickerPane::Workspaces;
            }
        }
        PickerOutcome::None
    }

    pub fn handle_key(&mut self, key: KeyEvent) -> PickerOutcome {
        match key.code {
            KeyCode::Up | KeyCode::Down => self.step_pane(self.focus, key.code == KeyCode::Down),
            KeyCode::Enter => return self.confirm_focused(),
            KeyCode::Right | KeyCode::Tab
                if self.focus == PickerPane::Organizations
                    && !key.modifiers.contains(KeyModifiers::SHIFT) =>
            {
                if self
                    .focused_org()
                    .is_some_and(|o| o.workspace_indices.len() > 1)
                {
                    self.focus_workspaces();
                }
            }
            KeyCode::Left | KeyCode::BackTab
                if self.focus == PickerPane::Workspaces && self.can_focus_orgs() =>
            {
                self.focus_organizations();
            }
            KeyCode::Tab
                if self.focus == PickerPane::Workspaces
                    && key.modifiers.contains(KeyModifiers::SHIFT)
                    && self.can_focus_orgs() =>
            {
                self.focus_organizations();
            }
            KeyCode::Esc => return self.handle_escape(),
            KeyCode::Backspace => self.pop_filter(),
            KeyCode::Char(c)
                if !c.is_control()
                    && !key.modifiers.intersects(
                        KeyModifiers::CONTROL | KeyModifiers::ALT | KeyModifiers::SUPER,
                    ) =>
            {
                self.push_filter_char(c);
            }
            _ => {}
        }
        PickerOutcome::None
    }

    pub fn paste(&mut self, text: &str) {
        let clean: String = text.chars().filter(|c| !c.is_control()).collect();
        if clean.is_empty() {
            return;
        }
        match self.focus {
            PickerPane::Organizations => {
                self.org_filter.push_str(&clean);
                self.org_list.select(0);
                self.sync_workspace_selection();
            }
            PickerPane::Workspaces => {
                self.ws_filter.push_str(&clean);
                self.ws_list.select(0);
            }
        }
        self.error = None;
    }

    fn push_filter_char(&mut self, c: char) {
        match self.focus {
            PickerPane::Organizations => {
                self.org_filter.push(c);
                self.org_list.select(0);
                self.sync_workspace_selection();
            }
            PickerPane::Workspaces => {
                self.ws_filter.push(c);
                self.ws_list.select(0);
            }
        }
        self.error = None;
    }

    fn pop_filter(&mut self) {
        match self.focus {
            PickerPane::Organizations if self.org_filter.pop().is_some() => {
                self.org_list.select(0);
                self.sync_workspace_selection();
                self.error = None;
            }
            PickerPane::Workspaces if self.ws_filter.pop().is_some() => {
                self.ws_list.select(0);
                self.error = None;
            }
            _ => {}
        }
    }

    fn handle_escape(&mut self) -> PickerOutcome {
        match self.focus {
            PickerPane::Organizations => {
                if !self.org_filter.is_empty() {
                    self.org_filter.clear();
                    self.org_list.select(0);
                    self.sync_workspace_selection();
                    self.error = None;
                    return PickerOutcome::None;
                }
                PickerOutcome::Skipped
            }
            PickerPane::Workspaces => {
                if !self.ws_filter.is_empty() {
                    self.ws_filter.clear();
                    self.sync_workspace_selection();
                    self.error = None;
                    return PickerOutcome::None;
                }
                if self.can_focus_orgs() {
                    self.focus_organizations();
                    return PickerOutcome::None;
                }
                PickerOutcome::Skipped
            }
        }
    }

    fn focus_workspaces(&mut self) {
        let had_filter = !self.ws_filter.is_empty();
        self.ws_filter.clear();
        self.focus = PickerPane::Workspaces;
        self.error = None;
        if had_filter {
            self.sync_workspace_selection();
        }
    }

    fn focus_organizations(&mut self) {
        self.ws_filter.clear();
        self.focus = PickerPane::Organizations;
        self.error = None;
        self.sync_workspace_selection();
    }

    fn confirm_focused(&mut self) -> PickerOutcome {
        match self.focus {
            PickerPane::Organizations => self.confirm_org(),
            PickerPane::Workspaces => self.confirm_workspace(),
        }
    }

    fn confirm_org(&mut self) -> PickerOutcome {
        let Some(org) = self.focused_org() else {
            return PickerOutcome::None;
        };
        if org.workspace_indices.len() > 1 {
            self.focus_workspaces();
            return PickerOutcome::None;
        }
        let t = &self.tenants[org.workspace_indices[0]];
        PickerOutcome::Selected {
            organization_id: t.organization_id.clone(),
            workspace_id: t.workspace_id.clone(),
        }
    }

    fn confirm_workspace(&self) -> PickerOutcome {
        let Some(&idx) = self.filtered_workspaces().get(self.ws_list.selected()) else {
            return PickerOutcome::None;
        };
        let t = &self.tenants[idx];
        PickerOutcome::Selected {
            organization_id: t.organization_id.clone(),
            workspace_id: t.workspace_id.clone(),
        }
    }
}
