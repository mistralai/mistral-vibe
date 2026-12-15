//! The manual update instructions, and the reinstall hint after a failed upgrade.

use std::path::Path;

use ratatui::style::{Modifier, Style};

use super::{color_span, UpdatePromptState};
use crate::ui::theme;
use crate::update_notifier::gateway::UpdateSource;

/// The Python uv installs Vibe on: some dependencies ship no wheels for newer
/// versions yet (see the install troubleshooting in `vibe/README.md`).
pub const UV_PYTHON: &str = "3.14";

/// The upgrade command for the install's own manager; uv is the documented install.
pub fn manual_update_command(source: UpdateSource) -> &'static str {
    match source {
        UpdateSource::Brew => "brew upgrade mistral-vibe",
        UpdateSource::Uv | UpdateSource::Pypi => "uv tool upgrade mistral-vibe",
    }
}

/// The post-dialog lines: which version to get and how, with every Vibe closed.
pub fn manual_update_lines(state: &UpdatePromptState) -> [String; 2] {
    [
        color_span(
            theme::text(theme::secondary()),
            &format!(
                "To update Vibe from {} to {}, close every running Vibe session (including IDE integrations), then run:",
                state.current_version, state.latest_version
            ),
        ),
        format!(
            "  {}",
            color_span(
                Style::default().add_modifier(Modifier::BOLD),
                &crate::utils::tls::uv_command_hint(manual_update_command(state.source))
            )
        ),
    ]
}

/// What to run when a failed upgrade removed the install it ran from: uv
/// upgrades a tool in place, so a failure after its uninstall step leaves no `vibe`.
pub fn reinstall_lines(source: UpdateSource, executable: &Path) -> Option<[String; 2]> {
    if executable.exists() {
        return None;
    }
    let command = match source {
        UpdateSource::Brew => "brew reinstall mistral-vibe".to_owned(),
        UpdateSource::Uv | UpdateSource::Pypi => {
            format!("uv tool install --force --python {UV_PYTHON} mistral-vibe")
        }
    };
    Some([
        color_span(
            theme::text(theme::secondary()),
            "The failed update removed Vibe. To install it again, run:",
        ),
        format!(
            "  {}",
            color_span(
                Style::default().add_modifier(Modifier::BOLD),
                &crate::utils::tls::uv_command_hint(&command)
            )
        ),
    ])
}

/// Print the instructions and exit: nothing ran, the user upgrades from a shell.
pub fn print_manual_update(state: &UpdatePromptState) -> Option<i32> {
    println!("{}", manual_update_lines(state).join("\n"));
    Some(0)
}
