//! Where a scrollbar drag or track page moves its owner: every target that paints a scrollbar has an arm.

use super::super::MouseTarget;
use crate::app::App;

/// A bottom-anchored offset (the transcript's, the console's) for top-down `position` out of `max`.
pub(super) fn transcript_scroll(position: usize, max: usize) -> u16 {
    u16::try_from(max - position.min(max)).unwrap_or(u16::MAX)
}

/// Scroll `target` so its first visible line is `position`, clamped to `max`.
pub(super) fn apply(app: &mut App, target: MouseTarget, position: usize, max: usize) {
    let position = position.min(max);
    match target {
        MouseTarget::ThemePicker
        | MouseTarget::ModelPicker
        | MouseTarget::ThinkingPicker
        | MouseTarget::ModePicker
        | MouseTarget::TasksPanel
        | MouseTarget::TranscriptSearch
        | MouseTarget::LogLevelPicker
        | MouseTarget::ArtifactsModal
        | MouseTarget::Loops
        | MouseTarget::GoalConfirm
        | MouseTarget::Mcp
        | MouseTarget::Plugins
        | MouseTarget::TrustedFolders
        | MouseTarget::Skills
        | MouseTarget::Hooks
        | MouseTarget::Scratchpad
        | MouseTarget::Config
        | MouseTarget::ConfigGroups
        | MouseTarget::Question
        | MouseTarget::McpOAuth
        | MouseTarget::ConnectorAuth
        | MouseTarget::SubagentList => {
            if let Some(list) = super::super::option_list(app, target) {
                list.detach_at(position);
            }
        }
        // Only the sessions column paints a bar: `option_list` would pick the folders under a stale pointer.
        MouseTarget::SessionsPage => app.sessions_page.browse.list.detach_at(position),
        MouseTarget::Transcript => {
            let scroll = transcript_scroll(position, max);
            app.view.scroll = scroll;
            app.view.scroll_target = scroll;
        }
        MouseTarget::Completion => {
            app.completion.scroll = position;
            app.completion.reveal = false;
        }
        MouseTarget::Approval => app.approval.detail_scroll = position,
        MouseTarget::SkillsBody => crate::skills_browser::scroll_body_to(app, position),
        MouseTarget::LoopsDetails => app.loops.details.scroll_to(position),
        MouseTarget::HooksDetails => app.hooks.details.scroll_to(position),
        MouseTarget::ConfigDetails => app.config_screen.details.scroll_to(position),
        MouseTarget::ScratchpadNote => {
            if let Some(reader) = app.scratchpad.reader.as_mut() {
                reader.pane.scroll_to(position);
            }
        }
        // A choice list scrolls as an option list; a text box scrolls its draft.
        MouseTarget::ConfigEditor | MouseTarget::ConfigInput => {
            match super::super::option_list(app, target) {
                Some(list) => list.detach_at(position),
                None => crate::config_edit::scroll_to(app, position),
            }
        }
        MouseTarget::Trust => app.trust.scroll = position,
        MouseTarget::RailWindow => crate::rail::scroll_to(app, position),
        MouseTarget::ReleaseNotes => app.release_notes.scroll = position,
        MouseTarget::CodePreview => crate::code_preview::scroll_to(app, position),
        MouseTarget::ProxySetup => {
            app.proxy_setup.scroll = position;
            app.proxy_setup.free_scroll = true;
        }
        MouseTarget::SessionsPreview => {
            crate::sessions_page::preview_view::scroll_to(app, transcript_scroll(position, max));
        }
        MouseTarget::DebugConsole => {
            app.debug_console.scroll = transcript_scroll(position, max);
        }
        // The wizard's theme preview reads the live drag position itself (`drag_scroll`): its scroll state is not app-owned.
        MouseTarget::OnboardingPreview => {}
        // These never paint a scrollbar: one that starts to must get its own arm above.
        MouseTarget::Blocked
        | MouseTarget::JumpToBottom
        | MouseTarget::StickyPrompt
        | MouseTarget::Composer
        | MouseTarget::Loading
        | MouseTarget::GoalRow
        | MouseTarget::LoopsForm
        | MouseTarget::BottomApp
        | MouseTarget::HooksForm
        | MouseTarget::OrgPicker
        | MouseTarget::OidcRecovery
        | MouseTarget::OidcMigration
        | MouseTarget::ConfigTargets
        | MouseTarget::BottomBar
        | MouseTarget::Rail
        | MouseTarget::TodoSidebar
        | MouseTarget::Onboarding
        | MouseTarget::OnboardingThemeList
        | MouseTarget::OnboardingTenantList
        | MouseTarget::OnboardingLinks
        | MouseTarget::OnboardingInputs => {}
    }
}
