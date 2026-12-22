//! Ending a captured gesture before its release.

use super::{scrollbar, Capture, MouseTarget};
use crate::app::App;
use crate::selection;

/// End the captured gesture, keeping (and copying) the selection in flight or aborting it.
pub(crate) fn cancel_capture(app: &mut App, keep_selection: bool) {
    if let Some(Capture::Target(target) | Capture::SelectOnly(target)) =
        app.view.mouse.capture.take()
    {
        // A screen selection can start on any target, listed or not.
        if selection::screen::dragging(app)
            || matches!(
                target,
                MouseTarget::Transcript
                    | MouseTarget::Composer
                    | MouseTarget::Trust
                    | MouseTarget::BottomBar
                    | MouseTarget::Loading
                    | MouseTarget::CodePreview
                    | MouseTarget::GoalRow
                    | MouseTarget::RailWindow
                    | MouseTarget::Question
                    | MouseTarget::Approval
                    | MouseTarget::BottomApp
                    | MouseTarget::ProxySetup
                    | MouseTarget::ThemePicker
                    | MouseTarget::ModelPicker
                    | MouseTarget::OrgPicker
                    | MouseTarget::ThinkingPicker
                    | MouseTarget::ModePicker
                    | MouseTarget::LogLevelPicker
                    | MouseTarget::ArtifactsModal
                    | MouseTarget::TranscriptSearch
                    | MouseTarget::Loops
                    | MouseTarget::GoalConfirm
                    | MouseTarget::SessionsPage
                    | MouseTarget::SessionsPreview
                    | MouseTarget::Mcp
                    | MouseTarget::Plugins
                    | MouseTarget::TrustedFolders
                    | MouseTarget::Hooks
                    | MouseTarget::HooksForm
                    | MouseTarget::Skills
                    | MouseTarget::SkillsBody
                    | MouseTarget::LoopsDetails
                    | MouseTarget::HooksDetails
                    | MouseTarget::ConfigDetails
                    | MouseTarget::LoopsForm
                    | MouseTarget::Scratchpad
                    | MouseTarget::ScratchpadNote
                    | MouseTarget::McpOAuth
                    | MouseTarget::ConnectorAuth
                    | MouseTarget::OidcRecovery
                    | MouseTarget::OidcMigration
                    | MouseTarget::Onboarding
                    | MouseTarget::OnboardingThemeList
                    | MouseTarget::OnboardingPreview
                    | MouseTarget::OnboardingLinks
                    | MouseTarget::OnboardingInputs
            )
        {
            if keep_selection {
                selection::end_drag(app);
            } else {
                selection::cancel_drag(app);
            }
        }
    }
    scrollbar::cancel(app);
}
