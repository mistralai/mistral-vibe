//! The `--setup` exit surface: the post-wizard messages and the
//! session-less exit that reaps the child. No session is ever opened, so
//! the trust gate never fires and nothing lands through `config/write`.

use std::io::{IsTerminal, Write};
use std::sync::Arc;

use anyhow::Result;

use crate::server::{child::ChildHandle, Client};
use crate::startup::StartupRecorder;
use crate::terminal::{TerminalGuard, Tui};
use crate::ui::theme::fixed::sgr;
use crate::utils::history_persist::Persister;

pub const SETUP_CANCELLED: &str = "Setup cancelled. See you next time!";
pub const SETUP_COMPLETE: &str =
    "Setup complete 🎉. Run \"vibe\" to start using the Mistral Vibe CLI.";

/// Which credential a completed wizard run persisted.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum SavedCredential {
    /// Browser or device-flow OIDC sign-in for Mistral AI.
    OidcSignIn,
    /// An API key stored for the provider.
    ApiKey { provider: String, env_var: String },
}

/// What a completed wizard run saved and warned about.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct SetupCompletion {
    pub warnings: Vec<String>,
    pub saved: Option<SavedCredential>,
    pub shell_key_override: Option<String>,
    pub storage_notice: Option<String>,
}

/// The completed-setup exit message: highlights the quoted `"vibe"` in green
/// and names what was saved, dropping color off-TTY and under NO_COLOR.
pub fn setup_complete_message(saved: Option<&SavedCredential>) -> String {
    let green =
        crate::session_exit::color_span(std::io::stdout().is_terminal(), sgr::GREEN, sgr::GREEN)
            .filter(|_| !crate::session_exit::no_color());
    let highlight = |text: &str| match green {
        Some(code) => text.replace("\"vibe\"", &format!("{code}\"vibe\"\u{1b}[0m")),
        None => text.to_owned(),
    };
    match (saved_summary(saved), SETUP_COMPLETE.split_once(". ")) {
        (Some(detail), Some((heading, run_line))) => {
            format!("\n{heading}. {detail}\n{}\n", highlight(run_line))
        }
        _ => format!("\n{}\n", highlight(SETUP_COMPLETE)),
    }
}

fn saved_summary(saved: Option<&SavedCredential>) -> Option<String> {
    match saved? {
        SavedCredential::OidcSignIn => Some("Mistral sign-in saved.".to_owned()),
        SavedCredential::ApiKey { provider, env_var } => {
            Some(match (provider.as_str(), env_var.is_empty()) {
                ("mistral", false) => format!("Saved Mistral API key ({env_var})."),
                (_, false) => format!("Saved API key for {provider} ({env_var})."),
                (_, true) => format!("Saved API key for {provider}."),
            })
        }
    }
}

/// Prominent post-setup notice when the parent shell already exports the
/// provider's API key env var: OIDC takes precedence in interactive Vibe
/// without touching the shell env var, whereas a saved API key is shadowed.
pub fn shell_override_exit_warning(env_var: &str, saved: Option<&SavedCredential>) -> String {
    if matches!(saved, Some(SavedCredential::OidcSignIn)) {
        return format!(
            "\nInteractive Vibe will use your Mistral sign-in and leave {env_var} in your shell \
             untouched for other tools (`vibe -p` and CI keep using {env_var}).\n"
        );
    }
    let enabled = std::io::stdout().is_terminal() && !crate::session_exit::no_color();
    let (yellow, reset) = if enabled {
        (sgr::YELLOW, "\x1b[0m")
    } else {
        ("", "")
    };
    let env_where = if cfg!(windows) {
        "in your system or PowerShell profile environment variables"
    } else {
        "e.g. in ~/.zshrc or ~/.bashrc"
    };
    format!(
        "\n{yellow}Warning: {env_var} is set in your shell environment and overrides your saved API key.{reset}\n\
         Unset {env_var} ({env_where}) to use the new key.\n"
    )
}

/// The `save_error` warning: the key lives in the server process's
/// memory for this run only (the keyring and `.env` writes both failed).
pub fn save_warning_message(error: &str) -> String {
    let path = crate::utils::paths::vibe_home()
        .map(|home| home.join(".env").display().to_string())
        .unwrap_or_else(|| "the .env file under your Vibe home".to_owned());
    format!(
        "\nWarning: Could not save API key to .env file: {error}\n\
         The API key is set for this session only. \
         You may need to set it manually in {path}\n"
    )
}

/// The `provider_config_error` exit message: the key was saved, but the
/// provider config write failed.
pub fn provider_config_warning(error: &str) -> String {
    format!(
        "\nWarning: Could not save provider config: {error}\n\
         The API key was saved, but the custom domain provider configuration \
         was not persisted to config.toml. You may need to update your \
         provider's browser_auth_base_url / browser_auth_api_base_url \
         settings manually.\n"
    )
}

/// The `env_var_error` exit message: nothing was saved and the run exits 1.
/// The failure line is yellow, the remedy dim.
pub fn env_var_error_message(env_key: &str) -> String {
    let enabled = std::io::stdout().is_terminal() && !crate::session_exit::no_color();
    let (yellow, dim) = if enabled {
        (sgr::YELLOW, "\x1b[2m")
    } else {
        ("", "")
    };
    let reset = if enabled { "\x1b[0m" } else { "" };
    format!(
        "\n{yellow}Could not save the API key because this provider is \
         configured with an invalid environment variable name: {env_key}.{reset}\n\
         {dim}The API key was not saved for this session. Update the \
         provider's api_key_env_var setting in your config and try again.{reset}\n"
    )
}

/// The interactive paths' post-wizard warnings (both print in every
/// mode): the same warning lines as `--setup`, without the
/// completion line — a clean wizard run stays silent.
pub fn warnings_message(warnings: &[String]) -> Option<String> {
    (!warnings.is_empty()).then(|| warnings.concat())
}

/// Pre-TUI warning lines for an interactive wizard run, including any OIDC storage fallback notice.
pub fn outcome_warnings(outcome: &SetupCompletion) -> Option<String> {
    let mut parts = outcome.warnings.clone();
    if let Some(notice) = &outcome.storage_notice {
        parts.push(format!("\n{notice}\n"));
    }
    warnings_message(&parts)
}

/// Print the wizard's continue-anyway warnings on the real terminal before
/// the TUI takes over: suspend the alternate
/// screen, print, re-enter, and clear so the next frame paints in full.
pub fn print_pre_tui_warning(
    message: &str,
    terminal: &mut Tui,
    guard: &mut TerminalGuard,
) -> Result<()> {
    guard.suspend();
    {
        let mut out = std::io::stdout();
        let _ = writeln!(out, "{message}");
        let _ = out.flush();
    }
    guard.resume()?;
    crate::terminal::repaint(terminal)?;
    Ok(())
}

/// The old-server skew: `setup/*` is absent, and no local fallback writer
/// exists (decision 10) — the run fails with a clear error instead.
pub fn setup_unavailable_message(detail: &str) -> String {
    format!(
        "\nSetup is unavailable: {detail}.\n\
         Update the Mistral Vibe CLI and app-server, then run setup again.\n"
    )
}

/// The wizard could not run at all: the app-server never started, or a
/// `setup/*` call failed on the wire — a plain failure, never the
/// old-server skew's version wording.
pub fn setup_failed_message(detail: &str) -> String {
    format!("\nSetup failed: {detail}.\n")
}

/// The cancelled exit message in named ANSI yellow, kept at every color
/// depth and dropped under NO_COLOR or off-TTY.
pub fn setup_cancelled_message() -> String {
    let yellow =
        crate::session_exit::color_span(std::io::stdout().is_terminal(), sgr::YELLOW, sgr::YELLOW)
            .filter(|_| !crate::session_exit::no_color());
    match yellow {
        Some(code) => format!("\n{code}{SETUP_CANCELLED}\x1b[0m"),
        None => format!("\n{SETUP_CANCELLED}"),
    }
}

/// Restore the terminal once through `TerminalGuard`, then print the
/// post-wizard message on the primary screen so no later `LeaveAlternateScreen`
/// can restore the cursor back over it.
pub fn restore_and_print(terminal: Tui, guard: TerminalGuard, message: Option<&str>) {
    drop(guard);
    crate::terminal::release(terminal);
    if let Some(message) = message {
        let mut out = std::io::stdout();
        let _ = writeln!(out, "{message}");
        let _ = out.flush();
    }
}

/// The `--setup` exit message: the completion confirmation (or continue-anyway
/// save/provider warnings), followed by the shell-override warning whenever
/// a credential was persisted and the shell environment shadows it.
pub fn setup_exit_message(outcome: &SetupCompletion) -> String {
    let mut message = warnings_message(&outcome.warnings)
        .unwrap_or_else(|| setup_complete_message(outcome.saved.as_ref()));
    if outcome.saved.is_some() {
        if let Some(env_var) = &outcome.shell_key_override {
            message.push_str(&shell_override_exit_warning(
                env_var,
                outcome.saved.as_ref(),
            ));
        }
    }
    if let Some(notice) = &outcome.storage_notice {
        message.push('\n');
        message.push_str(notice);
        message.push('\n');
    }
    message
}

/// `--setup`'s session-less end: the wizard already ran `setup/*` on the
/// initialized connection, so the terminal restores once, the outcome prints,
/// and the child is reaped — no handshake, no session, no trust gate.
pub async fn finish_setup(
    terminal: Tui,
    guard: TerminalGuard,
    client: &Arc<Client>,
    child: ChildHandle,
    outcome: SetupCompletion,
) -> Result<std::process::ExitCode> {
    let message = setup_exit_message(&outcome);
    restore_and_print(terminal, guard, Some(&message));
    // stdin EOF is the server's exit signal; the child is reaped after.
    client.close_stdin().await;
    match child.wait_with_grace().await {
        Some(status) => tracing::debug!("app-server reaped after setup: {status}"),
        None => tracing::debug!("app-server SIGKILLed after setup grace"),
    }
    Ok(std::process::ExitCode::SUCCESS)
}

/// The exit flushes every `--setup` exit path runs, in the normal loop's
/// order: history, timings, then Sentry.
pub fn exit_flushes(history_flush: &Arc<Persister>, timings: &StartupRecorder) {
    history_flush.flush();
    timings.flush();
    crate::observability::sentry::flush();
}
