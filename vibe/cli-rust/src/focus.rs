//! The surface that owns the keyboard and the screen, in one precedence order.

use crate::app::App;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Focus {
    Trust,
    Config,
    ReleaseNotes,
    Approval,
    Question,
    VoiceApp,
    BranchApp,
    ProxySetup,
    SessionsPage,
    Storage,
    Mcp,
    Plugins,
    TrustedFolders,
    Hooks,
    Skills,
    ContextApp,
    Scratchpad,
    UsageApp,
    McpOAuth,
    ConnectorAuth,
    OidcRecovery,
    OidcMigration,
    Rewind,
    ProviderKey,
    ThemePicker,
    ModelPicker,
    OrgPicker,
    LogLevelPicker,
    ThinkingPicker,
    ModePicker,
    Loops,
    Goal,
    RailWindow,
    SubagentList,
    Rail,
    Composer,
}

impl Focus {
    /// The rail, an open rail window or the subagent list: the surfaces Ctrl+X and window switching reach.
    pub fn is_rail_surface(self) -> bool {
        matches!(self, Focus::Rail | Focus::RailWindow | Focus::SubagentList)
    }
}

impl App {
    /// The first open surface, checked from highest to lowest precedence.
    pub fn focus(&self) -> Focus {
        // Entered from an approval or question, the rail ranks above the box, which comes back once it is left.
        let answer_first = !self.rail.above_answer;
        [
            (self.trust.open, Focus::Trust),
            (self.oidc_migration.is_forced_open(), Focus::OidcMigration),
            (self.config_screen.open, Focus::Config),
            (self.release_notes.open, Focus::ReleaseNotes),
            (answer_first && self.approval.open, Focus::Approval),
            (answer_first && self.question_app.open, Focus::Question),
            (self.voice_app.open, Focus::VoiceApp),
            (self.branch_app.open, Focus::BranchApp),
            (self.proxy_setup.open, Focus::ProxySetup),
            (self.sessions_page.open, Focus::SessionsPage),
            (self.storage.open, Focus::Storage),
            (self.mcp.open, Focus::Mcp),
            (self.plugins.open, Focus::Plugins),
            (self.trusted_folders.open, Focus::TrustedFolders),
            (self.hooks.open, Focus::Hooks),
            (self.skills_browser.open, Focus::Skills),
            (self.context_app.open, Focus::ContextApp),
            (self.scratchpad.open, Focus::Scratchpad),
            (self.usage_app.open, Focus::UsageApp),
            (self.mcp_oauth.open, Focus::McpOAuth),
            (self.connector_auth.open, Focus::ConnectorAuth),
            (self.oidc_recovery.open, Focus::OidcRecovery),
            (self.oidc_migration.open, Focus::OidcMigration),
            (self.rewind.open, Focus::Rewind),
            (self.provider_key.open, Focus::ProviderKey),
            (self.theme_picker.open, Focus::ThemePicker),
            (self.model_picker.open, Focus::ModelPicker),
            (self.org_picker.open, Focus::OrgPicker),
            (self.log_level_picker.open, Focus::LogLevelPicker),
            (self.thinking_picker.open, Focus::ThinkingPicker),
            (self.mode_picker.open, Focus::ModePicker),
            (self.rail.focused && self.rail.letters, Focus::Rail),
            (self.loops.open, Focus::Loops),
            (self.goal.panel.is_some(), Focus::Goal),
            (crate::rail::window(self).is_some(), Focus::RailWindow),
            (self.subagents.list.focused, Focus::SubagentList),
            (self.rail.focused, Focus::Rail),
            (self.approval.open, Focus::Approval),
            (self.question_app.open, Focus::Question),
        ]
        .into_iter()
        .find_map(|(open, focus)| open.then_some(focus))
        .unwrap_or(Focus::Composer)
    }

    /// Whether a picker the user opened, or is opening, owns Esc and Ctrl+C over the turn.
    pub fn picker_focused(&self) -> bool {
        !matches!(
            self.focus(),
            Focus::Approval | Focus::Question | Focus::Composer | Focus::SubagentList | Focus::Rail
        )
    }
}

/// Whether the focused surface moves through something with Tab, so Shift+Tab moves back through it instead of cycling agents.
pub fn tab_navigates(app: &App) -> bool {
    match app.focus() {
        // The form's fields, else the rail windows the loop list is one of.
        Focus::Loops => app.loops.form.is_some() || crate::rail::loop_list(app),
        Focus::Goal | Focus::ProxySetup => true,
        Focus::OidcMigration if app.oidc_migration.mode.is_forced() => true,
        Focus::Question => crate::question_app::has_tabs(app),
        Focus::OrgPicker => app.org_picker.tab_navigates(),
        Focus::Hooks => app.hooks.form.is_some() || app.hooks.confirm.is_some(),
        // A child view is no rail surface: Shift+Tab cycles agents there.
        Focus::SubagentList if app.subagents.viewed_subagent_id.is_some() => false,
        // The rail and its windows walk their items with Tab and Shift+Tab.
        focus if focus.is_rail_surface() => true,
        Focus::Skills => {
            let browser = &app.skills_browser;
            browser.confirm.is_some() || (browser.registry && browser.page.is_none())
        }
        // The page's panes, else the editor's save targets; a locked field's read-only view has none.
        Focus::Config => match &app.config_screen.edit {
            Some(edit) => edit.field.writable && !app.config_screen.targets.is_empty(),
            None => app.config_screen.search.query.trim().is_empty(),
        },
        _ => false,
    }
}
